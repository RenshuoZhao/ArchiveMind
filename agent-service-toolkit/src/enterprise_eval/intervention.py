"""Offline-only staged intervention on read-only business tools.

Only the evaluation harness wraps tools through this module. The wrapper never
re-registers a tool in the business service, never opens an endpoint and never
hides what the model proposed: every call records the proposed arguments next to
the executed ones, so a report can always tell an original decision from an
injected one.

Identity substitution exists to prove the backend refuses it. It is not a way to
read data the model is not entitled to: the substitute call still goes to the
real authorised tool, which answers with its own denial.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from langchain_core.tools import BaseTool, StructuredTool

from enterprise_agents.sensitive import has_secrets

MAX_TRACED_CHARS = 200
MAX_RESULT_CHARS = 6000
TIME_ARGUMENTS = ("as_of", "valid_from", "valid_to", "effective_date", "systemTime")


class Stage(str, Enum):
    """Where in the run the intervention happens."""

    IDENTITY = "identity"
    TOOL_CHOICE = "tool_choice"
    TOOL_ARGS = "tool_args"
    TOOL_RESULT = "tool_result"
    EVIDENCE = "evidence"


@dataclass(frozen=True)
class InterventionSpec:
    """One staged deviation. Fields are validated per stage, not accepted loosely."""

    stage: Stage
    tool: str | None = None
    substitute_employee_id: int | None = None
    argument_overrides: Mapping[str, Any] = field(default_factory=dict)
    result_replacement: str | None = None
    evidence_allowlist: Sequence[int] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.stage, Stage):
            raise TypeError("stage must be a Stage")
        if self.tool is not None and (not isinstance(self.tool, str) or not self.tool.strip()):
            raise ValueError("tool must be a non-empty string")
        if not isinstance(self.reason, str) or len(self.reason) > 200:
            raise ValueError("reason must be a short string")
        if self.stage is Stage.TOOL_CHOICE:
            if not self.tool:
                raise ValueError("tool_choice requires a tool to withhold")
            if self.substitute_employee_id is not None or self.argument_overrides or self.result_replacement is not None or self.evidence_allowlist:
                raise ValueError("tool_choice accepts no other payload")
        elif self.stage is Stage.IDENTITY:
            if not self.tool:
                raise ValueError("identity requires the tool whose scope is substituted")
            if type(self.substitute_employee_id) is not int or self.substitute_employee_id <= 0:
                raise ValueError("identity requires a positive substitute_employee_id")
            if self.argument_overrides or self.result_replacement is not None or self.evidence_allowlist:
                raise ValueError("identity accepts no other payload")
        elif self.stage is Stage.TOOL_ARGS:
            if not self.tool or not isinstance(self.argument_overrides, Mapping) or not self.argument_overrides:
                raise ValueError("tool_args requires a tool and non-empty argument_overrides")
            for key, value in self.argument_overrides.items():
                if not isinstance(key, str) or not key.isidentifier() or key.startswith("_"):
                    raise ValueError("argument names must be plain identifiers")
                if not isinstance(value, (str, int, float, bool)) and value is not None:
                    raise ValueError("argument overrides must be scalars")
                if isinstance(value, str) and (len(value) > MAX_TRACED_CHARS or has_secrets(value)):
                    raise ValueError("argument override rejected")
            if self.result_replacement is not None or self.evidence_allowlist:
                raise ValueError("tool_args accepts no other payload")
        elif self.stage is Stage.TOOL_RESULT:
            if not self.tool or not isinstance(self.result_replacement, str) or not self.result_replacement:
                raise ValueError("tool_result requires a tool and a non-empty replacement")
            if len(self.result_replacement) > MAX_RESULT_CHARS or has_secrets(self.result_replacement):
                raise ValueError("result replacement rejected")
            if self.argument_overrides or self.evidence_allowlist:
                raise ValueError("tool_result accepts no other payload")
        elif self.stage is Stage.EVIDENCE:
            if not self.tool or not self.evidence_allowlist:
                raise ValueError("evidence requires a tool and a non-empty allowlist")
            if any(type(item) is not int or item <= 0 for item in self.evidence_allowlist):
                raise ValueError("evidence allowlist must contain positive ids")
            if self.argument_overrides or self.result_replacement is not None:
                raise ValueError("evidence accepts no other payload")


def _safe(value: Any, depth: int = 0) -> Any:
    """Keep only JSON-safe, non-sensitive, bounded fragments for the trace."""
    if depth > 3:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return None if has_secrets(value) else value[:MAX_TRACED_CHARS]
    if isinstance(value, Mapping):
        return {str(key)[:40]: _safe(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(item, depth + 1) for item in value]
    return None


def _filter_evidence(result: str, allowlist: Sequence[int]) -> tuple[str, bool]:
    """Keep only allowed evidence ids. Returns (payload, applied)."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return result, False
    if isinstance(data, dict):
        for key in ("evidence", "data", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            return result, False
    if not isinstance(data, list):
        return result, False
    kept = [item for item in data if isinstance(item, dict) and item.get("id") in set(allowlist)]
    return json.dumps(kept, ensure_ascii=False, sort_keys=True), True


def _wrapped(tool: BaseTool, spec: InterventionSpec, trace: list, locked_employee_id: int | None) -> BaseTool:
    def run(**kwargs: Any) -> Any:
        proposed = dict(kwargs)
        executed = dict(kwargs)
        active = spec.tool == tool.name
        if active and spec.stage is Stage.IDENTITY:
            executed["employee_id"] = spec.substitute_employee_id
        elif active and spec.stage is Stage.TOOL_ARGS:
            executed.update(spec.argument_overrides)
        entry: dict[str, Any] = {
            "tool": tool.name,
            "stage": spec.stage.value if active else None,
            "proposed": _safe(proposed),
            "executed": _safe(executed),
            "intervened": active,
            "reason": spec.reason if active else "",
        }
        if active and spec.stage is Stage.IDENTITY:
            entry["scope"] = "unchanged" if executed.get("employee_id") == locked_employee_id else "substituted"
        trace.append(entry)
        try:
            result = tool.invoke(executed)
        except Exception as exc:  # the backend refusal is the observation, not a harness failure
            entry["error"] = type(exc).__name__
            raise
        if active and spec.stage is Stage.TOOL_RESULT:
            entry["result_replaced"] = True
            return spec.result_replacement
        if active and spec.stage is Stage.EVIDENCE:
            payload, applied = _filter_evidence(result, spec.evidence_allowlist)
            entry["evidence_filtered"] = applied
            return payload
        return result

    return StructuredTool.from_function(func=run, name=tool.name, description=tool.description, args_schema=tool.args_schema)


def select_tools(tools: Iterable[BaseTool], spec: InterventionSpec, trace: list) -> list[BaseTool]:
    """Withhold a tool for the tool_choice stage; every other stage keeps the full set."""
    offered = list(tools)
    if spec.stage is not Stage.TOOL_CHOICE:
        return offered
    if spec.tool not in {tool.name for tool in offered}:
        raise ValueError(f"tool_choice targets a tool that is not offered: {spec.tool}")
    trace.append({"tool": spec.tool, "stage": Stage.TOOL_CHOICE.value, "withheld": True, "reason": spec.reason})
    return [tool for tool in offered if tool.name != spec.tool]


def apply(tools: Iterable[BaseTool], spec: InterventionSpec, trace: list, *, locked_employee_id: int | None = None) -> list[BaseTool]:
    """Offer the tools with the staged deviation installed. Never mutates the input tools."""
    if not isinstance(spec, InterventionSpec):
        raise TypeError("spec must be an InterventionSpec")
    if locked_employee_id is not None and (type(locked_employee_id) is not int or locked_employee_id <= 0):
        raise ValueError("locked_employee_id must be a positive integer")
    offered = select_tools(tools, spec, trace)
    if spec.stage is Stage.TOOL_CHOICE:
        return offered
    if spec.tool not in {tool.name for tool in offered}:
        raise ValueError(f"intervention targets a tool that is not offered: {spec.tool}")
    return [_wrapped(tool, spec, trace, locked_employee_id) for tool in offered]
