"""Session-scoped view of the business backend for one delegated task.

The session cookie is bound to a single `HttpReader` instance that lives for the duration of
one role execution. It is never stored, never logged and never returned in an outcome.

Reads are the default and writes are the exception: exactly one role writes, and it does so
through `post`, which fetches a CSRF token with the same session first because the business
service requires one for any state-changing request. The CSRF round trip is not counted as a
role step — it is transport, not a business read.

The base-URL rule is reused from the existing adapter (`workflow_base_url`) instead of being
re-implemented: two copies of "loopback HTTP only" would eventually disagree, and the one
that disagreed would be the one nobody was reading.
"""
from __future__ import annotations

from typing import Any, Mapping

import httpx

import trace_context
from a2a.roles import ReaderError, WriteError

READ_TIMEOUT = 8.0
WRITE_TIMEOUT = 20.0


def _error_body(response: httpx.Response) -> tuple[str, str]:
    """Pull the backend's own code out of an error body, without trusting its shape."""
    try:
        body = response.json()
    except ValueError:
        return "BUSINESS_REJECTED", f"业务服务返回 {response.status_code}。"
    if isinstance(body, Mapping):
        code = body.get("code")
        message = body.get("message")
        return (str(code) if isinstance(code, str) and code else "BUSINESS_REJECTED",
                str(message) if isinstance(message, str) and message else f"业务服务返回 {response.status_code}。")
    return "BUSINESS_REJECTED", f"业务服务返回 {response.status_code}。"


class HttpReader:
    def __init__(self, session: str, base_url: str | None = None):
        if not session:
            raise ReaderError("UNAUTHENTICATED")
        self.session = session
        self.base_url = base_url
        # The trace id the business service reported for the last call. Kept so a caller can
        # prove the two sides are on one trace instead of assuming it.
        self.last_remote_trace = None

    def _base(self) -> str:
        if self.base_url:
            return self.base_url
        from agents.workflow_tools import workflow_base_url  # lazy: keeps this package light
        try:
            return workflow_base_url()
        except ValueError:
            raise ReaderError("UNAVAILABLE") from None

    async def get(self, path: str):
        try:
            async with httpx.AsyncClient(base_url=self._base(), timeout=READ_TIMEOUT, trust_env=False,
                                         follow_redirects=False,
                                         cookies={"JSESSIONID": self.session}) as client:
                response = await client.get(
                    path, headers=trace_context.inject({"Accept": "application/json"}))
                self.last_remote_trace = trace_context.parse(
                    response.headers.get(trace_context.HEADER))
        except (httpx.HTTPError, ValueError):
            raise ReaderError("UNAVAILABLE") from None
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError:
                raise ReaderError("INVALID_RESPONSE") from None
        if response.status_code == 401:
            raise ReaderError("UNAUTHENTICATED")
        if response.status_code == 403:
            raise ReaderError("FORBIDDEN")
        if response.status_code == 404:
            raise ReaderError("NOT_FOUND")
        raise ReaderError("UNAVAILABLE")

    async def post(self, path: str, payload: Mapping[str, Any]) -> Any:
        """One state-changing call, with the CSRF token the business service demands.

        A 4xx is a `WriteError` carrying the backend's code, not a transient read failure:
        retrying `STALE_ARCHIVE` would only reproduce it, and the caller must be able to tell
        the two apart without parsing prose.
        """
        try:
            async with httpx.AsyncClient(base_url=self._base(), timeout=WRITE_TIMEOUT,
                                         trust_env=False, follow_redirects=False,
                                         cookies={"JSESSIONID": self.session}) as client:
                token = await client.get(
                    "/api/auth/csrf",
                    headers=trace_context.inject({"Accept": "application/json"}))
                if token.status_code != 200:
                    raise ReaderError("UNAVAILABLE")
                try:
                    csrf = token.json()
                except ValueError:
                    raise ReaderError("INVALID_RESPONSE") from None
                if not isinstance(csrf, Mapping) or not csrf.get("token"):
                    raise ReaderError("INVALID_RESPONSE")
                header = str(csrf.get("headerName") or "X-CSRF-TOKEN")
                headers = trace_context.inject({"Accept": "application/json",
                                                header: str(csrf["token"])})
                response = await client.post(path, json=dict(payload), headers=headers)
                self.last_remote_trace = trace_context.parse(
                    response.headers.get(trace_context.HEADER))
        except (httpx.HTTPError, ValueError):
            raise ReaderError("UNAVAILABLE") from None
        if 200 <= response.status_code < 300:
            try:
                return response.json()
            except ValueError:
                raise ReaderError("INVALID_RESPONSE") from None
        if response.status_code == 401:
            raise ReaderError("UNAUTHENTICATED")
        code, message = _error_body(response)
        raise WriteError(code, message, response.status_code)


def factory(base_url: str | None = None):
    """Build the reader factory the A2A app expects: session in, reader out."""
    def build(session: str) -> HttpReader:
        return HttpReader(session, base_url)
    return build
