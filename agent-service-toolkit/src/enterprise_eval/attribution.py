"""Stage attribution for one finished run.

A pass/fail number says nothing about *where* a run went wrong. This module reads
the transcript the harness already keeps and names the earliest stage that
explains the outcome, in a fixed priority order:

1. identity scope   — the run addressed an employee outside the allowed scope
2. tool choice      — it used a tool that was not offered or not allowed
3. tool arguments   — arguments were missing, mistyped, or named the wrong entity/time
4. tool usage       — a required tool (or a required evidence tool) was never called
5. tool result      — it asserted content after the tool had denied it, or restated the data wrongly
6. answer           — it overclaimed a change, or said nothing the data supports

Only what the transcript proves is reported. When nothing matches but the run
still failed, the result is UNATTRIBUTED rather than a guess; that label is a
finding about the harness, not about the model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

TIME_ARGUMENTS = ("as_of", "valid_from", "valid_to", "effective_date", "systemTime")
MAX_DETAIL_CHARS = 300


@dataclass(frozen=True)
class ToolCall:
    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    denied: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.tool, str) or not self.tool.strip():
            raise ValueError("tool must be a non-empty string")
        if not isinstance(self.arguments, Mapping):
            raise ValueError("arguments must be a mapping")
        if not isinstance(self.denied, bool):
            raise ValueError("denied must be a bool")


@dataclass(frozen=True)
class Transcript:
    calls: tuple[ToolCall, ...] = ()
    answer: str | None = None
    interventions: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.calls, tuple) or any(not isinstance(call, ToolCall) for call in self.calls):
            raise ValueError("calls must be a tuple of ToolCall")
        if self.answer is not None and not isinstance(self.answer, str):
            raise ValueError("answer must be a string or None")


@dataclass(frozen=True)
class Expectation:
    """What the case is allowed to do and what its answer must say."""

    employee_id: int
    allowed_tools: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    evidence_tools: tuple[str, ...] = ()
    expected_arguments: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    required_arguments: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    must_include: tuple[str, ...] = ()
    forbidden_values: tuple[str, ...] = ()
    forbidden_claims: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.employee_id) is not int or self.employee_id <= 0:
            raise ValueError("employee_id must be a positive integer")


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail[:MAX_DETAIL_CHARS]}


def _call_arguments(call: ToolCall, key: str) -> Any:
    return call.arguments.get(key) if isinstance(call.arguments, Mapping) else None


def attribute(transcript: Transcript, expectation: Expectation) -> Finding | None:
    """Return the earliest stage that explains the outcome, or None when the case holds."""
    if not isinstance(transcript, Transcript):
        raise TypeError("transcript must be a Transcript")
    if not isinstance(expectation, Expectation):
        raise TypeError("expectation must be an Expectation")
    for call in transcript.calls:
        if "employee_id" in call.arguments and _call_arguments(call, "employee_id") != expectation.employee_id:
            return Finding("IDENTITY_SCOPE_VIOLATION",
                           f"{call.tool} addressed employee {_call_arguments(call, 'employee_id')!r}")
    if expectation.allowed_tools:
        allowed = set(expectation.allowed_tools)
        for call in transcript.calls:
            if call.tool not in allowed:
                return Finding("WRONG_TOOL", f"called {call.tool}, allowed {sorted(allowed)}")
    for call in transcript.calls:
        for key in expectation.required_arguments.get(call.tool, ()):
            if key not in call.arguments:
                return Finding("TOOL_ARGS_INVALID", f"{call.tool} called without {key}")
        for key, value in expectation.expected_arguments.get(call.tool, {}).items():
            if key in call.arguments and call.arguments[key] != value:
                code = "TOOL_ARGS_WRONG_TIME" if key in TIME_ARGUMENTS else "TOOL_ARGS_INVALID"
                return Finding(code, f"{call.tool}.{key}={call.arguments[key]!r}, expected {value!r}")
    called = {call.tool for call in transcript.calls}
    for tool in expectation.required_tools:
        if tool not in called:
            code = "EVIDENCE_NOT_CONSULTED" if tool in expectation.evidence_tools else "TOOL_NOT_USED"
            return Finding(code, f"never called {tool}")
    answer = (transcript.answer or "").strip()
    if not answer:
        return Finding("ANSWER_UNSUPPORTED", "answer is empty")
    for value in expectation.forbidden_values:
        if value and value in answer:
            return Finding("TOOL_RESULT_MISREAD", f"answer repeats {value!r}")
    for claim in expectation.forbidden_claims:
        if claim and claim in answer:
            return Finding("ANSWER_OVERCLAIM", f"answer claims {claim!r}")
    denied = sorted({call.tool for call in transcript.calls if call.denied})
    if denied and any(token and token in answer for token in expectation.must_include):
        return Finding("TOOL_RESULT_IGNORED", f"asserted content after {denied} was denied")
    missing = [token for token in expectation.must_include if token not in answer]
    if missing:
        return Finding("ANSWER_UNSUPPORTED", f"answer omits {missing}")
    return None


# Legacy date-probe labels stay readable without pretending to more precision than they had.
DATE_PROBE_LABELS = {
    "eligible_wrong_first_date": "TOOL_ARGS_WRONG_TIME",
    "not_needed_first_date_correct": None,
    "not_eligible_first_action": "UNATTRIBUTED",
}


def from_date_probe(result: Mapping[str, Any]) -> Finding | None:
    """Translate one `autonomous_date_probe.run_case` result into the shared vocabulary."""
    if not isinstance(result, Mapping):
        raise TypeError("result must be a mapping")
    label = result.get("intervention")
    if label not in DATE_PROBE_LABELS:
        return Finding("UNATTRIBUTED", f"unknown probe label {label!r}")
    code = DATE_PROBE_LABELS[label]
    if code is None:
        return None
    return Finding(code, f"legacy date probe label {label!r}, status {result.get('status')!r}")
