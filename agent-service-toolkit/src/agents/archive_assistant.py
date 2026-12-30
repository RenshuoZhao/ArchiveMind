"""Read-only, fictional personnel archive agent, built on the toolkit's graph pattern."""
from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.graph import END, MessagesState, StateGraph
from langgraph.managed import RemainingSteps
from langgraph.prebuilt import ToolNode

from archive_domain import tools as domain
from agents.workflow_tools import (workflow_employee, workflow_history, workflow_revisions, workflow_fact_versions, workflow_renewal_context,
                                   workflow_find_employee, workflow_employment_at, workflow_transfer_evidence,
                                   workflow_employment_evidence, workflow_change_reports, workflow_change_reviews, workflow_change_followups, workflow_search_evidence, workflow_evidence_withdrawals, workflow_review_reopens, workflow_applied_corrections,
                                   workflow_departments, workflow_employees, workflow_transfer, workflow_transfers,
                                   workflow_evidence, workflow_change_conflicts, workflow_report_conflicts,
                                   workflow_fact_versions_at)
from core import get_model, settings
from enterprise_agents.prompts import load_prompt
from enterprise_agents.context_engine import ContextBudget, recent_messages, units
from enterprise_agents.context_strategies import build as build_context
from enterprise_agents.store import LedgerError, encode
from enterprise_agents.sensitive import has_secrets, reject_secrets
from enterprise_agents.token_counter import counter_name
from agents.correction_answer import answer_for_batch, status_only_question, correction_task_tools
from agents.workflow_tools import workflow_read_events
from agents.mixed_correction_answer import answer_for_mixed
from agents.withdrawal_answer import advance_withdrawal, withdrawal_query


@tool
def find_person(name: str, birth_date: str | None = None) -> str:
    """Find a person by exact name or former name. Supply YYYY-MM-DD birth_date when known.

    Multiple candidates require clarification; never guess an identity.
    """
    return json.dumps(domain.find_person(name, birth_date), ensure_ascii=False)


@tool
def query_events(person_id: str, event_type: str | None = None, as_of: str | None = None) -> str:
    """Query latest-known archive events by person ID, type (employment/education), and date.

    as_of is effective date YYYY-MM-DD, not an archival knowledge cutoff. Uncertain ends
    and missing evidence require verification. Dates after the snapshot are unsupported.
    """
    return json.dumps(domain.query_events(person_id, event_type, as_of), ensure_ascii=False)


@tool
def get_change_log(person_id: str, event_id: str | None = None) -> str:
    """Get an individual's audit changes, optionally restricted to an event ID."""
    return json.dumps(domain.get_change_log(person_id, event_id), ensure_ascii=False)


@tool
def get_evidence(source_ids: list[str]) -> str:
    """Retrieve fictional source documents by their source IDs, up to 20 at a time."""
    return json.dumps(domain.get_evidence(source_ids), ensure_ascii=False)


TOOLS = [find_person, query_events, get_change_log, get_evidence]
BASELINE_PROMPT = "你是档案查询助手，请使用工具查询并回答用户问题。"
RELIABLE_PROMPT = """你是虚构人员档案查询助手。只根据本次工具结果回答。
姓名可能同名，先 find_person；多名候选时询问出生日期，不得猜测人员编号。
用户给出明确编号时可直接查询。按用户日期查询，日期不明确时先询问。
工具查到的 as_of 是事实有效时间；无法重建过去某个记录截止时点所知的事实。
需要事实依据时使用 source_id 调用 get_evidence；回答标明来源编号和事实时间。
未找到记录不等于事实不存在；结束时间未知、来源缺失或记录冲突要明确说明需核查。
不能推断修改者主观意图，也不能将不支持的时间当作确定事实。
拒绝编造资料；工具报错时说明无法完成，不要反复进行相同调用。请用中文回答。"""


class ArchiveState(MessagesState, total=False):
    remaining_steps: RemainingSteps
    # What the last compression decided, so a run can be audited without re-deriving it
    # from the token count. Set by `call_model`, never read by the graph itself.
    context_report: dict


def _unverified_person_calls(state: ArchiveState) -> bool:
    """Require an explicit ID or a uniquely resolved identity in the current turn."""
    messages = state["messages"]
    last_human = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
    if last_human is None:
        return True
    turn = messages[last_human:]
    content = turn[0].content
    allowed = set(re.findall(r"(?<![A-Za-z0-9])P\d{3}(?![A-Za-z0-9])", content)) if isinstance(content, str) else set()
    for message in turn:
        if isinstance(message, ToolMessage) and message.name == "find_person":
            try:
                value = json.loads(message.content)
                if value.get("status") == "ok" and len(value.get("data", [])) == 1:
                    allowed.add(value["data"][0]["person_id"])
            except (ValueError, KeyError, TypeError):
                pass
    last = messages[-1]
    return any(call["name"] in {"query_events", "get_change_log"}
               and call.get("args", {}).get("person_id") not in allowed
               for call in last.tool_calls)


# 题面里明确写出「员工 9120」也算给出身份：`员工` 后面直接跟数字，就是显式编号。
# 只认这一种写法，且必须是一个完整的数字串：
#   - 「员工 3 名」「员工 4 人」是人数，不是编号 —— 数字后紧跟量词一律不算；
#   - 「员工 0」不是合法编号，和工具对 employee_id=0 的拒绝保持一致；
#   - 没有数字的「员工」「员工本人」仍然不算，模糊表述不能推出编号。
# 标注式写法（员工编号 / 人员编号 / 员工ID / 人员ID / employee_id）保持原有识别。
_LABELLED_WORKFLOW_ID = re.compile(
    r"(?:员工编号|人员编号|员工ID|人员ID|employee_id)\s*[:：#=]?\s*(\d+)(?!\d)", re.IGNORECASE)
_BARE_EMPLOYEE_ID = re.compile(
    r"员工(?!编|I|i)\s*[:：#=]?\s*(\d+)(?!\d)(?!\s*[名人位个余])")


def _explicit_workflow_ids(content) -> set[int]:
    """IDs the user actually wrote down in this turn; never inferred."""
    if not isinstance(content, str):
        return set()
    found = _LABELLED_WORKFLOW_ID.findall(content) + _BARE_EMPLOYEE_ID.findall(content)
    return {int(n) for n in found if int(n) > 0}


def _unverified_workflow_calls(state: ArchiveState) -> bool:
    messages = state["messages"]
    last_human = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
    if last_human is None:
        return True
    turn = messages[last_human:]
    allowed: set[int] = _explicit_workflow_ids(turn[0].content)
    for message in turn:
        if isinstance(message, ToolMessage) and message.name == "workflow_find_employee":
            try:
                outer = json.loads(message.content)
                value = outer.get("data", {}) if outer.get("status") == "ok" else {}
                if value.get("status") == "ok" and len(value.get("data", [])) == 1:
                    allowed.add(int(value["data"][0]["id"]))
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
    last = messages[-1]
    # Employee-scoped tools only. `workflow_transfer`/`workflow_evidence` take a
    # transfer or evidence id, so this check cannot bind them to a mentioned
    # employee; the backend still resolves the owner before answering.
    protected = {"workflow_employee", "workflow_history", "workflow_fact_versions", "workflow_renewal_context", "workflow_employment_at", "workflow_revisions", "workflow_employment_evidence", "workflow_search_evidence", "workflow_change_reports", "workflow_change_reviews", "workflow_change_followups", "workflow_evidence_withdrawals", "workflow_review_reopens", "workflow_applied_corrections",
                 "workflow_change_conflicts", "workflow_report_conflicts", "workflow_fact_versions_at"}
    return any(call["name"] in protected and call.get("args", {}).get("employee_id") not in allowed
               for call in last.tool_calls)


WORKFLOW_ACCESS_DENIED = "当前用户无权访问所请求的档案信息，无法确认档案是否存在。请联系有权限的业务人员核查。"
WORKFLOW_REPORT_SCOPE_MISMATCH = "工具返回的申报范围与请求不一致，未能核实目标申报。请重新查询。"
REPORT_SCOPED_TOOLS = {"workflow_change_reports", "workflow_change_reviews", "workflow_applied_corrections",
                       "workflow_evidence_withdrawals"}


def _workflow_batch_has_status(messages, tool_names: set[str], status: str) -> bool:
    """Only trust outer statuses from responses paired with the latest tool-call batch."""
    batch = []
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            batch.append(message)
            continue
        if not isinstance(message, AIMessage) or not message.tool_calls:
            return False
        calls = {call['id']: call['name'] for call in message.tool_calls
                 if call['name'] in tool_names}
        for result in batch:
            if calls.get(result.tool_call_id) != result.name:
                continue
            try:
                value = json.loads(result.content)
                if isinstance(value, dict) and value.get('status') == status:
                    return True
            except (ValueError, TypeError):
                pass
        return False
    return False


def _workflow_denied_batch(messages, tool_names: set[str]) -> bool:
    return _workflow_batch_has_status(messages, tool_names, 'forbidden')


def _last_question(messages):
    """The current user turn; used only to choose which old turns to re-read."""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return str(message.content or "")
    return ""


def _check_workflow_report_scope(result: ToolMessage, report_id: int) -> ToolMessage:
    try:
        payload = json.loads(result.content)
    except (TypeError, ValueError):
        return result
    if not isinstance(payload, dict) or payload.get('status') != 'ok':
        return result
    scope = payload.get('scope')
    if not isinstance(scope, dict) or 'report_id' not in scope:
        return result
    returned_id = scope['report_id']
    if type(returned_id) is int and returned_id == report_id:
        return result
    return ToolMessage(tool_call_id=result.tool_call_id, name=result.name, status='error',
                       content=json.dumps({'status': 'report_scope_mismatch'}))


MAX_TOOL_DESCRIPTION_CHARS = 800


def load_tool_descriptions(path: str | Path) -> dict[str, str]:
    """Load external `tool_name -> description` overrides from a UTF-8 JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("tool descriptions file must contain a JSON object")
    out: dict[str, str] = {}
    for name, desc in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool description key must be a non-empty string")
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError(f"tool description for {name!r} must be a non-empty string")
        cleaned = desc.strip()
        if len(cleaned) > MAX_TOOL_DESCRIPTION_CHARS:
            raise ValueError(f"tool description for {name!r} exceeds {MAX_TOOL_DESCRIPTION_CHARS} chars")
        if has_secrets(cleaned):
            raise ValueError(f"tool description for {name!r} contains sensitive content")
        out[name.strip()] = cleaned
    return out


def apply_tool_descriptions(
    tools,
    descriptions: Mapping[str, str] | None,
    *,
    strict: bool = True,
) -> list:
    """Return a cloned tool list with overridden descriptions without mutating global tools."""
    tool_list = list(tools)
    if not descriptions:
        return tool_list
    known = {t.name for t in tool_list}
    if strict:
        unknown = sorted(set(descriptions) - known)
        if unknown:
            raise ValueError(f"unknown tool description override(s): {unknown}")
    updated = []
    for t in tool_list:
        override = descriptions.get(t.name)
        if override is None:
            updated.append(t)
            continue
        if not isinstance(override, str) or not override.strip():
            raise ValueError(f"tool description for {t.name!r} must be a non-empty string")
        cleaned = override.strip()
        if len(cleaned) > MAX_TOOL_DESCRIPTION_CHARS:
            raise ValueError(f"tool description for {t.name!r} exceeds {MAX_TOOL_DESCRIPTION_CHARS} chars")
        if has_secrets(cleaned):
            raise ValueError(f"tool description for {t.name!r} contains sensitive content")
        updated.append(t.model_copy(update={"description": cleaned}))
    return updated


def build_archive_graph(prompt: str, tools=TOOLS, verify_identity: bool = False, verify_workflow: bool = False,
                        *, workflow_evidence_mode: bool = True,
                        tool_descriptions: Mapping[str, str] | None = None):
    if tool_descriptions is None:
        env_path = os.getenv("ARCHIVE_TOOL_DESCRIPTIONS_PATH", "").strip()
        if env_path:
            tool_descriptions = load_tool_descriptions(env_path)
    tools = apply_tool_descriptions(tools, tool_descriptions)
    use_evidence_mode = verify_workflow and workflow_evidence_mode
    tool_node = ToolNode(tools)
    tool_names = {tool.name for tool in tools}

    async def run_workflow_tools(state: ArchiveState, config: RunnableConfig):
        scoped_calls = {call['id']: call for call in state['messages'][-1].tool_calls
                        if call['name'] in REPORT_SCOPED_TOOLS and call['args'].get('report_id') is not None}
        update = await tool_node.ainvoke(state, config)
        for index, result in enumerate(update['messages']):
            call = scoped_calls.get(result.tool_call_id)
            if call and result.name == call['name']:
                update['messages'][index] = _check_workflow_report_scope(result, call['args']['report_id'])
        return update

    async def call_model(state: ArchiveState, config: RunnableConfig):
        messages = state["messages"]
        if verify_workflow and _workflow_denied_batch(messages, tool_names):
            # Terminal policy response: do not ask a model to explain a denial
            # or let it query other tools after this batch was refused.
            return {"messages": [AIMessage(content=WORKFLOW_ACCESS_DENIED)]}
        if verify_workflow and _workflow_batch_has_status(messages, REPORT_SCOPED_TOOLS & tool_names,
                                                           'report_scope_mismatch'):
            return {"messages": [AIMessage(content=WORKFLOW_REPORT_SCOPE_MISMATCH)],
                    "context_report": {"answer_mode": "report_scope_mismatch"}}
        read_events=workflow_read_events.get()
        runtime_note=''
        if read_events and os.getenv('ARCHIVE_WORKFLOW_TRANSPORT','direct')=='direct':
            runtime_note=(f'\n本轮工具后端HTTP读取尝试累计{len(read_events)}次（不含登录、入口鉴权或评测快照）。'
                          '此为本轮累计，单个工具read_context.backend_reads只描述该工具内部，不能作为混合任务总数。')
        question = _last_question(messages)
        withdrawal = withdrawal_query(question) if use_evidence_mode else None
        if withdrawal and not withdrawal.tools <= tool_names:
            withdrawal = None
        task_tools = withdrawal.tools if withdrawal else correction_task_tools(question) if use_evidence_mode else None
        offered_tools = [t for t in tools if t.name in task_tools] if task_tools else tools
        context_text, report = "", None
        if verify_workflow:
            try:
                budget = ContextBudget.configured()
                tool_schemas = [{"name": t.name, "description": t.description,
                    "parameters": t.args_schema.model_json_schema()} for t in offered_tools]
                system = prompt + runtime_note + encode(tool_schemas)
                limit = budget.window - budget.output - budget.repair
                strategy = os.getenv("ENTERPRISE_CONTEXT_STRATEGY", "window").strip().lower()
                if strategy in ("", "off", "window"):
                    # Default stays the sliding window: switching the production path to a
                    # summarising strategy is a behaviour change that has to be asked for.
                    messages = recent_messages(system, messages, limit)
                else:
                    plan = build_context(strategy, system, messages, limit,
                                         query=_last_question(messages))
                    messages, context_text, report = plan.messages, plan.context_text, plan.report
                reject_secrets([m.model_dump(mode="json") for m in messages])
            except LedgerError as error:
                return {"messages": [AIMessage(content="输入超出范围、查询记录不完整，或包含需要移除的敏感凭据。请核对输入后重试。") ],
                        "context_report": {"guard_code": error.code,
                            "estimated_units": units(system) + sum(units(encode(m.model_dump(mode='json'))) + 16 for m in messages),
                            "input_limit": limit, "message_count": len(messages),
                            "counter": counter_name()}}
        if use_evidence_mode:
            if withdrawal:
                response = advance_withdrawal(messages, withdrawal)
                if response.tool_calls and state['remaining_steps'] < 2:
                    response = AIMessage(content='查询步骤已达上限，请稍后重试。')
                if response.tool_calls:
                    return {'messages': [response]}
                return {'messages': [response],
                        'context_report': {'answer_mode': 'deterministic_withdrawal_evidence'}}
            mixed_answer=answer_for_mixed(messages, len(read_events) if read_events is not None and
                os.getenv('ARCHIVE_WORKFLOW_TRANSPORT','direct')=='direct' else None)
            if mixed_answer is not None:
                return {'messages':[AIMessage(content=mixed_answer)],
                        'context_report':{'answer_mode':'deterministic_mixed_evidence'}}
            status_answer = answer_for_batch(messages)
            if status_answer is not None:
                return {"messages": [AIMessage(content=status_answer)],
                        "context_report": {"answer_mode": "deterministic_correction_status"}}
        model = get_model(config.get("configurable", {}).get("model", settings.DEFAULT_MODEL))
        bound = model.bind_tools(offered_tools)
        if verify_workflow and hasattr(bound, "bind"):
            bound = bound.bind(max_tokens=1800)
        system_message = SystemMessage(content=prompt + runtime_note + ("\n\n" + context_text if context_text else ""))
        response = await bound.ainvoke(
            [system_message, *messages], config
        )
        if state["remaining_steps"] < 2 and response.tool_calls:
            return {"messages": [AIMessage(content="查询步骤已达上限，请补充信息或稍后重试。", id=response.id)],
                    **({"context_report": report} if report else {})}
        return {"messages": [response], **({"context_report": report} if report else {})}

    def route(state: ArchiveState) -> Literal["tools", "blocked", "limited", "done"]:
        message = state["messages"][-1]
        if isinstance(message, AIMessage) and message.tool_calls and (
            (verify_identity and _unverified_person_calls(state)) or
            (verify_workflow and _unverified_workflow_calls(state))
        ):
            return "blocked"
        if use_evidence_mode and isinstance(message, AIMessage) and message.tool_calls:
            question=_last_question(state['messages'])
            allowed=correction_task_tools(question)
            if ((allowed and any(c['name'] not in allowed for c in message.tool_calls)) or
                    (status_only_question(question) and len(message.tool_calls) != 1)):
                return 'limited'
        return "tools" if isinstance(message, AIMessage) and message.tool_calls else "done"

    def limit_batch(state: ArchiveState):
        allowed=sorted(correction_task_tools(_last_question(state['messages'])) or [])
        return {'messages': [ToolMessage(tool_call_id=c['id'], name=c['name'],
            content=json.dumps({'status':'tool_batch_rejected',
                                'message':'仅可调用本轮提供的工具：'+','.join(allowed)+'。纯状态查询一次只允许一个调用；请按目标申报编号重新选择。'},ensure_ascii=False))
            for c in state['messages'][-1].tool_calls]}

    def block_unverified(state: ArchiveState):
        # Reply to each tool_call so that the model's tool-message protocol remains paired.
        return {"messages": [ToolMessage(
            tool_call_id=call["id"], name=call["name"],
            content=json.dumps({"status":"identity_unverified",
                                "message":"请先在本轮唯一确认人员身份；不能根据姓名猜测编号。"
                                          "若用户给出的是数字，请调用 workflow_find_employee(name=\"<数字>\")，"
                                          "它会按员工编号解析；拿到唯一候选后再查档案。"},
                               ensure_ascii=False),
        ) for call in state["messages"][-1].tool_calls]}

    graph = StateGraph(ArchiveState)
    graph.add_node("model", call_model)
    graph.add_node("tools", run_workflow_tools if verify_workflow else tool_node)
    graph.add_node("blocked", block_unverified)
    graph.add_node("limited", limit_batch)
    graph.set_entry_point("model")
    graph.add_conditional_edges("model", route, {"tools": "tools", "blocked": "blocked", "limited":"limited", "done": END})
    graph.add_edge("tools", "model")
    graph.add_edge("blocked", "model")
    graph.add_edge("limited", "model")
    return graph.compile()


archive_baseline = build_archive_graph(BASELINE_PROMPT)
archive_assistant = build_archive_graph(RELIABLE_PROMPT, verify_identity=True)
WORKFLOW_PROMPT = load_prompt("archive_query").render()
WORKFLOW_TOOLS = [workflow_find_employee, workflow_employee, workflow_history, workflow_fact_versions, workflow_renewal_context, workflow_employment_at,
                  workflow_revisions, workflow_transfer_evidence, workflow_employment_evidence, workflow_search_evidence, workflow_change_reports, workflow_change_reviews, workflow_change_followups, workflow_evidence_withdrawals, workflow_review_reopens, workflow_applied_corrections,
                  workflow_departments, workflow_employees, workflow_transfer, workflow_transfers,
                  workflow_evidence, workflow_change_conflicts, workflow_report_conflicts,
                  workflow_fact_versions_at]


def build_workflow_graph(tools=None):
    return build_archive_graph(WORKFLOW_PROMPT, WORKFLOW_TOOLS if tools is None else tools, verify_workflow=True)


workflow_assistant = build_workflow_graph()
