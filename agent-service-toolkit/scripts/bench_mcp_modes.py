"""Real localhost benchmark comparing per-session stdio MCP vs persistent Streamable HTTP MCP.

Spawns real OS subprocesses over loopback TCP/stdio:
1. Local stub business HTTP server returning deterministic employee records.
2. Persistent `archive_mcp_server.py --transport streamable-http` subprocess.
3. Measures cold-start + tool invocation latency for `stdio` (5 sessions) vs
   persistent `Streamable HTTP` with HMAC token delegation (20 sequential + 10 concurrent sessions).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("USE_FAKE_MODEL", "true")
os.environ.setdefault("ARCHIVE_MCP_DELEGATION_SECRET", "bench-delegation-secret-key")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


class _StubBackendHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        payload = {
            "id": 1001,
            "name": "林舟",
            "sessionSeen": cookie,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def _wait_for_port(host: str, port: int, timeout: float = 15.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            await asyncio.sleep(0.1)
    raise TimeoutError(f"server on {host}:{port} did not start within {timeout}s")


async def run_benchmark() -> dict:
    backend = ThreadingHTTPServer(("127.0.0.1", 0), _StubBackendHandler)
    backend_port = backend.server_port
    backend_thread = Thread(target=backend.serve_forever, daemon=True)
    backend_thread.start()

    mcp_port = _free_port()
    os.environ["PERSONNEL_WORKFLOW_URL"] = f"http://127.0.0.1:{backend_port}"
    os.environ["ARCHIVE_MCP_URL"] = f"http://127.0.0.1:{mcp_port}/mcp"

    from agents.archive_mcp_client import request_mcp_tools

    mcp_env = os.environ.copy()
    mcp_env["PYTHONPATH"] = str(SRC)
    mcp_proc = subprocess.Popen(
        [
            sys.executable,
            str(SRC / "archive_mcp_server.py"),
            "--transport",
            "streamable-http",
            "--host",
            "127.0.0.1",
            "--port",
            str(mcp_port),
        ],
        env=mcp_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        t_srv0 = time.perf_counter()
        await _wait_for_port("127.0.0.1", mcp_port, timeout=45.0)
        http_server_startup_s = round(time.perf_counter() - t_srv0, 2)

        # 1. Measure stdio mode (3 sequential per-session subprocesses)
        stdio_setup_ms: list[float] = []
        stdio_call_ms: list[float] = []
        stdio_total_ms: list[float] = []
        os.environ["ARCHIVE_WORKFLOW_TRANSPORT"] = "mcp"
        os.environ["ARCHIVE_MCP_MODE"] = "stdio"

        for i in range(3):
            t0 = time.perf_counter()
            async with request_mcp_tools(f"sess-stdio-{i}") as tools:
                t_init = time.perf_counter()
                get_emp = next(t for t in tools if t.name == "workflow_employee")
                out = json.loads(await get_emp.ainvoke({"employee_id": 1001}))
                t_done = time.perf_counter()
                assert out["status"] == "ok" and f"sess-stdio-{i}" in out["data"]["sessionSeen"]
            stdio_setup_ms.append((t_init - t0) * 1000.0)
            stdio_call_ms.append((t_done - t_init) * 1000.0)
            stdio_total_ms.append((t_done - t0) * 1000.0)

        # 2. Measure persistent Streamable HTTP mode (20 sequential sessions)
        http_setup_ms: list[float] = []
        http_call_ms: list[float] = []
        http_total_ms: list[float] = []
        os.environ["ARCHIVE_WORKFLOW_TRANSPORT"] = "mcp_http"
        os.environ["ARCHIVE_MCP_MODE"] = "http"

        # One warmup request so shared connection pool TCP handshake is warmed separately
        async with request_mcp_tools("sess-http-warmup") as tools:
            get_emp = next(t for t in tools if t.name == "workflow_employee")
            await get_emp.ainvoke({"employee_id": 1001})

        for i in range(20):
            t0 = time.perf_counter()
            async with request_mcp_tools(f"sess-http-{i}") as tools:
                t_init = time.perf_counter()
                get_emp = next(t for t in tools if t.name == "workflow_employee")
                out = json.loads(await get_emp.ainvoke({"employee_id": 1001}))
                t_done = time.perf_counter()
                assert out["status"] == "ok" and f"sess-http-{i}" in out["data"]["sessionSeen"]
            http_setup_ms.append((t_init - t0) * 1000.0)
            http_call_ms.append((t_done - t_init) * 1000.0)
            http_total_ms.append((t_done - t0) * 1000.0)

        # 3. Concurrent Streamable HTTP sessions (10 concurrent distinct users)
        async def _conc_one(idx: int) -> float:
            t0 = time.perf_counter()
            async with request_mcp_tools(f"sess-conc-{idx}") as tools:
                get_emp = next(t for t in tools if t.name == "workflow_employee")
                out = json.loads(await get_emp.ainvoke({"employee_id": 1001}))
                assert out["status"] == "ok" and f"sess-conc-{idx}" in out["data"]["sessionSeen"]
            return (time.perf_counter() - t0) * 1000.0

        conc_wall_t0 = time.perf_counter()
        conc_ms = list(await asyncio.gather(*(_conc_one(i) for i in range(10))))
        conc_wall_s = time.perf_counter() - conc_wall_t0

        p50_stdio = _pct(stdio_total_ms, 50)
        p50_http = _pct(http_total_ms, 50)
        return {
            "stdio_per_session": {
                "sessions": len(stdio_total_ms),
                "cold_first_ms": round(stdio_total_ms[0], 2),
                "setup_p50_ms": _pct(stdio_setup_ms, 50),
                "call_p50_ms": _pct(stdio_call_ms, 50),
                "total_p50_ms": p50_stdio,
                "total_p95_ms": _pct(stdio_total_ms, 95),
            },
            "streamable_http_persistent": {
                "server_cold_boot_once_s": http_server_startup_s,
                "sessions": len(http_total_ms),
                "setup_p50_ms": _pct(http_setup_ms, 50),
                "call_p50_ms": _pct(http_call_ms, 50),
                "total_p50_ms": p50_http,
                "total_p95_ms": _pct(http_total_ms, 95),
                "p50_speedup_x": round(p50_stdio / p50_http, 1) if p50_http > 0 else 0.0,
            },
            "streamable_http_concurrent_10": {
                "sessions": 10,
                "ok": len(conc_ms),
                "wall_seconds": round(conc_wall_s, 3),
                "session_qps": round(10 / conc_wall_s, 1) if conc_wall_s > 0 else 0.0,
                "p50_ms": _pct(conc_ms, 50),
                "p95_ms": _pct(conc_ms, 95),
            },
        }
    finally:
        mcp_proc.terminate()
        try:
            mcp_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mcp_proc.kill()
        backend.shutdown()
        backend.server_close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_benchmark()), ensure_ascii=False, indent=2))
