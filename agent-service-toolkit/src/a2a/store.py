"""Durable A2A task rows, one SQLite file per serving process.

The store exists so `tasks/get` can answer after a restart, and so a delegated task is a
first-class row instead of a dict that dies with the request. It is single-host and
process-local by design; there is no claim of distributed execution.

Idempotency is enforced by `UNIQUE(role, message_id)` rather than a read-then-write check.
Resending the same `messageId` returns the original task instead of running the role twice,
and a concurrent duplicate loses the insert race and reads the winner's row — which is the
same guarantee the main ledger gets from its unique constraint.

Three more tables carry the runtime guarantees added for background execution:

* the task row itself gained a lease (`lease_owner`, `lease_expires`) so exactly one worker
  owns a task at a time, and a dead owner's task becomes claimable again by expiry;
* `a2a_confirmation` has the task id as its primary key, so the *first* human decision wins
  and a second click cannot be mistaken for a second decision;
* `a2a_effect` records the intent to perform a write **before** the write happens. That row
  is the only reason a crash between the business write and the local bookkeeping can be
  reconciled instead of guessed at.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from a2a.protocol import can_transition

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS a2a_task (
  id TEXT PRIMARY KEY, role TEXT NOT NULL, message_id TEXT NOT NULL,
  context_id TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL,
  result_json TEXT, error_code TEXT, status_message TEXT,
  created REAL NOT NULL, updated REAL NOT NULL,
  UNIQUE(role, message_id));
CREATE INDEX IF NOT EXISTS a2a_task_role ON a2a_task(role, created);
CREATE TABLE IF NOT EXISTS a2a_confirmation (
  task_id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE,
  decision TEXT NOT NULL, note TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS a2a_effect (
  task_id TEXT NOT NULL, step TEXT NOT NULL, idempotency_key TEXT NOT NULL,
  state TEXT NOT NULL, result_json TEXT, created REAL NOT NULL, updated REAL NOT NULL,
  PRIMARY KEY(task_id, step));
"""

# Columns added after the first version of the table. `ALTER TABLE ... ADD COLUMN` is the
# only migration SQLite offers, so the set is applied by inspection rather than by version.
COLUMNS = {
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "lease_owner": "TEXT",
    "lease_expires": "REAL",
    "not_before": "REAL",
    "checkpoint_json": "TEXT",
    "fault_log_json": "TEXT",
    "payload_json": "TEXT",
    "recoveries": "INTEGER NOT NULL DEFAULT 0",
}
MAX_FAULTS = 50


class StoreUnavailable(Exception):
    """Storage fault. The caller answers with an internal error and never retries writes."""


class TaskStore:
    def __init__(self, path: str | Path | None = None):
        # Always a file: each operation opens its own connection, so an in-memory database
        # would be re-created empty on every call.
        self.path = Path(path or os.getenv("A2A_TASK_DB", str(
            Path(__file__).resolve().parents[2] / ".local/a2a-tasks.sqlite3")))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.db() as db:
                db.executescript(SCHEMA)
                existing = {row["name"] for row in db.execute("PRAGMA table_info(a2a_task)")}
                for name, declaration in COLUMNS.items():
                    if name not in existing:
                        # Identifiers come from the module constant above, never from input.
                        db.execute(f"ALTER TABLE a2a_task ADD COLUMN {name} {declaration}")
        except (OSError, sqlite3.Error):
            raise StoreUnavailable("task store unavailable") from None

    @contextmanager
    def db(self):
        db = None
        failed = False
        try:
            try:
                db = sqlite3.connect(self.path, timeout=10)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA busy_timeout=10000")
                yield db
                db.commit()
            except BaseException:
                failed = True
                if db is not None:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass  # Cleanup must not replace the original failure.
                raise
            finally:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        if not failed:
                            raise
        except sqlite3.Error as exc:
            # Keep SQL and paths out of the caller's exception; log only the numeric code.
            logger.warning("A2A store failure: sqlite_errorcode=%s", getattr(exc, "sqlite_errorcode", None))
            raise StoreUnavailable("task store unavailable") from None

    def create(self, *, role: str, message_id: str, context_id: str, text: str,
               payload: Mapping[str, Any] | None = None) -> dict:
        """Insert a submitted task, or return the one this message_id already produced.

        `payload` is structured input that is not prose — currently the upstream artifacts a
        review role consumes. It is stored with the row so a resumed task still has its
        input; it is never a credential.
        """
        task_id = uuid4().hex
        stamp = time.time()
        duplicate = False
        encoded = json.dumps(dict(payload), ensure_ascii=False) if payload is not None else None
        with self.db() as db:
            try:
                db.execute("INSERT INTO a2a_task(id,role,message_id,context_id,text,state,"
                           "created,updated,not_before,payload_json)"
                           " VALUES(?,?,?,?,?,'submitted',?,?,?,?)",
                           (task_id, role, message_id, context_id, text, stamp, stamp, stamp,
                            encoded))
            except sqlite3.IntegrityError:
                # The unique constraint, not a prior SELECT, decides who created the task.
                duplicate = True
        if duplicate:
            existing = self.by_message(role, message_id)
            if existing is None:
                raise StoreUnavailable("duplicate message lost its row")
            return existing
        return self.get(task_id)

    def get(self, task_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_task WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def by_message(self, role: str, message_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_task WHERE role=? AND message_id=?",
                             (role, message_id)).fetchone()
        return dict(row) if row else None

    def set_state(self, task_id: str, state: str, *, result: dict | None = None,
                  error_code: str | None = None, message: str | None = None) -> dict | None:
        """Move to `state` only from an allowed predecessor, in one conditional UPDATE.

        Returns None when the row was already in another state, so two concurrent writers
        cannot both "win" a terminal transition. Any transition clears the lease: a task that
        left `working` has no owner, and leaving a stale owner behind would make recovery
        skip a task nobody is running.
        """
        with self.db() as db:
            row = db.execute("SELECT state FROM a2a_task WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            if not can_transition(row["state"], state):
                return None
            changed = db.execute(
                "UPDATE a2a_task SET state=?, result_json=COALESCE(?,result_json), error_code=?,"
                " status_message=?, updated=?, lease_owner=NULL, lease_expires=NULL"
                " WHERE id=? AND state=?",
                (state, json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error_code, message, time.time(), task_id, row["state"])).rowcount
        return self.get(task_id) if changed == 1 else None

    def claim(self, worker: str, *, lease_seconds: float = 30.0, task_id: str | None = None,
              from_states: tuple[str, ...] = ("submitted", "working")) -> dict | None:
        """Take ownership of one runnable task, or return None.

        One statement does the picking and the taking, so two workers cannot both claim the
        same row: SQLite serialises the writers, and `RETURNING` tells the winner which row
        it got. A task whose lease has not expired is not claimable, which is what stops a
        second worker from running a live task a second time.

        `from_states` is explicit because `input-required` is only claimable *by a
        confirmation*: a background worker that could pick a paused task would resume work a
        human has not approved yet.
        """
        now = time.time()
        allowed = ", ".join("?" for _ in from_states)
        with self.db() as db:
            row = db.execute(
                "UPDATE a2a_task SET state='working', lease_owner=?, lease_expires=?, updated=?"
                " WHERE id=(SELECT id FROM a2a_task"
                f"   WHERE state IN ({allowed})"
                "     AND (lease_expires IS NULL OR lease_expires < ?)"
                "     AND (not_before IS NULL OR not_before <= ?)"
                "     AND (? IS NULL OR id = ?)"
                "   ORDER BY created LIMIT 1)"
                "   AND (lease_expires IS NULL OR lease_expires < ?)"
                " RETURNING *",
                (worker, now + lease_seconds, now, *from_states, now, now,
                 task_id, task_id, now)).fetchone()
        return dict(row) if row else None

    def expire_lease(self, task_id: str) -> None:
        """Declare the current owner gone without waiting out the lease.

        This is the same state the passage of time produces, made immediate so a crash can
        be tested without a thirty-second sleep. An operator can also use it to reclaim a
        task from a worker that is hung.
        """
        with self.db() as db:
            db.execute("UPDATE a2a_task SET lease_expires=?, updated=? WHERE id=?",
                       (time.time() - 1, time.time(), task_id))

    def settle(self, task_id: str, worker: str, state: str, *, result: dict | None = None,
               error_code: str | None = None, message: str | None = None,
               attempts: int | None = None, retry_in: float | None = None) -> dict | None:
        """Finish or requeue a claimed task. Guarded by the lease owner, not just the state.

        A worker that lost its lease (it was assumed dead) must not be able to overwrite the
        result of the worker that took over. `retry_in` puts the task back in the queue with
        a delay instead of ending it.
        """
        now = time.time()
        with self.db() as db:
            row = db.execute("SELECT state FROM a2a_task WHERE id=?", (task_id,)).fetchone()
            if row is None or not can_transition(row["state"], state):
                return None
            changed = db.execute(
                "UPDATE a2a_task SET state=?, result_json=COALESCE(?,result_json), error_code=?,"
                " status_message=?, updated=?, attempts=COALESCE(?,attempts),"
                " not_before=?, lease_owner=NULL, lease_expires=NULL"
                " WHERE id=? AND lease_owner=?",
                (state, json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error_code, message, now, attempts, now + retry_in if retry_in else None,
                 task_id, worker)).rowcount
        return self.get(task_id) if changed == 1 else None

    def checkpoint(self, task_id: str, payload: Mapping[str, Any]) -> None:
        """Record how far the task got. Best effort: losing a checkpoint costs a re-run of
        read-only steps, never correctness, so a storage fault here must not fail the task."""
        try:
            with self.db() as db:
                db.execute("UPDATE a2a_task SET checkpoint_json=?, updated=? WHERE id=?",
                           (json.dumps(dict(payload), ensure_ascii=False), time.time(), task_id))
        except StoreUnavailable:
            logger.warning("A2A checkpoint write failed; the task will re-run from its start")

    def record_fault(self, task_id: str, entry: Mapping[str, Any]) -> None:
        """Append to the task's fault log. Bounded, so a retry loop cannot grow it forever."""
        try:
            with self.db() as db:
                row = db.execute("SELECT fault_log_json FROM a2a_task WHERE id=?",
                                 (task_id,)).fetchone()
                if row is None:
                    return
                log = json.loads(row["fault_log_json"]) if row["fault_log_json"] else []
                log.append(dict(entry))
                db.execute("UPDATE a2a_task SET fault_log_json=?, updated=? WHERE id=?",
                           (json.dumps(log[-MAX_FAULTS:], ensure_ascii=False), time.time(), task_id))
        except (StoreUnavailable, ValueError):
            logger.warning("A2A fault log write failed; the fault is only in the process log")

    def confirm(self, task_id: str, message_id: str, decision: str, note: str
                ) -> tuple[dict | None, str]:
        """Record one human decision. Returns (row, status).

        `status` is `recorded` for the first decision, `replay` when the same message is
        delivered twice (a retried HTTP call), and `already` when a *different* message tries
        to decide a task that is already decided. Only `recorded` may cause work.
        """
        stamp = time.time()
        duplicate = False
        with self.db() as db:
            try:
                db.execute("INSERT INTO a2a_confirmation(task_id,message_id,decision,note,created)"
                           " VALUES(?,?,?,?,?)", (task_id, message_id, decision, note, stamp))
            except sqlite3.IntegrityError:
                duplicate = True
        if duplicate:
            row = self.confirmation_of(task_id)
            if row is None:
                raise StoreUnavailable("confirmation lost its row")
            return row, ("replay" if row["message_id"] == message_id else "already")
        return self.confirmation_of(task_id), "recorded"

    def confirmation_of(self, task_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_confirmation WHERE task_id=?",
                             (task_id,)).fetchone()
        return dict(row) if row else None

    def effect_begin(self, task_id: str, step: str, key: str) -> dict:
        """Declare an intent to write. A `pending` row means "may have happened"."""
        stamp = time.time()
        with self.db() as db:
            db.execute("INSERT INTO a2a_effect(task_id,step,idempotency_key,state,created,updated)"
                       " VALUES(?,?,?,'pending',?,?)"
                       " ON CONFLICT(task_id,step) DO UPDATE SET idempotency_key=excluded.idempotency_key",
                       (task_id, step, key, stamp, stamp))
            row = db.execute("SELECT * FROM a2a_effect WHERE task_id=? AND step=?",
                             (task_id, step)).fetchone()
        return dict(row)

    def effect_done(self, task_id: str, step: str, result: Mapping[str, Any]) -> None:
        with self.db() as db:
            db.execute("UPDATE a2a_effect SET state='done', result_json=?, updated=?"
                       " WHERE task_id=? AND step=?",
                       (json.dumps(dict(result), ensure_ascii=False), time.time(), task_id, step))

    def effect_of(self, task_id: str, step: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM a2a_effect WHERE task_id=? AND step=?",
                             (task_id, step)).fetchone()
        return dict(row) if row else None

    def stranded(self) -> list[dict]:
        """Tasks left in `working` by an owner that is gone (expired lease, or no lease)."""
        now = time.time()
        with self.db() as db:
            rows = db.execute("SELECT * FROM a2a_task WHERE state='working'"
                              " AND (lease_expires IS NULL OR lease_expires < ?)"
                              " ORDER BY created", (now,)).fetchall()
        return [dict(r) for r in rows]

    def requeue_stranded(self, task_id: str) -> dict | None:
        """Put a stranded task back in the queue, counting the recovery on the row."""
        now = time.time()
        with self.db() as db:
            changed = db.execute(
                "UPDATE a2a_task SET state='submitted', lease_owner=NULL, lease_expires=NULL,"
                " not_before=?, recoveries=recoveries+1, updated=?"
                " WHERE id=? AND state='working'"
                " AND (lease_expires IS NULL OR lease_expires < ?)",
                (now, now, task_id, now)).rowcount
        return self.get(task_id) if changed == 1 else None

    def recent(self, role: str, limit: int = 20) -> list[dict]:
        with self.db() as db:
            rows = db.execute("SELECT * FROM a2a_task WHERE role=? ORDER BY created DESC LIMIT ?",
                              (role, max(1, min(limit, 100)))).fetchall()
        return [dict(r) for r in rows]


def open_task_store(path: str | Path | None = None):
    """Select PostgresTaskStore when A2A_STORE_DSN/ENTERPRISE_LEDGER_DSN is configured, else SQLite TaskStore."""
    dsn = (os.getenv("A2A_STORE_DSN") or os.getenv("ENTERPRISE_LEDGER_DSN") or "").strip()
    if dsn:
        from a2a.postgres_store import PostgresTaskStore

        return PostgresTaskStore(dsn, artifact_path=path)
    return TaskStore(path)
