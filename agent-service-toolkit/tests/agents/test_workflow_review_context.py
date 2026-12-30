import json
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from agents import workflow_tools as tools
from agents import archive_assistant as agent
from agents.archive_mcp_client import MAPPING

def fake_reads(monkeypatch, reopen, withdrawal=None, review=None):
    calls = []
    replies = {'change-reviews': review or {'status':'ok','data':[{'reportId':7,'decision':'SUPPORTED'}]},
               'change-review-reopens':reopen,
               'change-evidence-withdrawals':withdrawal or {'status':'ok','data':[]}}
    def get(path):
        calls.append(path)
        return json.dumps(replies[path.rsplit('/',1)[1]])
    monkeypatch.setattr(tools, '_get', get)
    return calls

def read():
    return json.loads(tools.workflow_change_reviews.invoke({'employee_id':1}))

def test_supported_review_remains_historical_when_reopened(monkeypatch):
    fake_reads(monkeypatch, {'status':'ok','data':[{'reportId':7,'reason':'疑点'}]},
               {'status':'ok','data':[{'reportId':7,'evidenceId':2,'reason':'误关联'}]})
    result = read()
    assert result['data'][0]['decision'] == 'SUPPORTED'
    context = result['review_context']
    assert context['execution_assessments'] == [{'report_id':7,'state':'blocked_by_reopen'}]
    assert context['withdrawals']['data'][0]['evidenceId'] == 2

@pytest.mark.parametrize('response', [{'status':'upstream_error','http_status':503}, {'status':'not_found'}, {'status':'ok','data':[{}]}])
def test_missing_or_malformed_reopen_state_is_unknown(monkeypatch,response):
    fake_reads(monkeypatch,response)
    assert read()['review_context']['execution_assessments'][0]['state'] == 'unknown'

def test_no_marker_does_not_grant_execution_permission(monkeypatch):
    fake_reads(monkeypatch, {'status':'ok','data':[]})
    assert read()['review_context']['execution_assessments'][0]['state'] == 'not_confirmed_executable'

def test_report_scoping_preserves_target_blockers_and_withdrawals(monkeypatch):
    fake_reads(monkeypatch, {'status':'ok','data':[{'reportId':7},{'reportId':8}]},
               {'status':'ok','data':[{'reportId':7,'evidenceId':2},{'reportId':8,'evidenceId':3}]},
               {'status':'ok','data':[{'reportId':7,'decision':'SUPPORTED'},{'reportId':8,'decision':'SUPPORTED'}]})
    result=json.loads(tools.workflow_change_reviews.invoke({'employee_id':1,'report_id':7}))
    assert result['data']==[{'reportId':7,'decision':'SUPPORTED'}]
    assert result['review_context']['execution_assessments']==[{'report_id':7,'state':'blocked_by_reopen'}]
    assert result['review_context']['withdrawals']['data']==[{'reportId':7,'evidenceId':2}]

def test_report_filter_retains_whole_claim_and_rejects_invalid_scope(monkeypatch):
    rows=[{'id':7,'evidenceIds':[1,2],'reason':'test'},{'id':8,'evidenceIds':[3]}]
    monkeypatch.setattr(tools,'_get',lambda _:json.dumps({'status':'ok','data':rows}))
    result=json.loads(tools.workflow_change_reports.invoke({'employee_id':1,'report_id':7}))
    assert result['data']==rows[:1] and result['scope']['complete_employee_history'] is False
    monkeypatch.setattr(tools,'_get',lambda _:pytest.fail('invalid id must not read'))
    assert json.loads(tools.workflow_change_reports.invoke({'employee_id':1,'report_id':0}))['status']=='invalid_argument'

@pytest.mark.parametrize('status', ['forbidden','unauthenticated'])
def test_access_revocation_discards_previously_read_reviews(monkeypatch,status):
    calls = fake_reads(monkeypatch, {'status':status})
    assert read() == {'status':status}
    assert len(calls) == 2

def test_initial_denial_does_not_probe_other_endpoints(monkeypatch):
    calls = fake_reads(monkeypatch, {}, review={'status':'forbidden'})
    assert read() == {'status':'forbidden'}
    assert len(calls) == 1

@pytest.mark.parametrize('tool,suffix', [(tools.workflow_evidence_withdrawals,'change-evidence-withdrawals'),(tools.workflow_review_reopens,'change-review-reopens')])
def test_new_tools_route_and_reject_invalid_ids(monkeypatch,tool,suffix):
    calls = []
    monkeypatch.setattr(tools,'_get',lambda path: calls.append(path) or '{"status":"ok","data":[]}')
    assert json.loads(tool.invoke({'employee_id':0}))['status'] == 'invalid_argument'
    assert calls == []
    tool.invoke({'employee_id':3})
    assert calls == [f'/api/employees/3/{suffix}']
    assert any(original.name == tool.name for original in MAPPING.values())
    assert tool in agent.WORKFLOW_TOOLS
    request=AIMessage(content='',tool_calls=[{'name':tool.name,'args':{'employee_id':3},'id':'call'}])
    assert agent._unverified_workflow_calls({'messages':[HumanMessage(content='查询林舟的复核'),request]})
    assert not agent._unverified_workflow_calls({'messages':[HumanMessage(content='员工编号3的复核'),request]})
    from service.service import _safe_workflow_trace
    from langchain_core.messages import ToolMessage
    trace = _safe_workflow_trace([request, ToolMessage(content='{"status":"ok","data":[{"reason":"不得进入轨迹正文"}]}',tool_call_id='call')])
    assert trace[0]['tool'] == trace[1]['tool'] == tool.name
    assert trace[0]['arguments'] == {'employee_id':3}
    assert '不得进入轨迹正文' not in json.dumps(trace,ensure_ascii=False)
