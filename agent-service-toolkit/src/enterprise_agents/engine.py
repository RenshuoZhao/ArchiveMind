"""Three business graphs sharing authorization, retrieval, prompt validation and durable state.

LangGraph orchestrates read-only analysis. SQLite is an explicit single-host task/effect ledger,
not a claim of distributed exactly-once execution. All recovery re-reads authorized business facts.
"""
import asyncio
import json
import os
import re
import time
from typing import TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph

from enterprise_agents.contracts import Assessment
from enterprise_agents.context_engine import prepare_context
from enterprise_agents.knowledge import configured_method, configured_top_k, retrieve_configured
from enterprise_agents.prompts import load_prompt
from enterprise_agents.skills import registry
from enterprise_agents.procedures import CATALOG, retrieve_memories
from enterprise_agents.store import LedgerError, digest, encode
from enterprise_agents.telemetry import Telemetry

SKILLS = registry()
RUN_TIMEOUT_SECONDS = 95
MEMORY_RECIPES = {code: value["text"] for code, value in CATALOG.items()}

# Endpoint -> stable tool name. Only the template and a digest are recorded; no
# business content and no raw identifier leaves the ledger.
TOOL_ROUTES = (
    (r"^/api/me$", "auth.me"),
    (r"^/api/employees/\d+/employment-history$", "workflow_history"),
    (r"^/api/employees/\d+/employment-evidence$", "workflow_employment_evidence"),
    (r"^/api/employees/\d+$", "workflow_employee"),
    (r"^/api/access-audit$", "workflow_access_audit"),
    (r"^/api/material-tasks/[0-9a-f-]+/review-report$", "workflow_material_review_report"),
    (r"^/api/material-tasks/[0-9a-f-]+$", "workflow_material_task"),
    (r"^/api/transfer-requests/\d+$", "workflow_transfer"),
)


def tool_call_summary(path):
    """Stable tool name plus a short digest; never the raw path or identifiers."""
    route = str(path).split("?", 1)[0]
    for pattern, name in TOOL_ROUTES:
        if re.match(pattern, route):
            return name, digest({"path": path})[:12]
    return "http.get", digest({"path": path})[:12]


# Reviewed whitelist. Anything not listed here never reaches the event payload.
ARGUMENT_WHITELIST = ('business', 'as_of', 'employee_id', 'record_id', 'include_history')
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def argument_summary(context):
    """Only whitelisted keys, with identifiers reduced to digests.

    Returns (summary, problems). `problems` distinguishes a missing key from an
    invalid one so M1 can tell "参数缺失" from "参数错误".
    """
    summary, problems = {}, []
    context = context or {}
    for key in ARGUMENT_WHITELIST:
        if key not in context or context[key] is None:
            problems.append({'key': key, 'issue': 'missing'})
            continue
        value = context[key]
        if key == 'as_of':
            text = str(value).strip()
            if not DATE_PATTERN.match(text):
                problems.append({'key': key, 'issue': 'invalid'})
                continue
            summary['as_of'] = text
        elif key in ('employee_id', 'record_id'):
            summary['%s_digest' % key] = digest({key: str(value)})[:12]
        elif key == 'include_history':
            if not isinstance(value, bool):
                problems.append({'key': key, 'issue': 'invalid'})
                continue
            summary['include_history'] = value
        else:
            summary['business'] = str(value)
    return summary, problems


async def traced_get(raw_get, emit, task_id, path, context=None):
    """Every business read becomes one TOOL_CALLED/TOOL_FAILED event bound to the task."""
    started = time.monotonic()
    tool_name, target_digest = tool_call_summary(path)
    args, problems = argument_summary(context)
    detail = {"task_id": task_id, "tool_name": tool_name,
              "arguments_summary": {"endpoint": tool_name, "target_digest": target_digest, **args},
              "argument_problems": problems}
    try:
        result = await raw_get(path)
    except Exception as error:
        emit("TOOL_FAILED", {**detail, "status": "error",
                             "duration_ms": round((time.monotonic() - started) * 1000, 1),
                             "error_code": type(error).__name__})
        raise
    emit("TOOL_CALLED", {**detail, "status": "ok",
                         "duration_ms": round((time.monotonic() - started) * 1000, 1),
                         "error_code": None})
    return result


async def authorize(get, task, role):
    """Called on EACH read, resume, event stream and confirmation, not only task creation."""
    inp = json.loads(task["input_json"])
    live = await get("/api/me")
    allowed = SKILLS[task["business"]]["roles"]
    if role not in allowed or live.get("role") not in allowed:
        raise LedgerError("ROLE_FORBIDDEN", 403)
    if task.get("owner") and live.get("username") != task["owner"]:
        raise LedgerError("OWNER_MISMATCH", 403)
    if task["business"] == "audit_analysis":
        if role != "ADMIN":
            raise LedgerError("ROLE_FORBIDDEN", 403)
        await get(f'/api/employees/{inp["employee_id"]}')
    else:
        if role not in ("ADMIN", "HR"):
            raise LedgerError("ROLE_FORBIDDEN", 403)
        if task["business"] == "material_review":
            await get(f'/api/material-tasks/{inp["material_id"]}')
        else:
            transfer = await get(f'/api/transfer-requests/{inp["transfer_id"]}')
            await get(f'/api/employees/{transfer["employeeId"]}')


def access_snapshot(transfer, employee):
    # The source response includes reviewedAt; any status/current-department change invalidates confirmation.
    return digest({"transfer": transfer, "employee": employee})


def interval_metrics(history, evidence):
    linked = {x["employmentId"] for x in evidence}
    ordered = sorted(history, key=lambda x: (x["validFrom"], x["id"]))
    overlaps = []
    for i, first in enumerate(ordered):
        for second in ordered[i + 1:]:
            if second["validFrom"] < (first["validTo"] or "9999-12-31"):
                overlaps.append([first["id"], second["id"]])
    return {"employment_records": len(history), "missing_source_record_ids": [x["id"] for x in ordered if x["id"] not in linked],
            "overlapping_record_pairs": overlaps, "current_record_count": sum(bool(x["current"]) for x in ordered)}


class State(TypedDict, total=False):
    facts: dict
    sources: list
    findings: list
    plan: dict | None
    snapshot_hash: str | None
    policies: list
    assessment: dict
    metrics: dict


class Engine:
    def __init__(self, ledger, model):
        self.ledger, self.model = ledger, model
        self.telemetry = Telemetry(ledger.path.with_suffix(".spans.jsonl"))

    async def run(self, task_id, owner, role, version, get):
        with self.telemetry.span("enterprise.run", task_id=task_id) as span:
            trace_id = f"{span.get_span_context().trace_id:032x}"
            return await self._run(task_id, owner, role, version, get, trace_id)

    async def _run(self, task_id, owner, role, version, get, trace_id):
        task = self.ledger.get(task_id, owner)
        await authorize(get, task, role)
        run_id = self.ledger.claim(task_id, owner, version)
        business = task["business"]
        inp = json.loads(task["input_json"])
        started = time.monotonic()

        def event(name, detail=None):
            self.ledger.event(task_id, run_id, name, detail)

        raw_get = get
        tool_context = {"business": business, "as_of": inp.get("as_of"),
                        "employee_id": inp.get("employee_id"),
                        "record_id": inp.get("transfer_id") or inp.get("material_id"),
                        "include_history": None}

        async def get(path):
            return await traced_get(raw_get, event, task_id, path, tool_context)

        def stop(state, code):
            try:
                self.ledger.finish(task_id, run_id, state, error_code=code)
            except LedgerError:
                # Cancelled/recovered workers cannot overwrite a newer owner.
                # Storage outages retain the lease for bounded later recovery.
                pass

        @self.telemetry.node("collect")
        async def collect(_):
            event("COLLECT_STARTED", {"skill": business})
            findings, plan, snapshot_hash = [], None, None
            if business == "material_review":
                material = await get(f'/api/material-tasks/{inp["material_id"]}')
                report = await get(f'/api/material-tasks/{inp["material_id"]}/review-report')
                draft = json.loads(material["draft_json"]) if material.get("draft_json") else {}
                facts = {"material_version": material["version"], "draft": {k: v for k, v in draft.items() if k != "quotes"},
                         "rule_findings": report["findings"], "readiness": report["readiness"],
                         "employee_snapshot": report.get("employee"),
                         "identity_resolution": "explicit_id_resolved" if (report.get("employee") or {}).get("id") == draft.get("employeeId") and draft.get("employeeId") else "not_resolved",
                         "rule_scope": "必填字段、当前原部门、目标部门存在性、任职区间、生效日与待审申请；不验证材料真实或制度法律合规。",
                         "facts_scope": "当前最新记录，非历史系统快照"}
                findings = report["findings"]
                sources = [{"id": "MATERIAL", "title": material["title"], "content": material["content"]}]
                sources.append({"id": "ARCHIVE-CHECK", "title": "授权业务审查结果", "content": encode({
                    "employee": report.get("employee"), "readiness": report["readiness"], "findings": report["findings"]})})
                snapshot_hash = digest({"version": material["version"], "report": report})
            elif business == "access_handover":
                transfer = await get(f'/api/transfer-requests/{inp["transfer_id"]}')
                employee = await get(f'/api/employees/{transfer["employeeId"]}')
                if transfer["status"] != "APPROVED":
                    findings.append("TRANSFER_NOT_APPROVED")
                if employee["departmentId"] != transfer["targetDepartmentId"]:
                    findings.append("CURRENT_DEPARTMENT_MISMATCH")
                if transfer["sourceDepartmentId"] == transfer["targetDepartmentId"]:
                    findings.append("SAME_DEPARTMENT")
                access = self.ledger.simulation(employee["id"], transfer["sourceDepartmentId"], initialize=not findings)
                snapshot_hash = access_snapshot(transfer, employee)
                plan = {"transfer_id": transfer["id"], "employee_id": employee["id"],
                        "source_department_id": transfer["sourceDepartmentId"], "target_department_id": transfer["targetDepartmentId"],
                        "access_hash": digest(access), "actions": ["REVOKE_SIMULATED_SOURCE_ACCESS", "CREATE_HANDOVER_TICKET"],
                        "simulation_only": True, "target_access_granted": False}
                facts = {"transfer": transfer, "employee": employee, "simulated_access": access, "plan": plan, "blockers": findings}
                sources = [{"id": "TRANSFER", "title": "业务服务调岗记录", "content": encode(transfer)}]
            else:
                employee_id = inp["employee_id"]
                employee = await get(f"/api/employees/{employee_id}")
                history = await get(f"/api/employees/{employee_id}/employment-history")
                evidence = await get(f"/api/employees/{employee_id}/employment-evidence")
                audit = await get("/api/access-audit?limit=200")
                selected = [x for x in audit if x.get("targetEmployeeId") == employee_id]
                metrics = {**interval_metrics(history, evidence), "access_audit_sample_size": len(audit),
                           "employee_access_sample_size": len(selected), "denied_in_sample": sum(x["decision"] == "DENY" for x in selected),
                           "sample_limit": 200, "scope": "最近200条全局访问日志中属于该员工的样本，非全量/月度统计"}
                facts = {"employee": employee, "metrics": metrics, "history": history[:100],
                         "history_truncated_for_model": len(history) > 100}
                sources = [{"id": "AUDIT-METRICS", "title": "只读程序计算结果", "content": encode(metrics)}]
                findings = (["MISSING_EMPLOYMENT_SOURCES"] if metrics["missing_source_record_ids"] else []) + (
                    ["OVERLAPPING_EMPLOYMENT_INTERVALS"] if metrics["overlapping_record_pairs"] else [])
            event("COLLECT_COMPLETED", {"source_count": len(sources), "blocker_count": len(findings)})
            return {"facts": facts, "sources": sources, "findings": findings, "plan": plan, "snapshot_hash": snapshot_hash}

        @self.telemetry.node("retrieve")
        async def knowledge(state):
            retrieval_incomplete = False
            query = SKILLS[business]["label"] + " " + " ".join(str(x) for x in state["findings"])
            cache_path = self.ledger.path.with_suffix('.policy-vectors.sqlite3')
            agentic = os.getenv('ENTERPRISE_AGENTIC_RAG', 'off').lower()
            if agentic in {'rules', 'model'}:
                from enterprise_agents.agentic_rag import Budget, coverage_assess, model_plan, rule_plan, run as rag_run

                def fetch(text):
                    return retrieve_configured(text, business=business, role=role, as_of=inp["as_of"],
                                               cache_path=cache_path)

                def plan(text, seen):
                    return model_plan(self.model, text, seen) if agentic == 'model' else rule_plan(text, seen)

                def bounded(name, default, cap):
                    try:
                        return max(1, min(int(os.getenv(name, str(default))), cap))
                    except ValueError:
                        return default

                outcome = await asyncio.to_thread(
                    rag_run, query, plan=plan, retrieve=fetch, assess=coverage_assess,
                    budget=Budget(rounds=bounded('ENTERPRISE_AGENTIC_RAG_ROUNDS', 2, 4),
                                  sources=bounded('ENTERPRISE_AGENTIC_RAG_SOURCES', 3, 10)))
                event('AGENTIC_RAG_STOPPED', outcome.as_dict())
                if outcome.stop_reason == 'retrieval_failed':
                    # A broken sub-query is not an empty result set. With nothing retrieved the
                    # task stops here, instead of letting the model report "no applicable policy"
                    # — a statement about the corpus that would be false (docs/67).
                    if not outcome.sources:
                        raise LedgerError('RETRIEVAL_FAILED', 503)
                    # Partial results are still used, but the round is marked so the gap stays
                    # visible in the audit trail instead of being read as a complete search.
                    event('POLICY_RETRIEVAL_INCOMPLETE', {
                        'failure': outcome.failure, 'partial_source_count': len(outcome.sources),
                        'note': '部分子查询失败；已用已取得的制度继续，结论可能不完整。'})
                    retrieval_incomplete = True
                policies = list(outcome.sources)
            else:
                try:
                    policies = await asyncio.to_thread(retrieve_configured, query, business=business,
                        role=role, as_of=inp["as_of"], cache_path=cache_path,
                        limit=configured_top_k())
                except ValueError as error:
                    # The reranker refuses a query it cannot fit rather than silently shortening
                    # what the user asked. Translate that into a message the workbench shows
                    # verbatim (docs/66), instead of letting it surface as a bare HTTP 500.
                    if 'reranker query exceeds token budget' in str(error):
                        raise LedgerError('RERANK_QUERY_TOO_LONG', 422) from error
                    # Configuration, asset and data problems in the retrieval stack are not
                    # "no matching policy". Surface them as a retrieval failure so the user is
                    # not told the corpus lacks an answer (docs/67); the cause stays in the
                    # chained exception for logs.
                    event('POLICY_RETRIEVAL_FAILED', {'failure': type(error).__name__})
                    raise LedgerError('RETRIEVAL_FAILED', 503) from error
            if agentic not in {'rules', 'model'} and os.getenv('ENTERPRISE_BOUNDED_RETRIEVAL', 'false').lower() == 'true':
                from enterprise_agents.retrieval_planner import supplementary_query, merge_policies
                followup = supplementary_query(state['findings'], policies)
                if followup:
                    extra = await asyncio.to_thread(retrieve_configured, followup, business=business,
                        role=role, as_of=inp['as_of'], cache_path=self.ledger.path.with_suffix('.policy-vectors.sqlite3'),
                        limit=configured_top_k())
                    original_ids = {p['id'] for p in policies}
                    parent_limit = int(os.getenv('ENTERPRISE_POLICY_PARENT_LIMIT', '1'))
                    policies = merge_policies(policies, extra, terms=followup.split(), parent_limit=parent_limit)
                    event('POLICY_RETRIEVAL_FOLLOWUP', {'reason': 'known_finding_without_matching_terms',
                          'retrieval_calls': 2, 'additional_candidates': len(extra),
                          'accepted_source_ids': [p['id'] for p in policies if p['id'] not in original_ids]})
            if not policies:
                raise LedgerError("NO_EFFECTIVE_POLICY", 422)
            sources = state["sources"] + [{"id": p["id"], "title": p["title"], "content": p["content"],
                       "version": p["version"], "valid_from": p["valid_from"], "valid_to": p["valid_to"],
                       "provenance": p['provenance']} for p in policies]
            event("POLICY_RETRIEVED", {"policy_ids": [x["id"] for x in policies],
                "method": 'acl_date_filtered_' + configured_method(),
                "rankings": [p.get('retrieval', {'method': configured_method()}) for p in policies],
                "source_spans": [{'id': p['id'], **p['provenance']} for p in policies]})
            facts = {**state["facts"], "policy_retrieval_incomplete": retrieval_incomplete,
                     "policy_selection_date": inp["as_of"],
                     "policy_date_note": "policy_selection_date仅为检索适用日期，不是制度开始生效日；开始日见各来源valid_from。",
                     "temporal_semantics": {
                         "business_time": "业务日期表示事实何时生效；系统记录时间表示何时录入。二者可以不同。",
                         "ordering": "业务日期早于录入时间可能是历史记录事后录入，仅凭先后不能判定异常，也不能证明已完成补录核验。",
                         "policy_scope": "本任务按指定日期选择适用制度，当前业务数据不是该日的系统历史快照；历史业务日期早于制度生效日也不自动构成违规或制度不适用。"},
                     "policy_versions": [{k: p[k] for k in ("id", "version", "valid_from", "valid_to")} for p in policies]}
            return {"sources": sources, "policies": policies, "facts": facts}

        @self.telemetry.node("reason")
        async def reason(state):
            spec = load_prompt(business)
            candidates = []
            for memory in self.ledger.memories(owner, business):
                try:
                    source = self.ledger.get(memory["source_task"], owner)
                    await authorize(get, source, role)
                    if source["state"] in ("COMPLETED", "WAITING_CONFIRMATION", "BLOCKED"):
                        candidates.append(memory)
                except LedgerError as exc:
                    if exc.status not in (403, 404):
                        raise
            memories = retrieve_memories(candidates, SKILLS[business]["label"] + " " +
                                         " ".join(state["findings"]), business)
            payload = {"facts": state["facts"], "sources": state["sources"],
                       "procedural_recipes": [m["text"] for m in memories]}
            system = spec.render(Assessment.model_json_schema()) + "\n\n【本次可信业务技能】\n" + SKILLS[business]["instructions"]
            try:
                selected, context_info = prepare_context(system, payload)
            except LedgerError:
                self.ledger.save_context(task_id, run_id, {"system": system, "payload": payload},
                    metadata={"error_code": "CONTEXT_BUDGET_EXCEEDED", "trace_id": trace_id})
                raise
            snapshot_id = self.ledger.save_context(task_id, run_id, {"system": system, "payload": payload},
                {"system": system, "payload": selected}, {**context_info, "trace_id": trace_id})
            retained = len(selected["procedural_recipes"])
            memory_info = [{k: m[k] for k in ("code", "version", "sha256", "score", "source_task")}
                           for m in memories[:retained]]
            event("MEMORY_RETRIEVED", {"selected": memory_info, "eligible_count": len(candidates)})
            context = encode(selected)
            messages = [SystemMessage(content=system), HumanMessage(content=context)]
            event("PROMPT_BOUND", {"prompt_id": spec.id, "version": spec.version, "sha256": spec.digest,
                                  "skill_sha256": SKILLS[business]["sha256"],
                                  "context_chars": len(context), "memory_count": retained,
                                  "context_snapshot_id": snapshot_id, "trace_id": trace_id})
            usage, repairs = [], 0
            for attempt in range(2):
                # Maximum 2 calls, each with a timeout. No model tools, scripts or browser credentials.
                try:
                    with self.telemetry.span("model.invoke", attempt=attempt + 1) as model_span:
                        response = await asyncio.wait_for(self.model.ainvoke(messages, config={"callbacks": []}), timeout=35)
                        token_meta = getattr(response, "usage_metadata", None) or {}
                        for key in ("input_tokens", "output_tokens"):
                            if type(token_meta.get(key)) is int:
                                model_span.set_attribute(key, token_meta[key])
                except Exception:
                    event("MODEL_CALL_FAILED", {"attempt": attempt + 1})
                    if attempt == 0:
                        continue
                    if os.getenv("ENTERPRISE_DEGRADE_ON_OUTAGE", "false").lower() == "true":
                        from core.gateway import build_degraded_assessment
                        degraded_raw = build_degraded_assessment(
                            state["sources"], state["findings"], "MODEL_OUTAGE_DEGRADED"
                        )
                        degraded = validate_assessment(degraded_raw, state["sources"])
                        event("MODEL_DEGRADED_FALLBACK", {"reason": "MODEL_OUTAGE_DEGRADED"})
                        return {
                            "assessment": degraded.model_dump(),
                            "metrics": {
                                "model_calls": attempt + 1,
                                "validation_repairs": repairs,
                                "degraded": True,
                                "token_usage": usage,
                                "context_chars": len(context),
                                "prompt_id": spec.id,
                                "prompt_version": spec.version,
                                "prompt_sha256": spec.digest,
                                "skill_version": SKILLS[business]["version"],
                                "skill_sha256": SKILLS[business]["sha256"],
                                "system_sha256": digest(system),
                                "prompt_snapshot": system,
                                "context": context_info,
                                "context_snapshot_id": snapshot_id,
                                "memory_selection": memory_info,
                                "trace_id": trace_id,
                            },
                        }
                    raise LedgerError("MODEL_UNAVAILABLE", 502)
                meta = getattr(response, "usage_metadata", None) or {}
                usage.append({k: meta[k] for k in ("input_tokens", "output_tokens", "total_tokens")
                              if type(meta.get(k)) is int})
                try:
                    assessment = validate_assessment(response.content, state["sources"])
                    # Metrics describe the selected context, with a retrievable raw snapshot.
                    result = {"assessment": assessment.model_dump(), "metrics": {"model_calls": attempt + 1,
                            "validation_repairs": repairs, "token_usage": usage, "context_chars": len(context),
                            "prompt_id": spec.id, "prompt_version": spec.version, "prompt_sha256": spec.digest,
                            "skill_version": SKILLS[business]["version"], "skill_sha256": SKILLS[business]["sha256"],
                            "system_sha256": digest(system), "prompt_snapshot": system,
                            "context": context_info, "context_snapshot_id": snapshot_id,
                            "memory_selection": memory_info, "trace_id": trace_id}}
                    return result
                except (ValueError, TypeError):
                    repairs += 1
                    event("OUTPUT_REJECTED", {"reason": "SCHEMA_OR_CITATION", "attempt": attempt + 1})
                    # No rejected output is replayed: it could contain a prompt injection.
                    messages[-1] = HumanMessage(content=context + "\n校验反馈：上次输出格式或来源引用不合格。请仅返回契约JSON，引用sources中的逐字文本。")
            raise LedgerError("MODEL_OUTPUT_INVALID", 502)

        @self.telemetry.node("validate")
        async def finalize(state):
            event("REPORT_VALIDATED", {"citation_count": len(state["assessment"]["citations"])})
            return {}

        graph = StateGraph(State)
        for name, node in (("collect", collect), ("retrieve", knowledge), ("reason", reason), ("validate", finalize)):
            graph.add_node(name, node)
        graph.set_entry_point("collect")
        graph.add_edge("collect", "retrieve")
        graph.add_edge("retrieve", "reason")
        graph.add_edge("reason", "validate")
        graph.add_edge("validate", END)
        try:
            event("TRACE_STARTED", {"trace_id": trace_id})
            state = await asyncio.wait_for(graph.compile().ainvoke({}, {"recursion_limit": 8}), timeout=RUN_TIMEOUT_SECONDS)
            # Reauthorize and re-read after model latency; discard output if facts changed.
            await authorize(get, task, role)
            if business == "access_handover":
                tr = await get(f'/api/transfer-requests/{inp["transfer_id"]}')
                em = await get(f'/api/employees/{tr["employeeId"]}')
                if access_snapshot(tr, em) != state["snapshot_hash"]:
                    raise LedgerError("BUSINESS_SNAPSHOT_CHANGED")
            if business == "material_review":
                mat = await get(f'/api/material-tasks/{inp["material_id"]}')
                rep = await get(f'/api/material-tasks/{inp["material_id"]}/review-report')
                if digest({"version": mat["version"], "report": rep}) != state["snapshot_hash"]:
                    raise LedgerError("BUSINESS_SNAPSHOT_CHANGED")
            result = {k: state[k] for k in ("facts", "sources", "findings", "plan", "snapshot_hash", "assessment", "metrics")}
            result["metrics"]["elapsed_seconds"] = round(time.monotonic() - started, 3)
            result["limitations"] = ["模型解释仅为建议，结构和引用校验不证明语义真实。", "制度与权限系统为虚构演示。", "读取的是当前授权数据，不是历史知识快照。"]
            warnings = []
            if state["facts"].get("policy_retrieval_incomplete"):
                warnings.append({"code": "POLICY_RETRIEVAL_INCOMPLETE",
                    "message": "部分制度检索失败，本报告仅依据已取得的来源生成，依据可能不完整。请核对来源，并在检索恢复后重新核验。"})
            if state["metrics"].get("degraded"):
                warnings.append({"code": "MODEL_OUTAGE_DEGRADED",
                    "message": "主备大模型服务暂不可用，当前草稿仅基于经授权业务事实与检索来源原文生成，请人工终审确认。"})
            result["warnings"] = warnings
            status = "BLOCKED" if state["findings"] and business != "audit_analysis" else (
                "WAITING_CONFIRMATION" if business == "access_handover" else "COMPLETED")
            self.ledger.finish(task_id, run_id, status, result)
        except asyncio.CancelledError:
            stop("INTERRUPTED", "EXECUTION_INTERRUPTED")
            raise
        except TimeoutError:
            stop("FAILED", "EXECUTION_TIMEOUT")
            raise LedgerError("EXECUTION_TIMEOUT", 504) from None
        except Exception as exc:
            code = exc.code if isinstance(exc, LedgerError) else "EXECUTION_UNAVAILABLE"
            stop("FAILED", code)
            raise
        return self.ledger.get(task_id, owner)


def validate_assessment(raw, sources):
    from enterprise_agents.sensitive import has_secrets
    if not isinstance(raw, str) or len(raw) > 20000:
        raise ValueError("Expected bounded JSON")
    if has_secrets(raw):
        raise ValueError("Sensitive output rejected")
    assessment = Assessment.model_validate_json(raw)
    source_map = {s["id"]: s["content"] for s in sources}
    if any(c.source_id not in source_map or not c.quote.strip() or c.quote not in source_map[c.source_id]
           for c in assessment.citations):
        raise ValueError("Citation is not grounded in a supplied source")
    return assessment

