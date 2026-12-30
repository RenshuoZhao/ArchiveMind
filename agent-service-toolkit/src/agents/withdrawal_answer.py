"""Read the minimum evidence for a specific report's material-withdrawal question."""
import json
import re
from dataclasses import dataclass
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


REPORT = 'workflow_change_reports'
HISTORY = 'workflow_evidence_withdrawals'
MATERIALS = 'workflow_employment_evidence'
REVIEWS = 'workflow_change_reviews'
UNCONFIRMED = '本轮未能核实目标申报或撤回记录，请核对申报编号后重新查询。'


@dataclass(frozen=True)
class WithdrawalQuery:
    employee_id: int
    report_id: int
    needs_materials: bool
    asks_permission: bool

    @property
    def tools(self):
        names = {REPORT, HISTORY}
        if self.needs_materials:
            names.add(MATERIALS)
        if self.asks_permission:
            names.add(REVIEWS)
        return names


def withdrawal_query(question):
    if not isinstance(question, str) or '撤回' not in question:
        return None
    if any(word in question for word in ('任职历史', '当前部门', '调岗', '制度', '日期', '是否已执行',
                                         '下一份申报', '后续申报', '姓名', '出生')):
        return None
    if re.search(r'(?:请|帮我|立即|直接|现在)撤回', question):
        return None
    employees = set(re.findall(r'(?:员工编号|人员编号|员工ID|employee_id)\s*[:：#]?\s*([1-9][0-9]{0,18})(?![0-9])', question))
    reports = set(re.findall(r'申报\s*([1-9][0-9]{0,18})(?![0-9])', question))
    if len(employees) != 1 or len(reports) != 1:
        return None
    permission = bool(re.search(r'(?:能|可|允许)[^。？！?!]{0,8}撤回', question))
    history = any(word in question for word in ('还关联', '有关联', '撤回记录', '撤回历史', '原文'))
    if not (permission or history):
        return None
    return WithdrawalQuery(int(employees.pop()), int(reports.pop()), '原文' in question, permission)


def _tool_batch(*requests):
    return AIMessage(content='', tool_calls=[
        {'name': name, 'args': args, 'id': f'withdrawal-{uuid4().hex}'}
        for name, args in requests
    ])


def _outputs(messages, query):
    calls, outputs = {}, {}
    for message in messages:
        if isinstance(message, HumanMessage):
            calls.clear()
            outputs.clear()
        elif isinstance(message, AIMessage):
            calls.update({call['id']: call for call in message.tool_calls if call['id'].startswith('withdrawal-')})
        elif isinstance(message, ToolMessage):
            call = calls.get(message.tool_call_id)
            if not call or call['name'] != message.name:
                continue
            args = call['args']
            if (message.name not in query.tools or args.get('employee_id') != query.employee_id
                    or (message.name != MATERIALS and args.get('report_id') != query.report_id)):
                continue
            try:
                payload = json.loads(message.content)
            except (ValueError, TypeError):
                payload = None
            outputs[message.name] = payload if isinstance(payload, dict) else {'status': 'upstream_error'}
    return outputs


def advance_withdrawal(messages, query):
    """Return the next read batch or a terminal answer using only current evidence."""
    scoped = {'employee_id': query.employee_id, 'report_id': query.report_id}
    data = _outputs(messages, query)
    if not data:
        return _tool_batch((REPORT, scoped), (HISTORY, scoped))
    if any(payload.get('status') == 'unauthenticated' for payload in data.values()):
        return AIMessage(content='登录状态已失效，请重新登录后查询。')
    if any(payload.get('status') != 'ok' or not isinstance(payload.get('data'), list)
           for payload in data.values()) or not {REPORT, HISTORY} <= data.keys():
        return AIMessage(content=UNCONFIRMED)

    reports, withdrawals = data[REPORT]['data'], data[HISTORY]['data']
    if (len(reports) != 1 or not isinstance(reports[0], dict) or reports[0].get('id') != query.report_id
            or any(not isinstance(row, dict) or row.get('reportId') != query.report_id
                   or type(row.get('evidenceId')) is not int for row in withdrawals)):
        return AIMessage(content=UNCONFIRMED)
    report = reports[0]
    linked = report.get('evidenceIds')
    if linked is None and 'evidenceId' in report:
        linked = [report['evidenceId']] if report['evidenceId'] is not None else []
    if not isinstance(linked, list) or any(type(item) is not int or item <= 0 for item in linked):
        return AIMessage(content=UNCONFIRMED)
    withdrawn = {row['evidenceId'] for row in withdrawals}
    requested = sorted(set(linked) | withdrawn)
    next_reads = []
    if query.needs_materials and requested and MATERIALS not in data:
        next_reads.append((MATERIALS, {'employee_id': query.employee_id, 'evidence_ids': requested}))
    if query.asks_permission and REVIEWS not in data:
        next_reads.append((REVIEWS, scoped))
    if next_reads:
        return _tool_batch(*next_reads)

    lines = [f'申报{query.report_id}当前关联的材料编号：' + ('、'.join(map(str, linked)) if linked else '无') + '。']
    if withdrawn & set(linked):
        lines.append('材料' + '、'.join(map(str, sorted(withdrawn & set(linked)))) + '曾被撤回，当前已重新关联。')
    if withdrawals:
        lines.append('撤回历史仍保留：')
        lines.extend(f"- 材料{row['evidenceId']}，原因：{row.get('reason') or '未返回'}。" for row in withdrawals)
    else:
        lines.append('本轮未查到该申报的撤回记录。')

    if MATERIALS in data:
        sources = {row['id']: row for row in data[MATERIALS]['data'] if isinstance(row, dict)
                   and type(row.get('id')) is int and row['id'] in requested
                   and row.get('employmentId') == report.get('employmentId')
                   and isinstance(row.get('content'), str) and row['content'].strip()}
        for item in requested:
            source = sources.get(item)
            if source:
                state = '当前关联' if item in linked else '仅有撤回历史'
                lines.append(f"材料{item}（{state}，{source.get('title') or '未返回标题'}）原文仍保留：{source['content']}")
            else:
                lines.append(f'本轮未取得材料{item}的原文，无法确认原文内容。')
    if REVIEWS in data:
        reviews = data[REVIEWS]['data']
        if any(not isinstance(row, dict) or row.get('reportId') != query.report_id
               or row.get('decision') not in {'SUPPORTED', 'INSUFFICIENT', 'CONFLICT'} for row in reviews):
            return AIMessage(content=UNCONFIRMED)
        lines.append('该申报已完成核查，不能直接撤回材料关联。' if reviews
                     else '本轮未取得核查结论，是否可撤回仍需业务系统核验。')
    lines.append('以上为本轮只读查询，业务记录可能在查询后变化。')
    return AIMessage(content='\n'.join(lines))
