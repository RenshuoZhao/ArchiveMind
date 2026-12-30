"""Evidence coverage against independently annotated alternative source groups.

Each group represents one necessary fact; any member may establish it. An
unobserved or failed retrieval is never silently interpreted as an empty result.
"""
from collections.abc import Sequence


def evidence_recall(groups: Sequence[Sequence[str]], retrieved: Sequence[str] | None,
                    *, k: int, retrieval_complete: bool) -> dict:
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k must be a positive integer")
    if not isinstance(retrieval_complete, bool):
        raise ValueError("retrieval_complete must be boolean")
    if not groups or any(not group or isinstance(group, str) or any(
        not isinstance(item, str) or not item.strip() for item in group
    ) for group in groups):
        raise ValueError("each required fact needs at least one source id")
    if retrieved is not None and (isinstance(retrieved, str) or any(
        not isinstance(item, str) or not item.strip() for item in retrieved
    )):
        raise ValueError("retrieved must contain source ids")
    if retrieved is None or not retrieval_complete:
        return {"status": "unknown", "recall_at_k": None, "covered": None,
                "required": len(groups), "missing_groups": None}
    found = set(retrieved[:k])
    missing = [i for i, group in enumerate(groups) if not found.intersection(group)]
    covered = len(groups) - len(missing)
    return {"status": "measured", "recall_at_k": covered / len(groups),
            "covered": covered, "required": len(groups), "missing_groups": missing}
