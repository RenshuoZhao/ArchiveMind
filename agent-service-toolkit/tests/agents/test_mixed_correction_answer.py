import json
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
from agents.mixed_correction_answer import answer_for_mixed


def batch(material=False):
    question='员工编号1的申报2状态和'+('关联材料' if material else '任职历史')+'是什么？'
    correction={'status':'ok','data':[{'parentReportId':1,'correctiveReportId':2}],
                'execution_assessments':[{'report_id':2,'state':'base_changed'}],
                'read_context':{'backend_reads':3},'scope':{'report_id':2}}
    replies={'workflow_applied_corrections':correction}
    if material:
        replies.update(workflow_change_reports={'status':'ok','data':[{'id':2,'employmentId':5,'evidenceIds':[7]}]},
                       workflow_employment_evidence={'status':'ok','data':[{'id':7,'employmentId':5,'content':'目标原文'},
                                                                         {'id':8,'employmentId':5,'content':'无关原文'}]})
    else:
        replies['workflow_history']={'status':'ok','data':[{'id':5,'current':True}]}
    calls=[{'id':str(i),'name':name,'args':{'employee_id':1}} for i,name in enumerate(replies)]
    return [HumanMessage(content=question),AIMessage(content='',tool_calls=calls)]+[
        ToolMessage(content=json.dumps(replies[c['name']]),name=c['name'],tool_call_id=c['id']) for c in calls]


def test_combines_only_complete_current_evidence_and_measured_count():
    messages=batch()
    assert answer_for_mixed(messages[:-1],4) is None
    text=answer_for_mixed(messages,4)
    assert '本轮确认未执行且基准已关闭' in text and '任职历史' in text
    assert '尝试共4次' in text and '尝试共3次' not in text
    assert answer_for_mixed(messages+[HumanMessage(content='接着问别的')],4) is None
    messages[-1].tool_call_id='wrong'
    assert answer_for_mixed(messages,4) is None


def test_target_material_only_and_reject_missing_or_foreign_source():
    messages=batch(True)
    text=answer_for_mixed(messages,5)
    assert '目标原文' in text and '无关原文' not in text
    # 这里 2 本身就是 1 的后续申报，回答已经写出这条关系；再说「创建新的待核查申报」
    # 就自相矛盾（BC-COR-004）。仍然要求说清「原申报不能直接执行」。
    assert '原申报不能直接执行' in text
    assert '创建新的待核查申报' not in text
    value=json.loads(messages[-1].content)
    value['data'][0]['employmentId']=9
    messages[-1].content=json.dumps(value)
    assert answer_for_mixed(messages,5) is None


def test_permission_loss_does_not_replay_other_evidence():
    messages=batch()
    messages[-1].content=json.dumps({'status':'unauthenticated'})
    text=answer_for_mixed(messages,4)
    assert '登录失效' in text and 'current' not in text


def test_other_report_scope_is_not_misrepresented_as_empty_target_data():
    messages=batch(True)
    value=json.loads(messages[-2].content)
    value['scope']={'report_id':99}
    messages[-2].content=json.dumps(value)
    assert answer_for_mixed(messages,5) is None


def test_review_conclusion_states_successor_and_target_block_before_evidence():
    messages=batch()
    messages[0].content='员工编号1的申报2是否有后续，人工核查结论是什么？'
    messages[1].tool_calls[1]['name']='workflow_change_reviews'
    correction=json.loads(messages[2].content)
    correction['data'].append({'parentReportId':2,'correctiveReportId':3})
    correction['execution_assessments']=[{'report_id':2,'state':'has_successor'},
                                         {'report_id':3,'state':'unknown'}]
    messages[2].content=json.dumps(correction)
    reviews={'status':'ok','data':[{'reportId':2,'decision':'SUPPORTED'}],
             'review_context':{'execution_assessments':[{'report_id':2,'state':'blocked_by_reopen'}]}}
    messages[-1]=ToolMessage(content=json.dumps(reviews),name='workflow_change_reviews',tool_call_id='1')
    text=answer_for_mixed(messages,6)
    assert text.startswith('结论\n申报2的后续申报为3。申报2有证据支持的历史核查记录。复核标记已阻断原申报2执行。')
    assert '尝试共6次' in text

    reviews['data'][0]['decision']='INSUFFICIENT'
    messages[-1].content=json.dumps(reviews)
    assert '有证据支持的历史核查记录' not in answer_for_mixed(messages,6)
