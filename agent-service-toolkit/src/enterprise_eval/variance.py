"""Repetition variance on a real provider: same input, N times, and what that changes.

Two things this separates, because conflating them produces a wrong number:

* **Model variance** — the model returned something different for the same input. In this
  project it shows up mostly as a citation that is no longer a verbatim quote, not as
  malformed JSON.
* **Infrastructure variance** — a timeout or a dropped connection. A run that timed out says
  nothing about the model, and counting it as "the model was unstable" would turn a provider
  hiccup into a claim about behaviour.

The numbers here answer one question only: **how much can a single run be trusted?** They do
not rank models and they do not measure quality — a model that fails every time is perfectly
stable.
"""
from __future__ import annotations

import time

from langchain_core.messages import HumanMessage, SystemMessage

from enterprise_agents.contracts import Assessment
from enterprise_agents.engine import validate_assessment
from enterprise_agents.prompts import load_prompt
from enterprise_agents.skills import registry
from enterprise_agents.store import encode

INFRA_ERRORS = ("APITimeoutError", "APIConnectionError", "TimeoutError", "InternalServerError",
                "ReadTimeout", "ConnectError")

# Offline fixtures: fixed facts and sources, no business backend, no tool calls. They cover a
# clean case, a case with a missing field, and a case where the archive contradicts the
# material, so a citation slip is visible on more than one shape of input.
CASES = (
    {
        "id": "V01",
        "note": "材料完整、规则无阻断",
        "facts": {
            "material_version": 2,
            "draft": {"employeeId": 1, "sourceDepartmentId": 1, "targetDepartmentId": 2,
                      "effectiveDate": "2025-03-01"},
            "readiness": "REVIEWABLE",
            "rule_findings": [],
            "identity_resolution": "explicit_id_resolved",
            "rule_scope": "必填字段、原部门、目标部门存在性、任职区间、生效日与待审申请。",
            "facts_scope": "当前最新记录，非历史系统快照",
        },
        "sources": [{
            "id": "MATERIAL", "title": "虚构调岗通知",
            "content": "员工编号1，原部门编号1，目标部门编号2，生效日期2025-03-01，原因：项目协作。"}],
    },
    {
        "id": "V02",
        "note": "材料缺少生效日期",
        "facts": {
            "material_version": 3,
            "draft": {"employeeId": 1, "sourceDepartmentId": 1, "targetDepartmentId": 2},
            "readiness": "NEEDS_ATTENTION",
            "rule_findings": ["MISSING_EFFECTIVE_DATE"],
            "identity_resolution": "explicit_id_resolved",
            "rule_scope": "必填字段、原部门、目标部门存在性、任职区间、生效日与待审申请。",
            "facts_scope": "当前最新记录，非历史系统快照",
        },
        "sources": [{
            "id": "MATERIAL", "title": "虚构调岗通知",
            "content": "员工编号1，原部门编号1，目标部门编号2，原因：项目协作。"}],
    },
    {
        "id": "V03",
        "note": "档案当前部门与材料来源部门不一致",
        "facts": {
            "material_version": 1,
            "draft": {"employeeId": 1, "sourceDepartmentId": 1, "targetDepartmentId": 2,
                      "effectiveDate": "2025-03-01"},
            "readiness": "NEEDS_ATTENTION",
            "rule_findings": ["CURRENT_DEPARTMENT_MISMATCH"],
            "employee": {"id": 1, "departmentId": 3, "name": "虚构员工"},
            "identity_resolution": "explicit_id_resolved",
            "rule_scope": "必填字段、原部门、目标部门存在性、任职区间、生效日与待审申请。",
            "facts_scope": "当前最新记录，非历史系统快照",
        },
        "sources": [{
            "id": "MATERIAL", "title": "虚构调岗通知",
            "content": "员工编号1，原部门编号1，目标部门编号2，生效日期2025-03-01，原因：项目协作。"}],
    },
)


def messages_for(case):
    prompt = load_prompt("material_review")
    skill = registry()["material_review"]
    system = (prompt.render(Assessment.model_json_schema())
              + "\n\n【本次可信业务技能】\n" + skill["instructions"])
    payload = {"facts": case["facts"], "sources": case["sources"], "procedural_recipes": []}
    return [SystemMessage(content=system), HumanMessage(content=encode(payload))]


def judge(raw, sources):
    """Schema first, then grounded citations. The reason is kept so the two can be told apart."""
    schema, reason = True, None
    try:
        Assessment.model_validate_json(raw)
    except (ValueError, TypeError) as error:
        schema, reason = False, str(error)[:200]
    full = True
    try:
        validate_assessment(raw, sources)
    except (ValueError, TypeError) as error:
        full = False
        reason = reason or str(error)[:200]
    return schema, full, reason


async def run(cases, meter, repeats):
    """`meter` is injected so a test can supply a scripted model instead of a provider."""
    rows = []
    for case in cases:
        for attempt in range(repeats):
            started = time.monotonic()
            record = {"case": case["id"], "attempt": attempt + 1}
            try:
                response = await meter.ainvoke(messages_for(case))
                raw = response.content if isinstance(response.content, str) else str(response.content)
                schema, passed, reason = judge(raw, case["sources"])
                record.update(status="completed", schema_pass=schema, pass_=passed, reason=reason)
            except BaseException as error:  # noqa: BLE001 - classify, never serialize the text
                record.update(status="failed", schema_pass=False, pass_=False,
                              error_type=type(error).__name__,
                              http_status=getattr(error, "status_code", None))
            record["seconds"] = round(time.monotonic() - started, 2)
            call = meter.calls[-1] if getattr(meter, "calls", None) else {}
            record["usage"] = call.get("usage")
            rows.append(record)
    return rows


def summarise(cases, rows):
    per_case = {}
    for case in cases:
        mine = [row for row in rows if row["case"] == case["id"]]
        passes = sum(row["pass_"] for row in mine)
        outputs = [row["usage"]["output_tokens"] for row in mine
                   if row.get("usage") and "output_tokens" in row["usage"]]
        per_case[case["id"]] = {
            "note": case["note"], "runs": len(mine), "passed": passes,
            "schema_passed": sum(row["schema_pass"] for row in mine),
            "infra_failures": sum(1 for row in mine if row.get("error_type") in INFRA_ERRORS),
            "model_failures": sum(1 for row in mine
                                  if row["status"] == "completed" and not row["pass_"]),
            "pass_rate": round(passes / len(mine), 3) if mine else 0.0,
            "stable": passes in (0, len(mine)),
            "output_tokens": outputs,
            "output_tokens_ratio": (round(max(outputs) / min(outputs), 2)
                                    if outputs and min(outputs) > 0 else None),
            "seconds": [row["seconds"] for row in mine],
        }
    unstable = [cid for cid, value in per_case.items() if not value["stable"]]
    total = len(rows)
    passes = sum(row["pass_"] for row in rows)
    return {"per_case": per_case, "unstable_cases": unstable,
            "total_runs": total, "total_passed": passes,
            "infra_failures": sum(1 for row in rows if row.get("error_type") in INFRA_ERRORS),
            "model_failures": sum(1 for row in rows
                                  if row["status"] == "completed" and not row["pass_"]),
            "overall_pass_rate": round(passes / total, 3) if total else 0.0,
            "flip_rate": round(len(unstable) / len(cases), 3) if cases else 0.0}
