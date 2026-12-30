"""Dual-mode MCP client for the secure personnel workflow.

Supports:
1. Per-session isolated `stdio` subprocess (`ARCHIVE_MCP_MODE=stdio`): strongest OS process boundary.
2. Persistent shared `Streamable HTTP` MCP server (`ARCHIVE_MCP_MODE=http` or
   `ARCHIVE_WORKFLOW_TRANSPORT=mcp_http`): eliminates per-session Python cold startup overhead by
   reusing a pooled `httpx.AsyncClient` and passing a short-lived HMAC-signed delegation token.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import sys
import weakref
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import anyio
import httpx
from langchain_core.tools import StructuredTool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from agents.mcp_auth import MCP_DELEGATION_HEADER, issue_delegated_token, validate_session_cookie
from agents.workflow_tools import (
    workflow_applied_corrections,
    workflow_base_url,
    workflow_change_followups,
    workflow_change_reports,
    workflow_change_reviews,
    workflow_employee,
    workflow_employment_at,
    workflow_employment_evidence,
    workflow_evidence_withdrawals,
    workflow_find_employee,
    workflow_history,
    workflow_review_reopens,
    workflow_revisions,
    workflow_search_evidence,
    workflow_transfer_evidence,
)

MAPPING = {
    "find_employee": workflow_find_employee,
    "get_employee": workflow_employee,
    "get_employment_history": workflow_history,
    "get_employment_at": workflow_employment_at,
    "get_change_reports": workflow_change_reports,
    "get_change_reviews": workflow_change_reviews,
    "get_change_followups": workflow_change_followups,
    "get_change_evidence_withdrawals": workflow_evidence_withdrawals,
    "get_change_review_reopens": workflow_review_reopens,
    "get_applied_corrections": workflow_applied_corrections,
    "get_employment_evidence": workflow_employment_evidence,
    "search_employment_evidence": workflow_search_evidence,
    "get_transfer_revisions": workflow_revisions,
    "get_transfer_evidence": workflow_transfer_evidence,
}

_DELEGATED_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("archive_mcp_delegated_session", default="")
_DELEGATED_STATIC_TOKEN: contextvars.ContextVar[str] = contextvars.ContextVar("archive_mcp_delegated_static_token", default="")
_HTTP_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
_OVERRIDE_HTTP_CLIENT: httpx.AsyncClient | None = None


class _DelegatedTokenAuth(httpx.Auth):
    """Mints a fresh single-use short-lived delegation token per HTTP request."""

    def auth_flow(self, request: httpx.Request):
        sess = _DELEGATED_SESSION.get()
        if sess:
            request.headers[MCP_DELEGATION_HEADER] = issue_delegated_token(sess)
        else:
            static_tok = _DELEGATED_STATIC_TOKEN.get()
            if static_tok:
                request.headers[MCP_DELEGATION_HEADER] = static_tok
        yield request


def mcp_transport_mode() -> str:
    transport = os.getenv("ARCHIVE_WORKFLOW_TRANSPORT", "direct").strip().lower()
    if transport == "mcp_http":
        return "http"
    mode = os.getenv("ARCHIVE_MCP_MODE", "stdio").strip().lower()
    return "http" if mode == "http" else "stdio"


def validate_mcp_url(raw_url: str | None = None) -> str:
    url = (raw_url or os.getenv("ARCHIVE_MCP_URL", "http://127.0.0.1:8082/mcp")).strip()
    parsed = urlparse(url)
    allowed_hosts = {"127.0.0.1", "localhost", "::1", "archive-mcp", "mcp-http"}
    extra = os.getenv("ARCHIVE_MCP_ALLOWED_HOSTS", "")
    for item in extra.split(","):
        host = item.strip().split(":", 1)[0].strip("[]").lower()
        if host:
            allowed_hosts.add(host)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or hostname not in allowed_hosts or parsed.username or parsed.password:
        raise ValueError("ARCHIVE_MCP_URL host is not permitted for token delegation")
    return url


def _get_pooled_http_client() -> httpx.AsyncClient:
    if _OVERRIDE_HTTP_CLIENT is not None:
        return _OVERRIDE_HTTP_CLIENT
    loop = asyncio.get_running_loop()
    client = _HTTP_POOLS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            follow_redirects=False,
            trust_env=False,
            auth=_DelegatedTokenAuth(),
        )
        _HTTP_POOLS[loop] = client
    return client


async def _invoke(client, name, arguments):
    """Bound reads and return only safe failure states, never transport details.

    Do not retry or replace credentials: a fresh trusted request owns recovery.
    Cancellation deliberately propagates so request cleanup still runs.
    """
    try:
        response = await client.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=15))
    except (McpError, OSError, TimeoutError, anyio.EndOfStream,
            anyio.BrokenResourceError, anyio.ClosedResourceError):
        return json.dumps({"status": "unavailable"}, ensure_ascii=False)
    if response.isError:
        return json.dumps({"status": "upstream_error"}, ensure_ascii=False)
    try:
        payload = response.structuredContent
        if payload is None:
            payload = json.loads(response.content[0].text)
        if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
            raise ValueError("invalid tool result")
    except (ValueError, IndexError, AttributeError, TypeError):
        return json.dumps({"status": "upstream_error"}, ensure_ascii=False)
    return json.dumps(payload, ensure_ascii=False)


def _bind_tools(client: ClientSession, *, delegated_session: str = "") -> list[StructuredTool]:
    def wrap(remote_name, original):
        async def invoke(**kwargs):
            if delegated_session:
                tok = _DELEGATED_SESSION.set(delegated_session)
                try:
                    return await _invoke(client, remote_name, kwargs)
                finally:
                    _DELEGATED_SESSION.reset(tok)
            return await _invoke(client, remote_name, kwargs)

        return StructuredTool.from_function(
            coroutine=invoke,
            name=original.name,
            description=original.description,
            args_schema=original.args_schema,
        )

    return [wrap(name, original) for name, original in MAPPING.items()]


@asynccontextmanager
async def request_mcp_tools(session_cookie: str):
    validate_session_cookie(session_cookie)
    mode = mcp_transport_mode()
    if mode == "http":
        url = validate_mcp_url()
        http_client = _get_pooled_http_client()
        tok = _DELEGATED_SESSION.set(session_cookie)
        try:
            async with streamable_http_client(url, http_client=http_client, terminate_on_close=False) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=30)) as client:
                    await client.initialize()
                    remote = await client.list_tools()
                    if {item.name for item in remote.tools} != set(MAPPING):
                        raise RuntimeError("unexpected archive MCP tools")
                    yield _bind_tools(client, delegated_session=session_cookie)
        finally:
            _DELEGATED_SESSION.reset(tok)
        return

    src = Path(__file__).resolve().parents[1]
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE") if key in os.environ}
    env.update(
        PYTHONPATH=str(src),
        PERSONNEL_WORKFLOW_URL=workflow_base_url(),
        ARCHIVE_MCP_SESSION=session_cookie,
        USE_FAKE_MODEL="true",
    )
    params = StdioServerParameters(command=sys.executable, args=[str(src / "archive_mcp_server.py")], env=env)
    async with stdio_client(params) as (read, write):
        # Importing the existing agents package is slow on a cold Windows start.
        # Keep startup bounded separately from individual business reads.
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=120)) as client:
            await client.initialize()
            remote = await client.list_tools()
            if {item.name for item in remote.tools} != set(MAPPING):
                raise RuntimeError("unexpected archive MCP tools")
            yield _bind_tools(client)
