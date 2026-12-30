"""PostgreSQL multi-instance task store for A2A roles using connection pooling & SKIP LOCKED."""
from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

import psycopg

from a2a.protocol import can_transition
from a2a.store import MAX_FAULTS, StoreUnavailable
from enterprise_agents.postgres_store import _ConnectionPool

logger = logging.getLogger(__name__)


class PostgresTaskStore:
    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool_size: int = 8,
        artifact_path: str | Path | None = None,
    ):
        self.dsn = dsn or os.environ.get("A2A_STORE_DSN") or os.environ["ENTERPRISE_LEDGER_DSN"]
        self.path = Path(
            artifact_path
            or os.getenv("A2A_TASK_DB", str(Path(__file__).resolve().parents[2] / ".local/a2a-pg-tasks.sqlite3"))
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._pool = _ConnectionPool(self.dsn, max_size=pool_size)
        with self.db() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS a2a_task (
                  id TEXT PRIMARY KEY,
                  role TEXT NOT NULL,
                  message_id TEXT NOT NULL,
                  context_id TEXT NOT NULL,
                  text TEXT NOT NULL,
                  state TEXT NOT NULL,
                  result_json TEXT,
                  error_code TEXT,
                  status_message TEXT,
                  created DOUBLE PRECISION NOT NULL,
                  updated DOUBLE PRECISION NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0,
                  lease_owner TEXT,
                  lease_expires DOUBLE PRECISION,
                  not_before DOUBLE PRECISION,
                  checkpoint_json TEXT,
                  fault_log_json TEXT,
                  payload_json TEXT,
                  recoveries INTEGER NOT NULL DEFAULT 0,
                  UNIQUE(role, message_id)
                );
                CREATE INDEX IF NOT EXISTS a2a_task_role ON a2a_task(role, created);
                CREATE TABLE IF NOT EXISTS a2a_confirmation (
                  task_id TEXT PRIMARY KEY,
                  message_id TEXT NOT NULL UNIQUE,
                  decision TEXT NOT NULL,
                  note TEXT,
                  created DOUBLE PRECISION NOT NULL
                );
                CREATE TABLE IF NOT EXISTS a2a_effect (
                  task_id TEXT NOT NULL,
                  step TEXT NOT NULL,
                  idempotency_key TEXT NOT NULL,
                  state TEXT NOT NULL,
                  result_json TEXT,
                  created DOUBLE PRECISION NOT NULL,
                  updated DOUBLE PRECISION NOT NULL,
                  PRIMARY KEY(task_id, step)
                );
                """
            )

    def close(self) -> None:
        self._pool.close()

    def pool_stats(self) -> dict[str, int]:
        return self._pool.stats()

    @contextmanager
    def db(self):
        conn = None
        broken = False
        try:
            try:
                conn = self._pool.acquire()
                with conn.transaction():
                    yield conn
            except BaseException:
                broken = True
                raise
            finally:
                self._pool.release(conn, broken=broken)
        except psycopg.Error as exc:
            logger.warning("A2A Postgres store failure: %s", type(exc).__name__)
            raise StoreUnavailable("task store unavailable") from None

    def create(
        self,
        *,
        role: str,
        message_id: str,
        context_id: str,
        text: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict:
        task_id = uuid4().hex
        stamp = time.time()
        encoded = json.dumps(dict(payload), ensure_ascii=False) if payload is not None else None
        with self.db() as db:
            row = db.execute(
                "INSERT INTO a2a_task(id,role,message_id,context_id,text,state,created,updated,not_before,payload_json)"
                " VALUES(%s,%s,%s,%s,%s,'submitted',%s,%s,%s,%s)"
                " ON CONFLICT(role, message_id) DO NOTHING RETURNING *",
                (task_id, role, message_id, context_id, text, stamp, stamp, stamp, encoded),
            ).fetchone()
            if row is not None:
                return dict(row)
        existing = self.by_message(role, message_id)
        if existing is None:
            raise StoreUnavailable("duplicate message lost its row")
        return existing

    def get(self, task_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_task WHERE id=%s", (task_id,)).fetchone()
        return dict(row) if row else None

    def by_message(self, role: str, message_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_task WHERE role=%s AND message_id=%s", (role, message_id)).fetchone()
        return dict(row) if row else None

    def set_state(
        self,
        task_id: str,
        state: str,
        *,
        result: dict | None = None,
        error_code: str | None = None,
        message: str | None = None,
    ) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT state FROM a2a_task WHERE id=%s FOR UPDATE", (task_id,)).fetchone()
            if row is None or not can_transition(row["state"], state):
                return None
            updated = db.execute(
                "UPDATE a2a_task SET state=%s, result_json=COALESCE(%s,result_json), error_code=%s,"
                " status_message=%s, updated=%s, lease_owner=NULL, lease_expires=NULL"
                " WHERE id=%s AND state=%s RETURNING *",
                (
                    state,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error_code,
                    message,
                    time.time(),
                    task_id,
                    row["state"],
                ),
            ).fetchone()
        return dict(updated) if updated else None

    def claim(
        self,
        worker: str,
        *,
        lease_seconds: float = 30.0,
        task_id: str | None = None,
        from_states: tuple[str, ...] = ("submitted", "working"),
    ) -> dict | None:
        now = time.time()
        allowed = ", ".join("%s" for _ in from_states)
        with self.db() as db:
            picked = db.execute(
                f"SELECT id FROM a2a_task WHERE state IN ({allowed})"
                " AND (lease_expires IS NULL OR lease_expires < %s)"
                " AND (not_before IS NULL OR not_before <= %s)"
                " AND (%s IS NULL OR id = %s)"
                " ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED",
                (*from_states, now, now, task_id, task_id),
            ).fetchone()
            if not picked:
                return None
            row = db.execute(
                "UPDATE a2a_task SET state='working', lease_owner=%s, lease_expires=%s, updated=%s"
                " WHERE id=%s AND (lease_expires IS NULL OR lease_expires < %s) RETURNING *",
                (worker, now + lease_seconds, now, picked["id"], now),
            ).fetchone()
        return dict(row) if row else None

    def expire_lease(self, task_id: str) -> None:
        with self.db() as db:
            db.execute(
                "UPDATE a2a_task SET lease_expires=%s, updated=%s WHERE id=%s",
                (time.time() - 1, time.time(), task_id),
            )

    def settle(
        self,
        task_id: str,
        worker: str,
        state: str,
        *,
        result: dict | None = None,
        error_code: str | None = None,
        message: str | None = None,
        attempts: int | None = None,
        retry_in: float | None = None,
    ) -> dict | None:
        now = time.time()
        with self.db() as db:
            row = db.execute("SELECT state FROM a2a_task WHERE id=%s FOR UPDATE", (task_id,)).fetchone()
            if row is None or not can_transition(row["state"], state):
                return None
            updated = db.execute(
                "UPDATE a2a_task SET state=%s, result_json=COALESCE(%s,result_json), error_code=%s,"
                " status_message=%s, updated=%s, attempts=COALESCE(%s,attempts),"
                " not_before=%s, lease_owner=NULL, lease_expires=NULL"
                " WHERE id=%s AND lease_owner=%s RETURNING *",
                (
                    state,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error_code,
                    message,
                    now,
                    attempts,
                    now + retry_in if retry_in else None,
                    task_id,
                    worker,
                ),
            ).fetchone()
        return dict(updated) if updated else None

    def checkpoint(self, task_id: str, payload: Mapping[str, Any]) -> None:
        try:
            with self.db() as db:
                db.execute(
                    "UPDATE a2a_task SET checkpoint_json=%s, updated=%s WHERE id=%s",
                    (json.dumps(dict(payload), ensure_ascii=False), time.time(), task_id),
                )
        except StoreUnavailable:
            logger.warning("A2A checkpoint write failed; the task will re-run from its start")

    def record_fault(self, task_id: str, entry: Mapping[str, Any]) -> None:
        try:
            with self.db() as db:
                row = db.execute("SELECT fault_log_json FROM a2a_task WHERE id=%s FOR UPDATE", (task_id,)).fetchone()
                if row is None:
                    return
                log = json.loads(row["fault_log_json"]) if row["fault_log_json"] else []
                log.append(dict(entry))
                db.execute(
                    "UPDATE a2a_task SET fault_log_json=%s, updated=%s WHERE id=%s",
                    (json.dumps(log[-MAX_FAULTS:], ensure_ascii=False), time.time(), task_id),
                )
        except (StoreUnavailable, ValueError):
            logger.warning("A2A fault log write failed; the fault is only in the process log")

    def confirm(self, task_id: str, message_id: str, decision: str, note: str) -> tuple[dict | None, str]:
        stamp = time.time()
        with self.db() as db:
            inserted = db.execute(
                "INSERT INTO a2a_confirmation(task_id,message_id,decision,note,created)"
                " VALUES(%s,%s,%s,%s,%s) ON CONFLICT(task_id) DO NOTHING RETURNING *",
                (task_id, message_id, decision, note, stamp),
            ).fetchone()
            if inserted is not None:
                return dict(inserted), "recorded"
        row = self.confirmation_of(task_id)
        if row is None:
            raise StoreUnavailable("confirmation lost its row")
        return row, ("replay" if row["message_id"] == message_id else "already")

    def confirmation_of(self, task_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_confirmation WHERE task_id=%s", (task_id,)).fetchone()
        return dict(row) if row else None

    def effect_begin(self, task_id: str, step: str, key: str) -> dict:
        stamp = time.time()
        with self.db() as db:
            row = db.execute(
                "INSERT INTO a2a_effect(task_id,step,idempotency_key,state,created,updated)"
                " VALUES(%s,%s,%s,'pending',%s,%s)"
                " ON CONFLICT(task_id,step) DO UPDATE SET idempotency_key=EXCLUDED.idempotency_key RETURNING *",
                (task_id, step, key, stamp, stamp),
            ).fetchone()
        return dict(row)

    def effect_done(self, task_id: str, step: str, result: Mapping[str, Any]) -> None:
        with self.db() as db:
            db.execute(
                "UPDATE a2a_effect SET state='done', result_json=%s, updated=%s WHERE task_id=%s AND step=%s",
                (json.dumps(dict(result), ensure_ascii=False), time.time(), task_id, step),
            )

    def effect_of(self, task_id: str, step: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_effect WHERE task_id=%s AND step=%s", (task_id, step)).fetchone()
        return dict(row) if row else None

    def stranded(self) -> list[dict]:
        now = time.time()
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM a2a_task WHERE state='working' AND (lease_expires IS NULL OR lease_expires < %s) ORDER BY created",
                (now,),
            ).fetchall()
        return [dict(r) for r in rows]

    def requeue_stranded(self, task_id: str) -> dict | None:
        now = time.time()
        with self.db() as db:
            row = db.execute(
                "UPDATE a2a_task SET state='submitted', lease_owner=NULL, lease_expires=NULL,"
                " not_before=%s, recoveries=recoveries+1, updated=%s"
                " WHERE id=%s AND state='working' AND (lease_expires IS NULL OR lease_expires < %s) RETURNING *",
                (now, now, task_id, now),
            ).fetchone()
        return dict(row) if row else None

    def recent(self, role: str, limit: int = 20) -> list[dict]:
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM a2a_task WHERE role=%s ORDER BY created DESC LIMIT %s",
                (role, max(1, min(limit, 100))),
            ).fetchall()
        return [dict(r) for r in rows]
