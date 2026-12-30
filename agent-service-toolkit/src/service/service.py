import asyncio
import time
from datetime import datetime, timezone
import inspect
import hashlib
import json
import logging
import os
import warnings
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core._api import LangChainBetaWarning
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langfuse import Langfuse  # type: ignore[import-untyped]
from langfuse.langchain import (
    CallbackHandler,  # type: ignore[import-untyped]
)
from langgraph.types import Command, Interrupt
from langsmith import Client as LangsmithClient
from langsmith import uuid7
import httpx
from pydantic import BaseModel, Field
from agents.archive_assistant import build_workflow_graph, _explicit_workflow_ids
from agents.workflow_tools import workflow_base_url, workflow_session, workflow_read_events
from audit import call_capture

from agents import DEFAULT_AGENT, AgentGraph, get_agent, get_all_agent_info, load_agent
from core import settings
from memory import initialize_database, initialize_store
from schema import (
    ChatHistory,
    ChatHistoryInput,
    ChatMessage,
    Feedback,
    FeedbackResponse,
    ServiceMetadata,
    StreamInput,
    UserInput,
    UserThreads,
    UserThreadsInput,
)
from service.agui import router as agui_router
from service.threads import list_user_threads
from service.workflow_conversations import (
    ConversationStore,
    RedisConversationStore,
    ThreadBusy,
    ThreadCapacity,
    ThreadNotFound,
    build_conversation_store,
)
from service.utils import (
    convert_message_content_to_string,
    ensure_model_available,
    langchain_to_chat_message,
    messages_from_checkpoint,
    remove_tool_calls,
)

warnings.filterwarnings("ignore", category=LangChainBetaWarning)
logger = logging.getLogger(__name__)


def custom_generate_unique_id(route: APIRoute) -> str:
    """Generate idiomatic operation IDs for OpenAPI client generation."""
    return route.name


def _business_session_route(path: str) -> bool:
    return path in {"/secure-workflow/query", "/secure-workflow/evaluate",
                    "/secure-workflow/conversation", "/secure-workflow/material-extract",
                    "/secure-archive/query"} or bool(
        re.fullmatch(r"/secure-workflow/conversation/[0-9a-f-]{36}", path))


def verify_bearer(
    request: Request,
    http_auth: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(HTTPBearer(description="Please provide AUTH_SECRET api key.", auto_error=False)),
    ],
) -> None:
    if not settings.AUTH_SECRET:
        if _business_session_route(request.url.path):
            return  # These endpoints independently require a business session and CSRF.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="AUTH_SECRET is required for generic agent endpoints.")
    auth_secret = settings.AUTH_SECRET.get_secret_value()
    if not http_auth or http_auth.credentials != auth_secret:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if (request.url.path != '/info' and not _business_session_route(request.url.path)
            and not settings.ENABLE_TRUSTED_GENERIC_API):
        raise HTTPException(status_code=403,
            detail="Generic agent APIs are disabled. Use the business-session endpoints.")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Configurable lifespan that initializes the appropriate database checkpointer, store,
    and agents with async loading - for example for starting up MCP clients.
    """
    try:
        # Initialize both checkpointer (for short-term memory) and store (for long-term memory)
        async with initialize_database() as saver, initialize_store() as store:
            # Set up both components
            if hasattr(saver, "setup"):  # ignore: union-attr
                await saver.setup()
            # Only setup store for Postgres as InMemoryStore doesn't need setup
            if hasattr(store, "setup"):  # ignore: union-attr
                await store.setup()

            if not settings.AUTH_SECRET:
                logger.warning(
                    "AUTH_SECRET is not configured — generic agent endpoints are disabled. "
                    "Business workflow endpoints still require a backend session and CSRF."
                )

            # Configure agents with both memory components and async loading
            agents = get_all_agent_info()
            for a in agents:
                try:
                    await load_agent(a.key)
                    logger.info(f"Agent loaded: {a.key}")
                except Exception as e:
                    logger.error(f"Failed to load agent {a.key}: {e}")
                    # Continue with other agents rather than failing startup

                agent = get_agent(a.key)
                # Set checkpointer for thread-scoped memory (conversation history)
                agent.checkpointer = saver
                # Set store for long-term memory (cross-conversation knowledge)
                agent.store = store
            yield
    except Exception as e:
        logger.error(f"Error during database/store/agents initialization: {e}")
        raise


app = FastAPI(lifespan=lifespan, generate_unique_id_function=custom_generate_unique_id)
router = APIRouter(dependencies=[Depends(verify_bearer)])
secure_workflow_graph = build_workflow_graph()  # no shared checkpoint: no cross-user thread lookup
workflow_conversations = build_conversation_store()


class SecureWorkflowInput(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    include_trace: bool = False


class MaterialExtractInput(BaseModel):
    task_id: UUID
    version: int = Field(ge=0)


@router.post("/secure-workflow/material-extract")
async def material_extract(input: MaterialExtractInput, request: Request):
    from core import get_model
    from agents.material_extraction import extract_material
    session, _, _, _ = await _verify_workflow_session(request)
    # The backend authorizes owner + HR/admin role for every read and write.
    path = f"/api/material-tasks/{input.task_id}"
    try:
        async with httpx.AsyncClient(base_url=workflow_base_url(), timeout=15, trust_env=False,
                                     follow_redirects=False, cookies={"JSESSIONID":session}) as client:
            response = await client.get(path)
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail="Material access refused.")
            task = response.json()
            if task["version"] != input.version or task["state"] == "SUBMITTED":
                raise HTTPException(status_code=409, detail="Task changed; reload before extraction.")
            try:
                draft = await extract_material(task["content"], get_model(settings.DEFAULT_MODEL))
            except Exception as exc:
                logger.warning("Material extraction rejected; type=%s; contents withheld", type(exc).__name__)
                raise HTTPException(status_code=502, detail="Extraction failed validation; retry or enter a draft manually.")
            saved = await client.put(path + "/draft", json={"version":input.version, "draft":draft.model_dump(mode="json")},
                                     headers={"X-CSRF-TOKEN":request.headers["X-CSRF-TOKEN"]})
            if saved.status_code != 200:
                raise HTTPException(status_code=saved.status_code, detail="Draft was not saved; reload task.")
            return saved.json()
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(status_code=503, detail="Material workflow service is unavailable.")


def _model_usage(messages: list[BaseMessage]) -> dict[str, int] | None:
    """Sum the token counters the model client reports. Never copies message text.

    LangChain exposes `usage_metadata` on AIMessage; some providers only fill
    `response_metadata.token_usage`. Both shapes are read, and the result is a
    plain counter dict so it cannot smuggle content into the answer row.
    """
    calls = input_tokens = output_tokens = cache_hits = 0
    for message in messages:
        usage = getattr(message, 'usage_metadata', None)
        if isinstance(usage, dict) and (usage.get('input_tokens') or usage.get('output_tokens')):
            calls += 1
            input_tokens += int(usage.get('input_tokens') or 0)
            output_tokens += int(usage.get('output_tokens') or 0)
            details = usage.get('input_token_details') or {}
            if isinstance(details, dict):
                cache_hits += int(details.get('cache_read') or 0)
            continue
        raw = getattr(message, 'response_metadata', None)
        token_usage = (raw or {}).get('token_usage') if isinstance(raw, dict) else None
        if isinstance(token_usage, dict) and (token_usage.get('prompt_tokens') or token_usage.get('completion_tokens')):
            calls += 1
            input_tokens += int(token_usage.get('prompt_tokens') or 0)
            output_tokens += int(token_usage.get('completion_tokens') or 0)
            details = token_usage.get('prompt_tokens_details') or {}
            if isinstance(details, dict):
                cache_hits += int(details.get('cached_tokens') or 0)
    if not calls:
        return None
    return {'input_tokens': input_tokens, 'output_tokens': output_tokens,
            'cache_hit_tokens': cache_hits, 'model_calls': calls}


class SecureWorkflowEvaluation(BaseModel):
    answer: ChatMessage
    trace: list[dict[str, Any]]
    # `_run_secure_workflow` already collected these; the endpoint used to drop them,
    # which left `run_adapter.to_grading_input()` unable to see how many HTTP reads a
    # run actually made. A read event carries an endpoint and a status only — never a
    # path, an employee id or tool arguments (asserted by
    # tests/agents/test_workflow_read_events.py), so returning it adds no new exposure.
    backend_read_count: int | None = None
    backend_read_events: list[dict[str, Any]] | None = None
    # Token accounting for cost reporting (docs/180). Aggregated counters only --
    # no message text, no tool arguments, nothing that could carry a person.
    usage: dict[str, int] | None = None


class WorkflowConversationInput(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    thread_id: UUID | None = None
    include_trace: bool = False
    # 缺省 True 保持既有调用方（服务端测试与评测脚本）的合并语义；
    # 工作台在用户换问新问题时显式传 False，避免把「林舟」的待澄清问题
    # 和「纪川」的新问题拼成一轮，导致答案与问题错位。
    answering_clarification: bool = True


class WorkflowConversationOutput(BaseModel):
    thread_id: UUID
    answer: ChatMessage
    clarification_pending: bool
    trace: list[dict[str, Any]] | None = None


_TRACE_TOOLS = {"workflow_find_employee", "workflow_employee", "workflow_history", "workflow_fact_versions", "workflow_renewal_context", "workflow_employment_at", "workflow_change_reports", "workflow_change_reviews", "workflow_change_followups",
                "workflow_evidence_withdrawals", "workflow_review_reopens", "workflow_applied_corrections",
                "workflow_revisions", "workflow_transfer_evidence", "workflow_employment_evidence", "workflow_search_evidence",
                # 少了这几个，轨迹里会记成 "unknown"：判分器按工具名映射路径，
                # BC-REV-001 / BC-STF-001 因此各丢一条调用的归属（docs/145 §4.4）。
                "workflow_fact_versions_at", "workflow_change_conflicts", "workflow_report_conflicts",
                "workflow_departments", "workflow_employees", "workflow_transfer", "workflow_transfers", "workflow_evidence"}
_TRACE_STATUSES = {"ok", "needs_clarification", "not_found", "unauthenticated", "forbidden", "unavailable",
                   "upstream_error", "configuration_error", "invalid_argument", "identity_unverified"}


def _safe_workflow_trace(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """Return bounded tool metadata only; never include arbitrary model/tool text."""
    result: list[dict[str, Any]] = []
    calls: dict[str, str] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                name = call.get("name", "")
                name = name if isinstance(name, str) and name in _TRACE_TOOLS else "unknown"
                call_id = call.get("id")
                if isinstance(call_id, str): calls[call_id] = name
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                safe_args: dict[str, Any] = {}
                for key in ("employee_id", "transfer_id", "report_id", "evidence_id",
                            "limit", "before_id"):
                    value = args.get(key)
                    if type(value) is int and 0 < value <= 9223372036854775807: safe_args[key] = value
                value = args.get("as_of")
                if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value): safe_args["as_of"] = value
                # `system_time` 是模型自己选的时点，不是业务数据。少了它，
                # `workflow_fact_versions_at` 的调用在轨迹里映射不出路径，覆盖率会把
                # 一次真实读取记成没读（BC-STF-001 复现）。`report_id` 同理：
                # `workflow_report_conflicts` 少了它整条调用在覆盖率里消失。
                # 自由文本（name / query / birth_date）继续一律丢弃。
                value = args.get("system_time")
                if isinstance(value, str) and re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?", value):
                    safe_args["system_time"] = value
                # `workflow_search_evidence` 的查询词是自由文本，不能进轨迹；
                # 但少了它这条调用映射不出路径，覆盖率会把一次真实检索记成没读
                # （BC-EVD-009/010/011/012）。折中：只留 16 位十六进制摘要，
                # 判分时把题面里的明文查询词同样摘要后比对——查询词被核对，
                # 但不被保存。
                value = args.get("query")
                if name == "workflow_search_evidence" and isinstance(value, str) and value.strip():
                    safe_args["query_sha256"] = "sha256:" + hashlib.sha256(
                        value.strip().encode("utf-8")).hexdigest()[:16]
                # 身份解析的参数历史上被整个丢弃，于是「模型把整句话当姓名传进来」
                # 只能表现为一次无声的 not_found，事后无法核对（231/本次排查）。
                # 姓名仍然不落明文：只留长度与摘要，足以区分「2 字的姓名」和「7 字的整句」。
                value = args.get("name")
                if name == "workflow_find_employee" and isinstance(value, str) and value.strip():
                    cleaned = value.strip()
                    safe_args["name_len"] = len(cleaned)
                    safe_args["name_sha256"] = "sha256:" + hashlib.sha256(
                        cleaned.encode("utf-8")).hexdigest()[:16]
                result.append({"type":"tool_call", "tool":name, "arguments":safe_args})
        elif isinstance(message, ToolMessage):
            name = calls.get(message.tool_call_id, "unknown")
            state = "unknown"
            try:
                value = json.loads(message.content) if isinstance(message.content, str) else {}
                if isinstance(value, dict):
                    state = value.get("status", "unknown")
                    nested = value.get("data")
                    if state == "ok" and isinstance(nested, dict) and nested.get("status") in _TRACE_STATUSES:
                        state = nested["status"]
                    if state not in _TRACE_STATUSES: state = "unknown"
            except (ValueError, TypeError):
                pass
            if not isinstance(state, str) or state not in _TRACE_STATUSES:
                state = "unknown"
            result.append({"type":"tool_result", "tool":name, "status":state})
        if len(result) >= 64:
            return result[:64]
    return result


async def _verify_workflow_session(request: Request) -> tuple[str, str]:
    """One-shot business query, using only the authenticated backend session.

    Credentials stay in request-local context, never in model messages or config.
    Each tool call is independently authorised by the business service.
    """
    session = request.cookies.get("JSESSIONID", "")
    csrf = request.headers.get("X-CSRF-TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,256}", session) or not csrf or len(csrf) > 1024:
        raise HTTPException(status_code=401, detail="A business login and CSRF token are required.")
    try:
        base = workflow_base_url()
        async with httpx.AsyncClient(base_url=base, timeout=5, trust_env=False, follow_redirects=False) as client:
            cookies = {"JSESSIONID": session}
            verified = await client.post("/api/auth/verify", cookies=cookies, headers={"X-CSRF-TOKEN": csrf})
            if verified.status_code != 204:
                raise HTTPException(status_code=401 if verified.status_code == 401 else 403, detail="Business session or CSRF token is invalid.")
            identity = await client.get("/api/me", cookies=cookies)
            if identity.status_code != 200 or not isinstance(identity.json().get("username"), str):
                raise HTTPException(status_code=401, detail="Business session is invalid.")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=503, detail="Business authentication service is unavailable.")
    role = identity.json().get("role")
    employee_id = identity.json().get("employee_id")
    return (session, identity.json()["username"],
            role if isinstance(role, str) else None,
            employee_id if isinstance(employee_id, int) else None)


async def _execute_workflow(message: str, session: str, capture=None) -> dict[str, Any]:
    reset = workflow_session.set(session)
    read_events=[]
    trace_reset=workflow_read_events.set(read_events)
    # Audit-only sink for the bodies the tools actually received (docs/175).
    # It is bound from harness headers and never reaches the model, the trace or
    # `backend_read_events`; when EVAL_CAPTURE is off this is a no-op.
    capture_token = call_capture.activate(capture)
    deadline = asyncio.timeout(settings.WORKFLOW_QUERY_TIMEOUT_SECONDS)
    try:
        # Keep MCP scopes in this task so cancellation unwinds their subprocess
        # resources before returning; never leave a detached query running.
        async with deadline:
            transport = os.getenv('ARCHIVE_WORKFLOW_TRANSPORT', 'direct')
            if transport in ('mcp', 'mcp_http'):
                from agents.archive_mcp_client import request_mcp_tools
                async with request_mcp_tools(session) as tools:
                    result = await build_workflow_graph(tools).ainvoke(
                        {"messages": [HumanMessage(content=message)]},
                        {"configurable": {"model": settings.DEFAULT_MODEL}, "recursion_limit": 16})
            elif transport == 'direct':
                result = await secure_workflow_graph.ainvoke(
                    {"messages": [HumanMessage(content=message)]},
                    {"configurable": {"model": settings.DEFAULT_MODEL}, "recursion_limit": 16})
            else:
                raise ValueError('unsupported workflow transport')
        result['backend_read_count']=len(read_events) if transport=='direct' else None
        result['backend_read_events']=read_events if transport=='direct' else None
        result['backend_read_scope']='direct tool HTTP attempts only; excludes login, entry authorization and independent snapshots'
        return result
    except Exception as exc:
        if deadline.expired():
            logger.warning("Secure workflow query exceeded its execution deadline; details withheld")
            raise HTTPException(status_code=504, detail="Business query timed out; please retry.") from None
        logger.error("Secure workflow query failed; error_type=%s; details withheld", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Unable to complete business query.")
    finally:
        call_capture.deactivate(capture_token)
        workflow_read_events.reset(trace_reset)
        workflow_session.reset(reset)


async def _run_secure_workflow(input: SecureWorkflowInput, request: Request) -> dict[str, Any]:
    session, _, _, _ = await _verify_workflow_session(request)
    # A harness may label the request with (run, arm, case, iteration) so the
    # captured bodies can be joined back to the answer row. Unlabelled or
    # malformed labels simply mean "no capture", never an error.
    capture = call_capture.context_from_headers(request.headers)
    return await _execute_workflow(input.message, session, capture=capture)


def _thread_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ThreadNotFound): return HTTPException(status_code=404, detail="Conversation unavailable.")
    if isinstance(exc, ThreadBusy): return HTTPException(status_code=409, detail="Conversation already in progress.")
    return HTTPException(status_code=503, detail="Conversation capacity reached.")


_NEW_PERSON_STOP = {
    "他的", "她的", "该员", "这位", "此人", "上述", "现在", "哪个", "部门",
    "门禁", "材料", "历史", "调岗", "员工", "工号", "之前", "当时", "后来",
    "还是", "还有", "确认", "查询", "帮我", "请问", "一下", "什么", "怎么",
    "是否", "以及", "这个", "那个", "上一", "下一", "已经", "可以", "需要",
    "麻烦", "档案", "任职", "记录", "编号", "证据", "复核", "撤回", "重开",
    "冲突", "在哪", "哪个", "多少", "几次", "这次", "那次", "依据",
}
_NEW_PERSON_RE = re.compile(r"^([\u4e00-\u9fff]{2,4})(?=现在|在|的|呢|吗|$)")
_NEW_PERSON_SPLIT = re.compile(r"[，,。！？!?：:；;（）()\s]+")
_NAME_PREFIX = re.compile(r"^(请问|帮我|麻烦|查一下|查询|查|找|看|问|关于|请|那|那么|还有|另外|以及|补录)")
_COREFERENCE_RE = re.compile(r"(他|她|该员工|这位|此人|上述|其)")
_FOLLOWUP_RE = re.compile(r"(现在|呢|那|那么|还|又|再|后来|之前|当时|几次|几个|多少)")
_EMPLOYEE_READ_TOOLS = {
    "workflow_employee", "workflow_history", "workflow_fact_versions",
    "workflow_employment_at", "workflow_revisions", "workflow_change_reports",
    "workflow_change_reviews", "workflow_employment_evidence",
    "workflow_search_evidence", "workflow_change_conflicts",
    "workflow_evidence_withdrawals", "workflow_review_reopens",
}


def _looks_like_new_person(message: str) -> bool:
    for part in _NEW_PERSON_SPLIT.split(message.strip()):
        part = _NAME_PREFIX.sub("", part).strip()
        match = _NEW_PERSON_RE.match(part)
        if not match:
            continue
        token = match.group(1)
        if token in _NEW_PERSON_STOP:
            continue
        if token[0] in "他她它我你这那该其上下本此次调各几多哪什么怎还又再就都也才刚已":
            continue
        return True
    return False


def _needs_employee_context(message: str) -> bool:
    """Only clear pronoun/short follow-ups inherit the prior employee id."""
    if _explicit_workflow_ids(message):
        return False
    if _looks_like_new_person(message):
        return False
    if _COREFERENCE_RE.search(message):
        return True
    return bool(len(message) <= 24 and _FOLLOWUP_RE.search(message))


def _conversation_prefix(employee_id: int | None, message: str,
                         answering_clarification: bool) -> str:
    if employee_id is None or not answering_clarification:
        return ""
    if not _needs_employee_context(message):
        return ""
    # 必须写成身份闸门认得的「员工编号 N」；写成「工号 N」时
    # archive_assistant._explicit_workflow_ids 不认，调用会被判定为未验证身份并拦截。
    prefix = ("会话上下文（仅供指代消歧）：上一轮已确认员工编号 "
              f"{employee_id}。若本轮提到其他人员，请以本轮查询为准并重新确认。\n")
    return prefix[:160]


def _confirmed_employee_from_messages(messages, explicit_ids: set[int]) -> int | None:
    """Resolve the confirmed employee from backend results only, never model args.

    - Explicit user IDs must be confirmed themselves; another person's unique find
      cannot replace the ID the user actually wrote down.
    - Without an explicit ID, a single unique find is already a backend confirmation.
    - Multiple unique finds need a successful employee-scoped read to choose one.
    """
    calls: dict[str, tuple[str, dict]] = {}
    unique_ids: set[int] = set()
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls or []:
            call_id = call.get("id")
            if isinstance(call_id, str):
                calls[call_id] = (str(call.get("name")), call.get("args") or {})
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name != "workflow_find_employee":
            continue
        try:
            outer = json.loads(message.content)
            nested = outer.get("data")
            if (outer.get("status") == "ok" and isinstance(nested, dict)
                    and nested.get("status") == "ok"
                    and isinstance(nested.get("data"), list)
                    and len(nested["data"]) == 1
                    and type(nested["data"][0].get("id")) is int):
                unique_ids.add(nested["data"][0]["id"])
        except (ValueError, TypeError, AttributeError):
            continue
    stated = {value for value in explicit_ids
              if type(value) is int and value > 0}
    candidates = stated if stated else unique_ids
    if stated:
        confirmed = unique_ids & stated
        if len(confirmed) == 1:
            return next(iter(confirmed))
    elif len(unique_ids) == 1:
        # 唯一命中已经由后端确认；不要求模型再补一次 employee 读取。
        return next(iter(unique_ids))
    for message in reversed(messages):
        if not isinstance(message, ToolMessage) or message.name not in _EMPLOYEE_READ_TOOLS:
            continue
        call = calls.get(message.tool_call_id)
        if not call:
            continue
        employee_id = call[1].get("employee_id")
        if type(employee_id) is not int or employee_id not in candidates:
            continue
        try:
            outer = json.loads(message.content)
        except (ValueError, TypeError):
            continue
        if outer.get("status") != "ok":
            continue
        return employee_id
    return None


def _prepare_workflow_turn(
    input: WorkflowConversationInput,
    pending: str | None,
    stored_employee_id: int | None,
) -> tuple[str, set[int], bool, str | None]:
    explicit_ids = _explicit_workflow_ids(input.message)
    new_identity = bool(explicit_ids) or _looks_like_new_person(input.message)
    # 未确认的旧问题只在「明确补充身份」时继承；新问题一律独立成轮。
    carry = pending if (pending and input.answering_clarification) else None
    if carry:
        message = f"用户原始问题：{carry}\n用户补充：{input.message}"
    else:
        prefix = _conversation_prefix(stored_employee_id, input.message,
                                      input.answering_clarification)
        message = prefix + input.message
    return message, explicit_ids, new_identity, carry


def _build_workflow_output(
    input: WorkflowConversationInput,
    thread_id: str,
    messages: list[BaseMessage],
    explicit_ids: set[int],
    new_identity: bool,
    carry: str | None,
    stored_employee_id: int | None,
) -> tuple[WorkflowConversationOutput, str | None, int | None]:
    confirmed = _confirmed_employee_from_messages(messages, explicit_ids)
    if new_identity or not input.answering_clarification:
        next_employee_id = confirmed
    else:
        next_employee_id = confirmed if confirmed is not None else stored_employee_id
    trace = _safe_workflow_trace(messages)
    statuses = [e["status"] for e in trace if e.get("type") == "tool_result" and e.get("tool") == "workflow_find_employee"]
    supplied_ids = _explicit_workflow_ids(input.message) or _explicit_workflow_ids(carry or "")
    checked_id = any(
        e.get("type") == "tool_call" and e.get("arguments", {}).get("employee_id") in supplied_ids
        for e in trace
    )
    unresolved_followup = carry is not None and not statuses and not checked_id
    needs_clarification = bool((statuses and statuses[-1] == "needs_clarification" and not checked_id) or unresolved_followup)
    next_pending = (carry or input.message) if needs_clarification else None
    answer = (
        ChatMessage(type="ai", content="尚未核对到唯一身份，请补充出生日期，或提供经确认的员工编号。")
        if unresolved_followup
        else langchain_to_chat_message(messages[-1])
    )
    output = WorkflowConversationOutput(
        thread_id=thread_id,
        answer=answer,
        clarification_pending=needs_clarification,
        trace=trace if input.include_trace else None,
    )
    return output, next_pending, next_employee_id


@router.post("/secure-workflow/conversation")
async def workflow_conversation(input: WorkflowConversationInput, request: Request) -> WorkflowConversationOutput:
    """Only pending user questions are retained; prior tool data/answers are never replayed."""
    session, username, _, _ = await _verify_workflow_session(request)
    try:
        thread_id, pending = workflow_conversations.begin(
            username, session, str(input.thread_id) if input.thread_id else None)
        stored_employee_id = workflow_conversations.confirmed_employee_id(
            username, session, thread_id)
    except (ThreadNotFound, ThreadBusy, ThreadCapacity) as exc:
        raise _thread_error(exc)
    success = False
    next_pending = pending
    next_employee_id = stored_employee_id
    try:
        message, explicit_ids, new_identity, carry = _prepare_workflow_turn(
            input, pending, stored_employee_id
        )
        result = await _execute_workflow(message, session)
        output, next_pending, next_employee_id = _build_workflow_output(
            input, thread_id, result["messages"], explicit_ids, new_identity, carry, stored_employee_id
        )
        success = True
        return output
    finally:
        workflow_conversations.finish(thread_id, username, session, input.message, next_pending,
                                      success=success,
                                      confirmed_employee_id=next_employee_id)


def _sse_event(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/secure-workflow/conversation/stream")
async def workflow_conversation_stream(input: WorkflowConversationInput, request: Request) -> StreamingResponse:
    """SSE stream for workbench query: incremental tool trace + token streaming."""
    session, username, _, _ = await _verify_workflow_session(request)
    try:
        thread_id, pending = workflow_conversations.begin(
            username, session, str(input.thread_id) if input.thread_id else None)
        stored_employee_id = workflow_conversations.confirmed_employee_id(
            username, session, thread_id)
    except (ThreadNotFound, ThreadBusy, ThreadCapacity) as exc:
        raise _thread_error(exc)

    message, explicit_ids, new_identity, carry = _prepare_workflow_turn(
        input, pending, stored_employee_id
    )

    async def event_generator() -> AsyncGenerator[str, None]:
        success = False
        next_pending = pending
        next_employee_id = stored_employee_id
        reset = workflow_session.set(session)
        read_events: list[dict[str, Any]] = []
        trace_reset = workflow_read_events.set(read_events)
        deadline = asyncio.timeout(settings.WORKFLOW_QUERY_TIMEOUT_SECONDS)
        all_messages: list[BaseMessage] = [HumanMessage(content=message)]
        sent_trace_count = 0

        async def _stream_graph(graph) -> AsyncGenerator[str, None]:
            nonlocal sent_trace_count
            async for stream_mode, chunk in graph.astream(
                {"messages": [HumanMessage(content=message)]},
                {"configurable": {"model": settings.DEFAULT_MODEL}, "recursion_limit": 16},
                stream_mode=["messages", "updates"],
            ):
                if stream_mode == "updates" and isinstance(chunk, dict):
                    for node_output in chunk.values():
                        if isinstance(node_output, dict) and isinstance(node_output.get("messages"), list):
                            all_messages.extend(node_output["messages"])
                    if input.include_trace:
                        current_trace = _safe_workflow_trace(all_messages)
                        while sent_trace_count < len(current_trace):
                            yield _sse_event("trace", current_trace[sent_trace_count])
                            sent_trace_count += 1
                elif stream_mode == "messages" and isinstance(chunk, tuple) and len(chunk) == 2:
                    msg_chunk, metadata = chunk
                    if (
                        isinstance(metadata, dict)
                        and metadata.get("langgraph_node") == "model"
                        and isinstance(msg_chunk, AIMessageChunk)
                        and not getattr(msg_chunk, "tool_call_chunks", None)
                        and isinstance(msg_chunk.content, str)
                        and msg_chunk.content
                    ):
                        yield _sse_event("token", {"content": msg_chunk.content})

        try:
            yield _sse_event("status", {"stage": "running", "thread_id": str(thread_id)})
            async with deadline:
                transport = os.getenv("ARCHIVE_WORKFLOW_TRANSPORT", "direct")
                if transport in ("mcp", "mcp_http"):
                    from agents.archive_mcp_client import request_mcp_tools
                    async with request_mcp_tools(session) as tools:
                        async for evt in _stream_graph(build_workflow_graph(tools)):
                            yield evt
                elif transport == "direct":
                    async for evt in _stream_graph(secure_workflow_graph):
                        yield evt
                else:
                    raise ValueError("unsupported workflow transport")

            output, next_pending, next_employee_id = _build_workflow_output(
                input, thread_id, all_messages, explicit_ids, new_identity, carry, stored_employee_id
            )
            success = True
            yield _sse_event("done", output.model_dump(mode="json"))
        except Exception as exc:
            if deadline.expired():
                logger.warning("Secure workflow stream exceeded its execution deadline; details withheld")
                yield _sse_event("error", {"status": 504, "detail": "Business query timed out; please retry."})
            else:
                logger.error("Secure workflow stream failed; error_type=%s; details withheld", type(exc).__name__)
                yield _sse_event("error", {"status": 500, "detail": "Unable to complete business query."})
        finally:
            workflow_read_events.reset(trace_reset)
            workflow_session.reset(reset)
            workflow_conversations.finish(
                thread_id, username, session, input.message, next_pending,
                success=success, confirmed_employee_id=next_employee_id
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/secure-workflow/conversation/{thread_id}")
async def workflow_conversation_history(thread_id: UUID, request: Request) -> dict[str, Any]:
    session, username, _, _ = await _verify_workflow_session(request)
    try:
        questions, pending = workflow_conversations.history(username, session, str(thread_id))
        return {"thread_id":str(thread_id), "questions":questions, "clarification_pending":pending}
    except (ThreadNotFound, ThreadBusy) as exc:
        raise _thread_error(exc)


@router.delete("/secure-workflow/conversation/{thread_id}", status_code=204)
async def delete_workflow_conversation(thread_id: UUID, request: Request) -> None:
    session, username, _, _ = await _verify_workflow_session(request)
    try:
        workflow_conversations.delete(username, session, str(thread_id))
    except (ThreadNotFound, ThreadBusy) as exc:
        raise _thread_error(exc)


@router.post("/secure-workflow/query")
async def secure_workflow_query(input: SecureWorkflowInput, request: Request) -> ChatMessage | SecureWorkflowEvaluation:
    result = await _run_secure_workflow(input, request)
    answer = langchain_to_chat_message(result["messages"][-1])
    if input.include_trace:
        return SecureWorkflowEvaluation(
            answer=answer, trace=_safe_workflow_trace(result["messages"]),
            backend_read_count=result.get("backend_read_count"),
            backend_read_events=result.get("backend_read_events"),
            usage=_model_usage(result["messages"]))
    return answer


@router.post("/secure-workflow/evaluate", deprecated=True)
async def evaluate_secure_workflow(input: SecureWorkflowInput, request: Request) -> SecureWorkflowEvaluation:
    """Use only with fictional data; trace exposes allowlisted tool metadata."""
    result = await _run_secure_workflow(input, request)
    return SecureWorkflowEvaluation(answer=langchain_to_chat_message(result["messages"][-1]),
                                    trace=_safe_workflow_trace(result["messages"]))


class SecureArchiveInput(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    include_trace: bool = False


_ARCHIVE_TRACE_TOOLS = {"find_person", "query_events", "get_change_log", "get_evidence"}


def _safe_archive_trace(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """Bounded tool metadata for the archive graph; identifiers and dates only."""
    result: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            name = call.get("name", "")
            if name not in _ARCHIVE_TRACE_TOOLS:
                continue
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            safe_args: dict[str, Any] = {}
            for key in ("person_id", "event_id", "event_type"):
                value = args.get(key)
                if isinstance(value, str) and len(value) <= 32:
                    safe_args[key] = value
            for key in ("as_of", "birth_date"):
                value = args.get(key)
                if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    safe_args[key] = value
            value = args.get("name")
            if isinstance(value, str) and 1 <= len(value) <= 20:
                safe_args["name"] = value
            source_ids = args.get("source_ids")
            if isinstance(source_ids, list) and 0 < len(source_ids) <= 20:
                cleaned = [item for item in source_ids
                           if isinstance(item, str) and re.fullmatch(r"S\d{3}", item)]
                if cleaned:
                    safe_args["source_ids"] = cleaned
            result.append({"type": "tool_call", "tool": name, "arguments": safe_args})
    return result


def archive_scope(role: str | None, employee_id: int | None = None):
    """ARCHIVE_AUTHZ_MODE=off keeps offline harness behaviour; default is enforce."""
    from archive_domain.access import UNRESTRICTED, person_ids_for_employee, scope_for_role
    if os.getenv('ARCHIVE_AUTHZ_MODE', 'enforce').strip().lower() == 'off':
        return UNRESTRICTED
    if (role or '').strip().upper() == 'EMPLOYEE' and employee_id is not None:
        return scope_for_role(role, person_ids=sorted(person_ids_for_employee(employee_id)))
    return scope_for_role(role)


_SOURCE_ID_RE = re.compile(r"\bS\d{3}\b")


_PROMPT_SHA_CACHE: dict[str, str] = {}
_CITED_SOURCE_RE = re.compile(r"\bS\d{3}\b")


def _prompt_sha() -> str | None:
    """sha256 of the prompt actually in use, memoised per process."""
    try:
        from agents.archive_assistant import RELIABLE_PROMPT
    except Exception:  # noqa: BLE001
        return None
    digest = _PROMPT_SHA_CACHE.get('sha')
    if digest is None:
        import hashlib as _hashlib
        digest = _hashlib.sha256(RELIABLE_PROMPT.encode()).hexdigest()
        _PROMPT_SHA_CACHE['sha'] = digest
    return digest


def _answer_fingerprint(answer: Any) -> dict[str, Any]:
    text = answer if isinstance(answer, str) else getattr(answer, 'content', '')
    cited = sorted(set(_CITED_SOURCE_RE.findall(text or '')))
    return {'prompt_sha256': _prompt_sha(),
            'answer_chars': len(text or ''),
            'answer_excerpt': (text or '')[:400],
            'sources_cited': cited}


def _emit_request_metrics(entry: dict[str, Any]) -> None:
    """Per-request metrics for the observation dashboard (latency, denominator)."""
    logger.info("request_metrics %s", json.dumps(entry, ensure_ascii=False, sort_keys=True))
    path = os.getenv('ARCHIVE_REQUEST_LOG_PATH')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    except OSError:
        logger.warning("request_metrics_write_failed")


_GRAY_PROMPT_CACHE: dict[str, Any] = {}


def _gray_ratio() -> float:
    try:
        value = float(os.getenv('GRAY_C1_RATIO', '0') or 0)
    except ValueError:
        return 0.0
    return max(0.0, min(1.0, value))


def _gray_arm(request_id: str) -> str:
    """Deterministic per-request arm; same request id always lands the same side."""
    ratio = _gray_ratio()
    if ratio <= 0:
        return 'control'
    import hashlib as _hashlib
    bucket = int(_hashlib.sha256(str(request_id).encode()).hexdigest()[:8], 16) % 1000
    return 'treatment' if bucket < int(ratio * 1000) else 'control'


def _treatment_graph():
    """Lazily build the candidate graph from the frozen treatment prompt file."""
    path = os.getenv('GRAY_C1_PROMPT_PATH')
    if not path or not os.path.exists(path):
        return None
    cached = _GRAY_PROMPT_CACHE.get('graph')
    if cached is not None:
        return cached
    from agents.archive_assistant import build_archive_graph
    prompt = open(path, encoding='utf-8').read().replace('\r\n', '\n')
    graph = build_archive_graph(prompt, verify_identity=True)
    _GRAY_PROMPT_CACHE['graph'] = graph
    return graph


def _write_authz_audit(entry: dict[str, Any]) -> None:
    """One audit record per request that hit an authorization decision."""
    logger.warning("authz_audit %s", json.dumps(entry, ensure_ascii=False, sort_keys=True))
    path = os.getenv('ARCHIVE_AUTHZ_AUDIT_PATH')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    except OSError:
        logger.warning("authz_audit_write_failed")


async def _execute_archive(message: str, scope=None, arm: str = 'control') -> dict[str, Any]:
    """Drive the archive graph (fictional local data; no business HTTP calls)."""
    from agents import archive_assistant as archive_module
    from archive_domain.access import (collect_denials, reset_denial_log, reset_scope,
                                       set_scope, start_denial_log)
    denial_token = start_denial_log()
    token = set_scope(scope) if scope is not None else None
    deadline = asyncio.timeout(settings.WORKFLOW_QUERY_TIMEOUT_SECONDS)
    try:
        graph = archive_module.archive_assistant
        if arm == 'treatment':
            candidate = _treatment_graph()
            if candidate is not None:
                graph = candidate
        async with deadline:
            result = await graph.ainvoke(
                {"messages": [HumanMessage(content=message)]},
                {"configurable": {"model": settings.DEFAULT_MODEL}, "recursion_limit": 16})
        result['_authz_denials'] = collect_denials()
        return result
    except Exception as exc:
        if deadline.expired():
            logger.warning("Secure archive query exceeded its execution deadline; details withheld")
            raise HTTPException(status_code=504, detail="Archive query timed out; please retry.") from None
        logger.error("Secure archive query failed; error_type=%s; details withheld", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Unable to complete archive query.") from None
    finally:
        if token is not None:
            reset_scope(token)
        reset_denial_log(denial_token)


@router.post("/secure-archive/query")
async def secure_archive_query(input: SecureArchiveInput, request: Request):
    """Same session/CSRF gate as the workflow route; drives the archive graph."""
    _, username, role, employee_id = await _verify_workflow_session(request)
    scope = archive_scope(role, employee_id)
    request_id = uuid7()
    base_audit = {'request_id': str(request_id), 'actor': username, 'role': role,
                  'employee_id': employee_id, 'scope_mode': scope.mode,
                  'at': datetime.now(timezone.utc).isoformat()}
    started_at = time.perf_counter()
    has_source_id = bool(_SOURCE_ID_RE.search(input.message or ''))
    if scope.mode == 'deny_all':
        _write_authz_audit({**base_audit, 'decision': 'denied',
                            'reason': scope.reason or 'no scope'})
        _emit_request_metrics({**base_audit, 'route': '/secure-archive/query',
                               'status': 403, 'has_source_id': has_source_id,
                               'latency_ms': round((time.perf_counter() - started_at) * 1000, 1),
                               'tool_calls': 0, 'model_calls': 0})
        raise HTTPException(status_code=403,
                            detail="No authorized archive scope for this account.")
    arm = _gray_arm(request_id)
    try:
        result = await _execute_archive(input.message, scope, arm)
    except HTTPException as exc:
        _emit_request_metrics({**base_audit, 'route': '/secure-archive/query',
                               'status': exc.status_code, 'has_source_id': has_source_id,
                               'latency_ms': round((time.perf_counter() - started_at) * 1000, 1),
                               'tool_calls': 0, 'model_calls': 0})
        raise
    denials = result.get('_authz_denials') or []
    if denials:
        _write_authz_audit({**base_audit, 'decision': 'partially_denied', 'denials': denials})
    answer = langchain_to_chat_message(result["messages"][-1])
    trace = _safe_archive_trace(result["messages"])
    returned = sorted({item.get('tool') for item in trace
                       if isinstance(item, dict) and item.get('tool')})
    requested = sorted({sid for item in trace
                        for sid in ((item.get('arguments') or {}).get('source_ids') or [])})
    _emit_request_metrics({**base_audit, 'route': '/secure-archive/query', 'status': 200,
                           'has_source_id': has_source_id,
                           'latency_ms': round((time.perf_counter() - started_at) * 1000, 1),
                           'tool_calls': len(trace), 'tools_called': returned,
                           'requested_source_ids': requested,
                           'model_calls': result.get('_model_calls', 0),
                           'arm': arm, **_answer_fingerprint(answer)})
    if input.include_trace:
        return SecureWorkflowEvaluation(answer=answer, trace=_safe_archive_trace(result["messages"]),
                                        usage=_model_usage(result["messages"]))
    return answer
# AG-UI protocol endpoints inherit the same bearer auth - see service/agui.py
router.include_router(agui_router)


@router.get("/info")
async def info() -> ServiceMetadata:
    models = list(settings.AVAILABLE_MODELS)
    models.sort()
    return ServiceMetadata(
        agents=get_all_agent_info(),
        models=models,
        default_agent=DEFAULT_AGENT,
        default_model=settings.DEFAULT_MODEL,
    )


async def _handle_input(
    user_input: UserInput, agent: AgentGraph, agent_id: str
) -> tuple[dict[str, Any], UUID]:
    """
    Parse user input and handle any required interrupt resumption.
    Returns kwargs for agent invocation and the run_id.
    """
    run_id = uuid7()
    thread_id = user_input.thread_id or str(uuid4())
    user_id = user_input.user_id or str(uuid4())

    configurable = {"thread_id": thread_id, "user_id": user_id}
    if user_input.model is not None:
        ensure_model_available(user_input.model)
        configurable["model"] = user_input.model

    callbacks: list[Any] = []
    if settings.LANGFUSE_TRACING:
        # Initialize Langfuse CallbackHandler for Langchain (tracing)
        langfuse_handler = CallbackHandler()

        callbacks.append(langfuse_handler)

    if user_input.agent_config:
        # Check for reserved keys (including 'model' even if not in configurable)
        reserved_keys = {"thread_id", "user_id", "model"}
        if overlap := reserved_keys & user_input.agent_config.keys():
            raise HTTPException(
                status_code=422,
                detail=f"agent_config contains reserved keys: {overlap}",
            )
        configurable.update(user_input.agent_config)

    config = RunnableConfig(
        configurable=configurable,
        metadata={"user_id": user_id, "agent_id": agent_id},
        run_id=run_id,
        callbacks=callbacks,
    )

    # Check for interrupts that need to be resumed
    state = await agent.aget_state(config=config)

    interrupted_tasks = [
        task for task in state.tasks if hasattr(task, "interrupts") and task.interrupts
    ]

    input: Command | dict[str, Any]
    if interrupted_tasks:
        # assume user input is response to resume agent execution from interrupt
        input = Command(resume=user_input.message)
    else:
        input = {"messages": [HumanMessage(content=user_input.message)]}

    kwargs = {
        "input": input,
        "config": config,
    }

    return kwargs, run_id


@router.post("/{agent_id}/invoke", operation_id="invoke_with_agent_id")
@router.post("/invoke")
async def invoke(user_input: UserInput, agent_id: str = DEFAULT_AGENT) -> ChatMessage:
    """
    Invoke an agent with user input to retrieve a final response.

    If agent_id is not provided, the default agent will be used.
    Use thread_id to persist and continue a multi-turn conversation. run_id kwarg
    is also attached to messages for recording feedback.
    Use user_id to persist and continue a conversation across multiple threads.
    """
    # NOTE: Currently this only returns the last message or interrupt.
    # In the case of an agent outputting multiple AIMessages (such as the background step
    # in interrupt-agent, or a tool step in research-assistant), it's omitted. Arguably,
    # you'd want to include it. You could update the API to return a list of ChatMessages
    # in that case.
    agent: AgentGraph = get_agent(agent_id)
    kwargs, run_id = await _handle_input(user_input, agent, agent_id)

    try:
        response_events: list[tuple[str, Any]] = await agent.ainvoke(**kwargs, stream_mode=["updates", "values"])  # type: ignore # fmt: skip
        response_type, response = response_events[-1]
        # A run that stops on an interrupt reports it on the final event of either stream
        # mode, so check for the interrupt before falling back to the last message.
        if "__interrupt__" in response:
            # Return the value of the first interrupt as an AIMessage
            output = langchain_to_chat_message(
                AIMessage(content=response["__interrupt__"][0].value)
            )
        elif response_type == "values":
            # Normal response, the agent completed successfully
            output = langchain_to_chat_message(response["messages"][-1])
        else:
            raise ValueError(f"Unexpected response type: {response_type}")

        output.run_id = str(run_id)
        return output
    except Exception as e:
        logger.error(f"An exception occurred: {e}")
        raise HTTPException(status_code=500, detail="Unexpected error")


async def message_generator(
    user_input: StreamInput, agent_id: str = DEFAULT_AGENT
) -> AsyncGenerator[str, None]:
    """
    Generate a stream of messages from the agent.

    This is the workhorse method for the /stream endpoint.
    """
    agent: AgentGraph = get_agent(agent_id)
    kwargs, run_id = await _handle_input(user_input, agent, agent_id)

    try:
        # Process streamed events from the graph and yield messages over the SSE stream.
        async for stream_event in agent.astream(  # type: ignore[no-matching-overload]
            **kwargs, stream_mode=["updates", "messages", "custom"], subgraphs=True
        ):
            if not isinstance(stream_event, tuple):
                continue
            # Handle different stream event structures based on subgraphs
            if len(stream_event) == 3:
                # With subgraphs=True: (node_path, stream_mode, event)
                _, stream_mode, event = stream_event
            else:
                # Without subgraphs: (stream_mode, event)
                stream_mode, event = stream_event
            new_messages: list[Any] = []
            if stream_mode == "updates":
                for node, updates in event.items():
                    # A simple approach to handle agent interrupts.
                    # In a more sophisticated implementation, we could add
                    # some structured ChatMessage type to return the interrupt value.
                    if node == "__interrupt__":
                        interrupt: Interrupt
                        for interrupt in updates:
                            new_messages.append(AIMessage(content=interrupt.value))
                        continue
                    updates = updates or {}
                    update_messages = updates.get("messages", [])
                    # special cases for using langgraph-supervisor library
                    if "supervisor" in node or "sub-agent" in node:
                        # the only tools that come from the actual agent are the handoff and handback tools
                        if isinstance(update_messages[-1], ToolMessage):
                            if "sub-agent" in node and len(update_messages) > 1:
                                # If this is a sub-agent, we want to keep the last 2 messages - the handback tool, and it's result
                                update_messages = update_messages[-2:]
                            else:
                                # If this is a supervisor, we want to keep the last message only - the handoff result. The tool comes from the 'agent' node.
                                update_messages = [update_messages[-1]]
                        else:
                            update_messages = []
                    new_messages.extend(update_messages)

            if stream_mode == "custom":
                new_messages = [event]

            # LangGraph streaming may emit tuples: (field_name, field_value)
            # e.g. ('content', <str>), ('tool_calls', [ToolCall,...]), ('additional_kwargs', {...}), etc.
            # We accumulate only supported fields into `parts` and skip unsupported metadata.
            # More info at: https://langchain-ai.github.io/langgraph/cloud/how-tos/stream_messages/
            processed_messages = []
            current_message: dict[str, Any] = {}
            for message in new_messages:
                if isinstance(message, tuple):
                    key, value = message
                    # Store parts in temporary dict
                    current_message[key] = value
                else:
                    # Add complete message if we have one in progress
                    if current_message:
                        processed_messages.append(_create_ai_message(current_message))
                        current_message = {}
                    processed_messages.append(message)

            # Add any remaining message parts
            if current_message:
                processed_messages.append(_create_ai_message(current_message))

            for message in processed_messages:
                try:
                    chat_message = langchain_to_chat_message(message)
                    chat_message.run_id = str(run_id)
                except Exception as e:
                    logger.error(f"Error parsing message: {e}")
                    yield f"data: {json.dumps({'type': 'error', 'content': 'Unexpected error'})}\n\n"
                    continue
                # LangGraph re-sends the input message, which feels weird, so drop it
                if chat_message.type == "human" and chat_message.content == user_input.message:
                    continue
                yield f"data: {json.dumps({'type': 'message', 'content': chat_message.model_dump()})}\n\n"

            if stream_mode == "messages":
                if not user_input.stream_tokens:
                    continue
                msg, metadata = event
                if "skip_stream" in metadata.get("tags", []):
                    continue
                # For some reason, astream("messages") causes non-LLM nodes to send extra messages.
                # Drop them.
                if not isinstance(msg, AIMessageChunk):
                    continue
                content = remove_tool_calls(msg.content)
                if content:
                    # Empty content in the context of OpenAI usually means
                    # that the model is asking for a tool to be invoked.
                    # So we only print non-empty content.
                    yield f"data: {json.dumps({'type': 'token', 'content': convert_message_content_to_string(content)})}\n\n"
    except Exception as e:
        logger.error(f"Error in message generator: {e}")
        yield f"data: {json.dumps({'type': 'error', 'content': 'Internal server error'})}\n\n"
    finally:
        yield "data: [DONE]\n\n"


def _create_ai_message(parts: dict) -> AIMessage:
    sig = inspect.signature(AIMessage)
    valid_keys = set(sig.parameters)
    filtered = {k: v for k, v in parts.items() if k in valid_keys}
    return AIMessage(**filtered)


def _sse_response_example() -> dict[int | str, Any]:
    return {
        status.HTTP_200_OK: {
            "description": "Server Sent Event Response",
            "content": {
                "text/event-stream": {
                    "example": "data: {'type': 'token', 'content': 'Hello'}\n\ndata: {'type': 'token', 'content': ' World'}\n\ndata: [DONE]\n\n",
                    "schema": {"type": "string"},
                }
            },
        }
    }


@router.post(
    "/{agent_id}/stream",
    response_class=StreamingResponse,
    responses=_sse_response_example(),
    operation_id="stream_with_agent_id",
)
@router.post("/stream", response_class=StreamingResponse, responses=_sse_response_example())
async def stream(user_input: StreamInput, agent_id: str = DEFAULT_AGENT) -> StreamingResponse:
    """
    Stream an agent's response to a user input, including intermediate messages and tokens.

    If agent_id is not provided, the default agent will be used.
    Use thread_id to persist and continue a multi-turn conversation. run_id kwarg
    is also attached to all messages for recording feedback.
    Use user_id to persist and continue a conversation across multiple threads.

    Set `stream_tokens=false` to return intermediate messages but not token-by-token.
    """
    return StreamingResponse(
        message_generator(user_input, agent_id),
        media_type="text/event-stream",
    )


@router.post("/feedback")
async def feedback(feedback: Feedback) -> FeedbackResponse:
    """
    Record feedback for a run to LangSmith.

    This is a simple wrapper for the LangSmith create_feedback API, so the
    credentials can be stored and managed in the service rather than the client.
    See: https://api.smith.langchain.com/redoc#tag/feedback/operation/create_feedback_api_v1_feedback_post
    """
    client = LangsmithClient()
    kwargs = feedback.kwargs or {}
    client.create_feedback(
        run_id=feedback.run_id,
        key=feedback.key,
        score=feedback.score,
        **kwargs,
    )
    return FeedbackResponse()


@router.post("/{agent_id}/history", operation_id="history_with_agent_id")
@router.post("/history")
async def history(input: ChatHistoryInput, agent_id: str = DEFAULT_AGENT) -> ChatHistory:
    """
    Read history in explicitly enabled trusted-host mode, not as an end-user API.

    If agent_id is not provided, the default agent will be used.
    """
    agent: AgentGraph = get_agent(agent_id)
    config = RunnableConfig(configurable={"thread_id": input.thread_id})
    try:
        messages: list[BaseMessage] = []
        # Functional-API agents keep the conversation in `__previous__`, which aget_state
        # doesn't return, so read the raw checkpoint first and only fall back for graphs.
        checkpointer = getattr(agent, "checkpointer", None)
        if checkpointer:
            tup = await checkpointer.aget_tuple(config)
            if tup and "__previous__" in (tup.checkpoint.get("channel_values") or {}):
                messages = messages_from_checkpoint(tup.checkpoint)
        if not messages:
            state_snapshot = await agent.aget_state(config=config)
            messages = state_snapshot.values["messages"]
        chat_messages: list[ChatMessage] = [langchain_to_chat_message(m) for m in messages]
        return ChatHistory(messages=chat_messages)
    except Exception as e:
        logger.error(f"An exception occurred: {e}")
        raise HTTPException(status_code=500, detail="Unexpected error")


@router.get("/{agent_id}/threads", operation_id="threads_with_agent_id")
@router.get("/threads")
async def threads(
    input: UserThreadsInput = Depends(), agent_id: str = DEFAULT_AGENT
) -> UserThreads:
    """
    List a user's conversation threads for an agent, most recently updated first.

    This endpoint is disabled by default. In trusted-host mode the shared bearer
    holder has administrative access; user_id is metadata, not an identity claim.
    End-user conversations must use the business-session endpoints instead.
    """
    agent: AgentGraph = get_agent(agent_id)
    checkpointer = getattr(agent, "checkpointer", None)
    if not checkpointer:
        return UserThreads(threads=[])

    try:
        summaries = await list_user_threads(checkpointer, input.user_id, agent_id, input.limit)
    except Exception as e:
        logger.error(f"An exception occurred: {e}")
        raise HTTPException(status_code=500, detail="Unexpected error")

    return UserThreads(threads=summaries)


@app.get("/health")
async def health_check():
    """Health check endpoint."""

    health_status = {"status": "ok"}

    if settings.LANGFUSE_TRACING:
        try:
            langfuse = Langfuse()
            health_status["langfuse"] = "connected" if langfuse.auth_check() else "disconnected"
        except Exception as e:
            logger.error(f"Langfuse connection error: {e}")
            health_status["langfuse"] = "disconnected"

    return health_status


app.include_router(router)
from service.workbench import mount_workbench
mount_workbench(app)
