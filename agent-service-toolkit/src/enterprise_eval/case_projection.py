"""Whitelist projections for what an Agent or proposer may see.

Authoring/grading metadata stays out of model prompts:
- target_surface / category / provenance / must_include / forbidden / facts /
  required_tools / required_arguments / cluster_id / split / status
- case ID is for logs only, never for prompts.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

# Fields that exist on a case for authoring/grading and must not be projected.
CASE_METADATA_FIELDS = (
    "id", "split", "facts", "required_tools", "required_arguments",
    "requires_skill_scope", "retrieval_query", "must_include", "forbidden",
    "target_surface", "category", "provenance", "cluster_id", "status",
    "smoke_only",
)

AGENT_VISIBLE_FIELDS = ("question",)
PROPOSER_VISIBLE_FIELDS = ("question", "failure_code", "failure_detail", "allowed_surfaces")


def agent_input(case: Any) -> dict[str, Any]:
    """The only payload the tested Agent may receive: the question, nothing else."""
    return {"question": case.question}


def proposer_input(case: Any, *, failure_code: str, failure_detail: str = "",
                   allowed_surfaces: Sequence[str] = ()) -> dict[str, Any]:
    """The only payload a future proposer may receive.

    No case ID, facts, answer key, target surface, category, provenance or split.
    """
    return {
        "question": case.question,
        "failure_code": failure_code,
        "failure_detail": failure_detail,
        "allowed_surfaces": list(allowed_surfaces),
    }


def find_metadata_leaks(payload: Any, case: Any) -> list[str]:
    """Return leaked keys/values in a nested payload. Used by tests and the runner."""
    leaks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                if key in CASE_METADATA_FIELDS:
                    leaks.append(f"key:{key}")
                walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)
        elif isinstance(value, str):
            if getattr(case, "id", None) and case.id in value:
                leaks.append("value:case_id")
            for answer_key in tuple(getattr(case, "must_include", ())) + tuple(getattr(case, "forbidden", ())):
                if answer_key and answer_key in value:
                    leaks.append("value:answer_key")

    walk(payload)
    return sorted(set(leaks))


def assert_safe(payload: Any, case: Any) -> None:
    leaks = find_metadata_leaks(payload, case)
    if leaks:
        raise ValueError(f"case metadata leaked into model/proposer input: {leaks}")
