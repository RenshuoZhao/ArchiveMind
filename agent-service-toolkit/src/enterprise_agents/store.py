"""SQLite single-host task ledger. Leases fence stale workers; credentials never enter this DB."""
import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)


class LedgerError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class Ledger:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv("ENTERPRISE_LEDGER_PATH", str(
            Path(__file__).resolve().parents[2] / ".local/enterprise-ledger.sqlite3")))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise LedgerError("TASK_STORAGE_UNAVAILABLE", 503) from None
        # Journal mode is set once, here, and never again on a per-connection basis.
        # WAL was measured to be unusable for this ledger on Windows: with four concurrent
        # short-lived connections the shared-memory file is created and removed on every
        # open/close, and BEGIN IMMEDIATE then fails with SQLITE_READONLY instead of waiting
        # for the write lock (410 errors in 200 rounds; zero after switching to DELETE).
        # See docs/59 for the measurements.
        with self.db(journal="DELETE") as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS task (
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, business TEXT NOT NULL,
              request_key TEXT NOT NULL, input_json TEXT NOT NULL, input_hash TEXT NOT NULL,
              state TEXT NOT NULL DEFAULT 'CREATED', version INTEGER NOT NULL DEFAULT 0,
              attempts INTEGER NOT NULL DEFAULT 0, run_id TEXT, lease_until REAL,
              result_json TEXT, error_code TEXT, created REAL NOT NULL, updated REAL NOT NULL,
              UNIQUE(owner,request_key));
            CREATE INDEX IF NOT EXISTS task_owner ON task(owner,created);
            CREATE TABLE IF NOT EXISTS task_event (
              seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
              name TEXT NOT NULL, detail_json TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS simulated_access (
              employee_id INTEGER NOT NULL, department_id INTEGER NOT NULL,
              active INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(employee_id,department_id));
            CREATE TABLE IF NOT EXISTS handover (
              transfer_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, employee_id INTEGER NOT NULL,
              target_department_id INTEGER NOT NULL, state TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS simulation_audit (
              id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL UNIQUE,
              actor TEXT NOT NULL, action TEXT NOT NULL, payload_json TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS procedural_memory (
              owner TEXT NOT NULL, business TEXT NOT NULL, code TEXT NOT NULL,
              source_task TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(owner,business,code));
            CREATE TABLE IF NOT EXISTS simulation_receipt (
              transfer_id INTEGER PRIMARY KEY, payload_json TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS handover_ack (
              transfer_id INTEGER PRIMARY KEY, actor TEXT NOT NULL, recorded REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS context_snapshot (
              id TEXT PRIMARY KEY, task_id TEXT NOT NULL, run_id TEXT NOT NULL,
              original_json TEXT NOT NULL, selected_json TEXT, metadata_json TEXT NOT NULL,
              created REAL NOT NULL, expires REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS context_task ON context_snapshot(task_id,created);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {x["name"] for x in db.execute("PRAGMA table_info(procedural_memory)")}
            for name, declaration in (("recipe_sha256", "TEXT"), ("approved_version", "INTEGER"),
                                      ("created", "REAL"), ("revoked", "REAL")):
                if name not in columns:
                    db.execute(f"ALTER TABLE procedural_memory ADD COLUMN {name} {declaration}")

    @contextmanager
    def db(self, journal=None):
        db = None
        failed = False
        stage = 'connect'
        failure_stage = None
        try:
            try:
                db = sqlite3.connect(self.path, timeout=10)
                db.row_factory = sqlite3.Row
                if journal == "DELETE":
                    # Only the constructor asks for this. Setting a journal mode needs an
                    # exclusive lock; doing it on every open is what made concurrent writers
                    # collide in the first place.
                    stage = 'journal_mode'
                    db.execute("PRAGMA journal_mode=DELETE")
                stage = 'busy_timeout'
                db.execute("PRAGMA busy_timeout=10000")
                stage = 'transaction'
                yield db
                stage = 'commit'
                db.commit()
            except BaseException:
                failed = True
                failure_stage = stage
                if db is not None:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass  # Cleanup must not replace the original error/cancellation.
                raise
            finally:
                if db is not None:
                    try:
                        stage = 'close'
                        db.close()
                    except sqlite3.Error:
                        if not failed:
                            raise
        except sqlite3.Error as exc:
            # A storage fault is not a task-version conflict. Keep SQL, paths and
            # engine details out of the public exception, and never retry writes.
            error_code = getattr(exc, 'sqlite_errorcode', None)
            if type(error_code) is not int:
                error_code = None
            logger.warning('Ledger storage failure: stage=%s sqlite_errorcode=%s',
                           failure_stage or stage, error_code)
            raise LedgerError("TASK_STORAGE_UNAVAILABLE", 503) from None

    def _event(self, db, task_id, name, detail=None):
        db.execute("INSERT INTO task_event(task_id,name,detail_json,at) VALUES(?,?,?,?)",
                   (task_id, name, encode(detail or {}), time.time()))

    def _get(self, db, task_id, owner):
        row = db.execute("SELECT * FROM task WHERE id=? AND owner=?", (task_id, owner)).fetchone()
        if not row:
            raise LedgerError("TASK_NOT_FOUND", 404)
        return dict(row)

    def get(self, task_id, owner):
        with self.db() as db:
            return self._get(db, task_id, owner)

    def list(self, owner):
        with self.db() as db:
            return [dict(x) for x in db.execute(
                "SELECT * FROM task WHERE owner=? ORDER BY created DESC LIMIT 50", (owner,))]

    def create(self, owner, data):
        value = data.model_dump(mode="json")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM task WHERE owner=? AND request_key=?",
                                  (owner, value["request_key"])).fetchone()
            if existing:
                if existing["input_hash"] != digest(value):
                    raise LedgerError("IDEMPOTENCY_CONFLICT")
                return dict(existing)
            task_id = str(uuid4())
            now = time.time()
            db.execute("INSERT INTO task(id,owner,business,request_key,input_json,input_hash,created,updated) VALUES(?,?,?,?,?,?,?,?)",
                       (task_id, owner, value["business"], value["request_key"], encode(value), digest(value), now, now))
            self._event(db, task_id, "CREATED")
            return self._get(db, task_id, owner)

    def claim(self, task_id, owner, version, *, lease_seconds: float = 120.0):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, task_id, owner)
            now = time.time()
            if row["version"] != version:
                raise LedgerError("STALE_TASK")
            if row["state"] in ("COMPLETED", "CANCELLED"):
                raise LedgerError("TERMINAL_TASK")
            if row["state"] == "RUNNING" and row["lease_until"] > now:
                raise LedgerError("TASK_BUSY")
            if row["attempts"] >= 5:
                raise LedgerError("ATTEMPT_BUDGET_EXHAUSTED")
            active = db.execute("SELECT COUNT(*) FROM task WHERE owner=? AND state='RUNNING' AND lease_until>?",
                                (owner, now)).fetchone()[0]
            if active >= 2:
                raise LedgerError("OWNER_CAPACITY_REACHED", 429)
            run_id = str(uuid4())
            db.execute("UPDATE task SET state='RUNNING',version=version+1,attempts=attempts+1,run_id=?,lease_until=?,updated=?,error_code=NULL WHERE id=?",
                       (run_id, now + float(lease_seconds), now, task_id))
            self._event(db, task_id, "RUN_STARTED", {"attempt": row["attempts"] + 1})
            return run_id

    def claim_next(self, worker_id, *, business=None, owner=None, lease_seconds: float = 120.0):
        """Atomically dequeue the oldest runnable or lease-expired task respecting per-owner limits."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            clauses = [
                "(state='CREATED' OR (state='RUNNING' AND lease_until<=?))",
                "attempts < 5",
                "(SELECT COUNT(*) FROM task t2 WHERE t2.owner=task.owner AND t2.state='RUNNING' AND t2.lease_until>?) < 2",
            ]
            params: list = [now, now]
            if business is not None:
                clauses.append("business=?")
                params.append(business)
            if owner is not None:
                clauses.append("owner=?")
                params.append(owner)
            sql = f"SELECT * FROM task WHERE {' AND '.join(clauses)} ORDER BY created ASC LIMIT 1"
            row = db.execute(sql, params).fetchone()
            if not row:
                return None
            prior_state = row["state"]
            run_id = f"{worker_id}:{uuid4()}"
            lease_until = now + float(lease_seconds)
            db.execute(
                "UPDATE task SET state='RUNNING',version=version+1,attempts=attempts+1,"
                "run_id=?,lease_until=?,updated=?,error_code=NULL WHERE id=? AND version=?",
                (run_id, lease_until, now, row["id"], row["version"]),
            )
            ev = "LEASE_TAKEN_OVER" if prior_state == "RUNNING" else "RUN_STARTED"
            self._event(db, row["id"], ev, {"attempt": row["attempts"] + 1, "worker_id": worker_id})
            claimed = self._get(db, row["id"], row["owner"])
            claimed["takeover"] = prior_state == "RUNNING"
            return claimed

    def renew_lease(self, task_id, run_id, *, lease_seconds: float = 120.0, record_event: bool = False):
        """Extend active worker lease only if the worker still owns the current run_id."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            new_lease = now + float(lease_seconds)
            changed = db.execute(
                "UPDATE task SET lease_until=?,updated=? WHERE id=? AND run_id=? AND state='RUNNING' AND lease_until>?",
                (new_lease, now, task_id, run_id, now),
            )
            if changed.rowcount != 1:
                raise LedgerError("LEASE_LOST")
            if record_event:
                self._event(db, task_id, "LEASE_RENEWED", {"lease_until": new_lease})
            return new_lease

    def event(self, task_id, run_id, name, detail=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM task WHERE id=? AND run_id=? AND state='RUNNING' AND lease_until>?",
                              (task_id, run_id, time.time())).fetchone():
                raise LedgerError("LEASE_LOST")
            self._event(db, task_id, name, detail)

    def finish(self, task_id, run_id, state, result=None, error_code=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE task SET state=?,result_json=?,error_code=?,run_id=NULL,lease_until=NULL,version=version+1,updated=? WHERE id=? AND run_id=? AND state='RUNNING' AND lease_until>?",
                (state, encode(result) if result else None, error_code, time.time(), task_id, run_id, time.time()))
            if changed.rowcount != 1:
                raise LedgerError("LEASE_LOST")
            self._event(db, task_id, state, {"error_code": error_code} if error_code else {})

    def cancel(self, task_id, owner, version):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, task_id, owner)
            if row["version"] != version or row["state"] in ("COMPLETED", "CANCELLED"):
                raise LedgerError("STALE_OR_TERMINAL_TASK")
            db.execute("UPDATE task SET state='CANCELLED',version=version+1,run_id=NULL,lease_until=NULL,updated=? WHERE id=?",
                       (time.time(), task_id))
            self._event(db, task_id, "CANCELLED")

    def events(self, task_id):
        with self.db() as db:
            return [{**dict(x), "detail": json.loads(x["detail_json"])} for x in db.execute(
                "SELECT seq,name,detail_json,at FROM task_event WHERE task_id=? ORDER BY seq LIMIT 300", (task_id,))]

    def simulation(self, employee_id, source, initialize=False):
        with self.db() as db:
            if initialize:
                # Explicitly seeded as hypothetical previous-department access, never a real account.
                db.execute("INSERT OR IGNORE INTO simulated_access(employee_id,department_id,active) VALUES(?,?,1)",
                           (employee_id, source))
            return [dict(x) for x in db.execute("SELECT * FROM simulated_access WHERE employee_id=? ORDER BY department_id", (employee_id,))]

    def execute_simulation(self, task_id, owner, version, expected_snapshot):
        """Effect, audit receipt and terminal task state commit atomically in this SIMULATOR only."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, task_id, owner)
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
            current = [dict(x) for x in db.execute("SELECT * FROM simulated_access WHERE employee_id=? ORDER BY department_id", (plan["employee_id"],))]
            if digest(current) != plan["access_hash"]:
                raise LedgerError("SIMULATED_ACCESS_CHANGED")
            prior = db.execute("SELECT payload_json FROM simulation_receipt WHERE transfer_id=?", (plan["transfer_id"],)).fetchone()
            if prior:
                report["receipt"] = json.loads(prior["payload_json"])
                db.execute("UPDATE task SET state='COMPLETED',result_json=?,version=version+1,updated=? WHERE id=?",
                           (encode(report), time.time(), task_id))
                self._event(db, task_id, "SIMULATION_ALREADY_APPLIED", {"transfer_id": plan["transfer_id"]})
                return report
            db.execute("UPDATE simulated_access SET active=0,version=version+1 WHERE employee_id=? AND department_id=? AND active=1",
                       (plan["employee_id"], plan["source_department_id"]))
            db.execute("INSERT OR IGNORE INTO handover(transfer_id,task_id,employee_id,target_department_id,state,created) VALUES(?,?,?,?,?,?)",
                       (plan["transfer_id"], task_id, plan["employee_id"], plan["target_department_id"], "OPEN", time.time()))
            active = db.execute("SELECT active FROM simulated_access WHERE employee_id=? AND department_id=?",
                                (plan["employee_id"], plan["source_department_id"])).fetchone()
            if not active or active["active"]:
                raise LedgerError("POSTCONDITION_FAILED")
            receipt = {"simulation_only": True, "revoked_department_id": plan["source_department_id"],
                       "handover_transfer_id": plan["transfer_id"], "handover_state": "OPEN",
                       "target_access_granted": False, "postcondition_passed": True}
            db.execute("INSERT INTO simulation_audit(task_id,actor,action,payload_json,at) VALUES(?,?,?,?,?)",
                       (task_id, owner, "SIMULATED_REVOKE_AND_HANDOVER", encode(receipt), time.time()))
            db.execute("INSERT INTO simulation_receipt(transfer_id,payload_json,created) VALUES(?,?,?)",
                       (plan["transfer_id"], encode(receipt), time.time()))
            report["receipt"] = receipt
            db.execute("UPDATE task SET state='COMPLETED',result_json=?,version=version+1,updated=? WHERE id=?",
                       (encode(report), time.time(), task_id))
            self._event(db, task_id, "SIMULATION_COMMITTED", receipt)
            return report

    def remember(self, task_id, owner, version, code=None):
        from enterprise_agents.procedures import DEFAULTS, spec
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, task_id, owner)
            if row["version"] != version or row["state"] not in ("COMPLETED", "WAITING_CONFIRMATION", "BLOCKED"):
                raise LedgerError("MEMORY_NOT_READY")
            # Fixed, reviewed procedural recipe only. No names, raw prompts, model prose or live facts.
            code = code or DEFAULTS[row["business"]]
            recipe = spec(code)
            if not recipe or recipe["business"] != row["business"]:
                raise LedgerError("MEMORY_RECIPE_INVALID", 422)
            now = time.time()
            db.execute("""INSERT INTO procedural_memory(owner,business,code,source_task,expires,recipe_sha256,approved_version,created,revoked)
                VALUES(?,?,?,?,?,?,?,?,NULL) ON CONFLICT(owner,business,code) DO UPDATE SET
                source_task=excluded.source_task,expires=excluded.expires,recipe_sha256=excluded.recipe_sha256,
                approved_version=excluded.approved_version,created=excluded.created,revoked=NULL""",
                (owner, row["business"], code, task_id, now + 30 * 86400, recipe["sha256"], version, now))
            self._event(db, task_id, "PROCEDURAL_MEMORY_APPROVED", {"code": code, "sha256": recipe["sha256"]})

    def acknowledge_handover(self, task_id, owner, version):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, task_id, owner)
            if row["state"] != "COMPLETED" or row["business"] != "access_handover":
                raise LedgerError("HANDOVER_NOT_READY")
            report = json.loads(row["result_json"])
            transfer_id = report["plan"]["transfer_id"]
            prior = db.execute("SELECT 1 FROM handover_ack WHERE transfer_id=?", (transfer_id,)).fetchone()
            if prior:
                if report["receipt"]["handover_state"] != "COMPLETED":
                    if row["version"] != version:
                        raise LedgerError("STALE_TASK")
                    report["receipt"]["handover_state"] = "COMPLETED"
                    db.execute("UPDATE task SET result_json=?,version=version+1,updated=? WHERE id=?",
                               (encode(report), time.time(), task_id))
                return  # Existing human acknowledgement; never duplicate it.
            if row["version"] != version:
                raise LedgerError("STALE_TASK")
            db.execute("INSERT INTO handover_ack(transfer_id,actor,recorded) VALUES(?,?,?)", (transfer_id, owner, time.time()))
            db.execute("UPDATE handover SET state='COMPLETED' WHERE transfer_id=?", (transfer_id,))
            report["receipt"]["handover_state"] = "COMPLETED"
            db.execute("UPDATE simulation_receipt SET payload_json=? WHERE transfer_id=?", (encode(report["receipt"]), transfer_id))
            db.execute("UPDATE task SET result_json=?,version=version+1,updated=? WHERE id=?", (encode(report), time.time(), task_id))
            self._event(db, task_id, "HANDOVER_ACKNOWLEDGED", {"transfer_id": transfer_id, "actor": owner})

    def memories(self, owner, business):
        with self.db() as db:
            return [dict(x) for x in db.execute("SELECT code,source_task,expires,recipe_sha256,approved_version,created FROM procedural_memory WHERE owner=? AND business=? AND revoked IS NULL AND expires>?",
                                               (owner, business, time.time()))]

    def revoke_memory(self, owner, business, code):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT source_task FROM procedural_memory WHERE owner=? AND business=? AND code=? AND revoked IS NULL",
                             (owner, business, code)).fetchone()
            if not row:
                raise LedgerError("MEMORY_NOT_FOUND", 404)
            db.execute("UPDATE procedural_memory SET revoked=? WHERE owner=? AND business=? AND code=?",
                       (time.time(), owner, business, code))
            self._event(db, row["source_task"], "PROCEDURAL_MEMORY_REVOKED", {"code": code})

    def save_context(self, task_id, run_id, original, selected=None, metadata=None):
        from enterprise_agents.sensitive import reject_secrets
        reject_secrets(original)
        reject_secrets(selected)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM task WHERE id=? AND run_id=? AND state='RUNNING' AND lease_until>?",
                              (task_id, run_id, time.time())).fetchone():
                raise LedgerError("LEASE_LOST")
            snapshot_id, now = str(uuid4()), time.time()
            db.execute("DELETE FROM context_snapshot WHERE expires<=?", (now,))
            db.execute("INSERT INTO context_snapshot VALUES(?,?,?,?,?,?,?,?)", (snapshot_id, task_id, run_id,
                encode(original), encode(selected) if selected is not None else None, encode(metadata or {}), now, now + 30*86400))
            self._event(db, task_id, "CONTEXT_SAVED", {"snapshot_id": snapshot_id, **(metadata or {})})
            return snapshot_id

    def contexts(self, task_id, owner, snapshot_id=None):
        with self.db() as db:
            self._get(db, task_id, owner)
            if snapshot_id is not None:
                row = db.execute("SELECT * FROM context_snapshot WHERE task_id=? AND id=? AND expires>?",
                                 (task_id, snapshot_id, time.time())).fetchone()
                if not row:
                    raise LedgerError("CONTEXT_NOT_FOUND", 404)
                return {"id": row["id"], "original": json.loads(row["original_json"]),
                        "selected": json.loads(row["selected_json"]) if row["selected_json"] else None,
                        "metadata": json.loads(row["metadata_json"]), "expires": row["expires"]}
            return [{"id": x["id"], "created": x["created"], "expires": x["expires"],
                     "metadata": json.loads(x["metadata_json"])} for x in db.execute(
                "SELECT id,created,expires,metadata_json FROM context_snapshot WHERE task_id=? AND expires>? ORDER BY created DESC LIMIT 20",
                (task_id, time.time()))]


def open_ledger(path=None):
    dsn = os.getenv("ENTERPRISE_LEDGER_DSN", "").strip()
    if dsn.startswith(("postgresql://", "postgres://")):
        from enterprise_agents.postgres_store import PostgresLedger
        return PostgresLedger(dsn)
    return Ledger(path)
