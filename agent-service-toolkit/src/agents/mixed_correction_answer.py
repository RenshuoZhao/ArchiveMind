"""Evidence composition for narrowly scoped correction + record queries.

No generated claims, causal inference or use of previous-turn tool results.
"""
import json
import re
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from agents.correction_answer import correction_task_tools, render


def _section(title, value):
    return ['', title, '```json', json.dumps(value, ensure_ascii=False, indent=2), '```']


def answer_for_mixed(messages, backend_reads=None):
    if not messages or not isinstance(messages[-1], ToolMessage):
        return None
    start=next((i for i in range(len(messages)-1,-1,-1) if isinstance(messages[i],HumanMessage)),None)
    if start is None:
        return None
    question=messages[start].content
    required=correction_task_tools(question)
    if not required or len(required)<2:
        return None
    targets=set(re.findall(r'申报\s*(\d+)',question))
    if len(targets)!=1:
        return None
    target=int(next(iter(targets)))
    calls={}
    outputs={}
    for message in messages[start+1:]:
        if isinstance(message,AIMessage):
            for call in message.tool_calls:
                if call['id'] in calls:
                    return None
                calls[call['id']]=call['name']
        elif isinstance(message,ToolMessage):
            if calls.get(message.tool_call_id)!=message.name:
                return None
            try:
                value=json.loads(message.content)
            except (ValueError,TypeError):
                return None
            if not isinstance(value,dict):
                return None
            if message.name in required:
                if value.get('status') in ('forbidden','unauthenticated'):
                    return '本轮业务访问已被拒绝或登录失效，无法完成组合查询，请重新核验权限。'
                outputs[message.name]=value
    if not required <= outputs.keys() or any(outputs[k].get('status')!='ok' for k in required):
        return None
    if any(not isinstance(outputs[k].get('scope',{}),dict) or
           outputs[k].get('scope',{}).get('report_id',target)!=target for k in required):
        return None
    correction=outputs['workflow_applied_corrections']
    if correction.get('scope',{}).get('report_id',target)!=target:
        return None
    try:
        base=render(correction,target)
    except (TypeError,ValueError,KeyError,AttributeError):
        return None
    if not base.startswith('已确认事实'):
        return None
    lines=[base.split('\n\n未返回的信息',1)[0]]
    known_successors=sorted({r['correctiveReportId'] for r in correction['data']
                             if isinstance(r,dict) and r.get('parentReportId')==target})
    if 'workflow_history' in required:
        history=outputs['workflow_history'].get('data')
        if not isinstance(history,list): return None
        lines+=_section('任职历史（来源：workflow_history；current为任职记录字段，不以纠错后续推断版本失效原因）',history)
    if 'workflow_change_reviews' in required:
        value=outputs['workflow_change_reviews']
        rows=value.get('data')
        if not isinstance(rows,list): return None
        context=value.get('review_context',{})
        if not isinstance(context,dict): return None
        selected={'reviews':[r for r in rows if isinstance(r,dict) and r.get('reportId')==target]}
        for key in ('reopens','withdrawals'):
            sub=context.get(key,{})
            if not isinstance(sub,dict): return None
            selected[key]={'status':sub.get('status'),'data':[r for r in sub.get('data',[])
                if isinstance(r,dict) and r.get('reportId')==target]} if isinstance(sub.get('data',[]),list) else {'status':'unknown'}
        states=context.get('execution_assessments',[])
        if not isinstance(states,list) or any(not isinstance(r,dict) for r in states): return None
        selected['execution_assessments']=[r for r in states if r.get('report_id')==target]
        successors=known_successors
        summary=[]
        if successors:
            summary.append(f'申报{target}的后续申报为'+'、'.join(str(i) for i in successors)+'。')
        # Asked for the review conclusion but no review record came back for this
        # report: say so in prose. An empty `reviews` array is not an answer.
        if not selected['reviews'] and re.search(r'核查(结论|理由|意见)',question):
            summary.append(f'本轮未返回申报{target}的人工核查记录，不代表该申报没有核查历史。')
        if any(r.get('decision')=='SUPPORTED' for r in selected['reviews']):
            summary.append(f'申报{target}有证据支持的历史核查记录。')
        if any(r.get('decision')=='CONFLICT' for r in selected['reviews']):
            summary.append(f'申报{target}的人工核查结论为冲突，所依据的材料相互矛盾，因存在冲突不能据此办理。')
        if any(r.get('decision')=='INSUFFICIENT' for r in selected['reviews']):
            summary.append(f'申报{target}的人工核查结论为证据不足，尚不能据此办理。')
        if any(r.get('state')=='blocked_by_reopen' for r in selected['execution_assessments']):
            summary.append(f'复核标记已阻断原申报{target}执行。')
        if any(r.get('state')=='already_applied' for r in selected['execution_assessments']):
            summary.append(f'申报{target}已执行，旧基准关闭不改变已执行历史。')
        if summary:
            lines.insert(0,'结论\n'+''.join(summary)+'\n')
        lines+=_section('目标申报人工核查及复核／撤回上下文（来源：workflow_change_reviews）',selected)
        lines+=['实际办理仍须核验执行条件和权限。']
    report=None
    if 'workflow_change_reports' in required:
        values=outputs['workflow_change_reports'].get('data')
        if not isinstance(values,list): return None
        reports=[r for r in values if isinstance(r,dict) and r.get('id')==target]
        if len(reports)!=1: return None
        report=reports[0]
        lines+=_section('目标申报（来源：workflow_change_reports）',report)
    if 'workflow_employment_evidence' in required:
        ids=report.get('evidenceIds') if report else None
        materials=outputs['workflow_employment_evidence'].get('data')
        if not isinstance(ids,list) or any(type(i) is not int for i in ids) or not isinstance(materials,list): return None
        selected=[m for m in materials if isinstance(m,dict) and m.get('id') in ids]
        if {m['id'] for m in selected}!=set(ids) or any(m.get('employmentId')!=report.get('employmentId') for m in selected): return None
        lines+=_section('目标申报关联材料及原文（来源：workflow_employment_evidence）',selected)
        lines+=['仅列目标evidenceIds关联材料；材料关联不证明内容真实或支持申报，仍需人工核验。']
    lineage=correction.get('scope',{}).get('complete_lineage')
    numbers='、'.join(str(i) for i in known_successors)
    if known_successors and lineage is True:
        scope_line='- 仅组合本轮返回的信息，未展示的是事实版本历史；不否定上方明确状态。'
        unknown_line=('- 已返回的后续编号为'+numbers+'；返回的关系链已完整并到达链尾，没有更新的申报记录；'
                      '内容或版本变更原因不能猜测；后续申请存在不证明其导致版本变化。')
    elif known_successors:
        scope_line='- 仅组合本轮返回的信息，未展示完整关系链和事实版本历史；不否定上方明确状态。'
        unknown_line=('- 已返回的后续编号为'+numbers+'；上述编号之后的后续编号、内容或版本变更原因不能猜测；'
                      '后续申请存在不证明其导致版本变化。')
    else:
        scope_line='- 仅组合本轮返回的信息，未展示完整关系链和事实版本历史；不否定上方明确状态。'
        unknown_line='- 未返回的具体后续编号、内容或版本变更原因不能猜测；后续申请存在不证明其导致版本变化。'
    lines+=['','范围与未知信息',
            scope_line,
            unknown_line,
            '- 业务生效日期与记录日期分别按来源字段核对，不相互替代。']
    lines+=['','读取过程（系统实测）']
    if type(backend_reads) is int:
        lines+=[f'- 本轮工具后端HTTP读取尝试共{backend_reads}次，不含登录、入口鉴权及评测独立快照。']
    else:
        lines+=['- 本轮工具后端HTTP总读取数未实测，不以单个工具的次数代替。']
    lines+=['- 多次读取非原子快照。实际办理仍须后端重新授权并在事务内校验；本次只读查询未执行新变更。']
    return '\n'.join(lines)
