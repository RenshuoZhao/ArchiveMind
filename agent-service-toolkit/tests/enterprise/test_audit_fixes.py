"""Tests covering container host allowlist, MCP jti anti-replay, streaming gateway resilience, and A2A Postgres store."""
from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from a2a.postgres_store import PostgresTaskStore
from a2a.store import open_task_store
from agents import workflow_tools
from agents.mcp_auth import (
    clear_replay_cache,
    issue_delegated_token,
    verify_delegated_token,
)
from core.gateway import (
    CircuitBreaker,
    RateLimiter,
    RedisBreakerBackend,
    ResilientChatModel,
    RetryPolicy,
)


def test_workflow_base_url_docker_allowlist(monkeypatch):
    monkeypatch.delenv("ARCHIVE_WORKFLOW_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", "http://java-backend:8081")
    with pytest.raises(ValueError, match="白名单|本机"):
        workflow_tools.workflow_base_url()

    monkeypatch.setenv("ARCHIVE_WORKFLOW_ALLOWED_HOSTS", "java-backend")
    assert workflow_tools.workflow_base_url() == "http://java-backend:8081"

    # SSRF targets remain blocked even with internal allowlist active
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", "http://169.254.169.254")
    with pytest.raises(ValueError):
        workflow_tools.workflow_base_url()


def test_mcp_delegation_token_anti_replay_and_strict_secret(monkeypatch):
    clear_replay_cache()
    monkeypatch.setenv("ARCHIVE_MCP_DELEGATION_SECRET", "anti-replay-secret")
    tok = issue_delegated_token("sess-hr-777", ttl_seconds=60, now=2_000.0)
    assert verify_delegated_token(tok, now=2_010.0, single_use=True) == "sess-hr-777"
    with pytest.raises(ValueError, match="DELEGATION_TOKEN_REPLAYED"):
        verify_delegated_token(tok, now=2_011.0, single_use=True)

    monkeypatch.delenv("ARCHIVE_MCP_DELEGATION_SECRET", raising=False)
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    monkeypatch.setenv("ARCHIVE_MCP_REQUIRE_SECRET", "true")
    with pytest.raises(ValueError, match="ARCHIVE_MCP_DELEGATION_SECRET_REQUIRED"):
        issue_delegated_token("sess-hr-777")


@pytest.mark.asyncio
async def test_gateway_astream_retries_and_shares_redis_circuit():
    class FlakyStreamPrimary:
        def __init__(self):
            self.calls = 0

        async def astream(self, _inp, config=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("transient stream blip")
            yield "ok-chunk-1"
            yield "ok-chunk-2"

    gw = ResilientChatModel(
        FlakyStreamPrimary(),
        None,
        breaker=CircuitBreaker(failure_threshold=2),
        rate_limiter=RateLimiter(max_concurrency=2, max_rpm=10),
        retry_policy=RetryPolicy(max_retries=1, base_delay_seconds=0.0, jitter_ratio=0.0),
    )
    chunks = [c async for c in gw.astream("hello")]
    assert chunks == ["ok-chunk-1", "ok-chunk-2"]
    assert gw.breaker.snapshot()["failures"] == 0

    # Mini RESP2 TCP server to verify multi-worker Redis shared circuit state
    store: dict[str, str] = {}
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def _serve():
        while not stop.is_set():
            srv.settimeout(0.2)
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                f = conn.makefile("rb")
                while True:
                    hdr = f.readline()
                    if not hdr:
                        break
                    n = int(hdr[1:])
                    parts = []
                    for _ in range(n):
                        sz = int(f.readline()[1:])
                        val = f.read(sz).decode()
                        f.read(2)
                        parts.append(val)
                    cmd = parts[0].upper()
                    if cmd == "INCR":
                        nxt = int(store.get(parts[1], "0")) + 1
                        store[parts[1]] = str(nxt)
                        conn.sendall(f":{nxt}\r\n".encode())
                    elif cmd == "EXPIRE":
                        conn.sendall(b":1\r\n")
                    elif cmd == "SET":
                        store[parts[1]] = parts[2]
                        conn.sendall(b"+OK\r\n")
                    elif cmd == "GET":
                        v = store.get(parts[1])
                        if v is None:
                            conn.sendall(b"$-1\r\n")
                        else:
                            b = v.encode()
                            conn.sendall(f"${len(b)}\r\n".encode() + b + b"\r\n")
                    elif cmd == "DEL":
                        for k in parts[1:]:
                            store.pop(k, None)
                        conn.sendall(b":1\r\n")
                    else:
                        conn.sendall(b"+OK\r\n")

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        b1 = CircuitBreaker(failure_threshold=2, cooldown_seconds=30.0, shared_backend=RedisBreakerBackend(f"redis://127.0.0.1:{port}/0"))
        b2 = CircuitBreaker(failure_threshold=2, cooldown_seconds=30.0, shared_backend=RedisBreakerBackend(f"redis://127.0.0.1:{port}/0"))
        assert b1.record_failure() is False
        assert b2.record_failure() is True
        assert b1.is_open() is True
        b2.record_success()
        assert b2.is_open() is False
    finally:
        stop.set()
        srv.close()
        t.join(timeout=1.0)


def test_a2a_postgres_task_store_and_factory(monkeypatch, tmp_path):
    import a2a.postgres_store as a2a_pg

    executed: list[str] = []

    class FakeCursor:
        def __init__(self, row=None):
            self._row = row

        def fetchone(self):
            return self._row

        def fetchall(self):
            return [self._row] if self._row else []

    class FakeConn:
        closed = False
        broken = False

        @contextmanager
        def transaction(self):
            yield self

        def execute(self, sql: str, params=None):
            executed.append(sql)
            if "INSERT INTO a2a_task" in sql:
                return FakeCursor({"id": "a2a-1", "role": "archive-query", "state": "submitted"})
            if "FOR UPDATE SKIP LOCKED" in sql:
                return FakeCursor({"id": "a2a-1"})
            if "UPDATE a2a_task SET state='working'" in sql:
                return FakeCursor({"id": "a2a-1", "state": "working", "lease_owner": "w1"})
            if "INSERT INTO a2a_confirmation" in sql:
                return FakeCursor({"task_id": "a2a-1", "message_id": "m2", "decision": "approve", "note": ""})
            if "INSERT INTO a2a_effect" in sql:
                return FakeCursor({"task_id": "a2a-1", "step": "submit", "idempotency_key": "k1", "state": "pending"})
            return FakeCursor()

        def close(self):
            self.closed = True

    monkeypatch.setattr(a2a_pg.psycopg, "connect", lambda *_a, **_kw: FakeConn())
    monkeypatch.setenv("A2A_STORE_DSN", "postgresql://u:p@127.0.0.1:5432/a2a")
    store = open_task_store(tmp_path / "a2a.db")
    assert isinstance(store, PostgresTaskStore)
    assert store.path == tmp_path / "a2a.db"
    created = store.create(role="archive-query", message_id="m1", context_id="c1", text="hi")
    assert created["id"] == "a2a-1"
    claimed = store.claim("w1")
    assert claimed["state"] == "working"
    assert any("FOR UPDATE SKIP LOCKED" in sql for sql in executed)
    _, status = store.confirm("a2a-1", "m2", "approve", "")
    assert status == "recorded"
    eff = store.effect_begin("a2a-1", "submit", "k1")
    assert eff["state"] == "pending"
    store.close()


def test_dockerfiles_have_no_missing_copy_targets():
    root = Path(__file__).resolve().parents[2]
    df = (root / "docker" / "Dockerfile.service").read_text(encoding="utf-8")
    assert "COPY skills/" not in df
