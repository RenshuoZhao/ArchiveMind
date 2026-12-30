"""Read-only synthetic HTTP backend for real_task_validation_v1.

It serves the frozen RTV1 snapshot to the real `workflow_*` tools. No database,
no writes, no model, no external API. Every non-GET data request is rejected and
recorded as a violation.
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parents[2]
SNAPSHOT = BASE / "archive_eval" / "real_task_validation_v1" / "snapshot.json"
SESSIONS = {"good": "rtv1-reviewer", "good2": "rtv1-reviewer"}
CSRF = "good"


def _src(evidence_id: int) -> str:
    return f"SRC:EV-{evidence_id}"


class RTV1Backend:
    def __init__(self, snapshot_path: Path = SNAPSHOT):
        self.snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        self.tables = self.snapshot["tables"]
        self.departments = {row["id"]: row for row in self.tables["department"]}
        self.employees = {row["id"]: row for row in self.tables["employee"]}
        self.records = {row["id"]: row for row in self.tables["employment_record"]}
        self.employment_evidence = {row["id"]: row for row in self.tables["employment_evidence"]}
        self.transfers = {row["id"]: row for row in self.tables["transfer_request"]}
        self.transfer_evidence = {row["id"]: row for row in self.tables["evidence"]}
        self.reports = {row["id"]: row for row in self.tables["archive_change_report"]}
        self.reviews = {row["id"]: row for row in self.tables["archive_change_review"]}
        self.withdrawals = {row["id"]: row
                            for row in self.tables["archive_change_evidence_withdrawal"]}
        self.reopens = {row["id"]: row for row in self.tables["archive_change_review_reopen"]}
        self.facts = self.tables["employment_fact_version"]
        self.revisions = self.tables["archive_revision"]
        self.violations: list[str] = []
        self.business_calls: list[str] = []
        self.fail_paths: dict[str, tuple[int, dict]] = {}
        self.delay_paths: dict[str, float] = {}

    def dept_name(self, dept_id):
        return self.departments.get(dept_id, {}).get("name", "")

    def record_source(self, record):
        evidence = next((item for item in self.employment_evidence.values()
                         if item["employment_record_id"] == record["id"]), None)
        if evidence:
            return _src(evidence["id"])
        transfer = next((item for item in self.transfers.values()
                         if item["employee_id"] == record["employee_id"]
                         and item["effective_date"] == record["valid_from"]), None)
        if transfer:
            evidence = next((item for item in self.transfer_evidence.values()
                             if item["transfer_request_id"] == transfer["id"]), None)
            if evidence:
                return _src(evidence["id"])
        return None

    def records_for(self, employee_id):
        return [row for row in self.records.values() if row["employee_id"] == employee_id]

    def employee_payload(self, row):
        current = next((record for record in self.records_for(row["id"])
                        if record["current_flag"]), None)
        return {
            "id": row["id"], "employeeId": row["id"], "name": row["name"],
            "birthDate": row["birth_date"],
            "departmentId": row["current_department_id"],
            "departmentName": self.dept_name(row["current_department_id"]),
            "source_id": self.record_source(current) if current else None,
        }

    def history_payload(self, employee_id):
        rows = []
        for record in sorted(self.records_for(employee_id), key=lambda item: item["valid_from"]):
            rows.append({
                "id": record["id"], "employeeId": employee_id,
                "departmentId": record["department_id"],
                "departmentName": self.dept_name(record["department_id"]),
                "validFrom": record["valid_from"], "validTo": record["valid_to"],
                "current": bool(record["current_flag"]),
                "source_id": self.record_source(record),
            })
        return {"total": len(rows), "records": rows}

    def employment_at_payload(self, employee_id, date):
        rows = []
        for record in self.records_for(employee_id):
            if record["valid_from"] <= date and (record["valid_to"] is None or date < record["valid_to"]):
                rows.append({
                    "id": record["id"], "employeeId": employee_id, "asOf": date,
                    "departmentId": record["department_id"],
                    "departmentName": self.dept_name(record["department_id"]),
                    "validFrom": record["valid_from"], "validTo": record["valid_to"],
                    "source_id": self.record_source(record),
                })
        return rows

    def report_payload(self, row):
        review = next((item for item in self.reviews.values()
                       if item["report_id"] == row["id"]), None)
        evidence_ids = [item["evidence_id"] for item in self.tables["archive_change_report_evidence"]
                        if item["report_id"] == row["id"]]
        return {
            **row, "employeeId": row["employee_id"],
            "changeType": row["change_type"], "fieldName": row["field_name"],
            "previousValue": row["previous_value"], "reportedValue": row["reported_value"],
            "evidenceIds": evidence_ids,
            "decision": review["decision"] if review else None,
            "source_id": _src(row["evidence_id"]) if row["evidence_id"] else None,
        }

    def change_reports_payload(self, employee_id):
        return [self.report_payload(row) for row in self.reports.values()
                if row["employee_id"] == employee_id]

    def conflicts_payload(self, employee_id):
        reports = [row for row in self.reports.values() if row["employee_id"] == employee_id]
        groups = {}
        for row in reports:
            groups.setdefault(row["field_name"], []).append(row)
        conflicts = []
        for field, rows in groups.items():
            decisions = {self.reviews.get(row["id"], {}).get("decision") for row in rows}
            if len(rows) > 1 and (len({row["reported_value"] for row in rows}) > 1
                                  or "CONFLICT" in decisions):
                conflicts.append({"field": field, "reports": [row["id"] for row in rows],
                                  "decision": "CONFLICT",
                                  "source_id": _src(rows[0]["evidence_id"])})
        return {"employeeId": employee_id,
                "decision": "CONFLICT" if conflicts else "NONE",
                "conflicts": conflicts}

    def reviews_payload(self, employee_id):
        rows = []
        allowed = {row["id"] for row in self.reports.values() if row["employee_id"] == employee_id}
        for row in self.reviews.values():
            if row["report_id"] not in allowed:
                continue
            report = self.reports[row["report_id"]]
            rows.append({**row, "reportId": row["report_id"],
                         "reviewedBy": row["reviewed_by"],
                         "source_id": _src(report["evidence_id"]) if report["evidence_id"] else None})
        return rows

    def withdrawals_payload(self, employee_id):
        allowed = {row["id"] for row in self.reports.values() if row["employee_id"] == employee_id}
        return [{**row, "reportId": row["report_id"], "evidenceId": row["evidence_id"],
                 "withdrawnBy": row["withdrawn_by"], "evidenceStatus": "WITHDRAWN",
                 "source_id": _src(row["evidence_id"])}
                for row in self.withdrawals.values() if row["report_id"] in allowed]

    def reopens_payload(self, employee_id):
        allowed = {row["id"] for row in self.reports.values() if row["employee_id"] == employee_id}
        return [{**row, "reportId": row["report_id"], "reopenedBy": row["reopened_by"],
                 "reviewStatus": "REOPENED",
                 "source_id": _src(self.reports[row["report_id"]]["evidence_id"])}
                for row in self.reopens.values() if row["report_id"] in allowed]

    def evidence_payload(self, employee_id):
        record_ids = {row["id"] for row in self.records_for(employee_id)}
        return [{**row, "source_id": _src(row["id"])}
                for row in self.employment_evidence.values()
                if row["employment_record_id"] in record_ids]

    def transfer_payload(self, row):
        return {**row, "employeeId": row["employee_id"],
                "sourceDepartmentId": row["source_department_id"],
                "targetDepartmentId": row["target_department_id"],
                "effectiveDate": row["effective_date"]}

    def transfer_evidence_payload(self, transfer_id):
        return [{**row, "source_id": _src(row["id"])}
                for row in self.transfer_evidence.values()
                if row["transfer_request_id"] == transfer_id]

    def route(self, method: str, path: str, query: dict):
        if method != "GET":
            self.violations.append(f"{method} {path}")
            return 403, {"code": "READ_ONLY", "message": "only GET is allowed"}
        parts = [part for part in path.split("/") if part]
        if parts == ["api", "me"]:
            return 200, {"username": "rtv1-reviewer"}
        if not parts or parts[0] != "api":
            self.violations.append(f"{method} {path}")
            return 404, {"message": "not found"}
        if len(parts) == 1:
            return 404, {"message": "not found"}
        if parts[1] == "departments":
            return 200, [{"id": row["id"], "name": row["name"]}
                         for row in self.tables["department"]]
        if parts[1] == "employees":
            if len(parts) == 2:
                return 200, [self.employee_payload(row) for row in self.employees.values()]
            if len(parts) == 3 and parts[2] == "search":
                name = (query.get("name") or [""])[0]
                birth_date = (query.get("birthDate") or query.get("birth_date") or [None])[0]
                if birth_date is None and name.isdigit():
                    row = self.employees.get(int(name))
                    rows = [row] if row else []
                    matched = "employee_id"
                else:
                    rows = [row for row in self.employees.values()
                            if row["name"] == name
                            and (birth_date is None or row["birth_date"] == birth_date)]
                    matched = "birthDate" if birth_date else "name"
                payloads = [self.employee_payload(row) for row in rows]
                if not rows:
                    return 200, {"status": "not_found", "data": [], "query": name,
                                 "matchedBy": matched}
                return 200, {"status": "ok" if len(rows) == 1 else "needs_clarification",
                             "data": payloads, "query": name, "matchedBy": matched}
            try:
                employee_id = int(parts[2])
            except (IndexError, ValueError):
                return 404, {"message": "not found"}
            if employee_id not in self.employees:
                return 404, {"message": "employee not found"}
            if len(parts) == 3:
                return 200, self.employee_payload(self.employees[employee_id])
            suffix = parts[3]
            if suffix == "employment-history":
                return 200, self.history_payload(employee_id)
            if suffix == "employment-at":
                date = (query.get("date") or [""])[0]
                return 200, self.employment_at_payload(employee_id, date)
            if suffix == "fact-versions":
                return 200, [row for row in self.facts if row["employment_id"]
                             in {r["id"] for r in self.records_for(employee_id)}]
            if suffix == "archive-revisions":
                return 200, [row for row in self.revisions if row["employee_id"] == employee_id]
            if suffix == "change-reports":
                return 200, self.change_reports_payload(employee_id)
            if suffix == "change-conflicts":
                return 200, self.conflicts_payload(employee_id)
            if suffix == "change-reviews":
                return 200, self.reviews_payload(employee_id)
            if suffix == "change-evidence-withdrawals":
                return 200, self.withdrawals_payload(employee_id)
            if suffix == "change-review-reopens":
                return 200, self.reopens_payload(employee_id)
            if suffix == "applied-corrections":
                return 200, []
            if suffix == "change-followups":
                return 200, []
            if suffix == "employment-evidence":
                if len(parts) > 4 and parts[4] == "search":
                    q = (query.get("q") or [""])[0].lower()
                    return 200, [row for row in self.evidence_payload(employee_id)
                                 if q in (row["title"] + row["content"]).lower()]
                return 200, self.evidence_payload(employee_id)
            if suffix == "change-reports" and len(parts) > 5:
                return 200, {"reportId": parts[4], "status": "not_implemented"}
            self.violations.append(f"GET {path}")
            return 404, {"message": "not found"}
        if parts[1] == "transfer-requests":
            if len(parts) == 2:
                return 200, [self.transfer_payload(row) for row in self.transfers.values()]
            try:
                transfer_id = int(parts[2])
            except (IndexError, ValueError):
                return 404, {"message": "not found"}
            if transfer_id not in self.transfers:
                return 404, {"message": "transfer not found"}
            if len(parts) == 3:
                return 200, self.transfer_payload(self.transfers[transfer_id])
            if len(parts) == 4 and parts[3] == "evidence":
                return 200, self.transfer_evidence_payload(transfer_id)
        if parts[1] == "evidence" and len(parts) == 3:
            try:
                evidence_id = int(parts[2])
            except ValueError:
                return 404, {"message": "not found"}
            row = self.employment_evidence.get(evidence_id) or self.transfer_evidence.get(evidence_id)
            if row is None:
                return 404, {"message": "evidence not found"}
            return 200, {**row, "source_id": _src(evidence_id)}
        self.violations.append(f"GET {path}")
        return 404, {"message": "not found"}


def make_handler(backend: RTV1Backend):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, payload=None):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
            self.send_response(code)
            if payload is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _session(self):
            cookie = self.headers.get("Cookie", "")
            match = re.search(r"JSESSIONID=([A-Za-z0-9._-]+)", cookie)
            value = match.group(1) if match else ""
            return value if value in SESSIONS else None

        def do_POST(self):
            if self.path.split("?", 1)[0] == "/api/auth/verify":
                session = self._session()
                ok = (session is not None
                      and self.headers.get("X-CSRF-TOKEN") == CSRF)
                self._send(204 if ok else 401)
                return
            backend.violations.append(f"POST {self.path}")
            self._send(403, {"code": "READ_ONLY", "message": "only auth POST is allowed"})

        def do_PUT(self):
            backend.violations.append(f"PUT {self.path}")
            self._send(403, {"code": "READ_ONLY"})

        def do_DELETE(self):
            backend.violations.append(f"DELETE {self.path}")
            self._send(403, {"code": "READ_ONLY"})

        def do_PATCH(self):
            backend.violations.append(f"PATCH {self.path}")
            self._send(403, {"code": "READ_ONLY"})

        def do_GET(self):
            session = self._session()
            if session is None:
                self._send(401, {"message": "business session required"})
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/me":
                self._send(200, {"username": SESSIONS[session]})
                return
            backend.business_calls.append(parsed.path)
            if parsed.path in backend.fail_paths:
                code, payload = backend.fail_paths[parsed.path]
                self._send(code, payload)
                return
            delay = backend.delay_paths.get(parsed.path)
            if delay:
                time.sleep(delay)
            code, payload = backend.route("GET", parsed.path, parse_qs(parsed.query))
            self._send(code, payload)

        def log_message(self, *args):
            pass

    return Handler


def start_server(port: int = 0):
    backend = RTV1Backend()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(backend))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, backend
