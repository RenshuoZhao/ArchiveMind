"""Tests for ledger connection pooling, SKIP LOCKED queue claims, and lease renewal."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from enterprise_agents.contracts import TaskInput
from enterprise_agents.postgres_store import PostgresLedger
from enterprise_agents.store import Ledger, LedgerError


def _task_input(idx: int) -> TaskInput:
    return TaskInput(
        business="material_review",
        request_key=f"queue-req-{idx:04d}",
        material_id="11111111-1111-1111-1111-111111111111",
        as_of="2025-04-01",
    )


def test_sqlite_ledger_claim_next_skip_and_expired_takeover(tmp_path):
    store = Ledger(tmp_path / "ledger.sqlite3")
    # 3 tasks for same owner -> at most 2 active at once
    tasks = [store.create("hr_alice", _task_input(i)) for i in range(3)]
    c1 = store.claim_next("worker-1", lease_seconds=30.0)
    c2 = store.claim_next("worker-2", lease_seconds=30.0)
    c3 = store.claim_next("worker-3", lease_seconds=30.0)
    assert c1 is not None and c2 is not None
    assert c1["id"] != c2["id"]
    assert c1["takeover"] is False
    # 3rd task for hr_alice is deferred while 2 leases are active
    assert c3 is None

    # Renew lease on c1 succeeds for active run_id and fails for wrong run_id
    new_exp = store.renew_lease(c1["id"], c1["run_id"], lease_seconds=60.0, record_event=True)
    assert new_exp > time.time() + 45.0
    with pytest.raises(LedgerError, match="LEASE_LOST"):
        store.renew_lease(c1["id"], "wrong-run-id", lease_seconds=60.0)

    # Simulate worker-1 crash (expired lease_until) -> takeover reclaims c1
    with store.db() as db:
        db.execute("UPDATE task SET lease_until=? WHERE id=?", (time.time() - 5.0, c1["id"]))
    taken = store.claim_next("worker-4", lease_seconds=30.0)
    assert taken is not None
    assert taken["id"] == c1["id"]
    assert taken["takeover"] is True
    assert taken["attempts"] == 2
    assert any(ev["name"] == "LEASE_TAKEN_OVER" for ev in store.events(c1["id"]))

    # Finishing c1 + taken? finish taken frees a capacity slot so tasks[2] becomes runnable
    store.finish(taken["id"], taken["run_id"], "COMPLETED", {"ok": True})
    c4 = store.claim_next("worker-5", lease_seconds=30.0)
    assert c4 is not None and c4["id"] == tasks[2]["id"]


def test_sqlite_concurrent_workers_zero_duplicate_executions(tmp_path):
    store = Ledger(tmp_path / "conc.sqlite3")
    for i in range(24):
        store.create(f"hr_{i % 12}", _task_input(i))

    executed: list[str] = []
    lock = threading.Lock()

    def worker(w_idx: int):
        while True:
            item = store.claim_next(f"w-{w_idx}", lease_seconds=30.0)
            if item is None:
                break
            store.renew_lease(item["id"], item["run_id"], lease_seconds=30.0)
            with lock:
                executed.append(item["id"])
            store.finish(item["id"], item["run_id"], "COMPLETED", {"worker": w_idx})

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))

    assert len(executed) == 24
    assert len(set(executed)) == 24


def test_postgres_ledger_pool_reuse_path_and_skip_locked_sql(monkeypatch, tmp_path):
    import enterprise_agents.postgres_store as pg_mod

    created_conns: list = []
    executed_sql: list[str] = []

    class FakeCursor:
        def __init__(self, row=None):
            self._row = row
            self.rowcount = 1

        def fetchone(self):
            return self._row

    class FakeConn:
        def __init__(self):
            self.closed = False
            self.broken = False

        @contextmanager
        def transaction(self):
            yield self

        def execute(self, sql: str, params=None):
            executed_sql.append(sql)
            if "SELECT * FROM task WHERE" in sql and "FOR UPDATE OF task SKIP LOCKED" in sql:
                return FakeCursor({
                    "id": "pg-task-1",
                    "owner": "hr_1",
                    "business": "material_review",
                    "state": "CREATED",
                    "version": 0,
                    "attempts": 0,
                })
            if "SELECT * FROM task WHERE id=%s AND owner=%s" in sql:
                return FakeCursor({
                    "id": "pg-task-1",
                    "owner": "hr_1",
                    "business": "material_review",
                    "state": "RUNNING",
                    "version": 1,
                    "attempts": 1,
                    "run_id": "worker-9:abc",
                    "lease_until": time.time() + 120.0,
                })
            return FakeCursor()

        def close(self):
            self.closed = True

    def fake_connect(dsn, **kwargs):
        c = FakeConn()
        created_conns.append(c)
        return c

    monkeypatch.setattr(pg_mod.psycopg, "connect", fake_connect)

    ledger = PostgresLedger("postgresql://u:p@127.0.0.1:5432/db", pool_size=4, artifact_path=tmp_path / "pg.db")
    assert ledger.path == tmp_path / "pg.db"
    claimed = ledger.claim_next("worker-9", lease_seconds=60.0)
    assert claimed is not None and claimed["id"] == "pg-task-1" and claimed["takeover"] is False
    renewed = ledger.renew_lease("pg-task-1", claimed["run_id"], lease_seconds=90.0)
    assert renewed > time.time() + 60.0

    stats = ledger.pool_stats()
    assert stats["created"] == 1
    assert stats["reused"] >= 2
    assert any("FOR UPDATE OF task SKIP LOCKED" in sql for sql in executed_sql)

    # Mark pooled connection broken -> next borrow discards it and opens fresh
    created_conns[0].broken = True
    ledger.renew_lease("pg-task-1", claimed["run_id"], lease_seconds=90.0)
    stats_after = ledger.pool_stats()
    assert stats_after["created"] == 2
    assert stats_after["discarded"] >= 1
    ledger.close()
    assert created_conns[1].closed is True
