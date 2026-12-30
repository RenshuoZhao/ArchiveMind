"""Bounded, reversible context selection; never summarize away required evidence."""
from copy import deepcopy
from dataclasses import dataclass
import os

from enterprise_agents.store import LedgerError, digest, encode
from enterprise_agents.token_counter import count as count_tokens, counter_name


@dataclass(frozen=True)
class ContextBudget:
    # window/output/repair are tokenizer units; max_chars remains a character cap.
    window: int = 16384
    output: int = 1800
    repair: int = 256
    max_chars: int = 24000

    @classmethod
    def configured(cls):
        value = cls(window=int(os.getenv("ENTERPRISE_CONTEXT_WINDOW", "16384")))
        if value.window <= value.output + value.repair:
            raise ValueError("Context window must reserve output and repair space")
        return value


def units(value):
    """Count with the configured tokenizer; strict, with no silent byte fallback."""
    return count_tokens(value)


def fits(system, payload, budget):
    text = encode(payload)
    return (len(text) <= budget.max_chars and
            units(system) + units(text) + 32 + budget.output + budget.repair <= budget.window)


def prepare_context(system, payload, budget=None):
    budget = budget or ContextBudget.configured()
    selected = deepcopy(payload)
    removed_memories, removed_history = 0, 0
    # Optional procedures go before business evidence; remove whole entries.
    while not fits(system, selected, budget) and selected.get("procedural_recipes"):
        selected["procedural_recipes"].pop()
        removed_memories += 1
    # Audit aggregate truth/sources stay complete. Only redundant history detail
    # may use a recent window, explicitly labelled and recoverable in the ledger.
    facts = selected["facts"]
    history = facts.get("history")
    if isinstance(history, list) and "metrics" in facts:
        while not fits(system, selected, budget) and len(history) > 1:
            history.pop(0)
            removed_history += 1
            facts["context_history_window"] = {"omitted_records": removed_history,
                "retained_records": len(history), "note": "仅展示最近窗口；全量统计见metrics，不能据窗口认定完整历史。"}
    details = {"strategy": "optional_memory_then_audit_history_window", "counter": counter_name(),
        "provider_token_count": None, "window_units": budget.window, "output_reserve": budget.output,
        "repair_reserve": budget.repair, "original_units": units(system) + units(encode(payload)) + 32,
        "selected_units": units(system) + units(encode(selected)) + 32,
        "removed_memories": removed_memories, "omitted_history_records": removed_history,
        "original_sha256": digest(payload), "selected_sha256": digest(selected)}
    if not fits(system, selected, budget):
        # No arbitrary trimming of material, policies, identity or blockers.
        raise LedgerError("CONTEXT_BUDGET_EXCEEDED", 422)
    return selected, details


def group_turns(messages):
    """Split a conversation into user turns, validating the tool-call protocol.

    Kept separate from `recent_messages` because the compression strategies need the
    same grouping and must not re-implement (and drift from) these checks. A turn
    starts at a `HumanMessage`; an assistant `tool_calls` batch and its replies are
    never split, which is what makes "complete request/response pairs" enforceable
    rather than aspirational.
    """
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    groups, current = [], []
    for message in messages:
        if isinstance(message, HumanMessage):
            if current:
                groups.append(current)
            current = []
        elif not current:
            raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
        current.append(message)
    if current:
        groups.append(current)
    if not groups:
        raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
    for group in groups:
        pending = set()
        for message in group:
            if isinstance(message, AIMessage):
                if pending:
                    raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
                calls = [x["id"] for x in message.tool_calls]
                if len(set(calls)) != len(calls):
                    raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
                pending = set(calls)
            elif isinstance(message, ToolMessage):
                if message.tool_call_id not in pending:
                    raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
                pending.remove(message.tool_call_id)
        if pending:
            raise LedgerError("CONTEXT_PROTOCOL_INVALID", 422)
    return groups


def recent_messages(system, messages, max_units=20000):
    """Retain complete user turns and all assistant/tool pairs of the latest turn.

    The caller's persisted graph state is never edited. This is a sliding window,
    not a generated summary or a substitute for current authorization.
    """
    groups = group_turns(messages)

    def size(items):
        return units(system) + sum(units(encode(m.model_dump(mode="json"))) + 16 for m in items)
    chosen = list(groups[-1])
    if size(chosen) > max_units:
        raise LedgerError("CONTEXT_BUDGET_EXCEEDED", 422)
    for group in reversed(groups[:-1]):
        if size(group + chosen) > max_units:
            break
        chosen = group + chosen
    return chosen
