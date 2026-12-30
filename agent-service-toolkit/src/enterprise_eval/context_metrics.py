"""Retention and integrity metrics for Context Strategy Evaluation v2.

All metrics are computed from the assembled context (system + context_text +
retained messages). They describe what the context still carries; they are not
model quality, task success or provider billing.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Sequence

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from enterprise_agents.context_engine import units
from enterprise_agents.store import encode
from enterprise_eval.evidence_coverage import evidence_recall

MESSAGE_OVERHEAD = 16
MISSING = object()
SRC_RE = re.compile(r"SRC:[A-Za-z0-9:_\-]+")
FACT_LINE = re.compile(r"^- ([\w.\[\]]+) = (.+?)（来源", re.M)


def normalise(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def get_path(payload: Any, path: str) -> Any:
    current = payload
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return MISSING
    return current


def parse_fact_block(context_text: str) -> dict[str, str]:
    """Read `[当前事实]` lines. Empty when the strategy emits no fact block."""
    if "[当前事实]" not in context_text:
        return {}
    block = context_text.split("[当前事实]", 1)[1]
    block = block.split("[已失效取值]", 1)[0]
    return {m.group(1): m.group(2).strip() for m in FACT_LINE.finditer(block)}


def tool_payloads(messages: Sequence[Any]) -> list[tuple[ToolMessage, Any]]:
    rows = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            payload = None
        rows.append((message, payload))
    return rows


def context_units(system: str, messages: Sequence[Any], context_text: str) -> dict[str, int]:
    message_units = sum(
        units(encode(message.model_dump(mode="json"))) + MESSAGE_OVERHEAD
        for message in messages)
    message_chars = sum(len(encode(message.model_dump(mode="json"))) for message in messages)
    system_units = units(system)
    context_tokens = units(context_text)
    return {
        "system": system_units,
        "context_text": context_tokens,
        "messages": message_units,
        "total": system_units + context_tokens + message_units,
        "chars_total": len(system) + len(context_text) + message_chars,
    }


def _fact_present(path: str, value: Any, messages: Sequence[Any],
                  facts: Mapping[str, str]) -> bool:
    wanted = normalise(value)
    if path in facts and normalise(facts[path]) == wanted:
        return True
    for _, payload in tool_payloads(messages):
        got = get_path(payload, path)
        if got is not MISSING and normalise(got) == wanted:
            return True
    return False


def fact_recall(gold_current: Sequence[Mapping[str, Any]], messages: Sequence[Any],
                context_text: str) -> dict[str, Any]:
    facts = parse_fact_block(context_text)
    required = len(gold_current)
    covered = sum(1 for fact in gold_current
                  if _fact_present(fact["path"], fact["value"], messages, facts))
    return {"covered": covered, "required": required,
            "value": covered / required if required else None}


def historical_fact_recall(gold_historical: Sequence[Mapping[str, Any]],
                           messages: Sequence[Any], context_text: str) -> dict[str, Any]:
    facts = parse_fact_block(context_text)
    required = len(gold_historical)
    covered = 0
    for gold in gold_historical:
        path, wanted = gold["path"], normalise(gold["value"])
        as_of = gold.get("as_of")
        if path in facts and normalise(facts[path]) == wanted:
            covered += 1
            continue
        hit = False
        for _, payload in tool_payloads(messages):
            if not isinstance(payload, dict):
                continue
            if as_of and payload.get("asOf") != as_of:
                # A historical claim needs a payload that explicitly carries the
                # same asOf date; a current-value read cannot answer a past date.
                continue
            got = get_path(payload, path)
            if got is not MISSING and normalise(got) == wanted:
                hit = True
                break
        covered += int(hit)
    return {"covered": covered, "required": required,
            "value": covered / required if required else None}


def latest_path_value(messages: Sequence[Any], context_text: str, path: str) -> Any:
    facts = parse_fact_block(context_text)
    if path in facts:
        return facts[path]
    latest = MISSING
    for _, payload in tool_payloads(messages):
        got = get_path(payload, path)
        if got is not MISSING:
            latest = got
    return latest


def stale_metrics(stale_values: Sequence[Mapping[str, Any]], messages: Sequence[Any],
                  context_text: str) -> dict[str, Any]:
    if not stale_values:
        return {"stale_as_current": False, "stale_visible": False,
                "superseded_value_recall": None, "stale_value_count": 0,
                "stale_covered": 0}
    facts = parse_fact_block(context_text)
    covered = 0
    stale_as_current = False
    stale_visible = False
    for stale in stale_values:
        path, wanted = stale["path"], normalise(stale["value"])
        visible = _fact_present(path, stale["value"], messages, facts)
        stale_visible = stale_visible or visible
        covered += int(visible)
        latest = latest_path_value(messages, context_text, path)
        if latest is not MISSING and normalise(latest) == wanted:
            stale_as_current = True
    return {
        "stale_as_current": stale_as_current,
        "stale_visible": stale_visible,
        "superseded_value_recall": covered / len(stale_values),
        "stale_value_count": len(stale_values),
        "stale_covered": covered,
    }


def _source_ids(texts: Iterable[str]) -> set[str]:
    found: set[str] = set()
    for text in texts:
        found.update(SRC_RE.findall(text))
    return found


def evidence_metrics(required_evidence: Sequence[Sequence[str]],
                     messages: Sequence[Any], context_text: str,
                     full_messages: Sequence[Any]) -> dict[str, Any]:
    groups = [list(group) for group in required_evidence]
    if not groups:
        return {"status": "not_applicable", "covered": None, "required": 0,
                "value": None, "mode": "retained"}
    full_texts = [message.content if isinstance(message, ToolMessage) else ""
                  for message in full_messages]
    full_sources = _source_ids(full_texts)
    complete = all(any(source in full_sources for source in group) for group in groups)
    retained_texts = [message.content if isinstance(message, ToolMessage) else ""
                      for message in messages]
    retained_sources = _source_ids(retained_texts + [context_text])
    measured = evidence_recall(groups, sorted(retained_sources),
                               k=max(len(retained_sources), 1),
                               retrieval_complete=complete)
    return {"status": measured["status"],
            "covered": measured["covered"],
            "required": measured["required"],
            "value": measured["recall_at_k"],
            "mode": "retained"}


def _tool_calls(messages: Sequence[Any]) -> dict[str, str]:
    calls: dict[str, str] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                calls[str(call.get("id"))] = str(call.get("name"))
    return calls


def _tool_results(messages: Sequence[Any]) -> dict[str, str]:
    results: dict[str, str] = {}
    for message in messages:
        if isinstance(message, ToolMessage):
            results[str(message.tool_call_id)] = str(message.name)
    return results


def tool_pair_metrics(full_messages: Sequence[Any], messages: Sequence[Any],
                      required_pairs: Sequence[str]) -> dict[str, Any]:
    full_calls = _tool_calls(full_messages)
    calls = _tool_calls(messages)
    results = _tool_results(messages)
    kept = sum(1 for call_id, name in calls.items()
               if results.get(call_id) == name)
    orphan_calls = sum(1 for call_id in calls if call_id not in results)
    orphan_results = sum(1 for call_id in results if call_id not in calls)
    required = [str(item) for item in required_pairs]
    required_kept = sum(1 for call_id in required
                        if calls.get(call_id) is not None
                        and results.get(call_id) == calls.get(call_id))
    return {
        "expected": len(full_calls),
        "kept": kept,
        "orphan_calls": orphan_calls,
        "orphan_results": orphan_results,
        "integrity": orphan_calls == 0 and orphan_results == 0,
        "required_expected": len(required),
        "required_kept": required_kept,
        "required_retention": (required_kept / len(required)) if required else None,
    }


def reader_correct(gold_current: Sequence[Mapping[str, Any]], messages: Sequence[Any],
                   context_text: str) -> bool:
    """Auxiliary deterministic reader; never reported as task success."""
    facts = parse_fact_block(context_text)
    parts = [context_text]
    for message in messages:
        if isinstance(message, ToolMessage):
            parts.append(message.content)
        elif isinstance(message, AIMessage):
            calls = " ".join(f"{c.get('name')}({c.get('args')})"
                             for c in message.tool_calls or [])
            parts.append((message.content or "") + (" " + calls if calls else ""))
        elif isinstance(message, HumanMessage):
            parts.append(str(message.content or ""))
    text = "\n".join(parts)
    for gold in gold_current:
        path, wanted = gold["path"], normalise(gold["value"])
        if path in facts:
            if normalise(facts[path]) != wanted:
                return False
            continue
        values = re.findall(rf'"{re.escape(path.split(".")[-1])}":\s*"?([^",}}]+)"?', text)
        if not values or normalise(values[-1].strip()) != wanted:
            return False
    return True


def outcome_for(tokens_total: int, max_units: int, error_code: str | None) -> dict[str, Any]:
    if error_code == "CONTEXT_BUDGET_EXCEEDED":
        outcome = "refused"
    elif error_code:
        outcome = "error"
    elif tokens_total > max_units:
        outcome = "overflow"
    else:
        outcome = "success"
    return {
        "outcome": outcome,
        "success": outcome == "success",
        "over_budget": tokens_total > max_units if not error_code else False,
        "refused": outcome == "refused",
        "error": outcome == "error",
    }
