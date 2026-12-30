import json

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from agents import archive_assistant, workflow_tools
from agents.withdrawal_answer import withdrawal_query


QUESTIONS = {
    '15': '员工编号1的申报1刚撤回了误关联材料，现在还关联什么材料？被撤回的原文还在吗？',
    '16': '员工编号1的申报1先撤回最后一份材料，后来又关联回同一份。现在算有关联吗？原来的撤回记录还看得到吗？',
    '17': '员工编号1的申报1已完成核查，我现在还能撤回它的关联材料吗？只帮我确认。',
}


@pytest.mark.parametrize('case_id,expected_reads', [('15', 3), ('16', 2), ('17', 5)])
@pytest.mark.asyncio
async def test_withdrawal_uses_minimum_scoped_evidence(monkeypatch, case_id, expected_reads):
    unrelated = '其他申报及材料' * 4000
    history = [{'reportId': 1, 'evidenceId': 2, 'reason': '误选材料，保留历史'},
               {'reportId': 99, 'evidenceId': 99, 'reason': unrelated}]
    if case_id != '15':
        history.append({'reportId': 1, 'evidenceId': 3, 'reason': '撤回最后一份'})
    endpoints = {
        'change-reports': [{'id': 1, 'employmentId': 4, 'evidenceIds': [3]},
                           {'id': 99, 'reason': unrelated}],
        'change-evidence-withdrawals': history,
        'employment-evidence': [{'id': 2, 'employmentId': 4, 'title': '误关联材料', 'content': '原文甲'},
                                {'id': 3, 'employmentId': 4, 'title': '有效材料', 'content': '原文乙'},
                                {'id': 99, 'employmentId': 4, 'title': '无关材料', 'content': unrelated}],
        'change-reviews': [{'reportId': 1, 'decision': 'SUPPORTED'}],
        'change-review-reopens': [],
    }
    calls = []

    def get(path):
        endpoint = path.rsplit('/', 1)[-1]
        calls.append(endpoint)
        return json.dumps({'status': 'ok', 'data': endpoints[endpoint]}, ensure_ascii=False)

    def unexpected_model(_):
        pytest.fail('Deterministic withdrawal path used a model')

    monkeypatch.setattr(workflow_tools, '_get', get)
    monkeypatch.setattr(archive_assistant, 'get_model', unexpected_model)
    result = await archive_assistant.build_workflow_graph().ainvoke(
        {'messages': [HumanMessage(content=QUESTIONS[case_id])]})
    answer = result['messages'][-1].content
    assert result['context_report']['answer_mode'] == 'deterministic_withdrawal_evidence'
    assert set(calls[:2]) == {'change-reports', 'change-evidence-withdrawals'}
    assert len(calls) == expected_reads
    assert '当前关联的材料编号：3' in answer and '误选材料，保留历史' in answer
    assert all(unrelated not in msg.content for msg in result['messages'] if isinstance(msg, ToolMessage))
    if case_id == '15':
        assert '有效材料' in answer and '原文甲' in answer and '仅有撤回历史' in answer
    if case_id == '16':
        assert '材料3曾被撤回，当前已重新关联' in answer
    if case_id == '17':
        assert '已完成核查，不能直接撤回' in answer


@pytest.mark.asyncio
async def test_withdrawal_permission_loss_discards_prior_evidence(monkeypatch):
    def get(path):
        endpoint = path.rsplit('/', 1)[-1]
        if endpoint == 'employment-evidence':
            return '{"status":"unauthenticated"}'
        if endpoint == 'change-reports':
            data = [{'id': 1, 'evidenceIds': [3]}]
        else:
            data = [{'reportId': 1, 'evidenceId': 2, 'reason': '不应回放的理由'}]
        return json.dumps({'status': 'ok', 'data': data})

    monkeypatch.setattr(workflow_tools, '_get', get)
    result = await archive_assistant.build_workflow_graph().ainvoke(
        {'messages': [HumanMessage(content=QUESTIONS['15'])]})
    assert result['messages'][-1].content == '登录状态已失效，请重新登录后查询。'


@pytest.mark.parametrize('question', [
    '请撤回员工编号1的申报1的材料。',
    '员工编号1的申报1和申报2的撤回历史是什么？',
    '员工编号1的申报1撤回后还有关联材料吗？也查任职历史。',
])
def test_withdrawal_does_not_claim_other_workflows(question):
    assert withdrawal_query(question) is None


def test_mcp_tools_forward_optional_read_scope(monkeypatch):
    from archive_mcp_server import get_change_evidence_withdrawals, get_employment_evidence

    records = {
        'change-evidence-withdrawals': [{'reportId': 1, 'evidenceId': 2}, {'reportId': 9, 'evidenceId': 3}],
        'employment-evidence': [{'id': 2}, {'id': 3}],
    }
    monkeypatch.setenv('ARCHIVE_MCP_SESSION', 'test-only-session')
    monkeypatch.setattr(workflow_tools, '_get', lambda path: json.dumps({
        'status': 'ok', 'data': records[path.rsplit('/', 1)[-1]],
    }))
    assert get_change_evidence_withdrawals(1)['data'] == records['change-evidence-withdrawals']
    assert get_change_evidence_withdrawals(1, report_id=1)['data'] == [records['change-evidence-withdrawals'][0]]
    assert get_employment_evidence(1)['data'] == records['employment-evidence']
    assert get_employment_evidence(1, evidence_ids=[2])['data'] == [records['employment-evidence'][0]]
