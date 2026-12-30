"""Coordinator: split one question across discovered peers, then report what it cost.

This is deliberately not a planner. Routing is a fixed term table over declared skills, so a
report can say *why* a question went to three services instead of one. A model-driven
coordinator would be the next step, but it would also make the comparison in
`scripts/compare_agent_topologies.py` a comparison of two models rather than of two
topologies — which is not what stage 6 is trying to measure.

Every delegation is recorded with its state, error code, latency and business-read count.
Those four numbers are what makes "multi-agent is more expensive per question" a measurement
instead of an opinion.

`stop_reason` is a closed set. `partial` is the interesting one: it means some services
answered and some did not, and the report must not present that as success.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from a2a import client as a2a
from a2a.roles import route_skills

MAX_DELEGATIONS = 3
DELEGATION_TIMEOUT = 60.0
STOP_REASONS = ("no_route", "no_peer", "discovery_failed", "completed", "partial", "all_failed")


@dataclass(frozen=True)
class Target:
    """A peer plus the one skill this coordinator would delegate to it."""
    skill: str
    url: str


@dataclass(frozen=True)
class Delegation:
    skill: str
    url: str
    role: str
    state: str
    error_code: str | None
    task_id: str | None
    latency_ms: int
    reads: int
    text: str
    # The role's structured result. Kept off `as_dict` so a report stays small, but carried
    # so a second layer can review the findings instead of re-reading the backend.
    data: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"skill": self.skill, "url": self.url, "role": self.role, "state": self.state,
                "error_code": self.error_code, "task_id": self.task_id,
                "latency_ms": self.latency_ms, "reads": self.reads, "chars": len(self.text)}


@dataclass(frozen=True)
class Report:
    question: str
    delegations: tuple[Delegation, ...]
    stop_reason: str
    discovered: tuple[str, ...] = ()
    discovery_ms: int = 0
    # The second layer, when one was asked for. Kept out of `delegations` so the first-layer
    # numbers stay comparable with runs that had no review at all.
    review: Delegation | None = None

    @property
    def answered(self) -> int:
        return sum(1 for d in self.delegations if d.state == "completed")

    @property
    def reads(self) -> int:
        return sum(d.reads for d in self.delegations)

    @property
    def review_reads(self) -> int:
        return self.review.reads if self.review else 0

    @property
    def total_reads(self) -> int:
        return self.reads + self.review_reads

    @property
    def latency_ms(self) -> int:
        return max((d.latency_ms for d in self.delegations), default=0)

    def as_dict(self) -> dict[str, Any]:
        return {"question": self.question, "stop_reason": self.stop_reason,
                "discovered": list(self.discovered), "discovery_ms": self.discovery_ms,
                "answered": self.answered, "reads": self.reads,
                "review_reads": self.review_reads, "total_reads": self.total_reads,
                "latency_ms": self.latency_ms,
                "delegations": [d.as_dict() for d in self.delegations],
                "review": self.review.as_dict() if self.review else None}


async def _discover(urls: Sequence[str], cache: dict[str, a2a.Peer]) -> tuple[dict[str, a2a.Peer], int]:
    missing = [url for url in urls if url not in cache]
    started = time.monotonic()
    if missing:
        results = await asyncio.gather(*(a2a.discover(url) for url in missing), return_exceptions=True)
        for url, result in zip(missing, results):
            if isinstance(result, a2a.Peer):
                cache[url] = result
    return cache, int((time.monotonic() - started) * 1000)


async def _delegate(target: Target, peer: a2a.Peer, question: str, session: str,
                    message_id: str | None) -> Delegation:
    started = time.monotonic()
    try:
        task = await asyncio.wait_for(
            a2a.send(peer, question, session=session, message_id=message_id),
            timeout=DELEGATION_TIMEOUT)
    except TimeoutError:
        return Delegation(target.skill, target.url, peer.card.name, "failed", "DELEGATION_TIMEOUT",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    except a2a.A2AUnavailable:
        return Delegation(target.skill, target.url, peer.card.name, "unavailable", "PEER_UNAVAILABLE",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    except a2a.A2AProtocolError as exc:
        return Delegation(target.skill, target.url, peer.card.name, "failed", f"PROTOCOL_{exc.code}",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    return Delegation(target.skill, target.url, peer.card.name, a2a.state_of(task),
                      a2a.error_of(task), task.get("id"), int((time.monotonic() - started) * 1000),
                      a2a.reads_of(task), a2a.text_of(task), a2a.data_of(task))


async def _delegate_review(target: Target, peer: a2a.Peer, delegations: Sequence[Delegation],
                           question: str, session: str, message_id: str | None) -> Delegation:
    """Hand the first layer's artifacts to the review role.

    Only the artifacts travel, never the employee id: if the review could look the employee up
    again it would stop being a review of the first layer. That is also why its read count is
    the number to watch — one identity read and nothing else.
    """
    sources = [{"role": d.role, "state": d.state, "data": dict(d.data)} for d in delegations]
    started = time.monotonic()
    try:
        task = await asyncio.wait_for(
            a2a.review(peer, sources, session=session, question=question, message_id=message_id),
            timeout=DELEGATION_TIMEOUT)
    except TimeoutError:
        return Delegation(target.skill, target.url, peer.card.name, "failed", "DELEGATION_TIMEOUT",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    except a2a.A2AUnavailable:
        return Delegation(target.skill, target.url, peer.card.name, "unavailable", "PEER_UNAVAILABLE",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    except a2a.A2AProtocolError as exc:
        return Delegation(target.skill, target.url, peer.card.name, "failed", f"PROTOCOL_{exc.code}",
                          None, int((time.monotonic() - started) * 1000), 0, "")
    return Delegation(target.skill, target.url, peer.card.name, a2a.state_of(task),
                      a2a.error_of(task), task.get("id"), int((time.monotonic() - started) * 1000),
                      a2a.reads_of(task), a2a.text_of(task), a2a.data_of(task))


async def coordinate(question: str, *, targets: Sequence[Target], session: str,
                     max_delegations: int = MAX_DELEGATIONS,
                     cache: dict[str, a2a.Peer] | None = None,
                     message_prefix: str | None = None,
                     review: Target | None = None) -> Report:
    """Route, discover, delegate in parallel, then optionally review, with a closed stop reason."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    limit = max(1, min(int(max_delegations), MAX_DELEGATIONS))
    skills = route_skills(question, limit)
    if not skills:
        return Report(question, (), "no_route")
    wanted: list[Target] = []
    for skill in skills:
        for target in targets:
            if target.skill == skill and Target(skill, target.url) not in wanted:
                wanted.append(Target(skill, target.url))
    if not wanted:
        return Report(question, (), "no_peer")
    urls = {t.url for t in wanted} | ({review.url} if review is not None else set())
    peers, discovery_ms = await _discover(sorted(urls), cache if cache is not None else {})
    if not peers:
        return Report(question, (), "discovery_failed", (), discovery_ms)
    usable = [t for t in wanted if t.url in peers][:limit]
    results = await asyncio.gather(*(
        _delegate(t, peers[t.url], question, session,
                  f"{message_prefix}-{t.skill}" if message_prefix else None) for t in usable))
    delegations = tuple(results)
    if all(d.state == "completed" for d in delegations):
        stop = "completed"
    elif any(d.state == "completed" for d in delegations):
        stop = "partial"
    else:
        stop = "all_failed"

    second: Delegation | None = None
    if review is not None:
        peer = peers.get(review.url)
        second = (await _delegate_review(review, peer, delegations, question, session,
                                         f"{message_prefix}-review" if message_prefix else None)
                  if peer is not None
                  else Delegation(review.skill, review.url, "review", "unavailable",
                                  "PEER_UNAVAILABLE", None, 0, 0, ""))
        if second.state != "completed" and stop == "completed":
            # A review that was asked for and did not happen leaves the answer incomplete.
            stop = "partial"
    return Report(question, delegations, stop, tuple(sorted(peers)), discovery_ms, second)


def verdict(report: Report) -> str:
    """Three-way outcome. A refusal is not a failure, and a partial answer is not success."""
    if report.stop_reason == "no_route":
        return "refused"
    if report.delegations and all(d.state == "rejected" for d in report.delegations):
        return "refused"
    return "completed" if report.stop_reason == "completed" else "failed"


def summarise(report: Report) -> Mapping[str, Any]:
    """One-line shape for logs and comparison rows."""
    return {"stop_reason": report.stop_reason, "delegations": len(report.delegations),
            "answered": report.answered, "reads": report.reads,
            "review": report.review.state if report.review else None,
            "review_reads": report.review_reads, "total_reads": report.total_reads,
            "latency_ms": report.latency_ms}


def review_verdict(report: Report) -> str | None:
    """The review layer's own verdict, or None when no review ran or it produced nothing."""
    if report.review is None or report.review.state != "completed":
        return None
    value = report.review.data.get("verdict")
    return str(value) if value else None
