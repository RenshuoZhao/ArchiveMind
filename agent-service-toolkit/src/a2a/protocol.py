"""A2A protocol subset: JSON-RPC 2.0 envelope, task states, bounded messages.

Why a hand-written subset instead of the official `a2a-sdk`: installing the SDK in this
environment replaces `google/protobuf` (the install was refused for exactly that reason),
and this toolkit pins its own pydantic/starlette versions. What is implemented is the part
this project actually exercises — agent card discovery, `message/send`, `tasks/get`,
`tasks/cancel`, and a closed set of task states. What is deliberately absent: streaming
(`message/stream`), push notifications, file parts, and resuming a task with a new message
inside an existing context.

Two rules shape the whole module:

* A protocol failure is a JSON-RPC error. A task the remote agent could not complete is
  **not** an error — it is a task in state `failed` carrying an `error_code`, because the
  task exists and a client can still read its history. Conflating the two is how "the call
  succeeded but the work did not" disappears from a trace.
* Every field that reaches a remote process is bounded before it is stored or executed.
  A peer is not trusted just because it speaks JSON-RPC.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

JSONRPC = "2.0"
PROTOCOL_VERSION = "0.3.0"

METHOD_SEND = "message/send"
METHOD_STREAM = "message/stream"
METHOD_GET = "tasks/get"
METHOD_CANCEL = "tasks/cancel"
METHODS = frozenset({METHOD_SEND, METHOD_STREAM, METHOD_GET, METHOD_CANCEL})

# Closed set. `rejected` means the agent declined on policy; `failed` means it tried and
# could not. Keeping them apart is what makes an error trace readable later.
# `input-required` is the one non-terminal resting state: the task is paused because a
# human decision is needed, and it is neither progress nor failure.
STATES = ("submitted", "working", "input-required", "completed", "failed", "canceled", "rejected")
TERMINAL = frozenset({"completed", "failed", "canceled", "rejected"})
ALLOWED_TRANSITIONS = {
    "submitted": frozenset({"working", "canceled", "rejected", "failed"}),
    # A role may still refuse after starting: the first business read can come back 403.
    # `working -> submitted` is the retry edge: a transient fault puts the task back in the
    # queue rather than ending it, and `attempts` (not the state) is what bounds the loop.
    "working": frozenset({"completed", "failed", "canceled", "rejected", "input-required",
                          "submitted"}),
    # Confirmation resumes the paused task; declining it is a policy outcome, not a fault.
    "input-required": frozenset({"working", "canceled", "rejected", "failed"}),
}

# JSON-RPC 2.0 reserved codes plus the four this protocol adds.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
UNAUTHENTICATED = -32003

MAX_BODY_BYTES = 64 * 1024
MAX_TEXT_CHARS = 4000
MAX_PARTS = 4
MESSAGE_ID = re.compile(r"[A-Za-z0-9._:-]{8,128}")
CONTEXT_ID = re.compile(r"[A-Za-z0-9._:-]{8,128}")
TASK_ID = re.compile(r"[A-Za-z0-9._:-]{8,64}")


class ProtocolError(Exception):
    """A request the peer must be told about, with a code it can branch on."""

    def __init__(self, code: int, message: str, rpc_id: Any = None):
        self.code, self.rpc_id = code, rpc_id
        super().__init__(message)

    @property
    def message(self) -> str:
        return str(self)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def success(rpc_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC, "id": rpc_id, "result": dict(result)}


def failure(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC, "id": rpc_id, "error": {"code": code, "message": message}}


def decode(body: bytes) -> Any:
    """Reject oversize or non-JSON bodies before anything else looks at them."""
    if len(body) > MAX_BODY_BYTES:
        raise ProtocolError(INVALID_REQUEST, "请求体超过大小上限。")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError(PARSE_ERROR, "请求体不是合法的 JSON。") from None


def parse_request(payload: Any) -> tuple[str, dict[str, Any], Any]:
    """Return (method, params, id) or raise. Batches are not supported on purpose."""
    if not isinstance(payload, Mapping):
        raise ProtocolError(INVALID_REQUEST, "请求必须是单个 JSON-RPC 对象；不支持批量数组。")
    rpc_id = payload.get("id")
    if rpc_id is not None and (isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int))):
        raise ProtocolError(INVALID_REQUEST, "id 必须是字符串、整数或 null。")
    if payload.get("jsonrpc") != JSONRPC:
        raise ProtocolError(INVALID_REQUEST, "缺少 jsonrpc 2.0 版本字段。", rpc_id)
    method = payload.get("method")
    if not isinstance(method, str) or method not in METHODS:
        raise ProtocolError(METHOD_NOT_FOUND, "不支持的方法。", rpc_id)
    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise ProtocolError(INVALID_PARAMS, "params 必须是对象。", rpc_id)
    return method, dict(params), rpc_id


@dataclass(frozen=True)
class IncomingMessage:
    message_id: str
    text: str
    context_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"messageId": self.message_id, "contextId": self.context_id, "chars": len(self.text)}


def parse_message(params: Mapping[str, Any], rpc_id: Any = None) -> IncomingMessage:
    """Validate a delegated message. Only text parts exist here, so nothing else is accepted."""
    raw = params.get("message")
    if not isinstance(raw, Mapping):
        raise ProtocolError(INVALID_PARAMS, "缺少 message 对象。", rpc_id)
    if raw.get("role") != "user":
        raise ProtocolError(INVALID_PARAMS, "委托消息的 role 必须是 user。", rpc_id)
    parts = raw.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
        raise ProtocolError(INVALID_PARAMS, "parts 必须是 1 到 4 个文本片段。", rpc_id)
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping) or part.get("kind") != "text":
            raise ProtocolError(INVALID_PARAMS, "仅支持 kind=text 的片段。", rpc_id)
        text = part.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError(INVALID_PARAMS, "文本片段不能为空。", rpc_id)
        if len(text) > MAX_TEXT_CHARS:
            raise ProtocolError(INVALID_PARAMS, f"单个文本片段不能超过 {MAX_TEXT_CHARS} 字。", rpc_id)
        texts.append(text)
    message_id = raw.get("messageId")
    if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
        raise ProtocolError(INVALID_PARAMS, "messageId 缺失或格式不合法。", rpc_id)
    context_id = raw.get("contextId")
    if context_id is not None and (not isinstance(context_id, str) or not CONTEXT_ID.fullmatch(context_id)):
        raise ProtocolError(INVALID_PARAMS, "contextId 格式不合法。", rpc_id)
    return IncomingMessage(message_id, "\n".join(texts), context_id)


def parse_task_id(params: Mapping[str, Any], rpc_id: Any = None) -> str:
    task_id = params.get("id")
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise ProtocolError(INVALID_PARAMS, "任务 id 缺失或格式不合法。", rpc_id)
    return task_id


def can_transition(current: str, target: str) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


@dataclass(frozen=True)
class Confirmation:
    """A human decision delivered over `message/send`, addressed to a paused task.

    The decision rides in `params.metadata` rather than in a new JSON-RPC method, because
    A2A already says a follow-up message inside the same context continues the task. Adding
    a `tasks/confirm` method would have been our invention, not the protocol's.
    """
    task_id: str
    decision: str  # "approve" | "decline"
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {"taskId": self.task_id, "decision": self.decision, "note": self.note}


DECISIONS = ("approve", "decline")
MAX_NOTE_CHARS = 500


def parse_confirmation(params: Mapping[str, Any], rpc_id: Any = None) -> Confirmation | None:
    """Return the confirmation carried by this send, or None when it carries none."""
    metadata = params.get("metadata")
    if metadata is None:
        return None
    if not isinstance(metadata, Mapping):
        raise ProtocolError(INVALID_PARAMS, "metadata 必须是对象。", rpc_id)
    raw = metadata.get("confirmation")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ProtocolError(INVALID_PARAMS, "confirmation 必须是对象。", rpc_id)
    task_id = raw.get("taskId")
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise ProtocolError(INVALID_PARAMS, "confirmation.taskId 缺失或格式不合法。", rpc_id)
    decision = raw.get("decision")
    if decision not in DECISIONS:
        raise ProtocolError(INVALID_PARAMS, "confirmation.decision 只能是 approve 或 decline。", rpc_id)
    note = raw.get("note") or ""
    if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS:
        raise ProtocolError(INVALID_PARAMS, f"confirmation.note 必须是不超过 {MAX_NOTE_CHARS} 字的字符串。", rpc_id)
    return Confirmation(task_id, str(decision), note)


MAX_SOURCES = 3
MAX_SOURCE_CHARS = 4000
MAX_REVIEW_CHARS = 12000
SOURCE_STATES = ("completed", "rejected", "failed", "input-required")


@dataclass(frozen=True)
class ReviewRequest:
    """Upstream artifacts handed to a review role.

    The review role is the second layer: it consumes what other roles already read. Sending
    the artifacts rather than the employee id is what makes that structural — a review that
    could re-read the backend would be a second opinion, not a review of the first one.
    """
    question: str
    sources: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {"question": self.question, "sources": [dict(s) for s in self.sources]}


def parse_review(params: Mapping[str, Any], rpc_id: Any = None) -> ReviewRequest | None:
    """Validate a `metadata.review` payload. Every field is bounded before it is stored.

    No model sees this payload, so it is not a prompt-injection surface; it is still bounded
    because an unbounded payload would be an unbounded row in the task store.
    """
    metadata = params.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get("review")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ProtocolError(INVALID_PARAMS, "review 必须是对象。", rpc_id)
    question = raw.get("question") or ""
    if not isinstance(question, str) or len(question) > MAX_TEXT_CHARS:
        raise ProtocolError(INVALID_PARAMS, f"review.question 不能超过 {MAX_TEXT_CHARS} 字。", rpc_id)
    sources = raw.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ProtocolError(INVALID_PARAMS, f"review.sources 必须是 1 到 {MAX_SOURCES} 项。", rpc_id)
    cleaned: list[dict[str, Any]] = []
    total = 0
    for source in sources:
        if not isinstance(source, Mapping):
            raise ProtocolError(INVALID_PARAMS, "review.sources 的每一项必须是对象。", rpc_id)
        role = source.get("role")
        if not isinstance(role, str) or not role or len(role) > 64:
            raise ProtocolError(INVALID_PARAMS, "review.sources[].role 必须是不超过 64 字的字符串。", rpc_id)
        state = source.get("state")
        if state not in SOURCE_STATES:
            raise ProtocolError(INVALID_PARAMS, "review.sources[].state 不在允许的取值内。", rpc_id)
        data = source.get("data") or {}
        if not isinstance(data, Mapping):
            raise ProtocolError(INVALID_PARAMS, "review.sources[].data 必须是对象。", rpc_id)
        encoded = json.dumps(dict(data), ensure_ascii=False)
        if len(encoded) > MAX_SOURCE_CHARS:
            raise ProtocolError(INVALID_PARAMS,
                                f"review.sources[].data 不能超过 {MAX_SOURCE_CHARS} 字。", rpc_id)
        total += len(encoded)
        cleaned.append({"role": role, "state": state, "data": dict(data)})
    if total > MAX_REVIEW_CHARS:
        raise ProtocolError(INVALID_PARAMS, f"review 总体积不能超过 {MAX_REVIEW_CHARS} 字。", rpc_id)
    return ReviewRequest(question, tuple(cleaned))


def task_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """Project a stored row into the wire shape. No storage columns leak to the peer."""
    result = json.loads(row["result_json"]) if row.get("result_json") else None
    status: dict[str, Any] = {"state": row["state"], "timestamp": now()}
    if row.get("status_message"):
        status["message"] = {"role": "agent", "parts": [{"kind": "text", "text": row["status_message"]}]}
    if row.get("error_code"):
        status["errorCode"] = row["error_code"]
    artifacts = []
    if result:
        artifact = {"artifactId": row["id"] + "-0", "name": "result",
                    "parts": [{"kind": "text", "text": result.get("text", "")}]}
        # The role's structured result rides along as artifact metadata. A coordinator needs
        # the read list to say what a delegation cost; recomputing it from prose is not possible.
        if isinstance(result.get("data"), Mapping):
            artifact["metadata"] = dict(result["data"])
        artifacts.append(artifact)
    # Task metadata is where A2A puts out-of-band execution detail. This is how a caller can
    # see how many attempts a task cost and which faults it survived without reading logs.
    metadata: dict[str, Any] = {"attempts": row.get("attempts") or 0,
                                "checkpoint": json.loads(row["checkpoint_json"])
                                if row.get("checkpoint_json") else None,
                                "faults": json.loads(row["fault_log_json"])
                                if row.get("fault_log_json") else []}
    if row.get("state") == "input-required":
        metadata["awaiting"] = "confirmation"
    return {"kind": "task", "id": row["id"], "contextId": row["context_id"],
            "status": status, "artifacts": artifacts, "metadata": metadata}
