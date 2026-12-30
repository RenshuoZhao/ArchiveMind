"""Same-origin business task endpoints. Backend login + CSRF + live role/resource checks."""
import asyncio
import json
import sqlite3
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from agents.workflow_tools import workflow_base_url
from enterprise_agents.contracts import TaskAction, TaskInput
from enterprise_agents.engine import Engine, SKILLS, access_snapshot, authorize
from enterprise_agents.prompts import catalog
from enterprise_agents.procedures import CATALOG, spec
from enterprise_agents.context_engine import ContextBudget
from enterprise_agents.token_counter import counter_name
from enterprise_agents.knowledge import configured_method, configured_rerank
from enterprise_agents.telemetry import read_task_spans
from enterprise_agents.store import Ledger, LedgerError, open_ledger

router = APIRouter(prefix="/workbench/operations")


def ledger():
    # Lazy creation avoids touching a real ledger during test/module import.
    return open_ledger()


class Backend:
    def __init__(self, session):
        self.session = session

    async def get(self, path):
        try:
            async with httpx.AsyncClient(base_url=workflow_base_url(), timeout=8, trust_env=False,
                                        follow_redirects=False, cookies={"JSESSIONID": self.session}) as client:
                response = await client.get(path)
            if response.status_code != 200:
                raise LedgerError("BUSINESS_ACCESS_REFUSED", response.status_code if response.status_code in (401, 403, 404) else 503)
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise LedgerError("BUSINESS_UNAVAILABLE", 503)


async def identity(request):
    from service.service import _verify_workflow_session
    session, owner, _, _ = await _verify_workflow_session(request)
    backend = Backend(session)
    me = await backend.get("/api/me")
    if me.get("role") not in ("HR", "ADMIN"):
        raise LedgerError("ROLE_FORBIDDEN", 403)
    return owner, me["role"], backend.get


def public(row, store):
    return {k: row[k] for k in ("id", "owner", "business", "state", "version", "attempts", "created", "updated", "error_code")} | {
        "input": json.loads(row["input_json"]), "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "events": store.events(row["id"]), "lease_until": row["lease_until"]}


@router.get("/catalog")
async def configuration(request: Request):
    _, role, _ = await identity(request)
    return {"skills": [{"id": k, **v, "prompt_version": next(x["version"] for x in catalog() if x["id"] == k)}
                       for k, v in SKILLS.items() if k != "audit_analysis" or role == "ADMIN"],
            "prompts": catalog(), "storage": "single_host_sqlite", "model_call_budget": 2,
            "attempt_budget": 5, "context_char_budget": 24000,
            "policy_retrieval": configured_method() + " + role/effective-date filtering",
            "policy_rerank": configured_rerank(),
            "context_budget": {"window": ContextBudget.configured().window, "counter": counter_name()},
            "memory_recipes": [spec(code) for code, value in CATALOG.items()
                               if value["business"] != "audit_analysis" or role == "ADMIN"],
            "memory_retrieval": "approved_hash + live_authorization + lexical_overlap_top3",
            "telemetry": "OpenTelemetry local spans"}


@router.get("/memories")
async def memories(request: Request):
    owner, role, get = await identity(request)
    store, result = ledger(), []
    for business, skill in SKILLS.items():
        if role not in skill["roles"]:
            continue
        for row in store.memories(owner, business):
            recipe = spec(row["code"])
            if not recipe or recipe["sha256"] != row["recipe_sha256"]:
                continue
            source = store.get(row["source_task"], owner)
            try:
                await authorize(get, source, role)
            except LedgerError as exc:
                if exc.status in (403, 404):
                    continue
                raise
            if source["state"] in ("COMPLETED", "WAITING_CONFIRMATION", "BLOCKED"):
                result.append({**row, **recipe})
    return result


@router.delete("/memories/{business}/{code}", status_code=204)
async def revoke_memory(business: str, code: str, request: Request):
    owner, role, _ = await identity(request)
    if business not in SKILLS or role not in SKILLS[business]["roles"]:
        raise LedgerError("ROLE_FORBIDDEN", 403)
    ledger().revoke_memory(owner, business, code)


@router.get("/tasks/{task_id}/contexts")
async def contexts(task_id: UUID, request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    await authorize(get, store.get(str(task_id), owner), role)
    return store.contexts(str(task_id), owner)


@router.get("/tasks/{task_id}/contexts/{snapshot_id}")
async def context_snapshot(task_id: UUID, snapshot_id: UUID, request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    await authorize(get, store.get(str(task_id), owner), role)
    return store.contexts(str(task_id), owner, str(snapshot_id))


@router.get("/tasks/{task_id}/traces")
async def traces(task_id: UUID, request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    await authorize(get, store.get(str(task_id), owner), role)
    return {"spans": read_task_spans(store, str(task_id)), "retention": "bounded_local_files"}


@router.get("/tasks")
async def tasks(request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    visible = []
    for row in store.list(owner):
        try:
            await authorize(get, row, role)
            visible.append(public(row, store))
        except LedgerError as exc:
            if exc.status not in (403, 404):
                raise
    return visible


@router.post("/tasks", status_code=201)
async def create(data: TaskInput, request: Request):
    owner, role, get = await identity(request)
    temporary = {"business": data.business, "input_json": data.model_dump_json()}
    await authorize(get, temporary, role)
    store = ledger()
    return public(store.create(owner, data), store)


@router.get("/tasks/{task_id}")
async def task(task_id: UUID, request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    row = store.get(str(task_id), owner)
    await authorize(get, row, role)
    return public(row, store)


@router.post("/tasks/{task_id}/{operation}")
async def action(task_id: UUID, operation: str, data: TaskAction, request: Request):
    owner, role, get = await identity(request)
    store = ledger()
    task_id = str(task_id)
    row = store.get(task_id, owner)
    await authorize(get, row, role)
    if operation == "run":
        from enterprise_agents.modeling import business_model
        model = business_model()
        try:
            await Engine(store, model).run(task_id, owner, role, data.version, get)
        except LedgerError:
            raise
        except Exception:
            raise LedgerError("EXECUTION_UNAVAILABLE", 503)
    elif operation == "confirm":
        if not data.confirmed or row["business"] != "access_handover":
            raise LedgerError("EXPLICIT_CONFIRMATION_REQUIRED", 422)
        inp = json.loads(row["input_json"])
        transfer = await get(f'/api/transfer-requests/{inp["transfer_id"]}')
        employee = await get(f'/api/employees/{transfer["employeeId"]}')
        if transfer["status"] != "APPROVED" or employee["departmentId"] != transfer["targetDepartmentId"]:
            raise LedgerError("BUSINESS_SNAPSHOT_CHANGED")
        store.execute_simulation(task_id, owner, data.version, access_snapshot(transfer, employee))
    elif operation == "cancel":
        store.cancel(task_id, owner, data.version)
    elif operation == "remember":
        if not data.confirmed:
            raise LedgerError("EXPLICIT_CONFIRMATION_REQUIRED", 422)
        store.remember(task_id, owner, data.version, data.memory_code)
    elif operation == "acknowledge":
        if not data.confirmed:
            raise LedgerError("EXPLICIT_CONFIRMATION_REQUIRED", 422)
        store.acknowledge_handover(task_id, owner, data.version)
    else:
        raise HTTPException(status_code=404)
    return public(store.get(task_id, owner), store)


@router.get("/tasks/{task_id}/events")
async def events(task_id: UUID, request: Request, after: int = 0):
    owner, role, get = await identity(request)
    store = ledger()
    row = store.get(str(task_id), owner)
    await authorize(get, row, role)

    async def stream():
        cursor = after
        for _ in range(60):
            if await request.is_disconnected():
                return
            try:
                # Identity checks are repeated; a stream cannot outlive session/role revocation.
                now_owner, now_role, now_get = await identity(request)
                if now_owner != owner:
                    return
                await authorize(now_get, row, now_role)
            except (LedgerError, HTTPException):
                yield 'event: access_lost\ndata: {}\n\n'
                return
            for item in store.events(str(task_id)):
                if item["seq"] > cursor:
                    cursor = item["seq"]
                    yield f'id: {cursor}\nevent: task_event\ndata: {json.dumps(item, ensure_ascii=False)}\n\n'
            current = store.get(str(task_id), owner)
            if current["state"] != "RUNNING":
                yield f'event: state\ndata: {json.dumps({"state": current["state"], "version": current["version"]})}\n\n'
                return
            yield ': heartbeat\n\n'
            await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def mount_enterprise(app):
    from fastapi.responses import JSONResponse

    @app.exception_handler(LedgerError)
    async def ledger_error(_, exc):
        return JSONResponse(status_code=exc.status, content={"code": exc.code, "message": {
            "TASK_STORAGE_UNAVAILABLE": "任务账本暂不可用，请检查服务后重试；未自动重放任务。",
            "EXECUTION_TIMEOUT": "本次分析超时，请刷新任务状态后重新核验；未自动办理。",
            "BUSINESS_SNAPSHOT_CHANGED": "业务档案或审批状态已变化，请重新运行核验。",
            "SIMULATED_ACCESS_CHANGED": "模拟权限状态已变化，请重新生成计划。",
            "MODEL_OUTPUT_INVALID": "模型输出未通过结构或来源校验，已停止，未执行权限变更。",
            "TASK_BUSY": "任务仍在执行；若服务中断，租约到期后可恢复。",
            "CONTEXT_BUDGET_EXCEEDED": "输入超出当前上下文预算，请缩小材料或分析范围。",
            "RERANK_QUERY_TOO_LONG": "查询过长，超出制度重排模型的输入预算，请缩短问题后重试。",
            "RETRIEVAL_FAILED": "制度检索未能完成，本次没有给出结论——这不是「没有相关制度」。请稍后重试；若持续出现，请让管理员检查检索服务配置与模型资产。",
            "NO_EFFECTIVE_POLICY": "按当前日期与权限没有匹配到适用制度。这是检索完成后的结果，不是检索失败。",
            "SENSITIVE_CONTENT_REJECTED": "材料疑似包含密钥或会话凭据，请移除后重试；未发送给模型或保存为上下文。",
            "EXPLICIT_CONFIRMATION_REQUIRED": "需要明确勾选人工确认。",
            "STALE_TASK": "任务版本已变化，请刷新后重试。",
            "ATTEMPT_BUDGET_EXHAUSTED": "此任务已达到5次执行预算，请核查故障原因。",
            "TASK_NOT_FOUND": "任务不存在或不属于当前账户。",
        }.get(exc.code, "任务未完成，请检查权限、输入或服务状态；未自动执行办理。")})

    @app.exception_handler(sqlite3.Error)
    async def ledger_unavailable(_, exc):
        # Transaction context rolls back before this handler. No SQL, paths or values in response.
        return JSONResponse(status_code=503, content={"code": "TASK_STORAGE_UNAVAILABLE",
            "message": "任务账本暂不可用，本次模拟办理事务未完成。请检查服务后重试。"})

    app.include_router(router)
