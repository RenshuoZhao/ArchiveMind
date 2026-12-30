"""PostgreSQL multi-instance task ledger with connection pooling, SKIP LOCKED queuing, and FOR UPDATE leases.

Provides the exact same contract and LedgerError semantics as SQLite `Ledger`,
eliminating single-file write lock contention across horizontal worker replicas.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from enterprise_agents.store import LedgerError, digest, encode

logger = logging.getLogger(__name__)


class _ConnectionPool:
    """Thread-safe bounded connection pool for psycopg3 without external pool dependencies."""

    def __init__(self, dsn: str, *, max_size: int = 8):
        self.dsn = dsn
        self.max_size = max(1, int(max_size))
        self._idle: queue.LifoQueue = queue.LifoQueue(maxsize=self.max_size)
        self._lock = threading.Lock()
        self._closed = False
        self._stats = {"created": 0, "reused": 0, "discarded": 0}

    def acquire(self):
        while not self._closed:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            if getattr(conn, "closed", False) or getattr(conn, "broken", False):
                with self._lock:
                    self._stats["discarded"] += 1
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            with self._lock:
                self._stats["reused"] += 1
            return conn
        conn = psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)
        with self._lock:
            self._stats["created"] += 1
        return conn

    def release(self, conn, *, broken: bool = False) -> None:
        if conn is None:
            return
        if self._closed or broken or getattr(conn, "closed", False) or getattr(conn, "broken", False):
            with self._lock:
                self._stats["discarded"] += 1
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            with self._lock:
                self._stats["discarded"] += 1
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                **self._stats,
                "max_size": self.max_size,
                "idle": self._idle.qsize(),
            }


class PostgresLedger:
    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool_size: int = 8,
        artifact_path: Path | str | None = None,
    ):
        self.dsn = dsn or os.environ["ENTERPRISE_LEDGER_DSN"]
        self.path = (
            Path(artifact_path)
            if artifact_path is not None
            else Path(os.getenv("ENTERPRISE_LEDGER_ARTIFACT_DIR", ".local/postgres-ledger")) / "ledger.db"
        )
        self._pool = _ConnectionPool(self.dsn, max_size=pool_size)
        with self.db() as db:
            db.execute("""
            CREATE TABLE IF NOT EXISTS task (
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, business TEXT NOT NULL,
              request_key TEXT NOT NULL, input_json TEXT NOT NULL, input_hash TEXT NOT NULL,
              state TEXT NOT NULL DEFAULT 'CREATED', version INTEGER NOT NULL DEFAULT 0,
              attempts INTEGER NOT NULL DEFAULT 0, run_id TEXT, lease_until DOUBLE PRECISION,
              result_json TEXT, error_code TEXT, created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL,
              UNIQUE(owner, request_key));
            CREATE INDEX IF NOT EXISTS task_owner ON task(owner, created);
            CREATE TABLE IF NOT EXISTS task_event (
              seq BIGSERIAL PRIMARY KEY, task_id TEXT NOT NULL,
              name TEXT NOT NULL, detail_json TEXT NOT NULL, at DOUBLE PRECISION NOT NULL);
            CREATE TABLE IF NOT EXISTS simulated_access (
              employee_id BIGINT NOT NULL, department_id BIGINT NOT NULL,
              active INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(employee_id, department_id));
            CREATE TABLE IF NOT EXISTS handover (
              transfer_id BIGINT PRIMARY KEY, task_id TEXT NOT NULL, employee_id BIGINT NOT NULL,
              target_department_id BIGINT NOT NULL, state TEXT NOT NULL, created DOUBLE PRECISION NOT NULL);
            CREATE TABLE IF NOT EXISTS simulation_audit (
              id BIGSERIAL PRIMARY KEY, task_id TEXT NOT NULL UNIQUE,
              actor TEXT NOT NULL, action TEXT NOT NULL, payload_json TEXT NOT NULL, at DOUBLE PRECISION NOT NULL);
            CREATE TABLE IF NOT EXISTS procedural_memory (
              owner TEXT NOT NULL, business TEXT NOT NULL, code TEXT NOT NULL,
              source_task TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL,
              recipe_sha256 TEXT, approved_version INTEGER, created DOUBLE PRECISION, revoked DOUBLE PRECISION,
              PRIMARY KEY(owner, business, code));
            CREATE TABLE IF NOT EXISTS simulation_receipt (
              transfer_id BIGINT PRIMARY KEY, payload_json TEXT NOT NULL, created DOUBLE PRECISION NOT NULL);
            CREATE TABLE IF NOT EXISTS handover_ack (
              transfer_id BIGINT PRIMARY KEY, actor TEXT NOT NULL, recorded DOUBLE PRECISION NOT NULL);
            CREATE TABLE IF NOT EXISTS context_snapshot (
              id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL,
              original_json TEXT NOT NULL, selected_json TEXT, metadata_json TEXT NOT NULL,
              created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION NOT NULL);
            CREATE INDEX IF NOT EXISTS context_task ON context_snapshot(task_id, created);
            """)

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
            logger.warning("PostgresLedger storage failure: %s", type(exc).__name__)
            raise LedgerError("TASK_STORAGE_UNAVAILABLE", 503) from None

    def _event(self, db, task_id, name, detail=None):
        db.execute(
            "INSERT INTO task_event(task_id,name,detail_json,at) VALUES(%s,%s,%s,%s)",
            (task_id, name, encode(detail or {}), time.time()),
        )

    def _get(self, db, task_id, owner, *, for_update: bool = False):
        sql = "SELECT * FROM task WHERE id=%s AND owner=%s" + (" FOR UPDATE" if for_update else "")
        row = db.execute(sql, (task_id, owner)).fetchone()
        if not row:
            raise LedgerError("TASK_NOT_FOUND", 404)
        return dict(row)

    def get(self, task_id, owner):
        with self.db() as db:
            return self._get(db, task_id, owner)

    def list(self, owner):
        with self.db() as db:
            return [dict(x) for x in db.execute(
                "SELECT * FROM task WHERE owner=%s ORDER BY created DESC LIMIT 50", (owner,)
            )]

    def create(self, owner, data):
        value = data.model_dump(mode="json")
        with self.db() as db:
            existing = db.execute(
                "SELECT * FROM task WHERE owner=%s AND request_key=%s FOR UPDATE",
                (owner, value["request_key"]),
            ).fetchone()
            if existing:
                if existing["input_hash"] != digest(value):
                    raise LedgerError("IDEMPOTENCY_CONFLICT")
                return dict(existing)
            task_id = str(uuid4())
            now = time.time()
            db.execute(
                "INSERT INTO task(id,owner,business,request_key,input_json,input_hash,created,updated) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (task_id, owner, value["business"], value["request_key"],
                 encode(value), digest(value), now, now),
            )
            self._event(db, task_id, "CREATED")
            return self._get(db, task_id, owner)

    def claim(self, task_id, owner, version, *, lease_seconds: float = 120.0):
        with self.db() as db:
            row = self._get(db, task_id, owner, for_update=True)
            now = time.time()
            if row["version"] != version:
                raise LedgerError("STALE_TASK")
            if row["state"] in ("COMPLETED", "CANCELLED"):
                raise LedgerError("TERMINAL_TASK")
            if row["state"] == "RUNNING" and row["lease_until"] > now:
                raise LedgerError("TASK_BUSY")
            if row["attempts"] >= 5:
                raise LedgerError("ATTEMPT_BUDGET_EXHAUSTED")
            active = db.execute(
                "SELECT COUNT(*) AS cnt FROM task WHERE owner=%s AND state='RUNNING' AND lease_until>%s",
                (owner, now),
            ).fetchone()["cnt"]
            if active >= 2:
                raise LedgerError("OWNER_CAPACITY_REACHED", 429)
            run_id = str(uuid4())
            db.execute(
                "UPDATE task SET state='RUNNING',version=version+1,attempts=attempts+1,"
                "run_id=%s,lease_until=%s,updated=%s,error_code=NULL WHERE id=%s",
                (run_id, now + float(lease_seconds), now, task_id),
            )
            self._event(db, task_id, "RUN_STARTED", {"attempt": row["attempts"] + 1})
            return run_id

    def claim_next(self, worker_id, *, business=None, owner=None, lease_seconds: float = 120.0):
        """Non-blocking multi-worker dequeue via PostgreSQL `FOR UPDATE SKIP LOCKED`."""
        with self.db() as db:
            now = time.time()
            clauses = [
                "(state='CREATED' OR (state='RUNNING' AND lease_until<=%s))",
                "attempts < 5",
                "(SELECT COUNT(*) FROM task t2 WHERE t2.owner=task.owner AND t2.state='RUNNING' AND t2.lease_until>%s) < 2",
            ]
            params: list = [now, now]
            if business is not None:
                clauses.append("business=%s")
                params.append(business)
            if owner is not None:
                clauses.append("owner=%s")
                params.append(owner)
            sql = (
                f"SELECT * FROM task WHERE {' AND '.join(clauses)} "
                "ORDER BY created ASC FOR UPDATE OF task SKIP LOCKED LIMIT 1"
            )
            row = db.execute(sql, params).fetchone()
            if not row:
                return None
            prior_state = row["state"]
            run_id = f"{worker_id}:{uuid4()}"
            lease_until = now + float(lease_seconds)
            db.execute(
                "UPDATE task SET state='RUNNING',version=version+1,attempts=attempts+1,"
                "run_id=%s,lease_until=%s,updated=%s,error_code=NULL WHERE id=%s",
                (run_id, lease_until, now, row["id"]),
            )
            ev = "LEASE_TAKEN_OVER" if prior_state == "RUNNING" else "RUN_STARTED"
            self._event(db, row["id"], ev, {"attempt": row["attempts"] + 1, "worker_id": worker_id})
            claimed = self._get(db, row["id"], row["owner"])
            claimed["takeover"] = prior_state == "RUNNING"
            return claimed

    def renew_lease(self, task_id, run_id, *, lease_seconds: float = 120.0, record_event: bool = False):
        """Renew worker lease atomically while validating ownership and unexpired lease."""
        with self.db() as db:
            now = time.time()
            new_lease = now + float(lease_seconds)
            cur = db.execute(
                "UPDATE task SET lease_until=%s,updated=%s WHERE id=%s AND run_id=%s AND state='RUNNING' AND lease_until>%s",
                (new_lease, now, task_id, run_id, now),
            )
            if cur.rowcount != 1:
                raise LedgerError("LEASE_LOST")
            if record_event:
                self._event(db, task_id, "LEASE_RENEWED", {"lease_until": new_lease})
            return new_lease

    def event(self, task_id, run_id, name, detail=None):
        with self.db() as db:
            if not db.execute(
                "SELECT 1 FROM task WHERE id=%s AND run_id=%s AND state='RUNNING' AND lease_until>%s",
                (task_id, run_id, time.time()),
            ).fetchone():
                raise LedgerError("LEASE_LOST")
            self._event(db, task_id, name, detail)

    def finish(self, task_id, run_id, state, result=None, error_code=None):
        with self.db() as db:
            now = time.time()
            cur = db.execute(
                "UPDATE task SET state=%s,result_json=%s,error_code=%s,run_id=NULL,lease_until=NULL,"
                "version=version+1,updated=%s WHERE id=%s AND run_id=%s AND state='RUNNING' AND lease_until>%s",
                (state, encode(result) if result else None, error_code, now, task_id, run_id, now),
            )
            if cur.rowcount != 1:
                raise LedgerError("LEASE_LOST")
            self._event(db, task_id, state, {"error_code": error_code} if error_code else {})

    def cancel(self, task_id, owner, version):
        with self.db() as db:
            row = self._get(db, task_id, owner, for_update=True)
            if row["version"] != version or row["state"] in ("COMPLETED", "CANCELLED"):
                raise LedgerError("STALE_OR_TERMINAL_TASK")
            db.execute(
                "UPDATE task SET state='CANCELLED',version=version+1,run_id=NULL,lease_until=NULL,updated=%s WHERE id=%s",
                (time.time(), task_id),
            )
            self._event(db, task_id, "CANCELLED")

    def events(self, task_id):
        with self.db() as db:
            return [{**dict(x), "detail": json.loads(x["detail_json"])} for x in db.execute(
                "SELECT seq,name,detail_json,at FROM task_event WHERE task_id=%s ORDER BY seq LIMIT 300",
                (task_id,),
            )]

    def simulation(self, employee_id, source, initialize=False):
        with self.db() as db:
            if initialize:
                db.execute(
                    "INSERT INTO simulated_access(employee_id,department_id,active) VALUES(%s,%s,1) "
                    "ON CONFLICT DO NOTHING",
                    (employee_id, source),
                )
            return [dict(x) for x in db.execute(
                "SELECT * FROM simulated_access WHERE employee_id=%s ORDER BY department_id", (employee_id,)
            )]

    def execute_simulation(self, task_id, owner, version, expected_snapshot):
        with self.db() as db:
            row = self._get(db, task_id, owner, for_update=True)
            if row["state"] == "COMPLETED":
                if version != row["version"] - 1:
                    raise LedgerError("STALE_TASK")
                return json.loads(row["result_json"])
            if row["state"] != "WAITING_CONFIRMATION" or row["version"] != version:
                raise LedgerError("STALE_OR_UNREADY_TASK")
            report = json.loads(row["result_json"])
            if row["business"] != "access_handover" or report["snapshot_hash"] != expected_snapshot:
                raise LedgerError("BUSINESS_SNAPSHOT_CHANGED")
            plan = report["plan"]
            current = [dict(x) for x in db.execute(
                "SELECT * FROM simulated_access WHERE employee_id=%s ORDER BY department_id FOR UPDATE",
                (plan["employee_id"],),
            )]
            if digest(current) != plan["access_hash"]:
                raise LedgerError("SIMULATED_ACCESS_CHANGED")
            prior = db.execute(
                "SELECT payload_json FROM simulation_receipt WHERE transfer_id=%s",
                (plan["transfer_id"],),
            ).fetchone()
            if prior:
                report["receipt"] = json.loads(prior["payload_json"])
                db.execute(
                    "UPDATE task SET state='COMPLETED',result_json=%s,version=version+1,updated=%s WHERE id=%s",
                    (encode(report), time.time(), task_id),
                )
                self._event(db, task_id, "SIMULATION_ALREADY_APPLIED", {"transfer_id": plan["transfer_id"]})
                return report
            now = time.time()
            db.execute(
                "UPDATE simulated_access SET active=0,version=version+1 WHERE employee_id=%s AND department_id=%s AND active=1",
                (plan["employee_id"], plan["source_department_id"]),
            )
            db.execute(
                "INSERT INTO handover(transfer_id,task_id,employee_id,target_department_id,state,created) "
                "VALUES(%s,%s,%s,%s,'OPEN',%s) ON CONFLICT DO NOTHING",
                (plan["transfer_id"], task_id, plan["employee_id"], plan["target_department_id"], now),
            )
            active = db.execute(
                "SELECT active FROM simulated_access WHERE employee_id=%s AND department_id=%s",
                (plan["employee_id"], plan["source_department_id"]),
            ).fetchone()
            if not active or active["active"]:
                raise LedgerError("POSTCONDITION_FAILED")
            receipt = {
                "simulation_only": True,
                "revoked_department_id": plan["source_department_id"],
                "handover_transfer_id": plan["transfer_id"],
                "handover_state": "OPEN",
                "target_access_granted": False,
                "postcondition_passed": True,
            }
            db.execute(
                "INSERT INTO simulation_audit(task_id,actor,action,payload_json,at) VALUES(%s,%s,%s,%s,%s)",
                (task_id, owner, "SIMULATED_REVOKE_AND_HANDOVER", encode(receipt), now),
            )
            db.execute(
                "INSERT INTO simulation_receipt(transfer_id,payload_json,created) VALUES(%s,%s,%s)",
                (plan["transfer_id"], encode(receipt), now),
            )
            report["receipt"] = receipt
            db.execute(
                "UPDATE task SET state='COMPLETED',result_json=%s,version=version+1,updated=%s WHERE id=%s",
                (encode(report), now, task_id),
            )
            self._event(db, task_id, "SIMULATION_COMMITTED", receipt)
            return report

    def remember(self, task_id, owner, version, code=None):
        from enterprise_agents.procedures import DEFAULTS, spec
        with self.db() as db:
            row = self._get(db, task_id, owner, for_update=True)
            if row["version"] != version or row["state"] not in ("COMPLETED", "WAITING_CONFIRMATION", "BLOCKED"):
                raise LedgerError("MEMORY_NOT_READY")
            code = code or DEFAULTS[row["business"]]
            recipe = spec(code)
            if not recipe or recipe["business"] != row["business"]:
                raise LedgerError("MEMORY_RECIPE_INVALID", 422)
            now = time.time()
            db.execute(
                """INSERT INTO procedural_memory(owner,business,code,source_task,expires,recipe_sha256,approved_version,created,revoked)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,NULL) ON CONFLICT(owner,business,code) DO UPDATE SET
                   source_task=EXCLUDED.source_task,expires=EXCLUDED.expires,recipe_sha256=EXCLUDED.recipe_sha256,
                   approved_version=EXCLUDED.approved_version,created=EXCLUDED.created,revoked=NULL""",
                (owner, row["business"], code, task_id, now + 30 * 86400, recipe["sha256"], version, now),
            )
            self._event(db, task_id, "PROCEDURAL_MEMORY_APPROVED", {"code": code, "sha256": recipe["sha256"]})

    def acknowledge_handover(self, task_id, owner, version):
        with self.db() as db:
            row = self._get(db, task_id, owner, for_update=True)
            if row["state"] != "COMPLETED" or row["business"] != "access_handover":
                raise LedgerError("HANDOVER_NOT_READY")
            report = json.loads(row["result_json"])
            transfer_id = report["plan"]["transfer_id"]
            prior = db.execute("SELECT 1 FROM handover_ack WHERE transfer_id=%s", (transfer_id,)).fetchone()
            if prior:
                if report["receipt"]["handover_state"] != "COMPLETED":
                    if row["version"] != version:
                        raise LedgerError("STALE_TASK")
                    report["receipt"]["handover_state"] = "COMPLETED"
                    db.execute(
                        "UPDATE task SET result_json=%s,version=version+1,updated=%s WHERE id=%s",
                        (encode(report), time.time(), task_id),
                    )
                return
            if row["version"] != version:
                raise LedgerError("STALE_TASK")
            now = time.time()
            db.execute("INSERT INTO handover_ack(transfer_id,actor,recorded) VALUES(%s,%s,%s)", (transfer_id, owner, now))
            db.execute("UPDATE handover SET state='COMPLETED' WHERE transfer_id=%s", (transfer_id,))
            report["receipt"]["handover_state"] = "COMPLETED"
            db.execute("UPDATE simulation_receipt SET payload_json=%s WHERE transfer_id=%s", (encode(report["receipt"]), transfer_id))
            db.execute("UPDATE task SET result_json=%s,version=version+1,updated=%s WHERE id=%s", (encode(report), now, task_id))
            self._event(db, task_id, "HANDOVER_ACKNOWLEDGED", {"transfer_id": transfer_id, "actor": owner})

    def memories(self, owner, business):
        with self.db() as db:
            return [dict(x) for x in db.execute(
                "SELECT code,source_task,expires,recipe_sha256,approved_version,created "
                "FROM procedural_memory WHERE owner=%s AND business=%s AND revoked IS NULL AND expires>%s",
                (owner, business, time.time()),
            )]

    def revoke_memory(self, owner, business, code):
        with self.db() as db:
            row = db.execute(
                "SELECT source_task FROM procedural_memory WHERE owner=%s AND business=%s AND code=%s AND revoked IS NULL FOR UPDATE",
                (owner, business, code),
            ).fetchone()
            if not row:
                raise LedgerError("MEMORY_NOT_FOUND", 404)
            db.execute(
                "UPDATE procedural_memory SET revoked=%s WHERE owner=%s AND business=%s AND code=%s",
                (time.time(), owner, business, code),
            )
            self._event(db, row["source_task"], "PROCEDURAL_MEMORY_REVOKED", {"code": code})

    def save_context(self, task_id, run_id, original, selected=None, metadata=None):
        from enterprise_agents.sensitive import reject_secrets
        reject_secrets(original)
        reject_secrets(selected)
        with self.db() as db:
            now = time.time()
            if not db.execute(
                "SELECT 1 FROM task WHERE id=%s AND run_id=%s AND state='RUNNING' AND lease_until>%s",
                (task_id, run_id, now),
            ).fetchone():
                raise LedgerError("LEASE_LOST")
            snapshot_id = str(uuid4())
            db.execute("DELETE FROM context_snapshot WHERE expires<=%s", (now,))
            db.execute(
                "INSERT INTO context_snapshot VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (snapshot_id, task_id, run_id, encode(original),
                 encode(selected) if selected is not None else None,
                 encode(metadata or {}), now, now + 30 * 86400),
            )
            self._event(db, task_id, "CONTEXT_SAVED", {"snapshot_id": snapshot_id, **(metadata or {})})
            return snapshot_id

    def contexts(self, task_id, owner, snapshot_id=None):
        with self.db() as db:
            self._get(db, task_id, owner)
            now = time.time()
            if snapshot_id is not None:
                row = db.execute(
                    "SELECT * FROM context_snapshot WHERE task_id=%s AND id=%s AND expires>%s",
                    (task_id, snapshot_id, now),
                ).fetchone()
                if not row:
                    raise LedgerError("CONTEXT_NOT_FOUND", 404)
                return {
                    "id": row["id"],
                    "original": json.loads(row["original_json"]),
                    "selected": json.loads(row["selected_json"]) if row["selected_json"] else None,
                    "metadata": json.loads(row["metadata_json"]),
                    "expires": row["expires"],
                }
            return [{
                "id": x["id"],
                "created": x["created"],
                "expires": x["expires"],
                "metadata": json.loads(x["metadata_json"]),
            } for x in db.execute(
                "SELECT id,created,expires,metadata_json FROM context_snapshot WHERE task_id=%s AND expires>%s ORDER BY created DESC LIMIT 20",
                (task_id, now),
            )]
