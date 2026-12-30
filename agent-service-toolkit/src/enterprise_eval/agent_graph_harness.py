"""Real workflow graph + session + permission adapter for the harness.

This runs the current `build_workflow_graph` (real LangGraph, real workflow tools, real
session ContextVar) against an isolated local HTTP backend. The model is fake in tests.
`end_to_end_agent_eval` stays false until a real API/session smoke is approved and passes.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from langchain_core.messages import AIMessage, HumanMessage

from agents.workflow_tools import workflow_read_events, workflow_session
from enterprise_eval.attribution import ToolCall, Transcript
from enterprise_eval.case_projection import agent_input, assert_safe
from enterprise_eval.model_harness import EmptyAnswerError, ModelMeta

WORKFLOW_TO_CANONICAL = {
    "workflow_find_employee": "find_employee",
    "workflow_employee": "get_employee",
    "workflow_employment_at": "get_employee",
    "workflow_employment_evidence": "get_evidence",
    "workflow_search_evidence": "get_evidence",
}


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class WorkflowAgentGraphRunner:
    """Runs the real workflow graph; only the model is injected (fake in tests)."""

    def __init__(self, graph: Any, *, session: str | None, run_root: str | Path,
                 model_meta: ModelMeta | None = None, model_name: str = "fake",
                 isolated_backend: bool = False, recursion_limit: int = 16):
        self.graph = graph
        self.session = session
        self.run_root = Path(run_root)
        self.model_meta = model_meta
        self.model_name = model_name
        self.isolated_backend = isolated_backend
        self.recursion_limit = recursion_limit

    async def run(self, case: Any, workspace: Any = None) -> tuple[Transcript, dict]:
        payload = agent_input(case)
        assert_safe(payload, case)
        started = time.monotonic()
        started_at = _now()
        events: list = []
        session_token = workflow_session.set(self.session or None)
        events_token = workflow_read_events.set(events)
        try:
            result = await self.graph.ainvoke(
                {"messages": [HumanMessage(content=payload["question"])]},
                {"configurable": {"model": self.model_name},
                 "recursion_limit": self.recursion_limit},
            )
        finally:
            workflow_read_events.reset(events_token)
            workflow_session.reset(session_token)
        messages = result.get("messages", [])
        calls = []
        for message in messages:
            if isinstance(message, AIMessage) and message.tool_calls:
                for call in message.tool_calls:
                    canonical = WORKFLOW_TO_CANONICAL.get(call["name"], call["name"])
                    calls.append(ToolCall(tool=canonical, arguments=dict(call.get("args", {}))))
        answer = ""
        for message in reversed(messages):
            if isinstance(message, AIMessage) and not message.tool_calls:
                answer = message.content or ""
                break
        status = "completed"
        notes = "real workflow graph, real workflow tools, session ContextVar, isolated backend"
        if not answer.strip():
            status = "failed"
            notes = "empty_answer"
        record = self._record(case, payload, calls, answer, status, notes, started, started_at,
                              result, events)
        if status != "completed":
            raise EmptyAnswerError("empty answer")
        return Transcript(calls=tuple(calls), answer=answer), record

    def _record(self, case: Any, payload: Mapping[str, Any], calls, answer: str, status: str,
                notes: str, started: float, started_at: str, result: Mapping[str, Any],
                events: list) -> dict:
        run_id = f"{case.id}-{int(time.time() * 1000)}"
        meta = self.model_meta
        backend_reads = result.get("backend_read_count")
        if backend_reads is None:
            backend_reads = len(events)
        record = {
            "schema_version": "rrsi-agent-graph-run/v1",
            "run_id": run_id,
            "case_id": case.id,
            "split": case.split,
            "scope": "agent_graph",
            "agent_graph_used": True,
            "end_to_end_agent_eval": False,
            "scope_note": "Real graph/session/tools on an isolated backend with a fake model; "
                          "real API smoke is not done, so end_to_end_agent_eval stays false.",
            "isolated_backend": self.isolated_backend,
            "chain_verified_on_isolated_backend": bool(self.isolated_backend),
            "service_http_entrypoint_used": False,
            "csrf_verified": False,
            "chain_scope": "graph+tools+workflow_session ContextVar+isolated backend; "
                           "FastAPI auth/CSRF entrypoint not used",
            "session_context_used": self.session is not None,
            "status": status,
            "provider": meta.provider if meta else "fake",
            "model": meta.model if meta else self.model_name,
            "model_version": meta.model_version if meta else None,
            "model_version_source": meta.model_version_source if meta else "manual",
            "server_version_verified": meta.server_version_verified if meta else False,
            "version_reproducible": meta.version_reproducible if meta else False,
            "billed_as": meta.billed_as if meta else "fake",
            "temperature": 0,
            "max_output_tokens": 0,
            "prompt_hash": _sha(payload),
            "tool_schema_hash": _sha([c["name"] for m in result.get("messages", [])
                                      if isinstance(m, AIMessage) and m.tool_calls
                                      for c in m.tool_calls]),
            "case_set_hash": _sha({"case_id": case.id, "question": case.question}),
            "config_hash": _sha({"model": self.model_name, "isolated_backend": self.isolated_backend}),
            "started_at": started_at,
            "finished_at": _now(),
            "request_id": None,
            "usage": {"input_tokens": 0, "cache_hit_input_tokens": 0,
                      "cache_miss_input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "tool_calls": len(calls),
            "latency_seconds": round(time.monotonic() - started, 3),
            "budget_cap_cny": 0,
            "estimated_cost_cny": 0,
            "pricing_sha256": "not_applicable",
            "fx_rate_cny_per_usd": 0,
            "backend_read_count": backend_reads,
            "recorded_at": _now(),
            "notes": notes,
        }
        self.run_root.mkdir(parents=True, exist_ok=True)
        path = self.run_root / f"{run_id}.json"
        record["record_path"] = str(path)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record
