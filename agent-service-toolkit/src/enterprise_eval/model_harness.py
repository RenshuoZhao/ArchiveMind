"""Independent model + tool loop harness (NOT the current Agent graph).

This is NOT `harness_loop.run_case` (deterministic specification follower), and it is NOT
the current Agent graph/session end-to-end. It calls a model client with a bounded tool loop,
executes tools through a ToolExecutor, and records usage/cost/latency/version. The record
marks `scope=independent_tool_loop` and `end_to_end_agent_eval=false`.

The real client is OpenAI-compatible; tests use FakeModelClient and never call an API.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from enterprise_eval.attribution import ToolCall, Transcript
from enterprise_eval.budget import BudgetExceeded, BudgetTracker, Usage
from enterprise_eval.case_projection import agent_input, assert_safe


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _merge_usage(a: Usage, b: Usage) -> Usage:
    b = b.normalized()
    return Usage(
        input_tokens=a.input_tokens + b.input_tokens,
        cache_hit_input_tokens=a.cache_hit_input_tokens + b.cache_hit_input_tokens,
        cache_miss_input_tokens=a.cache_miss_input_tokens + b.cache_miss_input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        total_tokens=a.total_tokens + b.total_tokens,
    )


@dataclass(frozen=True)
class ModelMeta:
    provider: str
    model: str
    model_version: str | None
    model_version_source: str
    server_version_verified: bool
    version_reproducible: bool
    billed_as: str


@dataclass(frozen=True)
class ToolCallRequest:
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    id: str | None = None


@dataclass(frozen=True)
class ModelResponse:
    content: str
    tool_calls: tuple[ToolCallRequest, ...] = ()
    usage: Usage = field(default_factory=Usage)
    request_id: str | None = None
    model: str | None = None
    model_version: str | None = None


class ModelClient(Protocol):
    def complete(self, *, messages: list[dict], tools: list[dict], temperature: float,
                 max_output_tokens: int) -> ModelResponse: ...


class ToolExecutor(Protocol):
    def specs(self) -> list[dict]: ...
    def execute(self, name: str, arguments: Mapping[str, Any]) -> str: ...


class FakeModelClient:
    """A test-only client. It never calls a provider."""

    def __init__(self, responses: Sequence[ModelResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.messages: list[list[dict]] = []

    def complete(self, *, messages: list[dict], tools: list[dict], temperature: float,
                 max_output_tokens: int) -> ModelResponse:
        # Snapshot the messages: the runner mutates the live list after tool calls.
        snapshot = json.loads(json.dumps(messages, ensure_ascii=False))
        self.calls.append({"messages": snapshot, "tools": tools,
                           "temperature": temperature, "max_output_tokens": max_output_tokens})
        self.messages.append(snapshot)
        if not self.responses:
            raise RuntimeError("fake model has no response left")
        return self.responses.pop(0)


class FakeToolExecutor:
    """A test-only tool executor with a fixed response per tool."""

    def __init__(self, specs: Sequence[dict], handlers: Mapping[str, Any]):
        self._specs = list(specs)
        self._handlers = dict(handlers)
        self.calls: list[tuple[str, dict]] = []

    def specs(self) -> list[dict]:
        return list(self._specs)

    def execute(self, name: str, arguments: Mapping[str, Any]) -> str:
        self.calls.append((name, dict(arguments)))
        handler = self._handlers[name]
        return handler(dict(arguments))


class EmptyAnswerError(RuntimeError):
    pass


class ToolValidationError(RuntimeError):
    pass


def _type_ok(value: Any, expected: str, schema: Mapping[str, Any]) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list) and all(
            _type_ok(item, schema.get("items", {}).get("type", ""), schema.get("items", {}))
            for item in value)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_tool_call(name: str, arguments: Mapping[str, Any], specs: Sequence[dict]) -> None:
    """Validate tool name and argument schema before execution. Unknown args are rejected."""
    by_name = {spec["function"]["name"]: spec for spec in specs}
    if name not in by_name:
        raise ToolValidationError(f"unknown tool {name!r}")
    parameters = by_name[name]["function"].get("parameters", {})
    properties = parameters.get("properties", {})
    required = parameters.get("required", [])
    missing = [key for key in required if key not in arguments]
    if missing:
        raise ToolValidationError(f"{name}: missing required arguments {missing}")
    unknown = [key for key in arguments if key not in properties]
    if unknown:
        raise ToolValidationError(f"{name}: unknown arguments {unknown}")
    for key, value in arguments.items():
        schema = properties[key]
        expected = schema.get("type")
        if expected and not _type_ok(value, expected, schema):
            raise ToolValidationError(f"{name}.{key}: expected {expected}")
        if "enum" in schema and value not in schema["enum"]:
            raise ToolValidationError(f"{name}.{key}: value not in enum")


class IndependentToolLoopRunner:
    """Runs one case through an independent model + bounded tool loop.

    This is deliberately NOT the current Agent graph/session. Records mark that scope.
    """

    def __init__(self, *, client: ModelClient, tools: ToolExecutor, budget: BudgetTracker,
                 run_root: str | Path, model_meta: ModelMeta, max_steps: int = 6,
                 temperature: float = 0.0, max_output_tokens: int = 1200):
        self.client = client
        self.tools = tools
        self.budget = budget
        self.run_root = Path(run_root)
        self.model_meta = model_meta
        self.max_steps = max_steps
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens

    def run(self, case: Any, workspace: Any) -> tuple[Transcript, dict]:
        case_id = case.id
        payload = agent_input(case)
        assert_safe(payload, case)
        messages = self._messages(workspace, payload)
        tools = self.tools.specs()
        started = time.monotonic()
        started_at = _now()
        usage = Usage()
        calls: list[ToolCall] = []
        answer = ""
        request_id = None
        server_model = None
        server_version = None
        status = "completed"
        notes = ""
        try:
            for step in range(self.max_steps):
                self.budget.check_before_sample(self._estimate_tokens(messages),
                                                self.max_output_tokens)
                response = self.client.complete(messages=messages, tools=tools,
                                                temperature=self.temperature,
                                                max_output_tokens=self.max_output_tokens)
                usage = _merge_usage(usage, response.usage)
                self.budget.record(response.usage)
                request_id = response.request_id or request_id
                server_model = response.model or server_model
                server_version = response.model_version or server_version
                if self.budget.spent_cny > self.budget.cap_cny + 1e-9:
                    raise BudgetExceeded(self.budget.spent_cny, self.budget.cap_cny)
                if not response.tool_calls:
                    if not (response.content or "").strip():
                        raise EmptyAnswerError("empty answer")
                    answer = response.content or ""
                    break
                # Validate every call before executing any of them.
                for call in response.tool_calls:
                    validate_tool_call(call.name, call.arguments, tools)
                message_calls, records = [], []
                for i, call in enumerate(response.tool_calls):
                    call_id = call.id or f"call_{step}_{i}"
                    message_calls.append({
                        "id": call_id,
                        "type": "function",
                        "function": {"name": call.name,
                                     "arguments": json.dumps(dict(call.arguments), ensure_ascii=False)},
                    })
                    records.append((call_id, call))
                messages.append({"role": "assistant", "content": response.content or None,
                                 "tool_calls": message_calls})
                for call_id, call in records:
                    result = self.tools.execute(call.name, call.arguments)
                    calls.append(ToolCall(tool=call.name, arguments=dict(call.arguments)))
                    messages.append({"role": "tool", "tool_call_id": call_id,
                                     "content": str(result)})
            else:
                status = "failed"
                notes = "max_steps_exceeded"
        except BudgetExceeded:
            status = "aborted"
            notes = "budget_exceeded"
            self._write_record(case, workspace, messages, usage, calls, answer, status, notes,
                               request_id, server_model, server_version, started, started_at)
            raise
        except EmptyAnswerError:
            status = "failed"
            notes = "empty_answer"
            self._write_record(case, workspace, messages, usage, calls, answer, status, notes,
                               request_id, server_model, server_version, started, started_at)
            raise
        except ToolValidationError as exc:
            status = "failed"
            notes = f"tool_validation_error: {exc}"
            self._write_record(case, workspace, messages, usage, calls, answer, status, notes,
                               request_id, server_model, server_version, started, started_at)
            raise
        except Exception as exc:
            status = "failed"
            notes = f"{type(exc).__name__}: {exc}"
            self._write_record(case, workspace, messages, usage, calls, answer, status, notes,
                               request_id, server_model, server_version, started, started_at)
            raise
        record = self._write_record(case, workspace, messages, usage, calls, answer, status, notes,
                                    request_id, server_model, server_version, started, started_at)
        return Transcript(calls=tuple(calls), answer=answer), record

    def _messages(self, workspace: Any, payload: Mapping[str, Any]) -> list[dict]:
        parts = [workspace.prompt]
        if workspace.tool_description:
            parts.append("Tool instructions:\n" + workspace.tool_description)
        if workspace.skill_text:
            parts.append(workspace.skill_text)
        parts.append(f"Context policy: {workspace.context_policy}; "
                     f"retrieval_topk: {workspace.retrieval_topk}")
        return [
            {"role": "system", "content": "\n\n".join(parts)},
            {"role": "user", "content": payload["question"]},
        ]

    @staticmethod
    def _estimate_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
        return sum(max(1, len(str(message.get("content") or "")) // 4) for message in messages)

    def _write_record(self, case: Any, workspace: Any, messages: list[dict], usage: Usage,
                      calls: Sequence[ToolCall], answer: str, status: str, notes: str,
                      request_id: str | None, server_model: str | None,
                      server_version: str | None, started: float, started_at: str) -> dict:
        started_at = started_at
        finished_at = _now()
        latency = round(time.monotonic() - started, 3)
        run_id = f"{case.id}-{int(time.time() * 1000)}"
        record = {
            "schema_version": "rrsi-model-run/v1",
            "run_id": run_id,
            "case_id": case.id,
            "split": case.split,
            "scope": "independent_tool_loop",
            "agent_graph_used": False,
            "end_to_end_agent_eval": False,
            "scope_note": "Independent model+tool loop, not the current Agent graph/session; "
                          "do not report as end-to-end Agent evaluation.",
            "status": status,
            "provider": self.model_meta.provider,
            "model": self.model_meta.model,
            "model_version": self.model_meta.model_version,
            "model_version_source": ("server_returned" if server_version
                                     else self.model_meta.model_version_source),
            "server_version_verified": bool(server_version) or self.model_meta.server_version_verified,
            "server_model_field": server_model,
            "server_version_field": server_version,
            "version_reproducible": self.model_meta.version_reproducible,
            "billed_as": self.model_meta.billed_as,
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "prompt_hash": _sha(messages[:2]),
            "tool_schema_hash": _sha(self.tools.specs()),
            "case_set_hash": _sha({"case_id": case.id, "question": case.question}),
            "config_hash": _sha({"model": self.model_meta.model,
                                 "temperature": self.temperature,
                                 "max_steps": self.max_steps,
                                 "max_output_tokens": self.max_output_tokens,
                                 "workspace": workspace.as_dict()}),
            "started_at": started_at,
            "finished_at": finished_at,
            "request_id": request_id,
            "usage": asdict(usage.normalized()),
            "tool_calls": len(calls),
            "latency_seconds": latency,
            "budget_cap_cny": self.budget.cap_cny,
            "estimated_cost_cny": round(self.budget.spent_cny, 6),
            "pricing_sha256": self.budget.price_table.pricing_sha256,
            "fx_rate_cny_per_usd": self.budget.price_table.fx_rate_cny_per_usd,
            "recorded_at": _now(),
            "notes": notes,
        }
        self.run_root.mkdir(parents=True, exist_ok=True)
        path = self.run_root / f"{run_id}.json"
        record["record_path"] = str(path)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record


class OpenAICompatibleClient:
    """Real client for the current OpenAI-compatible provider.

    Lazy import: fake-model tests never import/construct this. No API key is recorded.
    """

    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float = 120.0):
        from openai import OpenAI

        self._client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout)
        self.model = model

    def complete(self, *, messages: list[dict], tools: list[dict], temperature: float,
                 max_output_tokens: int) -> ModelResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_output_tokens,
        }
        if tools:
            kwargs["tools"] = tools
        response = self._client.chat.completions.create(**kwargs)
        choice = response.choices[0].message
        tool_calls = []
        for call in choice.tool_calls or []:
            try:
                arguments = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {"_raw": call.function.arguments}
            tool_calls.append(ToolCallRequest(name=call.function.name,
                                              arguments=arguments, id=call.id))
        usage = response.usage
        cached = 0
        details = getattr(usage, "prompt_tokens_details", None)
        if details is not None:
            cached = getattr(details, "cached_tokens", 0) or 0
        prompt = usage.prompt_tokens or 0
        completion = usage.completion_tokens or 0
        return ModelResponse(
            content=choice.content or "",
            tool_calls=tuple(tool_calls),
            usage=Usage(input_tokens=prompt, cache_hit_input_tokens=cached,
                        cache_miss_input_tokens=max(prompt - cached, 0),
                        output_tokens=completion,
                        total_tokens=usage.total_tokens or (prompt + completion)),
            request_id=response.id,
            model=response.model,
            model_version=None,
        )


class WorkflowToolExecutor:
    """Adapter for the current Agent tool layer.

    The host must set the business session (workflow_tools.workflow_session) before execution;
    this class only maps canonical harness tool names to the existing workflow tools. It never
    receives case metadata beyond tool arguments.
    """

    def __init__(self, handlers: Mapping[str, Any] | None = None):
        self.handlers = dict(handlers) if handlers is not None else default_workflow_handlers()

    def specs(self) -> list[dict]:
        return [
            {"type": "function", "function": {
                "name": "get_employee",
                "description": "Read an employee, or the employment at an explicit as_of date.",
                "parameters": {"type": "object", "properties": {
                    "employee_id": {"type": "integer"},
                    "as_of": {"type": "string", "description": "YYYY-MM-DD"},
                }, "required": ["employee_id"]},
            }},
            {"type": "function", "function": {
                "name": "get_evidence",
                "description": "Read employment evidence records for an employee.",
                "parameters": {"type": "object", "properties": {
                    "employee_id": {"type": "integer"},
                    "evidence_ids": {"type": "array", "items": {"type": "integer"}},
                }, "required": ["employee_id"]},
            }},
        ]

    def execute(self, name: str, arguments: Mapping[str, Any]) -> str:
        employee_id = int(arguments.get("employee_id", 1))
        if name == "get_employee":
            if arguments.get("as_of"):
                return self.handlers["employment_at"](employee_id, str(arguments["as_of"]))
            return self.handlers["employee"](employee_id)
        if name == "get_evidence":
            evidence_ids = arguments.get("evidence_ids")
            if evidence_ids:
                return self.handlers["evidence"](employee_id, evidence_ids)
            return self.handlers["evidence"](employee_id)
        raise KeyError(f"unknown tool {name!r}")


def default_workflow_handlers() -> dict[str, Any]:
    from agents import workflow_tools

    return {
        "employee": workflow_tools.workflow_employee,
        "employment_at": workflow_tools.workflow_employment_at,
        "evidence": workflow_tools.workflow_employment_evidence,
    }
