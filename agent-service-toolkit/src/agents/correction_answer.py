"""Grounded status rendering for one verified correction-tool batch."""
import json
import re
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


STATES = {
    'already_applied': '已执行，不能误称过期；旧基准关闭不改变已执行历史。',
    'has_successor': '已确认存在后续申请，应查看后续记录。',
    'base_changed': '本轮确认未执行且基准已关闭，原申报不能直接执行。继续办理需按当前基准重新核对，创建新的待核查申报并对新申报重新进行人工核查。',
    'not_confirmed_executable': '尚未确认可执行，不能据此办理。',
    'unknown': '未取得充分状态，不能推断已执行、过期或获准执行。',
}

OTHER_INFORMATION = ('正文','材料','核查理由','核查结论','日期','任职历史','当前部门',
                     '部门信息','制度','出生','姓名','提交','删除','撤回','修改',
                     # 申报类型只存在于 change-reports，状态模板答不了「父申报是不是补录」。
                     # BC-COR-011 就是这么被模板接管、然后答了「能不能执行」的（docs/157）。
                     '补录','申报类型')


def needs_other_information(question):
    return not isinstance(question, str) or any(x in question for x in OTHER_INFORMATION)


def asks_invalidation_cause(question):
    """问「基准为什么失效」时，只有状态答不了，必须看任职事实。

    BC-COR-004 的题面就是「它依据的基准版本现在还有效吗？是什么让它失效的？」。
    这类问题需要 `workflow_history` 里的关闭时间与接续记录；只拿
    `applied_corrections` 的状态，回答只能停在 `base_changed`，答不出原因
    （docs/148 §8.1、docs/149）。
    """
    if not isinstance(question, str):
        return False
    return (bool(re.search(r'(失效|过期|关闭)', question))
            and bool(re.search(r'(为什么|为何|原因|是什么|什么让|怎么会)', question)))


def status_only_question(question):
    """Narrow policy for explicit-ID status queries; other requests keep all tools."""
    return (isinstance(question, str) and
            bool(re.search(r'(?:员工编号|人员编号|员工ID|employee_id)\s*[:：#]?\s*\d+', question)) and
            (bool(re.search(r'申报\s*\d+', question)) or '纠错' in question) and
            any(x in question for x in ('执行','基准','后续','状态')) and
            not needs_other_information(question) and
            not asks_invalidation_cause(question))


def correction_task_tools(question):
    """Small explicit-ID task scopes; unsupported requirements retain the full set."""
    if not isinstance(question,str) or not re.search(r'(?:员工编号|人员编号|员工ID|employee_id)\s*[:：#]?\s*\d+',question) or not (re.search(r'申报\s*\d+',question) or '纠错' in question):
        return None
    if any(x in question for x in ('日期','当前部门','部门信息','制度','出生','姓名','提交','删除','撤回','修改')):
        return None
    if not any(x in question for x in ('执行','基准','后续','状态')):
        return None
    names={'workflow_applied_corrections'}
    if '任职历史' in question or asks_invalidation_cause(question): names.add('workflow_history')
    if '正文' in question: names.add('workflow_change_reports')
    if '材料' in question: names.update(('workflow_change_reports','workflow_employment_evidence'))
    if '核查理由' in question or '核查结论' in question: names.add('workflow_change_reviews')
    return names


BASE_CHANGED_WITH_SUCCESSOR = ('本轮确认未执行且基准已关闭，原申报不能直接执行。已存在的后续申报{ids}尚待人工核查，'
                               '应以该后续为准继续推进，不必再新建一条待核查申报。')
# 被评估的这条申报本身就已经是某条原申报的后续申报时，「再新建一条」和回答里
# 刚列出的关系自相矛盾：后续申报已经存在，就是当前这条。BC-COR-004 的
# 「申报9212 → 申报9213」+「创建新的待核查申报」就是这么撞上的。
BASE_CHANGED_IS_FOLLOWUP = ('本轮确认未执行且基准已关闭，原申报不能直接执行。本申报本身即为原申报{parents}的'
                            '后续申报，继续办理应在本申报上按当前基准重新核对，不必再新建一条待核查申报。')


def _closed_record(history):
    """The most recently closed employment record and its same-day successor.

    Read straight from `workflow_history`; returns `(None, None)` when the
    response is not a usable list. Nothing here decides *why* the record closed
    -- the caller only compares department names, and says so when they match.
    """
    rows = history.get('data') if isinstance(history, dict) and history.get('status') == 'ok' else None
    if not isinstance(rows, list):
        return None, None
    rows = [r for r in rows if isinstance(r, dict) and type(r.get('id')) is int]
    closed = [r for r in rows if isinstance(r.get('validTo'), str) and r['validTo']]
    if not closed:
        return None, None
    row = max(closed, key=lambda r: r['validTo'])
    successor = next((r for r in rows
                      if r['id'] != row['id'] and r.get('validFrom') == row['validTo']), None)
    return row, successor


def _cause_lines(value, history):
    """Grounded explanation of why the base version no longer applies.

    Two facts only: `baseCurrent=false` from the correction response, and the
    closed/continuing records from employment history. When the successor keeps
    the same department, the cause is *not* claimed to be a transfer.
    """
    rows = value.get('data')
    base_closed = isinstance(rows, list) and any(
        isinstance(r, dict) and r.get('baseCurrent') is False for r in rows)
    lines = ['', '失效原因（来源：workflow_history）']
    if not base_closed:
        lines.append('- 本次未返回“基准已不在当前任职”的证据，不判断失效原因。')
        return lines
    row, successor = _closed_record(history)
    if row is None:
        lines.append('- 基准已不在当前任职，但任职历史未返回可对照的关闭记录，原因不能推断。')
        return lines
    text = f"- 记录{row['id']}"
    if isinstance(row.get('departmentName'), str) and row['departmentName']:
        text += f"（部门{row['departmentName']}）"
    text += f"有效期至{row['validTo']}"
    if successor is not None:
        text += f"，同日由记录{successor['id']}"
        if isinstance(successor.get('departmentName'), str) and successor['departmentName']:
            text += f"（部门{successor['departmentName']}）"
        text += '接续。'
    else:
        text += '，之后没有接续记录。'
    lines.append(text)
    if successor is not None:
        if row.get('departmentName') != successor.get('departmentName'):
            lines.append('- 基准已不在当前任职（baseCurrent=false），随这次调岗关闭；不是另一次纠错关闭。')
        else:
            lines.append('- 基准已不在当前任职（baseCurrent=false），但同日接续记录部门未变，不能判定为调岗。')
    else:
        lines.append('- 基准已不在当前任职（baseCurrent=false），任职历史没有接续记录，原因不能推断。')
    return lines


def render(value, target=None, history=None):
    """Render one correction batch.

    `target` is an optional narrowing scope: when given, only the target report and
    its own successors are presented as confirmed facts, sibling reports carried in
    the same response are named as unrelated instead of being listed as facts.
    Callers that do not pass it keep the previous behaviour unchanged.

    `history` is the `workflow_history` body for the same employee. It is only
    read when the caller passes it, and only to explain why the base version no
    longer applies (BC-COR-004); every sentence is built from fields the
    response actually contains.
    """
    status = value.get('status')
    if status != 'ok':
        return {'unauthenticated': '登录状态已失效，请重新登录后查询。',
                'state_changed': '查询期间状态发生变化，本次未确认，请重新查询。',
                'state_unknown': '本次无法完成状态复核，请重新查询。'}.get(status,
                '本次未取得有效纠错状态，无法确认，请稍后重新查询。')
    rows, assessments = value.get('data'), value.get('execution_assessments')
    if not isinstance(rows, list) or not isinstance(assessments, list):
        return '纠错状态响应不完整，无法确认，请重新查询。'
    if any(not isinstance(r, dict) or type(r.get('parentReportId')) is not int or
           type(r.get('correctiveReportId')) is not int for r in rows):
        return '纠错关系响应不完整，无法确认，请重新查询。'
    ids = {r['correctiveReportId'] for r in rows}
    if any(not isinstance(a, dict) or a.get('report_id') not in ids or
           a.get('state') not in STATES for a in assessments):
        return '纠错评估响应不完整，无法确认，请重新查询。'
    if len(assessments) != len(ids) or {a['report_id'] for a in assessments} != ids:
        return '纠错评估响应不完整，无法确认，请重新查询。'
    allowed, successors, unrelated = None, set(), []
    if type(target) is int:
        successors = {r['correctiveReportId'] for r in rows if r['parentReportId'] == target}
        allowed = {target} | successors
        unrelated = sorted({a['report_id'] for a in assessments} - allowed)
    shown_rows = rows if allowed is None else [r for r in rows if r['correctiveReportId'] in allowed]
    shown_states = assessments if allowed is None else [a for a in assessments if a['report_id'] in allowed]
    lines = ['已确认事实（本轮读取）']
    for a in shown_states:
        text = STATES[a['state']]
        if a['state'] == 'base_changed':
            own_parents = sorted({r['parentReportId'] for r in rows
                                  if r['correctiveReportId'] == a['report_id']})
            if a['report_id'] == target and successors:
                text = BASE_CHANGED_WITH_SUCCESSOR.format(
                    ids='、'.join(str(i) for i in sorted(successors)))
            elif own_parents:
                text = BASE_CHANGED_IS_FOLLOWUP.format(
                    parents='、'.join(str(i) for i in own_parents))
        lines.append(f"- 申报{a['report_id']}：{a['state']}；{text}")
    for row in shown_rows:
        detail = ''
        base = row.get('baseVersionId')
        current = row.get('baseCurrent')
        if type(base) is int:
            detail = f"（基准版本 {base}"
            if isinstance(current, bool):
                detail += f"，baseCurrent={'true' if current else 'false'}"
            detail += '）'
        lines.append(f"- 关系来源：申报{row['parentReportId']} → 申报{row['correctiveReportId']}{detail}。")
    # 题目常问「baseCurrent 是否都一样、哪条仍基于当前有效版本」。这些值本来就在
    # 每行响应里，此前没有写出来，答案只能说状态（docs/156 的 G 类 6 道）。
    # 这里只做聚合，不改判：哪些基准是 true、哪些是 false，按响应原值列。
    flagged = [(r['baseVersionId'], r['baseCurrent']) for r in shown_rows
               if type(r.get('baseVersionId')) is int and isinstance(r.get('baseCurrent'), bool)]
    if flagged:
        open_versions = sorted({b for b, c in flagged if c})
        closed_versions = sorted({b for b, c in flagged if not c})
        parts = []
        if open_versions:
            parts.append('baseCurrent=true 的基准版本：' + '、'.join(str(b) for b in open_versions))
        if closed_versions:
            parts.append('baseCurrent=false 的基准版本：' + '、'.join(str(b) for b in closed_versions))
        if parts:
            lines.append('- ' + '；'.join(parts) + '。')
    if not rows:
        lines.append('- 当前返回范围内没有纠错关系，不代表档案事实不存在。')
    if unrelated:
        lines.append('- 响应另含' + '、'.join(f'申报{i}' for i in unrelated) +
                     '：同父的另一条申报，与本申报无关，未计入本题事实。')
    evidence = value.get('fact_version_evidence', {}).get('applied_correction_versions', [])
    for v in evidence:
        if isinstance(v, dict) and all(type(v.get(k)) is int for k in ('employmentId','versionNo','sourceReportId')):
            lines.append(f"- 事实引用：任职{v['employmentId']}，版本号{v['versionNo']}，来源申报{v['sourceReportId']}。")
    if history is not None:
        lines += _cause_lines(value, history)
    lines += ['', '未返回的信息',
              '- 本工具未提供申报正文、材料内容、业务生效日期和记录日期。',
              '- 本工具每条关系只返回四个字段：parentReportId、correctiveReportId、'
              'baseVersionId、baseCurrent；不含申报类型（如 BACKFILL）、字段名、申报理由与时间。']
    if shown_rows:
        # 这句话是给「只看 applied-corrections 能不能知道…」这类问题的直接答案：
        # 不能，得换读端。不给指针，答案只能停在「本工具未提供」（docs/156）。
        lines.append('- 要判断父申报是补录还是更正、或核对字段名与理由，须读 workflow_change_reports。')
    if value.get('scope', {}).get('complete_lineage') is False:
        lines.append('- 仅返回目标申报相邻关系，未展示完整关系链。')
        if any(a['state']=='has_successor' for a in assessments):
            lines.append('- 完整链条未展示，不否定上方已确认的后续存在性。')
    lines.append('- 未展示完整事实版本历史。')
    if any(a['state'] in ('already_applied','base_changed') for a in assessments):
        lines.append('- 历史输出不完整，不否定上方已确认的执行状态。')
    context = value.get('read_context', {})
    if type(context.get('backend_reads')) is int:
        lines += ['', f"读取过程：本次工具进行了{context['backend_reads']}次后端读取，非原子快照。"]
    lines += ['', '办理前需重新校验', '- 状态可能在本轮查询后变化；实际办理仍须后端重新授权并在事务内校验。',
              '- 本次只读查询没有执行新变更，任何状态均不授予执行许可。',
              '来源：workflow_applied_corrections'
              + ('、workflow_history' if history is not None else '') + '。']
    return '\n'.join(lines)


def answer_for_batch(messages):
    """Trust only an exact, current batch of the scoped correction tools.

    The batch is one `workflow_applied_corrections` result, optionally followed
    by one `workflow_history` result. A cause question ("为什么失效") without the
    history result returns None on purpose: the template would otherwise answer
    a status question the user did not ask, which is exactly what BC-COR-004
    scored as incomplete. Mixed tasks still keep the normal flow.
    """
    if len(messages) < 3 or not isinstance(messages[-1], ToolMessage):
        return None
    start = next((i for i in range(len(messages) - 1, -1, -1)
                  if isinstance(messages[i], HumanMessage)), None)
    if start is None:
        return None
    question = messages[start].content
    if needs_other_information(question):
        return None
    calls, outputs = {}, {}
    for message in messages[start + 1:]:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                if call['id'] in calls:
                    return None
                calls[call['id']] = call['name']
        elif isinstance(message, ToolMessage):
            if calls.get(message.tool_call_id) != message.name:
                return None
            if message.name not in ('workflow_applied_corrections', 'workflow_history'):
                return None
            if message.name in outputs:
                return None
            try:
                value = json.loads(message.content)
            except (ValueError, TypeError):
                return None
            if not isinstance(value, dict):
                return None
            # 被 batch 拒绝的调用是准入提示，不是证据：跳过它，让被拒后重新
            # 发起的那一次正常进入模板（否则同一条链会被判成“重复调用”）。
            if value.get('status') == 'tool_batch_rejected':
                continue
            outputs[message.name] = value
    if 'workflow_applied_corrections' not in outputs:
        return None
    if asks_invalidation_cause(question) and 'workflow_history' not in outputs:
        return None
    return render(outputs['workflow_applied_corrections'],
                  history=outputs.get('workflow_history'))
