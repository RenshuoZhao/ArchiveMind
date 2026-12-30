"""Local runtime concurrency, SQLite ledger contention, and SSE overhead benchmark.

Measures pure system/runtime overhead (FastAPI + LangGraph + SQLite Ledger + SSE)
without external LLM network variance, using isolated in-process fake/stub dependencies.
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("USE_FAKE_MODEL", "true")
os.environ.setdefault("DEFAULT_MODEL", "fake")
os.environ.setdefault("ARCHIVE_WORKFLOW_TRANSPORT", "direct")

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import httpx
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from enterprise_agents.contracts import TaskInput
from enterprise_agents.engine import Engine
from enterprise_agents.store import Ledger, LedgerError
from service import service
from service.service import app


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


async def bench_sse_concurrency(concurrency: int, total_requests: int) -> dict:
    async def fake_verify(_request):
        return ("sess-bench", "bench_hr", "HR", 1001)

    class BenchGraph:
        async def astream(self, _input, _config, stream_mode=None):
            call_msg = AIMessage(
                content="",
                tool_calls=[{"id": "tc_1", "name": "workflow_employee", "args": {"employee_id": 1001}}],
            )
            yield ("updates", {"model": {"messages": [call_msg]}})
            tool_msg = ToolMessage(
                content='{"status":"ok","data":{"id":1001}}',
                tool_call_id="tc_1",
                name="workflow_employee",
            )
            yield ("updates", {"tools": {"messages": [tool_msg]}})
            yield ("messages", (AIMessageChunk(content="员工 1001 当前任职正常。"), {"langgraph_node": "model"}))
            yield ("updates", {"model": {"messages": [AIMessage(content="员工 1001 当前任职正常。")]}})

    orig_verify = service._verify_workflow_session
    orig_graph = service.secure_workflow_graph
    service._verify_workflow_session = fake_verify
    service.secure_workflow_graph = BenchGraph()

    latencies_ms: list[float] = []
    ok_count = 0
    err_count = 0
    sem = asyncio.Semaphore(concurrency)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async def one(i: int):
                nonlocal ok_count, err_count
                async with sem:
                    t0 = time.perf_counter()
                    try:
                        async with client.stream(
                            "POST",
                            "/workbench/agent/conversation-stream",
                            json={"message": f"查询员工编号 1001 第{i}次", "include_trace": True},
                        ) as resp:
                            body = await resp.aread()
                            dt = (time.perf_counter() - t0) * 1000.0
                            if resp.status_code == 200 and b"event: done" in body:
                                ok_count += 1
                                latencies_ms.append(dt)
                            else:
                                err_count += 1
                    except Exception:
                        err_count += 1

            wall_t0 = time.perf_counter()
            await asyncio.gather(*(one(i) for i in range(total_requests)))
            wall_s = time.perf_counter() - wall_t0
    finally:
        service._verify_workflow_session = orig_verify
        service.secure_workflow_graph = orig_graph

    return {
        "concurrency": concurrency,
        "total_requests": total_requests,
        "ok": ok_count,
        "errors": err_count,
        "wall_seconds": round(wall_s, 3),
        "qps": round(ok_count / wall_s, 1) if wall_s > 0 else 0.0,
        "p50_ms": pct(latencies_ms, 50),
        "p95_ms": pct(latencies_ms, 95),
        "max_ms": round(max(latencies_ms), 2) if latencies_ms else 0.0,
    }


async def bench_sqlite_ledger_contention(num_owners: int, tasks_per_owner: int) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "bench-ledger.sqlite3"
        store = Ledger(db_path)

        class StubModel:
            async def ainvoke(self, messages, config):
                await asyncio.sleep(0.005)
                payload = json.loads(messages[-1].content)
                sid = payload["sources"][0]["id"] if payload.get("sources") else "POL-001"
                quote = payload["sources"][0]["content"][:15] if payload.get("sources") else "制度"
                return AIMessage(
                    content=json.dumps({
                        "summary": "材料核验完成。",
                        "observations": ["已核对员工编号。"],
                        "uncertainties": [],
                        "citations": [{"source_id": sid, "quote": quote}],
                        "suggested_next_steps": ["进入人工复核"],
                    }, ensure_ascii=False)
                )

        async def stub_backend(path: str):
            if path == "/api/me":
                return {"username": "bench", "role": "HR"}
            if "/review-report" in path:
                return {"taskVersion": 1, "readiness": "REVIEWABLE", "findings": [], "employee": {"id": 1001, "name": "林舟"}}
            if "/api/material-tasks/" in path:
                return {"id": "11111111-1111-1111-1111-111111111111", "version": 1, "state": "READY",
                        "title": "调岗通知", "content": "林舟自研发部调岗至产品部。",
                        "draft": {"employeeId": 1001, "sourceDepartmentId": 1001, "targetDepartmentId": 1002, "effectiveDate": "2026-06-01"}}
            return {}

        # Override authorize inside engine temporarily to match owner dynamically
        import enterprise_agents.engine as eng_mod
        orig_auth = eng_mod.authorize

        async def bench_auth(task, expected_owner, get, *, required_roles=None):
            return ("HR", {"material_version": 1, "report_readiness": "REVIEWABLE"})

        eng_mod.authorize = bench_auth

        completed = 0
        busy_or_sqlite_err = 0
        capacity_rejected = 0
        error_details: dict[str, int] = {}
        latencies_ms: list[float] = []

        try:
            async def run_owner(o_idx: int):
                nonlocal completed, busy_or_sqlite_err, capacity_rejected
                owner = f"hr_{o_idx}"
                created = []
                for t_idx in range(tasks_per_owner):
                    inp = TaskInput(
                        business="material_review",
                        request_key=f"bench-{o_idx}-{t_idx}-0001",
                        material_id="11111111-1111-1111-1111-111111111111",
                        as_of="2025-04-01",
                    )
                    created.append(store.create(owner, inp))

                async def exec_one(row):
                    nonlocal completed, busy_or_sqlite_err, capacity_rejected
                    t0 = time.perf_counter()
                    try:
                        res = await Engine(store, StubModel()).run(row["id"], owner, "HR", 0, stub_backend)
                        if res["state"] in ("COMPLETED", "BLOCKED"):
                            completed += 1
                            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    except LedgerError as exc:
                        if exc.code == "OWNER_CAPACITY_REACHED":
                            capacity_rejected += 1
                        else:
                            busy_or_sqlite_err += 1
                            key = f"LedgerError:{exc.code}"
                            error_details[key] = error_details.get(key, 0) + 1
                    except Exception as exc:
                        busy_or_sqlite_err += 1
                        key = f"{type(exc).__name__}:{exc}"
                        error_details[key] = error_details.get(key, 0) + 1

                await asyncio.gather(*(exec_one(r) for r in created))

            t0 = time.perf_counter()
            await asyncio.gather(*(run_owner(i) for i in range(num_owners)))
            wall_s = time.perf_counter() - t0
        finally:
            eng_mod.authorize = orig_auth

        # Also test idempotency under 20 concurrent create calls with identical request_key
        idem_ids = set()
        idem_inp = TaskInput(
            business="material_review",
            request_key="idem-concurrent-0001",
            material_id="11111111-1111-1111-1111-111111111111",
            as_of="2025-04-01",
        )
        for _ in range(20):
            idem_ids.add(store.create("idem_hr", idem_inp)["id"])

        return {
            "owners": num_owners,
            "tasks_per_owner": tasks_per_owner,
            "total_tasks": num_owners * tasks_per_owner,
            "completed": completed,
            "capacity_rejected_429": capacity_rejected,
            "sqlite_or_unexpected_errors": busy_or_sqlite_err,
            "error_details": error_details,
            "wall_seconds": round(wall_s, 3),
            "p50_ms": pct(latencies_ms, 50),
            "p95_ms": pct(latencies_ms, 95),
            "idempotent_unique_rows_from_20_calls": len(idem_ids),
        }


async def bench_worker_lease_contention(
    num_workers: int = 8,
    race_tasks: int = 20,
    queue_tasks: int = 60,
    expired_takeover_tasks: int = 10,
) -> dict:
    """Measure multi-worker claim lock conflict rate, SKIP LOCKED / queue dispatch throughput,
    lease renewal, expired-worker takeover recovery, and zero-duplicate side-effect guarantee.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "worker-bench.sqlite3"
        store = Ledger(db_path)

        # Phase A: N concurrent workers race to claim the exact same `race_tasks` items
        raced = [
            store.create(
                f"race_owner_{i}",
                TaskInput(
                    business="material_review",
                    request_key=f"race-key-{i:04d}",
                    material_id="11111111-1111-1111-1111-111111111111",
                    as_of="2025-04-01",
                ),
            )
            for i in range(race_tasks)
        ]
        race_winners: list[str] = []
        race_conflicts = 0
        race_claims_ms: list[float] = []
        race_lock = threading.Lock()

        def race_one_task(t_row):
            nonlocal race_conflicts
            barrier = threading.Barrier(num_workers)

            def attempt(_w):
                nonlocal race_conflicts
                barrier.wait()
                t0 = time.perf_counter()
                try:
                    rid = store.claim(t_row["id"], t_row["owner"], t_row["version"])
                    dt = (time.perf_counter() - t0) * 1000.0
                    with race_lock:
                        race_winners.append(rid)
                        race_claims_ms.append(dt)
                except LedgerError as exc:
                    if exc.code in ("STALE_TASK", "TASK_BUSY"):
                        with race_lock:
                            race_conflicts += 1
                    else:
                        raise

            with ThreadPoolExecutor(max_workers=num_workers) as pool:
                list(pool.map(attempt, range(num_workers)))

        for row in raced:
            race_one_task(row)
        # Mark raced tasks finished so Phase B has a clean queue
        for row, rid in zip(raced, race_winners):
            store.finish(row["id"], rid, "COMPLETED", {"phase": "race"})

        # Phase B: Queue dispatch (`claim_next`) + expired lease crash takeover + idempotent side-effect ledger
        with store.db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS bench_side_effect (task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, worker_id TEXT NOT NULL)"
            )

        for i in range(queue_tasks):
            store.create(
                f"q_owner_{i % 30}",
                TaskInput(
                    business="material_review",
                    request_key=f"queue-key-{i:04d}",
                    material_id="11111111-1111-1111-1111-111111111111",
                    as_of="2025-04-01",
                ),
            )

        # Inject crashed worker leases (expired lease_until < now)
        for j in range(expired_takeover_tasks):
            crashed = store.create(
                f"crash_owner_{j}",
                TaskInput(
                    business="material_review",
                    request_key=f"crash-key-{j:04d}",
                    material_id="11111111-1111-1111-1111-111111111111",
                    as_of="2025-04-01",
                ),
            )
            store.claim(crashed["id"], crashed["owner"], 0, lease_seconds=0.001)
        time.sleep(0.02)

        completed_ids: list[str] = []
        takeover_count = 0
        renew_failures = 0
        duplicate_side_effects = 0
        dispatch_latencies_ms: list[float] = []
        disp_lock = threading.Lock()

        def worker_loop(w_idx: int):
            nonlocal takeover_count, renew_failures, duplicate_side_effects
            worker_id = f"worker-{w_idx}"
            while True:
                t0 = time.perf_counter()
                item = store.claim_next(worker_id, lease_seconds=30.0)
                if item is None:
                    break
                try:
                    store.renew_lease(item["id"], item["run_id"], lease_seconds=30.0)
                except LedgerError:
                    with disp_lock:
                        renew_failures += 1
                    continue
                # Simulate idempotent external side effect guarded by unique PK
                with store.db() as db:
                    existing = db.execute(
                        "SELECT 1 FROM bench_side_effect WHERE task_id=?", (item["id"],)
                    ).fetchone()
                    if existing:
                        with disp_lock:
                            duplicate_side_effects += 1
                    else:
                        db.execute(
                            "INSERT INTO bench_side_effect VALUES (?,?,?)",
                            (item["id"], item["run_id"], worker_id),
                        )
                store.finish(item["id"], item["run_id"], "COMPLETED", {"worker": worker_id})
                dt = (time.perf_counter() - t0) * 1000.0
                with disp_lock:
                    completed_ids.append(item["id"])
                    if item.get("takeover"):
                        takeover_count += 1
                    dispatch_latencies_ms.append(dt)

        wall_t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=num_workers) as pool:
            list(pool.map(worker_loop, range(num_workers)))
        wall_s = time.perf_counter() - wall_t0

        total_attempts = num_workers * race_tasks
        total_expected = queue_tasks + expired_takeover_tasks
        return {
            "workers": num_workers,
            "lock_race_attempts": total_attempts,
            "lock_race_winners": len(race_winners),
            "lock_race_conflicts": race_conflicts,
            "lock_race_conflict_rate": round(race_conflicts / total_attempts, 4) if total_attempts else 0.0,
            "lock_race_winner_claim_p95_ms": pct(race_claims_ms, 95),
            "queue_total_tasks": total_expected,
            "queue_completed": len(completed_ids),
            "expired_takeover_recovered": takeover_count,
            "lease_renewal_failures": renew_failures,
            "duplicate_side_effects": duplicate_side_effects,
            "duplicate_execution_rate": round(duplicate_side_effects / len(completed_ids), 6) if completed_ids else 0.0,
            "queue_wall_seconds": round(wall_s, 3),
            "queue_throughput_tasks_per_sec": round(len(completed_ids) / wall_s, 1) if wall_s > 0 else 0.0,
            "queue_task_p50_ms": pct(dispatch_latencies_ms, 50),
            "queue_task_p95_ms": pct(dispatch_latencies_ms, 95),
        }


async def main():
    sse_c10 = await bench_sse_concurrency(10, 100)
    sse_c25 = await bench_sse_concurrency(25, 100)
    ledger_res = await bench_sqlite_ledger_contention(10, 4)
    worker_res = await bench_worker_lease_contention(8, 20, 60, 10)
    report = {
        "scope": "in-process ASGI + real disk SQLite (fake/stub model, zero external LLM latency)",
        "sse_concurrency_10": sse_c10,
        "sse_concurrency_25": sse_c25,
        "sqlite_ledger_contention": ledger_res,
        "worker_lease_contention": worker_res,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
