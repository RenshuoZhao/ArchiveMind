"""Pilot driver through the FastAPI auth/CSRF entrypoint.

It posts to `/secure-workflow/query` with a business session cookie and CSRF header,
using the real service endpoint and the real workflow graph. Tests use an isolated
backend and a fake model; no real API is called.

`end_to_end_agent_eval` stays false until the real model chain is reviewed.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from enterprise_eval.agent_graph_harness import WORKFLOW_TO_CANONICAL
from enterprise_eval.attribution import ToolCall, Transcript
from enterprise_eval.case_projection import agent_input, assert_safe
from enterprise_eval.harness_loop import grade
from enterprise_eval.model_harness import EmptyAnswerError, ModelMeta


class ServiceRequestError(RuntimeError):
    """Base error for non-200 HTTP responses from the service entrypoint."""

    def __init__(self, status_code: int, detail: str, *, prefix: str = "service entrypoint returned unexpected status"):
        super().__init__(f"{prefix}: {status_code} {detail}")
        self.status_code = status_code
        self.detail = detail


class ServiceAuthError(ServiceRequestError):
    """HTTP 401/403 authentication or authorization failure at the service entrypoint."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(status_code, detail, prefix="service entrypoint rejected the request")


class ServiceRateLimitError(ServiceRequestError):
    """HTTP 429 rate-limit response from the service entrypoint."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(status_code, detail, prefix="service entrypoint rate limited the request")


class ServiceTimeoutError(ServiceRequestError):
    """HTTP 504 timeout response from the service entrypoint."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(status_code, detail, prefix="service entrypoint timed out")


class ServiceInternalError(ServiceRequestError):
    """HTTP 5xx internal error (e.g. unhandled runtime/guard exception) from the service entrypoint."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(status_code, detail, prefix="service entrypoint internal error")


def _classify_http_error(status_code: int, detail: str) -> tuple[str, ServiceRequestError]:
    if status_code in (401, 403):
        return "auth_failed", ServiceAuthError(status_code, detail)
    if status_code == 429:
        return "rate_limited", ServiceRateLimitError(status_code, detail)
    if status_code == 504:
        return "timeout", ServiceTimeoutError(status_code, detail)
    if 500 <= status_code < 600:
        return "server_error", ServiceInternalError(status_code, detail)
    return "request_failed", ServiceRequestError(status_code, detail)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_TRACE_ARG_KEYS = {
    "employee_id", "transfer_id", "report_id", "evidence_id", "limit", "before_id",
    "as_of", "system_time", "person_id", "event_id", "event_type", "birth_date",
    "name", "source_ids", "report_type", "query", "status", "review_id", "change_id",
}
_TRACE_MAX_CALLS = 32


def _bounded_trace(trace) -> list[dict]:
    """Keep only tool name + allowlisted argument keys; never free-form text bodies."""
    if not isinstance(trace, list):
        return []
    out: list[dict] = []
    for entry in trace[:_TRACE_MAX_CALLS]:
        if not isinstance(entry, dict):
            continue
        name = entry.get("tool")
        if not isinstance(name, str) or not name:
            continue
        arguments = entry.get("arguments")
        safe: dict = {}
        if isinstance(arguments, dict):
            for key, value in arguments.items():
                if key not in _TRACE_ARG_KEYS:
                    continue
                if isinstance(value, (int, float, bool)) or value is None:
                    safe[key] = value
                elif isinstance(value, str) and len(value) <= 64:
                    safe[key] = value
                elif isinstance(value, list) and len(value) <= 20:
                    cleaned = [item for item in value
                               if isinstance(item, (int, float, str)) and len(str(item)) <= 32]
                    if cleaned:
                        safe[key] = cleaned
        out.append({"tool": name, "arguments": safe})
    return out


class ServicePilotDriver:
    """Calls the real FastAPI service endpoint; caller supplies session + CSRF."""

    def __init__(self, client: httpx.AsyncClient, *, run_root: str | Path,
                 model_meta: ModelMeta | None = None, isolated_backend: bool = False,
                 scope_note: str | None = None, real_model_used: bool = False,
                 endpoint: str = '/secure-workflow/query'):
        self.client = client
        self.endpoint = endpoint
        self.run_root = Path(run_root)
        self.model_meta = model_meta
        self.isolated_backend = isolated_backend
        self.scope_note = scope_note or (
            "FastAPI /secure-workflow/query with auth/CSRF; isolated backend; "
            "fake model. Real model chain has not been reviewed.")
        self.real_model_used = real_model_used

    async def run(self, case: Any, *, session: str | None, csrf: str | None,
                  bearer: str | None = None) -> tuple[Transcript, dict]:
        payload = agent_input(case)
        assert_safe(payload, case)
        started = time.monotonic()
        started_at = _now()
        cookies = {"JSESSIONID": session} if session else {}
        headers = {"X-CSRF-TOKEN": csrf} if csrf else {}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        try:
            response = await self.client.post(
                self.endpoint,
                json={"message": payload["question"], "include_trace": True},
                cookies=cookies, headers=headers)
        except httpx.HTTPError as exc:
            self._write_failure(case, status="failed", http_status=None, notes=type(exc).__name__,
                                session=session, bearer=bearer, started=started,
                                started_at=started_at)
            raise
        if response.status_code != 200:
            detail = response.text[:200]
            failure_status, exc = _classify_http_error(response.status_code, detail)
            self._write_failure(case, status=failure_status, http_status=response.status_code,
                                notes=detail, session=session, bearer=bearer,
                                started=started, started_at=started_at)
            raise exc
        data = response.json()
        answer_value = data.get("answer", {}).get("content", "")
        answer = answer_value if isinstance(answer_value, str) else json.dumps(answer_value, ensure_ascii=False)
        calls = []
        for entry in data.get("trace", []):
            if entry.get("type") != "tool_call":
                continue
            name = entry.get("tool", "")
            canonical = WORKFLOW_TO_CANONICAL.get(name, name)
            arguments = entry.get("arguments") if isinstance(entry.get("arguments"), dict) else {}
            calls.append(ToolCall(tool=canonical, arguments=dict(arguments)))
        transcript = Transcript(calls=tuple(calls), answer=answer)
        graded = grade(case, transcript, {})
        status = "completed" if answer.strip() else "failed"
        record = self._record(case, status=status, http_status=200, calls=calls, answer=answer,
                              graded=graded, data=data, session=session, bearer=bearer,
                              started=started, started_at=started_at,
                              notes="service endpoint, isolated backend")
        if status != "completed":
            raise EmptyAnswerError("empty answer")
        return transcript, record

    def _base_record(self, case: Any, *, status: str, http_status: int | None,
                     session: str | None, bearer: str | None, started: float,
                     started_at: str, notes: str) -> dict:
        meta = self.model_meta
        run_id = f"{case.id}-{int(time.time() * 1000)}"
        return {
            "schema_version": "rrsi-service-pilot-run/v1",
            "run_id": run_id,
            "case_id": case.id,
            "split": case.split,
            "scope": "service_entrypoint",
            "service_entrypoint_used": True,
            "agent_graph_used": True,
            "session_context_used": session is not None,
            "csrf_verified": False,
            "auth_entrypoint_used": True,
            "bearer_auth_used": bearer is not None,
            "bearer_verified": False,
            "isolated_backend": self.isolated_backend,
            "chain_verified_on_isolated_backend": bool(self.isolated_backend),
            "end_to_end_agent_eval": False,
            "used_for_quality": False,
            "real_model_used": self.real_model_used,
            "scope_note": self.scope_note,
            "status": status,
            "http_status": http_status,
            "provider": meta.provider if meta else "fake",
            "model": meta.model if meta else "fake",
            "model_version": meta.model_version if meta else None,
            "model_version_source": meta.model_version_source if meta else "manual",
            "server_version_verified": meta.server_version_verified if meta else False,
            "version_reproducible": meta.version_reproducible if meta else False,
            "billed_as": meta.billed_as if meta else "fake",
            "started_at": started_at,
            "finished_at": _now(),
            "latency_seconds": round(time.monotonic() - started, 3),
            "recorded_at": _now(),
            "notes": notes,
        }

    def _write(self, record: dict) -> dict:
        self.run_root.mkdir(parents=True, exist_ok=True)
        path = self.run_root / f"{record['run_id']}.json"
        record["record_path"] = str(path)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record

    def _write_failure(self, case: Any, *, status: str, http_status: int | None,
                       notes: str, session: str | None, bearer: str | None,
                       started: float, started_at: str) -> dict:
        record = self._base_record(case, status=status, http_status=http_status,
                                   session=session, bearer=bearer, started=started,
                                   started_at=started_at, notes=notes)
        record.update({"agent_graph_used": False, "session_context_used": False,
                       "backend_read_count": 0, "canonical_calls": [], "answer": "",
                       "grade_passed": False})
        return self._write(record)

    def _record(self, case: Any, *, status: str, http_status: int, calls, answer: str,
                graded: Mapping[str, Any], data: Mapping[str, Any], session: str | None,
                bearer: str | None, started: float, started_at: str, notes: str) -> dict:
        record = self._base_record(case, status=status, http_status=http_status,
                                   session=session, bearer=bearer, started=started,
                                   started_at=started_at, notes=notes)
        record.update({
            "csrf_verified": True,
            "bearer_verified": bool(bearer) and http_status == 200,
            "backend_read_count": data.get("backend_read_count"),
            "canonical_calls": [call.tool for call in calls],
            "trace": _bounded_trace(data.get("trace")),
            "answer": answer,
            "grade_passed": bool(graded.get("passed")),
            "grade_finding": graded.get("finding"),
        })
        return self._write(record)
