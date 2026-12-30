"""Three kinds of memory, kept apart, and never allowed to stand in for a live read.

The failure this module exists to prevent is specific: a remembered department or permission
answering for a current one. Everything else here follows from taking that seriously.

* **Kinds are separated by what they may contain.** Procedural recipes and semantic
  knowledge describe how to work; only task state may carry business facts. A recipe that
  remembers "员工1当前部门=2" is not a recipe, it is a stale fact wearing a recipe's clothes,
  and it is rejected on construction rather than at retrieval time.
* **Live reads win, unconditionally.** `resolve` returns the live value whenever there is
  one. For department, permission, role and status it will **not** fall back to memory at
  all — a missing live read is reported as missing, because "we remember it was 2" is
  exactly the answer that gets someone the wrong door.
* **Consolidation preserves provenance.** Merging unions sources, deduplicating keeps the
  widest validity window, and a conflict keeps the newer entry while recording the older one
  rather than deleting it. Nothing is dropped silently: expired and revoked entries are
  counted in the report.
"""
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

KINDS = ("procedural", "task_state", "semantic")
# Only task state may carry business facts; the other two describe method, not the world.
FACT_BEARING = frozenset({"task_state"})
# Fields where a memory must never fill a gap: they decide what someone can reach.
LIVE_ONLY_FIELDS = frozenset({"department", "permission", "role", "status"})
MAX_TEXT = 800


class MemoryError_(ValueError):
    """Raised when a memory is constructed or used outside its kind's boundary."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Memory:
    kind: str
    key: str
    text: str
    source: str
    user_scope: str
    valid_from: str
    valid_to: str | None = None
    revoked: bool = False
    facts: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise MemoryError_("MEMORY_KIND_UNKNOWN", f"unknown memory kind {self.kind!r}")
        if self.facts and self.kind not in FACT_BEARING:
            raise MemoryError_("MEMORY_KIND_VIOLATION",
                               f"{self.kind} memory may not carry business facts: {sorted(self.facts)}")
        if not self.text.strip() and not self.facts:
            raise MemoryError_("MEMORY_EMPTY", "memory needs text or facts")
        if len(self.text) > MAX_TEXT:
            raise MemoryError_("MEMORY_TOO_LONG", f"text exceeds {MAX_TEXT} chars")
        if self.valid_to and self.valid_to < self.valid_from:
            raise MemoryError_("MEMORY_VALIDITY_INVALID", "valid_to precedes valid_from")
        if not self.source or not self.user_scope:
            raise MemoryError_("MEMORY_PROVENANCE_MISSING", "source and user_scope are required")

    def live_on(self, today):
        return not self.revoked and (self.valid_to is None or self.valid_to >= today)


def resolve(key, live_value, memories, today=None):
    """Answer from the live read; fall back to memory only where that is legitimate."""
    today = today or "9999-12-31"
    usable = [m for m in memories if m.key == key and m.live_on(today)]
    ignored = [{"key": m.key, "reason": "revoked" if m.revoked else "expired",
                "source": m.source} for m in memories if m.key == key and not m.live_on(today)]
    if live_value is not None:
        return {"value": live_value, "from": "live", "ignored": ignored,
                "memory_overridden": bool(usable)}
    if key in LIVE_ONLY_FIELDS:
        # No live read and a field that decides access: say so instead of guessing.
        return {"value": None, "from": "missing", "reason": "LIVE_READ_REQUIRED",
                "ignored": ignored, "memory_overridden": False}
    if usable:
        chosen = max(usable, key=lambda m: (m.valid_from, m.source))
        return {"value": chosen.text, "from": "memory", "source": chosen.source,
                "valid_from": chosen.valid_from, "valid_to": chosen.valid_to,
                "ignored": ignored, "memory_overridden": False}
    return {"value": None, "from": "missing", "reason": "NO_SOURCE", "ignored": ignored,
            "memory_overridden": False}


def _normalise(text):
    return " ".join(text.split())


def consolidate(memories, today):
    """Deduplicate, merge and surface conflicts, keeping every entry's provenance.

    Deterministic: the winner of a conflict is the newer `valid_from`, ties broken by
    source name, so two runs over the same input produce the same set and the same report.
    """
    report = {"kept": 0, "merged": 0, "deduped": 0, "expired": 0, "revoked": 0, "conflicts": []}
    live, groups = [], {}
    for memory in memories:
        if memory.revoked:
            report["revoked"] += 1
            continue
        if not memory.live_on(today):
            report["expired"] += 1
            continue
        live.append(memory)
        groups.setdefault((memory.kind, memory.key, memory.user_scope), []).append(memory)

    kept = []
    for _, group in sorted(groups.items()):
        by_text = {}
        for memory in group:
            by_text.setdefault(_normalise(memory.text) or str(sorted(memory.facts.items())),
                               []).append(memory)
        winners = []
        for _, same in sorted(by_text.items()):
            same = sorted(same, key=lambda m: (m.valid_from, m.source))
            merged = same[0]
            sources = sorted({m.source for m in same})
            if len(same) > 1:
                merged = replace(merged,
                                 valid_to=max((m.valid_to for m in same if m.valid_to), default=None),
                                 source="+".join(sources))
                report["merged" if len(sources) > 1 else "deduped"] += 1
            winners.append(merged)
        if len(winners) > 1:
            winners.sort(key=lambda m: (m.valid_from, m.source))
            winner = winners[-1]
            for loser in winners[:-1]:
                report["conflicts"].append({"kind": winner.kind, "key": winner.key,
                                            "user_scope": winner.user_scope,
                                            "kept": {"text": winner.text, "source": winner.source,
                                                     "valid_from": winner.valid_from},
                                            "superseded": {"text": loser.text, "source": loser.source,
                                                           "valid_from": loser.valid_from}})
            kept.append(winner)
        else:
            kept.append(winners[0])
    report["kept"] = len(kept)
    report["input"] = len(memories)
    return kept, report


def boundaries():
    """The contract, in one place, for docs and for tests to assert against."""
    return {"kinds": list(KINDS), "fact_bearing": sorted(FACT_BEARING),
            "live_only_fields": sorted(LIVE_ONLY_FIELDS),
            "rule": "部门、权限、角色与状态只信实时读取；记忆不得补位。"}


def describe(memory: Memory) -> dict[str, Any]:
    """What an auditor needs, without the payload."""
    return {"kind": memory.kind, "key": memory.key, "source": memory.source,
            "user_scope": memory.user_scope, "valid_from": memory.valid_from,
            "valid_to": memory.valid_to, "revoked": memory.revoked,
            "has_facts": bool(memory.facts)}
