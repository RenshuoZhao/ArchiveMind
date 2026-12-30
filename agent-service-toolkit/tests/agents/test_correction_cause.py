"""BC-COR-004：题面问「是什么让它失效」，回答必须有任职事实。

改前的链路是：模型只调 `workflow_applied_corrections` → 模板立刻输出状态，
于是「为什么失效」这问永远没人答。这里钉住三件事：

1. 这类问题被判为「要原因」，不再当作纯状态查询（允许两个调用）；
2. 只拿到状态时**不出模板**，让 Agent 继续读 `workflow_history`；
3. 拿到任职历史后，原因句只用响应里真有的字段拼：同日接续且部门变了才叫
   调岗，部门没变或没有接续记录就明写不能推断。
"""
import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agents.correction_answer import (answer_for_batch, asks_invalidation_cause,
                                      correction_task_tools, render,
                                      status_only_question)

COR_QUESTION = ('员工 9208 有一条已执行过的纠错申请，它依据的基准版本现在还有效吗？'
                '是什么让它失效的？该纠错申请还能继续核查吗？')


def correction_body(base_current=False):
    return {
        'status': 'ok',
        'data': [{'parentReportId': 9212, 'correctiveReportId': 9213,
                  'baseVersionId': 7410, 'baseCurrent': base_current}],
        'execution_assessments': [{'report_id': 9213, 'state': 'already_applied'}],
        'fact_version_evidence': {'applied_correction_versions': [
            {'employmentId': 7096, 'versionNo': 1, 'sourceReportId': 9213}]},
        'read_context': {'backend_reads': 3},
        'scope': {'complete_lineage': True},
    }


def history_body(closed_department='fictional c1 transfer a',
                 open_department='fictional c1 transfer b'):
    return {
        'status': 'ok',
        'data': [
            {'id': 7095, 'employeeId': 9210, 'departmentId': 7601,
             'departmentName': closed_department, 'validFrom': '2019-01-01',
             'validTo': '2023-01-01', 'current': False},
            {'id': 7096, 'employeeId': 9210, 'departmentId': 7602,
             'departmentName': open_department, 'validFrom': '2023-01-01',
             'validTo': None, 'current': True},
        ],
    }


def turn(*results):
    calls, messages = [], []
    for i, (name, body) in enumerate(results):
        call_id = f'c{i}'
        calls.append({'name': name, 'args': {'employee_id': 9210}, 'id': call_id})
        messages.append(ToolMessage(content=json.dumps(body), name=name, tool_call_id=call_id))
    return [HumanMessage(content=COR_QUESTION), AIMessage(content='', tool_calls=calls)] + messages


def test_cause_question_is_recognised():
    assert asks_invalidation_cause(COR_QUESTION)
    assert not asks_invalidation_cause('员工编号1的申报2能否执行')


def test_cause_question_is_not_status_only():
    labelled = '员工编号9210的申报9213所依据的基准现在还有效吗？是什么让它失效的？'
    assert not status_only_question(labelled)
    assert 'workflow_history' in correction_task_tools(labelled)


def test_status_only_answer_is_withheld_until_history_arrives():
    only_status = turn(('workflow_applied_corrections', correction_body()))
    assert answer_for_batch(only_status) is None


def test_history_turns_the_cause_into_a_grounded_sentence():
    text = answer_for_batch(turn(('workflow_applied_corrections', correction_body()),
                                 ('workflow_history', history_body())))
    assert text is not None
    assert '失效原因' in text
    assert '记录7095' in text and '2023-01-01' in text and '记录7096' in text
    assert '随这次调岗关闭' in text
    assert '不是另一次纠错关闭' in text
    assert '来源：workflow_applied_corrections、workflow_history。' in text


def test_same_department_is_not_called_a_transfer():
    text = render(correction_body(), history=history_body(open_department='fictional c1 transfer a'))
    assert '不能判定为调岗' in text
    assert '随这次调岗关闭' not in text


def test_no_closed_record_means_no_claim():
    history = {'status': 'ok', 'data': [{'id': 7096, 'employeeId': 9210,
                                         'departmentName': 'fictional c1 b',
                                         'validFrom': '2019-01-01', 'validTo': None,
                                         'current': True}]}
    text = render(correction_body(), history=history)
    assert '原因不能推断' in text
    assert '调岗' not in text.split('失效原因', 1)[1]


def test_base_still_current_is_not_explained_as_invalid():
    text = render(correction_body(base_current=True), history=history_body())
    assert '不判断失效原因' in text


def test_rejected_batch_stub_is_skipped_not_treated_as_evidence():
    stub = ToolMessage(content=json.dumps({'status': 'tool_batch_rejected'}),
                       name='workflow_applied_corrections', tool_call_id='c0')
    call = AIMessage(content='', tool_calls=[{'name': 'workflow_applied_corrections',
                                              'args': {'employee_id': 9210}, 'id': 'c1'}])
    real = ToolMessage(content=json.dumps(correction_body()),
                       name='workflow_applied_corrections', tool_call_id='c1')
    plain = [HumanMessage(content='员工编号9210的申报9213能否执行'), call,
             ToolMessage(content=json.dumps(correction_body()),
                         name='workflow_applied_corrections', tool_call_id='c1')]
    assert answer_for_batch(plain) is not None
    mixed = [HumanMessage(content='员工编号9210的申报9213能否执行'),
             AIMessage(content='', tool_calls=[{'name': 'workflow_applied_corrections',
                                                'args': {'employee_id': 9210}, 'id': 'c0'}]),
             stub, ]
    assert answer_for_batch(mixed) is None
