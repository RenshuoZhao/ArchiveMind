"""Bounded live-model driver: one real model run becomes one Transcript.

The offline probe proves the harness. This module is the only place that lets a
real model drive it, and it is deliberately the smallest possible bridge:

* it never talks to the business service directly — the tools it binds are the
  ones already offered by the caller (optionally wrapped by `intervention`);
* every call it records is the arguments the *model* proposed, so attribution
  stays a statement about the model and not about an injected value;
* three independent budgets bound the run, because a model that loops must cost
  a bounded amount of money and time.

Budgets are generation turns, tool calls per turn, and tool calls per run. A run
that hits any of them stops with an explicit reason instead of silently
truncating the transcript.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

from enterprise_eval.attribution import ToolCall, Transcript
from enterprise_eval.intervention import InterventionSpec, apply

MAX_RESULT_CHARS = 6000
DENIED_STATUS = "DENIED"


@dataclass(frozen=True)
class Budget:
    """Hard caps for one run. Defaults keep a single case in the low tens of cents."""

    generations: int = 4
    tool_calls_per_turn: int = 3
    tool_calls_total: int = 6

    def __post_init__(self) -> None:
        for name in ("generations", "tool_calls_per_turn", "tool_calls_total"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class RunResult:
    transcript: Transcript
    trace: tuple[Mapping[str, Any], ...]
    usage: Mapping[str, int]
    stop_reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "answer": self.transcript.answer,
            "calls": [{"tool": c.tool, "arguments": dict(c.arguments), "denied": c.denied}
                      for c in self.transcript.calls],
            "usage": dict(self.usage),
            "stop_reason": self.stop_reason,
        }


def _text(message: AIMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [item.get("text", "") for item in content if isinstance(item, Mapping)]
        return "".join(parts)
    return ""


def _denied(payload: str) -> bool:
    """A denial is an explicit status in the tool payload, never a guess about wording."""
    try:
        body = json.loads(payload)
    except (TypeError, ValueError):
        return False
    return isinstance(body, Mapping) and body.get("status") == DENIED_STATUS


def _usage(message: AIMessage) -> dict[str, int]:
    usage = getattr(message, "usage_metadata", None) or {}
    return {key: usage[key] for key in ("input_tokens", "output_tokens")
            if type(usage.get(key)) is int and usage[key] >= 0}


def _clip(payload: Any) -> str:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    return text[:MAX_RESULT_CHARS]


def run_once(model: Any, tools: Iterable[BaseTool], messages: Sequence[BaseMessage], *,
             spec: InterventionSpec | None = None, budget: Budget = Budget(),
             locked_employee_id: int | None = None) -> RunResult:
    """Drive one bounded run and return the transcript plus what the harness did."""
    offered = list(tools)
    trace: list[Mapping[str, Any]] = []
    if spec is not None:
        offered = apply(offered, spec, trace, locked_employee_id=locked_employee_id)
    by_name = {tool.name: tool for tool in offered}
    bound = model.bind_tools(offered) if offered else model

    history: list[BaseMessage] = list(messages)
    calls: list[ToolCall] = []
    usage: dict[str, int] = {}
    stop_reason = "generation_budget"

    for _ in range(budget.generations):
        response = bound.invoke(history)
        for key, value in _usage(response).items():
            usage[key] = usage.get(key, 0) + value
        history.append(response)
        requested = list(getattr(response, "tool_calls", None) or ())
        if not requested:
            stop_reason = "answered"
            return RunResult(Transcript(calls=tuple(calls), answer=_text(response), interventions=tuple(trace)),
                             tuple(trace), usage, stop_reason)
        if len(requested) > budget.tool_calls_per_turn:
            stop_reason = "tool_call_overflow"
            return RunResult(Transcript(calls=tuple(calls), answer=None, interventions=tuple(trace)),
                             tuple(trace), usage, stop_reason)
        for call in requested:
            if len(calls) >= budget.tool_calls_total:
                stop_reason = "tool_budget"
                return RunResult(Transcript(calls=tuple(calls), answer=None, interventions=tuple(trace)),
                                 tuple(trace), usage, stop_reason)
            name = call.get("name", "")
            arguments = call.get("args") or {}
            # The recorded arguments are the model's own, before any intervention.
            recorded = dict(arguments) if isinstance(arguments, Mapping) else {}
            tool = by_name.get(name)
            try:
                if tool is None:
                    raise LookupError(f"tool not offered: {name}")
                raw = tool.invoke(arguments)
                payload = _clip(raw)
                denied = _denied(raw if isinstance(raw, str) else payload)
            except Exception as exc:  # a refusal is an observation the model must see, not a crash
                payload, denied = f"{type(exc).__name__}: {exc}"[:MAX_RESULT_CHARS], True
            calls.append(ToolCall(tool=name, arguments=recorded, denied=denied))
            history.append(ToolMessage(content=payload, tool_call_id=call.get("id") or name))

    return RunResult(Transcript(calls=tuple(calls), answer=None, interventions=tuple(trace)),
                     tuple(trace), usage, stop_reason)
