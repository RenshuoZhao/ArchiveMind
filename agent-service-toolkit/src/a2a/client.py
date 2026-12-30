"""A2A client: discover a peer, delegate one task, read its state, cancel if needed.

Three behaviours are deliberate and each is the opposite of a convenient default:

* **No retries.** A delegation that fails is reported as a failed delegation. Silently
  retrying turns one business read into two, and the coordinator's call count — the number
  a topology comparison is built on — stops meaning anything.
* **No redirects.** The business session travels in a header; following a redirect would
  hand it to whatever host the redirect names.
* **Loopback only.** Like the business adapter, this prototype refuses to talk to a remote
  host, so "A2A" here cannot be mistaken for an internet-facing deployment.

A transport failure and a protocol refusal are separate exceptions because the coordinator
reacts differently: the first is worth reporting as unavailable, the second carries a code
that says which side refused.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlparse
from uuid import uuid4

import httpx

import trace_context

from a2a import protocol as p
from a2a.card import AgentCard, parse_card

CARD_PATH = "/.well-known/agent-card.json"
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 45.0
MAX_POLLS = 3


class A2AUnavailable(Exception):
    """The peer could not be reached or answered with a non-protocol response."""


class A2AProtocolError(Exception):
    def __init__(self, code: int | str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Peer:
    base_url: str
    card: AgentCard

    def supports(self, skill_id: str) -> bool:
        return skill_id in self.card.skill_ids

    def as_dict(self) -> dict[str, Any]:
        return {"base_url": self.base_url, "name": self.card.name, "version": self.card.version,
                "protocol": self.card.protocol_version, "skills": sorted(self.card.skill_ids)}


def loopback(base_url: str) -> str:
    """Accept only a local HTTP peer, and strip any path so a card cannot smuggle a route."""
    parsed = urlparse(base_url.rstrip("/"))
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("A2A 原型仅允许连接本机 HTTP 服务。")
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("A2A 地址只能是 scheme://host:port。")
    return f"http://{parsed.hostname}:{parsed.port}" if parsed.port else f"http://{parsed.hostname}"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, follow_redirects=False,
                             timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT))


async def _rpc(peer: Peer, session: str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    payload = {"jsonrpc": p.JSONRPC, "id": uuid4().hex, "method": method, "params": dict(params)}
    try:
        async with _client() as client:
            # The coordinator's trace continues into the role process; without this the
            # four span files would be four unrelated traces.
            headers = trace_context.inject({"X-Archive-Session": session,
                                            "Accept": "application/json"})
            response = await client.post(peer.base_url + "/", json=payload, headers=headers)
    except httpx.HTTPError:
        raise A2AUnavailable("peer unavailable") from None
    if response.status_code != 200:
        raise A2AUnavailable(f"peer returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise A2AUnavailable("peer returned a non-JSON body") from None
    if not isinstance(body, Mapping):
        raise A2AUnavailable("peer returned an unexpected envelope")
    if "error" in body:
        error = body.get("error") or {}
        raise A2AProtocolError(error.get("code", p.INTERNAL_ERROR), str(error.get("message", "peer error")))
    result = body.get("result")
    if not isinstance(result, Mapping):
        raise A2AUnavailable("peer returned no task object")
    return dict(result)


async def discover(base_url: str) -> Peer:
    base = loopback(base_url)
    try:
        async with _client() as client:
            response = await client.get(base + CARD_PATH, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        raise A2AUnavailable("peer unavailable during discovery") from None
    if response.status_code != 200:
        raise A2AUnavailable(f"card endpoint returned HTTP {response.status_code}")
    try:
        card = parse_card(response.json())
    except ValueError as exc:
        raise A2AProtocolError(getattr(exc, "code", "CARD_INVALID"), "对端卡片无法通过校验。") from None
    if card.protocol_version.split(".")[0] != p.PROTOCOL_VERSION.split(".")[0]:
        raise A2AProtocolError("UNSUPPORTED_PROTOCOL", "对端协议主版本不兼容。")
    # The card's own `url` is recorded, not used for routing: a peer must not be able to
    # redirect where this client sends a session.
    return Peer(base_url=base, card=card)


def _terminal(task: Mapping[str, Any]) -> bool:
    state = (task.get("status") or {}).get("state")
    return state in p.TERMINAL


async def send(peer: Peer, text: str, *, session: str, message_id: str | None = None,
               context_id: str | None = None, wait: bool = True,
               blocking: bool = True) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "user", "messageId": message_id or uuid4().hex,
                               "parts": [{"kind": "text", "text": text}]}
    if context_id:
        message["contextId"] = context_id
    params: dict[str, Any] = {"message": message, "configuration": {"blocking": blocking}}
    task = await _rpc(peer, session, p.METHOD_SEND, params)
    if not wait or _terminal(task):
        return task
    # A peer that answers `working` is allowed, but this client will not spin: three polls
    # then the caller sees the last state it actually had.
    for _ in range(MAX_POLLS):
        await asyncio.sleep(0.2)
        task = await _rpc(peer, session, p.METHOD_GET, {"id": task["id"]})
        if _terminal(task):
            break
    return task


async def confirm(peer: Peer, task_id: str, decision: str, *, session: str, message_id: str,
                  context_id: str | None = None, note: str = "") -> dict[str, Any]:
    """Answer a paused task. The decision is addressed to a task id, never inferred."""
    message: dict[str, Any] = {"role": "user", "messageId": message_id,
                               "parts": [{"kind": "text", "text": "确认"}]}
    if context_id:
        message["contextId"] = context_id
    return await _rpc(peer, session, p.METHOD_SEND, {
        "message": message,
        "metadata": {"confirmation": {"taskId": task_id, "decision": decision, "note": note}}})


async def review(peer: Peer, sources, *, session: str, question: str,
                 message_id: str | None = None, blocking: bool = True) -> dict[str, Any]:
    """Delegate a review of already-collected artifacts.

    The artifacts travel in `metadata.review`, not in the text part: they are structured
    input, and a review role that received only prose would have to re-read the backend to
    recover what the first layer already knew.
    """
    text = question.strip() or "审查上游产出"
    message: dict[str, Any] = {"role": "user", "messageId": message_id or uuid4().hex,
                               "parts": [{"kind": "text", "text": text[:4000]}]}
    return await _rpc(peer, session, p.METHOD_SEND, {
        "message": message,
        "configuration": {"blocking": blocking},
        "metadata": {"review": {"question": text[:4000],
                                "sources": [dict(s) for s in sources]}}})


async def wait_terminal(peer: Peer, task_id: str, *, session: str, attempts: int = 60,
                        delay: float = 0.25) -> dict[str, Any]:
    """Poll until the task stops moving.

    `tasks/get` carries the session, and on this server that is also what lets a task left
    `submitted` by a restart resume. Polling is therefore not passive here.
    """
    task = await get(peer, task_id, session=session)
    for _ in range(attempts):
        if _terminal(task) or state_of(task) == "input-required":
            return task
        await asyncio.sleep(delay)
        task = await get(peer, task_id, session=session)
    return task


async def get(peer: Peer, task_id: str, *, session: str) -> dict[str, Any]:
    return await _rpc(peer, session, p.METHOD_GET, {"id": task_id})


async def cancel(peer: Peer, task_id: str, *, session: str) -> dict[str, Any]:
    return await _rpc(peer, session, p.METHOD_CANCEL, {"id": task_id})


def text_of(task: Mapping[str, Any]) -> str:
    """Read the artifact text without trusting its shape."""
    for artifact in task.get("artifacts") or []:
        for part in artifact.get("parts") or []:
            if part.get("kind") == "text" and isinstance(part.get("text"), str):
                return part["text"]
    return ""


def state_of(task: Mapping[str, Any]) -> str:
    return str((task.get("status") or {}).get("state", "unknown"))


def error_of(task: Mapping[str, Any]) -> str | None:
    value = (task.get("status") or {}).get("errorCode")
    return str(value) if value else None


def data_of(task: Mapping[str, Any]) -> dict[str, Any]:
    """Read the role's structured result from artifact metadata, tolerating any shape."""
    for artifact in task.get("artifacts") or []:
        metadata = artifact.get("metadata")
        if isinstance(metadata, Mapping):
            return dict(metadata)
    return {}


def reads_of(task: Mapping[str, Any]) -> int:
    """How many business paths one delegation touched. Unknown shapes count as zero."""
    reads = data_of(task).get("reads")
    return len(reads) if isinstance(reads, list) else 0


def metadata_of(task: Mapping[str, Any]) -> dict[str, Any]:
    """Execution detail (attempts, checkpoint, fault log) from the task's metadata."""
    value = task.get("metadata")
    return dict(value) if isinstance(value, Mapping) else {}
