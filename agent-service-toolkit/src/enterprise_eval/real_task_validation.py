"""Real-task validation v1: dataset validation and dropped tool-pair analysis.

This module is offline only. It does not call a model or a business backend.
The dropped-pair analysis uses the gold trace, not a model-generated trace.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE / "src") not in sys.path:
    sys.path.insert(0, str(BASE / "src"))

from langchain_core.messages import ToolMessage  # noqa: E402

from enterprise_agents.context_strategies import build  # noqa: E402
from enterprise_agents.store import LedgerError  # noqa: E402
from enterprise_eval import context_metrics as metrics  # noqa: E402
from enterprise_eval.context_strategy_v2 import SYSTEM, to_messages  # noqa: E402

DATA_DIR = BASE / "archive_eval" / "real_task_validation_v1"
CASES = DATA_DIR / "cases.jsonl"
SNAPSHOT = DATA_DIR / "snapshot.json"
EVIDENCE = DATA_DIR / "evidence.json"
MANIFEST = DATA_DIR / "manifest.json"
REPORT = DATA_DIR / "dropped_pair_report.json"

KNOWN_TOOLS = {
    "workflow_find_employee", "workflow_employee", "workflow_history",
    "workflow_fact_versions", "workflow_employment_at", "workflow_revisions",
    "workflow_change_reports", "workflow_change_reviews",
    "workflow_applied_corrections", "workflow_evidence_withdrawals",
    "workflow_review_reopens", "workflow_renewal_context",
    "workflow_change_followups", "workflow_employment_evidence",
    "workflow_search_evidence", "workflow_transfer_evidence",
    "workflow_departments", "workflow_employees", "workflow_transfer",
    "workflow_transfers", "workflow_evidence", "workflow_change_conflicts",
    "workflow_report_conflicts", "workflow_fact_versions_at",
}

TABLES = (
    "department", "employee", "employment_record", "employment_evidence",
    "transfer_request", "evidence", "archive_change_report",
    "archive_change_report_evidence", "archive_change_review",
    "employment_fact_version", "archive_revision",
    "archive_change_evidence_withdrawal", "archive_change_review_reopen",
)


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def load_snapshot(path: Path = SNAPSHOT) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_evidence(path: Path = EVIDENCE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_manifest(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _ids(rows, key="id"):
    return {row[key] for row in rows}


def validate_snapshot(snapshot: dict) -> list[str]:
    issues = []
    tables = snapshot.get("tables", {})
    for name in TABLES:
        if name not in tables:
            issues.append(f"snapshot table missing: {name}")
    if issues:
        return issues
    dep = _ids(tables["department"])
    emp = _ids(tables["employee"])
    rec = _ids(tables["employment_record"])
    ee = _ids(tables["employment_evidence"])
    tr = _ids(tables["transfer_request"])
    ev = _ids(tables["evidence"])
    rep = _ids(tables["archive_change_report"])
    rev = _ids(tables["archive_change_review"])
    versions = _ids(tables["employment_fact_version"])
    for row in tables["employee"]:
        if row["current_department_id"] not in dep:
            issues.append(f"employee {row['id']} department missing")
    for row in tables["employment_record"]:
        if row["employee_id"] not in emp or row["department_id"] not in dep:
            issues.append(f"employment_record {row['id']} refs missing")
    for row in tables["employment_evidence"]:
        if row["employment_record_id"] not in rec:
            issues.append(f"employment_evidence {row['id']} record missing")
    for row in tables["transfer_request"]:
        if (row["employee_id"] not in emp or row["source_department_id"] not in dep
                or row["target_department_id"] not in dep):
            issues.append(f"transfer_request {row['id']} refs missing")
    for row in tables["evidence"]:
        if row["transfer_request_id"] not in tr:
            issues.append(f"evidence {row['id']} transfer missing")
    for row in tables["archive_change_report"]:
        if (row["employee_id"] not in emp or row["employment_record_id"] not in rec
                or (row["evidence_id"] is not None and row["evidence_id"] not in ee)):
            issues.append(f"archive_change_report {row['id']} refs missing")
    for row in tables["archive_change_report_evidence"]:
        if row["report_id"] not in rep or row["evidence_id"] not in ee:
            issues.append(f"report_evidence {row} refs missing")
    for row in tables["archive_change_review"]:
        if row["report_id"] not in rep:
            issues.append(f"review {row['id']} report missing")
    for row in tables["employment_fact_version"]:
        if row["employment_id"] not in rec or row["department_id"] not in dep:
            issues.append(f"fact_version {row['id']} refs missing")
        if row["source_report_id"] is not None and row["source_report_id"] not in rep:
            issues.append(f"fact_version {row['id']} report missing")
    for row in tables["archive_revision"]:
        if (row["transfer_request_id"] not in tr or row["employee_id"] not in emp
                or row["old_employment_id"] not in rec or row["new_employment_id"] not in rec):
            issues.append(f"revision {row['id']} refs missing")
    for row in tables["archive_change_evidence_withdrawal"]:
        if row["report_id"] not in rep or row["evidence_id"] not in ee:
            issues.append(f"withdrawal {row['id']} refs missing")
    for row in tables["archive_change_review_reopen"]:
        if row["report_id"] not in rep:
            issues.append(f"reopen {row['id']} report missing")
    return issues


def validate_cases(cases: list[dict], snapshot: dict, evidence: list[dict]) -> list[str]:
    issues = []
    tables = snapshot["tables"]
    employees = _ids(tables["employee"])
    transfers = _ids(tables["transfer_request"])
    reports = _ids(tables["archive_change_report"])
    src_ids = {item["src_id"] for item in evidence}
    seen = set()
    for case in cases:
        cid = case.get("id")
        if not cid or cid in seen:
            issues.append(f"duplicate/empty case id: {cid}")
            continue
        seen.add(cid)
        if case.get("status") != "frozen":
            issues.append(f"{cid}: status is not frozen")
        if not case.get("turns") or not case.get("gold_answer"):
            issues.append(f"{cid}: missing turns or gold answer")
        messages = to_messages(case.get("context_trace", []))
        all_text = "\n".join(m.content for m in messages if isinstance(m, ToolMessage))
        for fact in case.get("required_facts", []):
            if fact.get("employee_id") not in employees:
                issues.append(f"{cid}: required fact employee missing")
            if not metrics._fact_present(fact["path"], fact["value"], messages, {}):
                issues.append(f"{cid}: fact {fact['path']}={fact['value']} not in trace")
        for group in case.get("required_evidence", []):
            if not group or not any(src in src_ids for src in group):
                issues.append(f"{cid}: evidence group {group} unknown")
            if not any(src in all_text for src in group):
                issues.append(f"{cid}: evidence group {group} not in trace")
        for call in case.get("expected_tool_calls", []):
            tool = call.get("tool")
            if tool not in KNOWN_TOOLS:
                issues.append(f"{cid}: unknown tool {tool}")
            if not isinstance(call.get("turn"), int) or not 1 <= call["turn"] <= len(case["turns"]):
                issues.append(f"{cid}: bad turn in expected call")
            args = call.get("args") or {}
            if "employee_id" in args and args["employee_id"] not in employees:
                issues.append(f"{cid}: expected call employee missing")
            if "transfer_id" in args and args["transfer_id"] not in transfers:
                issues.append(f"{cid}: expected call transfer missing")
            if "report_id" in args and args["report_id"] not in reports:
                issues.append(f"{cid}: expected call report missing")
        calls = metrics._tool_calls(messages)
        results = metrics._tool_results(messages)
        if set(calls) != set(results):
            issues.append(f"{cid}: gold trace has orphan tool calls/results")
        for pair in case.get("required_tool_pairs", []):
            if pair not in calls or results.get(pair) != calls.get(pair):
                issues.append(f"{cid}: required tool pair {pair} missing in trace")
    return issues


def validate_dataset() -> dict:
    cases = load_cases()
    snapshot = load_snapshot()
    evidence = load_evidence()
    manifest = load_manifest()
    issues = validate_snapshot(snapshot) + validate_cases(cases, snapshot, evidence)
    sha = hashlib.sha256(CASES.read_bytes()).hexdigest()
    if manifest.get("cases_sha256") != sha:
        issues.append("cases sha256 does not match manifest")
    if len(cases) != manifest.get("cases"):
        issues.append("case count does not match manifest")
    return {"cases": len(cases), "evidence": len(evidence), "issues": issues,
            "cases_sha256": sha, "ok": not issues}


def _find_tool_message(messages, call_id):
    for message in messages:
        if isinstance(message, ToolMessage) and str(message.tool_call_id) == str(call_id):
            return message
    return None


def analyze_dropped_pairs(case: dict, budgets=(4096, 8192, 16384),
                          strategies=("summary_trace", "window")) -> list[dict]:
    full_messages = to_messages(case["context_trace"])
    required = [str(item) for item in case.get("required_tool_pairs", [])]
    sources = [source for group in case.get("required_evidence", []) for source in group]
    facts = [str(fact["value"]) for fact in case.get("required_facts", [])]
    rows = []
    for strategy in strategies:
        for budget in budgets:
            try:
                plan = build(strategy, SYSTEM, full_messages, budget,
                             query=case["turns"][-1])
            except LedgerError as exc:
                rows.append({"case_id": case["id"], "strategy": strategy,
                             "budget": budget, "outcome": "refused",
                             "error_code": getattr(exc, "code", "LEDGER_ERROR")})
                continue
            pairs = metrics.tool_pair_metrics(full_messages, plan.messages, required)
            retained_calls = metrics._tool_calls(plan.messages)
            dropped = []
            for call_id in required:
                if call_id in retained_calls:
                    continue
                message = _find_tool_message(full_messages, call_id)
                content = message.content if message else ""
                evidence_hit = any(src in content for src in sources)
                fact_hit = any(value in content for value in facts)
                dropped.append({
                    "call_id": call_id,
                    "tool": metrics._tool_calls(full_messages).get(call_id),
                    "evidence_hit": evidence_hit,
                    "gold_fact_hit": fact_hit,
                })
            rows.append({
                "case_id": case["id"], "strategy": strategy, "budget": budget,
                "outcome": "success",
                "tokens": plan.report.get("units_after"),
                "required_pairs": pairs["required_expected"],
                "kept_required_pairs": pairs["required_kept"],
                "dropped": dropped,
                "dropped_evidence_bearing": sum(1 for item in dropped if item["evidence_hit"]),
                "dropped_gold_bearing": sum(1 for item in dropped if item["gold_fact_hit"]),
            })
    return rows


def run_analysis() -> dict:
    cases = load_cases()
    rows = []
    for case in cases:
        rows.extend(analyze_dropped_pairs(case))
    report = {
        "schema_version": "real-task-validation-dropped-pairs/v1",
        "dataset_version": load_manifest().get("dataset_version"),
        "cases_sha256": hashlib.sha256(CASES.read_bytes()).hexdigest(),
        "real_model_calls": 0,
        "scope": "gold-trace offline pre-flight; not a model-generated trace",
        "rows": rows,
        "summary": {
            "rows": len(rows),
            "refused": sum(1 for row in rows if row["outcome"] == "refused"),
            "rows_with_dropped_evidence": sum(
                1 for row in rows if row.get("dropped_evidence_bearing", 0) > 0),
            "rows_with_dropped_gold": sum(
                1 for row in rows if row.get("dropped_gold_bearing", 0) > 0),
        },
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
