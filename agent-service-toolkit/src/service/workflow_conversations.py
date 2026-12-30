"""Bounded, session-bound clarification threads (in-memory default + Redis distributed store)."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import socket
import threading
import time
from urllib.parse import urlparse
from uuid import uuid4


class ThreadNotFound(Exception): pass
class ThreadBusy(Exception): pass
class ThreadCapacity(Exception): pass


@dataclass
class ThreadState:
    owner: bytes
    updated: float
    pending: str | None = None
    questions: list[str] = field(default_factory=list)
    confirmed_employee_id: int | None = None
    busy: bool = False


class ConversationStore:
    def __init__(self, *, ttl_seconds=900, capacity=256, clock=time.monotonic):
        self.ttl = ttl_seconds
        self.capacity = capacity
        self.clock = clock
        self._threads: dict[str, ThreadState] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _owner(username: str, session: str) -> bytes:
        return hashlib.sha256((username + '\0' + session).encode('utf-8')).digest()

    def _prune(self, now: float):
        for key, state in list(self._threads.items()):
            if not state.busy and now - state.updated >= self.ttl:
                del self._threads[key]

    def _lookup(self, thread_id: str, owner: bytes) -> ThreadState:
        state = self._threads.get(thread_id)
        if state is None or not hmac.compare_digest(state.owner, owner):
            raise ThreadNotFound()
        return state

    def begin(self, username: str, session: str, thread_id: str | None):
        now = self.clock()
        owner = self._owner(username, session)
        with self._lock:
            self._prune(now)
            if thread_id is None:
                if len(self._threads) >= self.capacity: raise ThreadCapacity()
                thread_id = str(uuid4())
                self._threads[thread_id] = ThreadState(owner=owner, updated=now)
            state = self._lookup(thread_id, owner)
            if state.busy: raise ThreadBusy()
            state.busy = True
            return thread_id, state.pending

    def confirmed_employee_id(self, username: str, session: str, thread_id: str):
        owner = self._owner(username, session)
        with self._lock:
            state = self._lookup(thread_id, owner)
            return state.confirmed_employee_id

    def finish(self, thread_id: str, username: str, session: str, question: str,
               pending: str | None, *, success: bool,
               confirmed_employee_id: int | None = None):
        owner = self._owner(username, session)
        with self._lock:
            state = self._lookup(thread_id, owner)
            if not success and not state.questions and state.pending is None:
                del self._threads[thread_id]
                return
            if success:
                state.questions = (state.questions + [question])[-10:]
                state.pending = pending
                state.confirmed_employee_id = (
                    int(confirmed_employee_id)
                    if type(confirmed_employee_id) is int
                    and 0 < confirmed_employee_id <= 9223372036854775807
                    else None)
                state.updated = self.clock()
            state.busy = False

    def history(self, username: str, session: str, thread_id: str):
        owner = self._owner(username, session)
        with self._lock:
            now = self.clock()
            self._prune(now)
            state = self._lookup(thread_id, owner)
            if state.busy: raise ThreadBusy()
            state.updated = now
            return list(state.questions), state.pending is not None

    def delete(self, username: str, session: str, thread_id: str):
        owner = self._owner(username, session)
        with self._lock:
            self._prune(self.clock())
            state = self._lookup(thread_id, owner)
            if state.busy: raise ThreadBusy()
            del self._threads[thread_id]


class _RespError(RuntimeError):
    pass


class _RespClient:
    """Minimal zero-dependency RESP2 TCP client for Redis distributed locks and state."""

    def __init__(self, url: str, timeout: float = 3.0):
        parsed = urlparse(url)
        if parsed.scheme not in ("redis", "rediss") or not parsed.hostname:
            raise ValueError(f"Unsupported REDIS_URL scheme: {parsed.scheme}")
        self.host = parsed.hostname
        self.port = parsed.port or 6379
        self.password = parsed.password
        self.db = int(parsed.path.lstrip("/") or 0)
        self.timeout = timeout
        self._lock = threading.Lock()

    @staticmethod
    def _encode_cmd(*args: str | int) -> bytes:
        parts = [f"*{len(args)}\r\n".encode("utf-8")]
        for arg in args:
            raw = str(arg).encode("utf-8")
            parts.append(f"${len(raw)}\r\n".encode("utf-8"))
            parts.append(raw + b"\r\n")
        return b"".join(parts)

    @staticmethod
    def _readline(fp) -> bytes:
        line = fp.readline()
        if not line:
            raise _RespError("Unexpected EOF from Redis")
        return line[:-2] if line.endswith(b"\r\n") else line.rstrip(b"\n")

    @classmethod
    def _read_resp(cls, fp):
        prefix = fp.read(1)
        if not prefix:
            raise _RespError("Unexpected EOF from Redis")
        if prefix == b"+":
            return cls._readline(fp).decode("utf-8", "replace")
        if prefix == b"-":
            raise _RespError(cls._readline(fp).decode("utf-8", "replace"))
        if prefix == b":":
            return int(cls._readline(fp))
        if prefix == b"$":
            length = int(cls._readline(fp))
            if length == -1:
                return None
            data = fp.read(length)
            fp.read(2)  # CRLF
            return data.decode("utf-8", "replace")
        if prefix == b"*":
            count = int(cls._readline(fp))
            if count == -1:
                return None
            return [cls._read_resp(fp) for _ in range(count)]
        raise _RespError(f"Unknown RESP prefix: {prefix!r}")

    def execute(self, *args: str | int):
        with self._lock:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                fp = sock.makefile("rb")
                if self.password:
                    sock.sendall(self._encode_cmd("AUTH", self.password))
                    self._read_resp(fp)
                if self.db:
                    sock.sendall(self._encode_cmd("SELECT", self.db))
                    self._read_resp(fp)
                sock.sendall(self._encode_cmd(*args))
                return self._read_resp(fp)


_LUA_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class RedisConversationStore:
    """Multi-instance distributed conversation store backed by Redis + atomic lock."""

    def __init__(self, redis_url: str, *, ttl_seconds: int = 900,
                 lock_ttl_ms: int = 180_000, prefix: str = "archivemind:conv"):
        self.client = _RespClient(redis_url)
        self.ttl = int(ttl_seconds)
        self.lock_ttl_ms = int(lock_ttl_ms)
        self.prefix = prefix
        self._tokens: dict[str, str] = {}
        self._local_lock = threading.Lock()

    @staticmethod
    def _owner_hex(username: str, session: str) -> str:
        return hashlib.sha256((username + '\0' + session).encode('utf-8')).hexdigest()

    def _data_key(self, thread_id: str) -> str:
        return f"{self.prefix}:thread:{thread_id}"

    def _lock_key(self, thread_id: str) -> str:
        return f"{self.prefix}:lock:{thread_id}"

    def _load(self, thread_id: str, owner_hex: str) -> dict:
        raw = self.client.execute("GET", self._data_key(thread_id))
        if raw is None:
            raise ThreadNotFound()
        data = json.loads(raw)
        if not hmac.compare_digest(str(data.get("owner", "")), owner_hex):
            raise ThreadNotFound()
        return data

    def _save(self, thread_id: str, data: dict):
        self.client.execute(
            "SET", self._data_key(thread_id),
            json.dumps(data, ensure_ascii=False), "EX", self.ttl,
        )

    def begin(self, username: str, session: str, thread_id: str | None):
        owner_hex = self._owner_hex(username, session)
        now = time.time()
        created = False
        if thread_id is None:
            thread_id = str(uuid4())
            created = True
            self._save(thread_id, {
                "owner": owner_hex, "updated": now, "pending": None,
                "questions": [], "confirmed_employee_id": None,
            })
        data = self._load(thread_id, owner_hex)
        token = str(uuid4())
        acquired = self.client.execute(
            "SET", self._lock_key(thread_id), token, "NX", "PX", self.lock_ttl_ms
        )
        if acquired != "OK":
            if created:
                self.client.execute("DEL", self._data_key(thread_id))
            raise ThreadBusy()
        with self._local_lock:
            self._tokens[thread_id] = token
        return thread_id, data.get("pending")

    def confirmed_employee_id(self, username: str, session: str, thread_id: str):
        data = self._load(thread_id, self._owner_hex(username, session))
        return data.get("confirmed_employee_id")

    def finish(self, thread_id: str, username: str, session: str, question: str,
               pending: str | None, *, success: bool,
               confirmed_employee_id: int | None = None):
        owner_hex = self._owner_hex(username, session)
        with self._local_lock:
            token = self._tokens.pop(thread_id, None)
        try:
            data = self._load(thread_id, owner_hex)
            if not success and not data.get("questions") and data.get("pending") is None:
                self.client.execute("DEL", self._data_key(thread_id))
                return
            if success:
                data["questions"] = (list(data.get("questions") or []) + [question])[-10:]
                data["pending"] = pending
                data["confirmed_employee_id"] = (
                    int(confirmed_employee_id)
                    if type(confirmed_employee_id) is int
                    and 0 < confirmed_employee_id <= 9223372036854775807
                    else None
                )
                data["updated"] = time.time()
                self._save(thread_id, data)
        finally:
            if token:
                self.client.execute("EVAL", _LUA_RELEASE_LOCK, 1, self._lock_key(thread_id), token)

    def history(self, username: str, session: str, thread_id: str):
        owner_hex = self._owner_hex(username, session)
        if self.client.execute("GET", self._lock_key(thread_id)) is not None:
            raise ThreadBusy()
        data = self._load(thread_id, owner_hex)
        data["updated"] = time.time()
        self._save(thread_id, data)
        return list(data.get("questions") or []), data.get("pending") is not None

    def delete(self, username: str, session: str, thread_id: str):
        owner_hex = self._owner_hex(username, session)
        self._load(thread_id, owner_hex)
        if self.client.execute("GET", self._lock_key(thread_id)) is not None:
            raise ThreadBusy()
        self.client.execute("DEL", self._data_key(thread_id))


def build_conversation_store(*, ttl_seconds: int = 900, capacity: int = 256):
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        return RedisConversationStore(redis_url, ttl_seconds=ttl_seconds)
    return ConversationStore(ttl_seconds=ttl_seconds, capacity=capacity)
