"""Four ways to fit a long conversation into the window; none of them invents a fact.

The strategies differ only in **what they drop**, and every one of them keeps the
tool request/response protocol intact — a retained `tool_calls` batch always carries
its replies, because a half pair is not a shorter conversation, it is an invalid one.

Two deliberate non-choices:

* **No model-written summary.** A summary produced by a model is not reproducible,
  cannot be diffed between runs, and would turn the four-strategy comparison into a
  comparison of two different models. Compression here is deterministic extraction.
* **A summary is not a turn.** It is returned as `context_text` for the caller to
  append to the system prompt, not as a synthetic `HumanMessage`/`AIMessage`. Putting
  words in the user's mouth to save tokens is how a summary quietly becomes an
  instruction.

The rule that keeps memory from overriding current state: **a summary records actions,
never values.** Values live only in `facts`, keyed by path, and only the *latest*
occurrence survives — so a department read in turn 2 cannot be quoted after turn 5
read a different one. Superseded values are reported, not silently dropped.
"""
from collections import OrderedDict
import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from enterprise_agents.context_engine import group_turns, recent_messages, units
from enterprise_agents.knowledge import bm25_rank, configured_embedder, local_fallback_embedder, policy_embedder, tokens
from enterprise_agents.store import LedgerError, digest, encode
from enterprise_agents.token_counter import counter_name

STRATEGIES = ("full", "window", "summary_facts", "summary_trace")
TRACE_RETRIEVAL_MODES = ("lexical", "bm25", "hybrid")

MAX_SUMMARY_CHARS = 160
MAX_FACTS = 60
MAX_FACT_CHARS = 120
MAX_TRACE_FETCHES = 3
MAX_TRACE_MEMORY_VECTORS = 1024
DEFAULT_TRACE_SEMANTIC_THRESHOLD = 0.50
# Only these keys are copied out of a tool result into a turn summary. They describe
# the *call*, not the world, so they cannot go stale the way a department id can.
STATUS_KEYS = ("status", "state", "readiness", "decision", "code")


@dataclass(frozen=True)
class Plan:
    """What the caller actually sends: real turns plus a block for the system prompt."""
    messages: list
    context_text: str
    report: dict[str, Any] = field(default_factory=dict)


def _clip(value, limit=MAX_SUMMARY_CHARS):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _leaves(value, prefix=""):
    """Scalar leaves of a JSON tool result, as (path, text) pairs."""
    if isinstance(value, dict):
        for key in value:
            yield from _leaves(value[key], f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list):
        # Lists are summarized by length only: indexing them would create paths that
        # mean different things after a later read reorders the list.
        if prefix:
            yield prefix + "[]", str(len(value))
    elif value is None:
        return
    elif isinstance(value, bool):
        yield prefix, "true" if value else "false"
    elif isinstance(value, (int, float, str)):
        text = str(value)
        if len(text) <= MAX_FACT_CHARS:
            yield prefix, text


def _index(groups, turn, offset):
    """Message index in the flattened conversation, so a fact can be traced back."""
    return sum(len(g) for g in groups[:turn]) + offset


def extract_facts(groups):
    """Latest value per path, each with a pointer back to the message it came from.

    Returning `superseded` rather than merging is the point: a fact that changed is
    evidence that something happened, and hiding it would make the compressed context
    look tidier than the trajectory really was.
    """
    latest: dict[str, dict] = {}
    superseded: list[dict] = []
    for turn, group in enumerate(groups):
        for offset, message in enumerate(group):
            if not isinstance(message, ToolMessage):
                continue
            try:
                payload = json.loads(message.content)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            for path, text in _leaves(payload):
                previous = latest.get(path)
                if previous is not None and previous["value"] == text:
                    # Same value read again: the provenance moves to the newest read, so a
                    # fact always points at a message that really contains it.
                    previous["source"] = {"turn": turn, "tool": message.name,
                                          "call_id": message.tool_call_id,
                                          "message": _index(groups, turn, offset)}
                    continue
                if previous is not None:
                    superseded.append({"path": path, "value": previous["value"],
                                       "source": previous["source"]})
                latest[path] = {"path": path, "value": text,
                                "source": {"turn": turn, "tool": message.name,
                                           "call_id": message.tool_call_id,
                                           "message": _index(groups, turn, offset)}}
    return list(latest.values())[-MAX_FACTS:], superseded


def summarise_turn(group, turn):
    """One line per turn: what was asked, which tools ran, how they ended."""
    user = next((m.content for m in group if isinstance(m, HumanMessage)), "")
    calls, answer = [], ""
    for message in group:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                calls.append({"tool": call.get("name"), "args": sorted((call.get("args") or {}))})
            if not message.tool_calls and message.content:
                answer = message.content
    statuses = []
    for message in group:
        if not isinstance(message, ToolMessage):
            continue
        try:
            payload = json.loads(message.content)
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict):
            status = {k: payload[k] for k in STATUS_KEYS if k in payload}
            if status:
                statuses.append({"tool": message.name, **{k: str(v) for k, v in status.items()}})
    return {"turn": turn, "user": _clip(user), "calls": calls, "statuses": statuses,
            "answer": _clip(answer) if answer else ""}


def render_summary(summaries):
    lines = ["[历史轮次摘要] 以下为已压缩轮次，只记录动作与状态，不含取值；取值见事实表。"]
    for item in summaries:
        calls = "；".join(f"{c['tool']}({','.join(c['args'])})" for c in item["calls"]) or "无工具调用"
        statuses = "；".join(
            f"{s['tool']}:{'/'.join(f'{k}={v}' for k, v in s.items() if k != 'tool')}"
            for s in item["statuses"])
        line = f"- 第{item['turn'] + 1}轮：{item['user']} → {calls}"
        if statuses:
            line += f" → {statuses}"
        if item["answer"]:
            line += f" → 答复：{item['answer']}"
        lines.append(line)
    return "\n".join(lines)


def render_facts(facts, superseded):
    lines = ["[当前事实] 每个路径只保留最近一次读取的取值，可回查来源。"]
    for item in facts:
        source = item["source"]
        lines.append(f"- {item['path']} = {item['value']}"
                     f"（来源：第{source['turn'] + 1}轮 {source['tool']}）")
    if superseded:
        paths = sorted({s["path"] for s in superseded})
        lines.append(f"[已失效取值] {len(superseded)} 条历史取值被后续读取覆盖，路径：{paths}；"
                     "如需核对请检索原始轨迹，不要据旧值回答当前状态。")
    return "\n".join(lines)


class _MemoryVectorCache:
    """In-process bounded vector cache implementing VectorCache.documents() without disk I/O."""

    def __init__(self, max_entries: int = MAX_TRACE_MEMORY_VECTORS):
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._items: OrderedDict[str, Any] = OrderedDict()

    def documents(self, docs, embedder):
        import numpy as np
        from enterprise_agents.embeddings import normalize

        docs = list(docs)
        if not docs:
            return []
        keys = [
            hashlib.sha256(
                (embedder.identity + "\n" + doc["title"] + "\n" + doc["content"]).encode("utf-8")
            ).hexdigest()
            for doc in docs
        ]
        found: dict[str, Any] = {}
        missing_indices: list[int] = []
        with self._lock:
            for idx, key in enumerate(keys):
                if key in self._items:
                    self._items.move_to_end(key)
                    found[key] = self._items[key]
                else:
                    missing_indices.append(idx)
        if missing_indices:
            texts = [docs[i]["title"] + "\n" + docs[i]["content"] for i in missing_indices]
            batch = getattr(embedder, "embed_many", None)
            vectors = batch(texts) if callable(batch) else [embedder.embed(t) for t in texts]
            if len(vectors) != len(texts):
                raise ValueError("embedding provider returned the wrong number of vectors")
            with self._lock:
                for idx, raw_vec in zip(missing_indices, vectors):
                    key = keys[idx]
                    vec = normalize(np.asarray(raw_vec, dtype=np.float32))
                    found[key] = vec
                    self._items[key] = vec
                    self._items.move_to_end(key)
                    while len(self._items) > self._max_entries:
                        self._items.popitem(last=False)
        return [found[key] for key in keys]


_TRACE_VECTOR_CACHE = _MemoryVectorCache()


def configured_trace_retrieval() -> str:
    """Configured trace retrieval mode; defaults to 'lexical' for pure determinism."""
    mode = (os.getenv("ENTERPRISE_TRACE_RETRIEVAL", "lexical") or "lexical").strip().lower()
    if mode not in TRACE_RETRIEVAL_MODES:
        raise ValueError("invalid trace retrieval mode")
    return mode


def configured_trace_semantic_threshold() -> float:
    raw = os.getenv("ENTERPRISE_TRACE_SEMANTIC_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_TRACE_SEMANTIC_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("ENTERPRISE_TRACE_SEMANTIC_THRESHOLD must be a float") from None
    if not 0.0 <= value <= 1.0:
        raise ValueError("ENTERPRISE_TRACE_SEMANTIC_THRESHOLD out of range")
    return value


def _turn_documents(group, turn: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build complementary lexical (raw tools/IDs) and semantic (natural language) docs for a turn."""
    raw_parts: list[str] = []
    human_parts: list[str] = []
    ai_parts: list[str] = []
    tool_names: list[str] = []
    for message in group:
        if isinstance(message, HumanMessage):
            text = str(message.content or "")
            raw_parts.append(text)
            if text.strip():
                human_parts.append(text.strip())
        elif isinstance(message, AIMessage):
            text = str(message.content or "")
            raw_parts.append(text)
            if text.strip():
                ai_parts.append(text.strip())
            for call in getattr(message, "tool_calls", None) or []:
                name = str(call.get("name") or "")
                if name:
                    tool_names.append(name)
                    raw_parts.append(name)
                raw_parts.extend(str(key) for key in (call.get("args") or {}))
        elif isinstance(message, ToolMessage):
            raw_parts.append(str(message.content or "")[:400])
    summary = summarise_turn(group, turn)
    title = " ".join(part for part in (summary["user"], *tool_names) if part).strip() or f"turn_{turn}"
    lexical_doc = {"id": f"turn_{turn}", "turn": turn, "title": title, "content": " ".join(raw_parts)}
    semantic_body = " ".join(ai_parts) or " ".join(human_parts) or summary["answer"] or summary["user"]
    status_note = " ".join(
        f"{s['tool']}:{'/'.join(f'{k}={v}' for k, v in s.items() if k != 'tool')}"
        for s in summary["statuses"]
    )
    semantic_content = " ".join(p for p in (semantic_body[:450], status_note) if p).strip() or lexical_doc["content"][:400]
    semantic_doc = {"id": f"turn_{turn}", "turn": turn, "title": summary["user"] or title, "content": semantic_content}
    return lexical_doc, semantic_doc


def _lexical_trace(groups, omitted, query, limit):
    wanted = set(tokens(query))
    if not wanted:
        return []
    scored = []
    for turn in omitted:
        lexical_doc, _ = _turn_documents(groups[turn], turn)
        score = len(wanted & set(tokens(lexical_doc["title"] + " " + lexical_doc["content"])))
        if score:
            scored.append((score, turn))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [turn for _, turn in scored[:limit]]


def _resolve_trace_cache(cache):
    if cache is not None:
        return cache
    cache_path = os.getenv("ENTERPRISE_TRACE_CACHE_PATH", "").strip()
    if cache_path:
        from enterprise_agents.embeddings import VectorCache
        return VectorCache(cache_path)
    return _TRACE_VECTOR_CACHE


def retrieve_trace(
    groups,
    omitted,
    query,
    limit=MAX_TRACE_FETCHES,
    *,
    method=None,
    embedder=None,
    cache=None,
    semantic_threshold=None,
    diagnostics=None,
):
    """Re-read whole turns from the raw trajectory when the question touches them.

    Supports three modes via ENTERPRISE_TRACE_RETRIEVAL / `method`:
    - `lexical` (default): deterministic token overlap, zero external dependencies.
    - `bm25`: BM25 scoring over turn text + tool names/args/results (`score > 0` required).
    - `hybrid`: BM25 (full fields) + dense embedding (natural-language summary) + RRF,
      gated by `bm25_score > 0 or cos_sim >= semantic_threshold` so unrelated queries
      still fetch zero turns, with automatic fallback to BM25 on embedder failure.
    """
    active_method = (method or configured_trace_retrieval()).strip().lower()
    if active_method not in TRACE_RETRIEVAL_MODES:
        raise ValueError("invalid trace retrieval mode")
    if diagnostics is not None:
        diagnostics["trace_retrieval"] = active_method
    if not query or not str(query).strip() or not omitted:
        return []
    if active_method == "lexical":
        return _lexical_trace(groups, omitted, query, limit)

    lexical_docs, semantic_docs = zip(*(_turn_documents(groups[turn], turn) for turn in omitted))
    bm25_ranked = bm25_rank(query, list(lexical_docs))
    if active_method == "bm25":
        return [row["turn"] for row in bm25_ranked if row["score"] > 0][:limit]

    bm25_scores = {row["turn"]: float(row["score"]) for row in bm25_ranked}
    bm25_ranks = {row["turn"]: idx + 1 for idx, row in enumerate(bm25_ranked)}
    threshold = configured_trace_semantic_threshold() if semantic_threshold is None else float(semantic_threshold)
    try:
        from enterprise_agents.embeddings import normalize
        from enterprise_agents.embeddings_remote import EmbeddingUnavailable

        active_embedder = embedder if embedder is not None else policy_embedder()
        active_cache = _resolve_trace_cache(cache)
        try:
            query_vector = normalize(active_embedder.embed(query, query=True))
            doc_vectors = active_cache.documents(list(semantic_docs), active_embedder)
        except EmbeddingUnavailable:
            backup = None
            if embedder is None and configured_embedder() != "local":
                backup = local_fallback_embedder()
            if backup is None or backup is active_embedder:
                raise
            query_vector = normalize(backup.embed(query, query=True))
            doc_vectors = active_cache.documents(list(semantic_docs), backup)
            if diagnostics is not None:
                diagnostics["trace_retrieval"] = "hybrid_local_fallback"
                diagnostics["trace_fallback_reason"] = "EmbeddingUnavailable"
        semantic_rows = []
        for doc, vec in zip(semantic_docs, doc_vectors):
            if vec.shape != query_vector.shape:
                raise ValueError("embedding dimension mismatch")
            semantic_rows.append((float(query_vector @ vec), doc["turn"]))
        semantic_rows.sort(key=lambda pair: (-pair[0], pair[1]))
        semantic_scores = {turn: score for score, turn in semantic_rows}
        semantic_ranks = {turn: idx + 1 for idx, (_, turn) in enumerate(semantic_rows)}
        # Relevance gate: never inject unrelated early turns when neither lexical nor semantic clears bar.
        eligible = [
            turn for turn in omitted
            if bm25_scores.get(turn, 0.0) > 0.0 or semantic_scores.get(turn, 0.0) >= threshold
        ]
        if not eligible:
            return []
        fused = [
            (
                1.0 / (60 + bm25_ranks[turn]) + 1.0 / (60 + semantic_ranks[turn]),
                bm25_scores[turn],
                semantic_scores[turn],
                turn,
            )
            for turn in eligible
        ]
        fused.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
        return [item[3] for item in fused[:limit]]
    except AssertionError:
        raise
    except Exception as exc:
        if diagnostics is not None:
            diagnostics["trace_retrieval"] = "bm25_fallback"
            diagnostics["trace_fallback_reason"] = type(exc).__name__
        return [row["turn"] for row in bm25_ranked if row["score"] > 0][:limit]


def build(
    strategy,
    system,
    messages,
    max_units,
    query=None,
    keep_turns=1,
    *,
    trace_retrieval=None,
    trace_embedder=None,
    trace_cache=None,
    trace_semantic_threshold=None,
):
    """Return the plan for one strategy plus a report that can be persisted and diffed."""
    if strategy not in STRATEGIES:
        raise LedgerError("CONTEXT_STRATEGY_UNKNOWN", 422)
    groups = group_turns(messages)
    before = units(system) + sum(units(encode(m.model_dump(mode="json"))) + 16 for m in messages)

    if strategy == "full":
        report = {"strategy": strategy, "turns_total": len(groups), "turns_kept": len(groups),
                  "turns_summarised": 0, "turns_omitted": 0, "trace_fetches": 0,
                  "facts_kept": 0, "facts_superseded": 0, "tool_pairs_kept": _pairs(messages)}
        return Plan(list(messages), "",
                    _finish(report, system, messages, "", max_units, before, allow_over=True))

    if strategy == "window":
        selected = recent_messages(system, messages, max_units)
        kept = len(group_turns(selected))
        report = {"strategy": strategy, "turns_total": len(groups), "turns_kept": kept,
                  "turns_summarised": 0, "turns_omitted": len(groups) - kept,
                  "trace_fetches": 0, "facts_kept": 0, "facts_superseded": 0,
                  "tool_pairs_kept": _pairs(selected)}
        return Plan(selected, "", _finish(report, system, selected, "", max_units, before))

    tail = list(range(len(groups) - min(keep_turns, len(groups)), len(groups)))
    earlier = [turn for turn in range(len(groups)) if turn not in tail]
    facts, superseded = extract_facts(groups)
    trace_diag: dict[str, Any] = {}
    ranked = (
        retrieve_trace(
            groups,
            earlier,
            query,
            method=trace_retrieval,
            embedder=trace_embedder,
            cache=trace_cache,
            semantic_threshold=trace_semantic_threshold,
            diagnostics=trace_diag,
        )
        if strategy == "summary_trace"
        else []
    )
    dropped = 0

    def assemble(fetched):
        summarised = [turn for turn in earlier if turn not in fetched]
        summaries = [summarise_turn(groups[turn], turn) for turn in summarised]
        selected = [message for turn in sorted(fetched) + tail for message in groups[turn]]
        return selected, summaries, render_summary(summaries) + "\n" + render_facts(facts, superseded)

    selected, summaries, context_text = assemble(ranked)
    # Optional retrieval must not push the whole context over the limit: drop the weakest
    # fetch first, and say so, rather than letting a nice-to-have refuse the turn.
    while ranked and _size(system, selected, context_text) > max_units:
        ranked = ranked[:-1]
        dropped += 1
        selected, summaries, context_text = assemble(ranked)
    if not summaries:
        # Nothing was compressed, so a summary block would only restate the turns that
        # are already there — and cost more than the history it was meant to shrink.
        context_text = ""

    report = {"strategy": strategy, "turns_total": len(groups), "turns_kept": len(ranked) + len(tail),
              "turns_summarised": len(summaries),
              "turns_omitted": len(groups) - len(ranked) - len(tail) - len(summaries),
              "trace_fetches": len(ranked), "trace_dropped": dropped,
              "trace_turns": sorted(ranked),
              **({"trace_retrieval": trace_diag["trace_retrieval"]} if "trace_retrieval" in trace_diag else {}),
              **({"trace_fallback_reason": trace_diag["trace_fallback_reason"]} if "trace_fallback_reason" in trace_diag else {}),
              "facts_kept": len(facts), "facts_superseded": len(superseded),
              "tool_pairs_kept": _pairs(selected), "summaries": summaries,
              "facts": facts, "superseded": superseded}
    return Plan(selected, context_text,
                _finish(report, system, selected, context_text, max_units, before))


def _size(system, selected, context_text):
    return units(system) + units(context_text) + sum(
        units(encode(m.model_dump(mode="json"))) + 16 for m in selected)


def _pairs(messages):
    return sum(len(m.tool_calls) for m in messages if isinstance(m, AIMessage))


def _finish(report, system, selected, context_text, max_units, before, allow_over=False):
    after = _size(system, selected, context_text)
    over = after > max_units
    if over and not allow_over:
        # Silently truncating is how a compressed context starts lying. Refuse instead,
        # except for the `full` baseline, which exists to show the cost of not compressing.
        raise LedgerError("CONTEXT_BUDGET_EXCEEDED", 422)
    report.update({"units_before": before, "units_after": after, "max_units": max_units,
                   "over_budget": over,
                   "compression_ratio": round(after / before, 4) if before else 1.0,
                   "counter": counter_name(), "provider_token_count": None,
                   "context_sha256": digest({"text": context_text,
                                             "messages": [m.model_dump(mode="json")
                                                          for m in selected]})})
    return report
