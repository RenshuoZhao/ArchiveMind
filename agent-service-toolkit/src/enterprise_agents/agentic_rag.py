"""Bounded agentic retrieval: decide, query, retrieve, judge, stop.

The existing retrieval path asks one question once. This module adds the control loop
around it, with three properties that matter more than the loop itself:

* every round is bounded (rounds, queries per round, total sources), so a planner that
  keeps asking cannot spend unbounded time or context;
* every decision is recorded, so a report can say *why* retrieval stopped instead of
  only what was returned;
* a planner that fails is reported as `planner_failed` with the sources it already
  collected, never silently replaced by a heuristic that looks like a decision.

Planners are injected. `rule_plan`/`coverage_assess` are deterministic and used as the
offline default; `model_plan`/`model_assess` adapt a chat model that must answer with
strict JSON. Neither is required by `run`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from enterprise_agents.knowledge import tokens

MAX_ROUNDS = 4
MAX_QUERIES_PER_ROUND = 3
MAX_SOURCES = 10
# Character cap for rewritten queries; it does not guarantee a token budget.
# The optional reranker separately checks the tokenized query and each query/document
# pair. Token counts depend on the tokenizer and content, so even a query under this
# cap can be rejected, including when its paired document exceeds the remaining budget.
MAX_QUERY_CHARS = 300
POLICY_TERMS = ("制度", "规定", "流程", "依据", "标准", "要求", "审批", "权限", "规范")
STOP_TERMS = frozenset({"员工", "编号", "什么", "哪个", "是否", "以及", "请问", "查询", "请", "的", "在", "是", "和"})


@dataclass(frozen=True)
class Budget:
    rounds: int = 2
    queries_per_round: int = 2
    sources: int = 3

    def __post_init__(self) -> None:
        for name, value, cap in (("rounds", self.rounds, MAX_ROUNDS),
                                 ("queries_per_round", self.queries_per_round, MAX_QUERIES_PER_ROUND),
                                 ("sources", self.sources, MAX_SOURCES)):
            if type(value) is not int or not 1 <= value <= cap:
                raise ValueError(f"{name} must be an integer between 1 and {cap}")


@dataclass(frozen=True)
class Plan:
    needs_retrieval: bool
    queries: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.needs_retrieval, bool):
            raise ValueError("needs_retrieval must be a bool")
        if any(not isinstance(q, str) or not q.strip() or len(q) > MAX_QUERY_CHARS for q in self.queries):
            raise ValueError("invalid query")


@dataclass(frozen=True)
class Assessment:
    sufficient: bool
    reason: str = ""


@dataclass(frozen=True)
class Step:
    round: int
    queries: tuple[str, ...]
    added_ids: tuple[str, ...]
    sufficient: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {"round": self.round, "queries": list(self.queries), "added_ids": list(self.added_ids),
                "sufficient": self.sufficient, "reason": self.reason}


@dataclass(frozen=True)
class Outcome:
    sources: tuple[Mapping[str, Any], ...]
    steps: tuple[Step, ...]
    stop_reason: str
    # Exception class name when a sub-query raised. Only the type is kept: messages can carry
    # paths or configuration values, and the caller only needs to know retrieval broke rather
    # than returned nothing (docs/67).
    failure: str | None = None

    @property
    def sufficient(self) -> bool:
        return self.stop_reason == "sufficient"

    def as_dict(self) -> dict[str, Any]:
        return {"stop_reason": self.stop_reason, "source_ids": [s.get("id") for s in self.sources],
                "steps": [s.as_dict() for s in self.steps], "failure": self.failure}


def rule_plan(question: str, seen: Sequence[str]) -> Plan:
    """Ask for retrieval only when the question names a rule-like concept."""
    named = [term for term in POLICY_TERMS if term in question]
    if not named:
        return Plan(False, (), "问题未指向制度或流程，不触发检索")
    return Plan(True, (question.strip()[:MAX_QUERY_CHARS],), f"问题包含 {named[0]}，需要制度依据")


def coverage_assess(question: str, sources: Sequence[Mapping[str, Any]], *, minimum: int = 2) -> Assessment:
    """Enough only when some source shares at least `minimum` distinct question terms."""
    wanted = {t for t in tokens(question) if t not in STOP_TERMS}
    if not sources:
        return Assessment(False, "没有可用来源")
    for source in sources:
        shared = wanted & set(tokens(str(source.get("title", "")) + " " + str(source.get("content", ""))))
        if len(shared) >= minimum:
            return Assessment(True, f"来源 {source.get('id')} 覆盖 {len(shared)} 个问题词")
    return Assessment(False, "现有来源未覆盖问题要点")


def _json_object(text: str) -> Mapping[str, Any] | None:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return None
    return value if isinstance(value, Mapping) else None


def model_plan(model: Any, question: str, seen: Sequence[str]) -> Plan | None:
    """Ask a chat model for one strict JSON decision; None means the answer was unusable."""
    prompt = ("只输出一个 JSON 对象，不要解释。判断回答该问题是否需要检索制度/流程文档；"
              "需要时给出不超过 2 条检索词，每条不超过 60 字。格式："
              '{"needs_retrieval": true, "queries": ["..."], "reason": "..."}\n'
              f"已检索来源：{list(seen)}\n问题：{question}")
    try:
        answer = model.invoke(prompt)
        text = getattr(answer, "content", answer)
        if not isinstance(text, str):
            return None
        body = _json_object(text)
        if body is None or not isinstance(body.get("needs_retrieval"), bool):
            return None
        queries = body.get("queries") or []
        if not isinstance(queries, list):
            return None
        queries = tuple(q for q in queries if isinstance(q, str) and q.strip())[:2]
        if body["needs_retrieval"] and not queries:
            return None
        return Plan(body["needs_retrieval"], queries, str(body.get("reason", ""))[:200])
    except Exception:
        return None


def model_assess(model: Any, question: str, sources: Sequence[Mapping[str, Any]]) -> Assessment | None:
    prompt = ("只输出一个 JSON 对象。判断下列来源是否足以回答该问题。格式："
              '{"sufficient": true, "reason": "..."}\n'
              f"来源标题：{[s.get('title') for s in sources]}\n问题：{question}")
    try:
        answer = model.invoke(prompt)
        text = getattr(answer, "content", answer)
        if not isinstance(text, str):
            return None
        body = _json_object(text)
        if body is None or not isinstance(body.get("sufficient"), bool):
            return None
        return Assessment(body["sufficient"], str(body.get("reason", ""))[:200])
    except Exception:
        return None


def run(question: str, *, plan: Callable[..., Plan], retrieve: Callable[[str], Sequence[Mapping[str, Any]]],
        assess: Callable[..., Assessment] | None = None, budget: Budget = Budget(),
        seen: Sequence[Mapping[str, Any]] = ()) -> Outcome:
    """Drive at most `budget.rounds` retrieval rounds and report why it stopped."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    if not isinstance(budget, Budget):
        raise TypeError("budget must be a Budget")
    assess = assess or coverage_assess
    sources: list[Mapping[str, Any]] = list(seen)
    known = {str(item.get("id")) for item in sources}
    steps: list[Step] = []
    tried: set[str] = set()

    try:
        first = plan(question, tuple(known))
    except Exception:
        return Outcome(tuple(sources), (), "planner_failed")
    if first is None:
        return Outcome(tuple(sources), (), "planner_failed")
    if not first.needs_retrieval:
        return Outcome(tuple(sources), (Step(0, (), (), False, first.reason),), "not_needed")

    queries = [q for q in first.queries if q.strip() and q.strip() not in tried]
    for number in range(1, budget.rounds + 1):
        queries = queries[:budget.queries_per_round]
        if not queries:
            return Outcome(tuple(sources), tuple(steps), "no_query" if not steps else "no_new_query")
        added: list[str] = []
        for query in queries:
            tried.add(query.strip())
            try:
                found = retrieve(query)
            except Exception as error:
                # Deliberately non-fatal: one failed sub-query must not abort the whole loop.
                # The reason distinguishes "nothing found" from "retrieval broke", and `failure`
                # carries the exception type so engine.py can tell the user which one happened.
                # An oversized query is still reported as RERANK_QUERY_TOO_LONG by the direct
                # retrieval path; here the loop only records that the round failed.
                return Outcome(tuple(sources), tuple(steps), "retrieval_failed", type(error).__name__)
            for item in found or ():
                identity = str(item.get("id"))
                if identity in known:
                    continue
                if len(sources) >= budget.sources:
                    break
                sources.append(item)
                known.add(identity)
                added.append(identity)
        try:
            verdict = assess(question, tuple(sources))
        except Exception:
            verdict = Assessment(False, "评估失败，按不足处理")
        steps.append(Step(number, tuple(queries), tuple(added), verdict.sufficient, verdict.reason))
        if verdict.sufficient:
            return Outcome(tuple(sources), tuple(steps), "sufficient")
        if number == budget.rounds:
            break
        try:
            following = plan(question, tuple(known))
        except Exception:
            return Outcome(tuple(sources), tuple(steps), "planner_failed")
        if following is None:
            return Outcome(tuple(sources), tuple(steps), "planner_failed")
        queries = [q for q in following.queries if q.strip() and q.strip() not in tried]
        if not following.needs_retrieval:
            return Outcome(tuple(sources), tuple(steps), "planner_declined")
    return Outcome(tuple(sources), tuple(steps), "budget")
