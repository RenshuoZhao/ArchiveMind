"""Tests for production upgrades: Redis sessions, Postgres routing, async tool pool,
sandboxed PDF extraction, Model Gateway circuit breaker, and A2A message/stream.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# 1. RedisConversationStore (with real TCP RESP2 mini-server)
# ---------------------------------------------------------------------------

def _start_mini_redis():
    data: dict[str, tuple[str, float | None]] = {}
    lock = threading.Lock()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def read_line(fp):
        line = fp.readline()
        if not line:
            return None
        return line[:-2] if line.endswith(b"\r\n") else line.rstrip(b"\n")

    def read_cmd(fp):
        head = read_line(fp)
        if head is None or not head.startswith(b"*"):
            return None
        n = int(head[1:])
        parts = []
        for _ in range(n):
            sz_line = read_line(fp)
            sz = int(sz_line[1:])
            payload = fp.read(sz)
            fp.read(2)
            parts.append(payload.decode("utf-8"))
        return parts

    def handle(conn):
        with conn:
            fp = conn.makefile("rb")
            while not stop.is_set():
                cmd = read_cmd(fp)
                if not cmd:
                    break
                op = cmd[0].upper()
                now = time.monotonic()
                with lock:
                    for k in list(data):
                        exp = data[k][1]
                        if exp is not None and now >= exp:
                            del data[k]
                    if op == "GET":
                        val = data.get(cmd[1])
                        if val is None:
                            conn.sendall(b"$-1\r\n")
                        else:
                            b = val[0].encode("utf-8")
                            conn.sendall(f"${len(b)}\r\n".encode() + b + b"\r\n")
                    elif op == "SET":
                        key, val = cmd[1], cmd[2]
                        nx = "NX" in [c.upper() for c in cmd[3:]]
                        exp = None
                        for i, tok in enumerate(cmd[3:], start=3):
                            if tok.upper() == "EX":
                                exp = now + float(cmd[i + 1])
                            elif tok.upper() == "PX":
                                exp = now + float(cmd[i + 1]) / 1000.0
                        if nx and key in data:
                            conn.sendall(b"$-1\r\n")
                        else:
                            data[key] = (val, exp)
                            conn.sendall(b"+OK\r\n")
                    elif op == "DEL":
                        removed = 1 if data.pop(cmd[1], None) is not None else 0
                        conn.sendall(f":{removed}\r\n".encode())
                    elif op == "EVAL":
                        # Handles our CAS lock-release Lua script
                        key, token = cmd[3], cmd[4]
                        cur = data.get(key)
                        if cur and cur[0] == token:
                            del data[key]
                            conn.sendall(b":1\r\n")
                        else:
                            conn.sendall(b":0\r\n")
                    else:
                        conn.sendall(b"-ERR unknown\r\n")

    def accept_loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    t = threading.Thread(target=accept_loop, daemon=True)
    t.start()
    return f"redis://127.0.0.1:{port}/0", stop, srv


def test_redis_conversation_store_distributed_lock_and_isolation():
    from service.workflow_conversations import RedisConversationStore, ThreadBusy, ThreadNotFound

    url, stop, srv = _start_mini_redis()
    try:
        node_a = RedisConversationStore(url)
        node_b = RedisConversationStore(url)
        tid, pending = node_a.begin("hr_user", "sess_1", None)
        assert pending is None

        # Second replica sees distributed busy lock
        with pytest.raises(ThreadBusy):
            node_b.begin("hr_user", "sess_1", tid)

        # Different session cannot hijack the thread
        with pytest.raises(ThreadNotFound):
            node_b.begin("hr_user", "sess_other", tid)

        node_a.finish(tid, "hr_user", "sess_1", "问1030", None, success=True, confirmed_employee_id=1030)
        assert node_b.confirmed_employee_id("hr_user", "sess_1", tid) == 1030
        qs, has_pending = node_b.history("hr_user", "sess_1", tid)
        assert qs == ["问1030"]
        assert has_pending is False
        node_b.delete("hr_user", "sess_1", tid)
        with pytest.raises(ThreadNotFound):
            node_a.history("hr_user", "sess_1", tid)
    finally:
        stop.set()
        srv.close()


# ---------------------------------------------------------------------------
# 2. PostgresLedger routing
# ---------------------------------------------------------------------------

def test_open_ledger_routes_to_postgres_when_dsn_set(monkeypatch):
    from enterprise_agents import postgres_store, store

    called = {}

    class FakePg:
        def __init__(self, dsn):
            called["dsn"] = dsn

    monkeypatch.setattr(postgres_store, "PostgresLedger", FakePg)
    monkeypatch.setenv("ENTERPRISE_LEDGER_DSN", "postgresql://user:pass@localhost:5432/db")
    res = store.open_ledger()
    assert isinstance(res, FakePg)
    assert called["dsn"].startswith("postgresql://")


# ---------------------------------------------------------------------------
# 3. Async httpx pool in workflow_tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_workflow_tools_use_async_pool_when_awaited(monkeypatch):
    from agents import workflow_tools

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps({"id": 1030, "name": "林舟"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", f"http://127.0.0.1:{server.server_port}")
    tok = workflow_tools.workflow_session.set("sess_pool")
    try:
        out = await asyncio.gather(
            workflow_tools.workflow_employee.ainvoke({"employee_id": 1030}),
            workflow_tools.workflow_employee.ainvoke({"employee_id": 1030}),
        )
        assert all(json.loads(item)["status"] == "ok" for item in out)
    finally:
        workflow_tools.workflow_session.reset(tok)
        server.shutdown()


# ---------------------------------------------------------------------------
# 4. Sandboxed PDF extraction + workbench endpoint
# ---------------------------------------------------------------------------

def _minimal_pdf_bytes(text: str) -> bytes:
    # Build a valid single-page PDF with Helvetica text via pure ASCII PDF operators
    safe = text.replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode() + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


def test_sandboxed_pdf_extract_and_workbench_gate(monkeypatch):
    from enterprise_agents.pdf_extract import parse_pdf_sandboxed
    from enterprise_agents.store import LedgerError
    from service import service
    from service.service import app

    pdf_bytes = _minimal_pdf_bytes("Employee 1030 transfer notice effective 2026-06-01")
    parsed = parse_pdf_sandboxed(pdf_bytes)
    assert parsed["pages"] == 1
    assert "Employee 1030 transfer notice" in parsed["text"]

    with pytest.raises(LedgerError) as bad:
        parse_pdf_sandboxed(b"not a pdf")
    assert bad.value.code == "PDF_MAGIC_INVALID"

    async def fake_verify_emp(_request):
        return ("s1", "emp", "EMPLOYEE", 1030)

    async def fake_verify_hr(_request):
        return ("s2", "hr", "HR", None)

    client = TestClient(app)
    monkeypatch.setattr(service, "_verify_workflow_session", fake_verify_emp)
    assert client.post("/workbench/agent/parse-pdf", content=pdf_bytes).status_code == 403

    monkeypatch.setattr(service, "_verify_workflow_session", fake_verify_hr)
    resp = client.post("/workbench/agent/parse-pdf", content=pdf_bytes)
    assert resp.status_code == 200
    assert "Employee 1030" in resp.json()["text"]


# ---------------------------------------------------------------------------
# 5. Model Gateway circuit breaker & fallback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_model_gateway_circuit_breaker_and_fallback():
    from core.gateway import CircuitBreaker, ResilientChatModel

    class FlakyPrimary:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, inp, config=None, **kwargs):
            self.calls += 1
            raise TimeoutError("upstream timeout")

    class HealthyFallback:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, inp, config=None, **kwargs):
            self.calls += 1
            return "fallback-ok"

    now = [100.0]
    primary = FlakyPrimary()
    fallback = HealthyFallback()
    breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=10.0, clock=lambda: now[0])
    gw = ResilientChatModel(primary, fallback, breaker=breaker)

    # 1st & 2nd failures trip circuit breaker
    assert await gw.ainvoke("hi") == "fallback-ok"
    assert await gw.ainvoke("hi") == "fallback-ok"
    assert primary.calls == 2
    assert breaker.is_open() is True

    # 3rd call skips primary completely while circuit is open
    assert await gw.ainvoke("hi") == "fallback-ok"
    assert primary.calls == 2
    assert fallback.calls == 3

    # After cooldown expires, primary is probed again
    now[0] += 11.0
    assert breaker.is_open() is False
    assert await gw.ainvoke("hi") == "fallback-ok"
    assert primary.calls == 3


# ---------------------------------------------------------------------------
# 6. A2A message/stream SSE endpoint
# ---------------------------------------------------------------------------

def test_a2a_message_stream_emits_sse_until_terminal(tmp_path):
    from a2a import roles, server, store as a2a_store

    class StubReader:
        async def get(self, path):
            if path == "/api/me":
                return {"username": "hr", "role": "HR"}
            return []

    task_store = a2a_store.TaskStore(tmp_path / "a2a-stream.sqlite3")
    app = server.create_app(
        roles.ArchiveRole(),
        store=task_store,
        url="http://127.0.0.1:9001",
        reader_factory=lambda _sess: StubReader(),
        recover_on_start=False,
    )
    client = TestClient(app)
    with client.stream(
        "POST",
        "/",
        headers={"X-Archive-Session": "sess-stream-a2a"},
        json={
            "jsonrpc": "2.0",
            "id": "rpc-stream-1",
            "method": "message/stream",
            "params": {
                "message": {
                    "messageId": "msg-stream-0001",
                    "role": "user",
                    "parts": [{"kind": "text", "text": "查询员工 1030 的任职历史"}],
                }
            },
        },
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        raw = "".join(resp.iter_text())

    frames = [json.loads(line[5:].strip()) for line in raw.splitlines() if line.startswith("data:")]
    assert len(frames) >= 1
    assert frames[-1]["result"]["status"]["state"] == "completed"
