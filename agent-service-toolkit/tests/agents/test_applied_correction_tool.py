import json
import pytest
from agents import workflow_tools as tools
from agents import archive_assistant as agent
from agents.archive_mcp_client import MAPPING
from langchain_core.messages import AIMessage, HumanMessage

def invoke(monkeypatch, rows, facts):
    monkeypatch.setattr(tools,'_get',lambda p:json.dumps({'status':'ok','data':rows}) if p.endswith('applied-corrections') else json.dumps(facts))
    return json.loads(tools.workflow_applied_corrections.invoke({'employee_id':1}))

def test_applied_child_is_not_misclassified_as_expired(monkeypatch):
    row={'parentReportId':1,'correctiveReportId':2,'baseVersionId':10,'baseCurrent':False}
    result=invoke(monkeypatch,[row],{'status':'ok','data':[{'sourceReportId':2}]})
    assert result['execution_assessments']==[{'report_id':2,'state':'already_applied'}]

def test_fact_evidence_keeps_only_lineage_references(monkeypatch):
    result=invoke(monkeypatch,[{'parentReportId':1,'correctiveReportId':2}],
        {'status':'ok','data':[{'sourceReportId':2,'employmentId':8,'versionNo':3,'current':False,'departmentName':'x'*50000},
                               {'sourceReportId':99,'employmentId':8,'versionNo':4}]})
    evidence=result['fact_version_evidence']
    assert evidence['complete_history'] is False
    assert evidence['applied_correction_versions']==[{'sourceReportId':2,'employmentId':8,'versionNo':3,'current':False}]
    assert 'fact_versions' not in result and len(json.dumps(result))<2000

def test_lineage_distinguishes_successor_stale_and_unconfirmed(monkeypatch):
    rows=[{'parentReportId':1,'correctiveReportId':2,'baseCurrent':False},
          {'parentReportId':2,'correctiveReportId':3,'baseCurrent':False},
          {'parentReportId':4,'correctiveReportId':5,'baseCurrent':True}]
    result=invoke(monkeypatch,rows,{'status':'ok','data':[]})
    assert [r['state'] for r in result['execution_assessments']]==['has_successor','base_changed','not_confirmed_executable']

def test_report_scope_keeps_successor_truth_without_unrelated_history(monkeypatch):
    rows=[{'parentReportId':1,'correctiveReportId':2,'baseCurrent':False},
          {'parentReportId':2,'correctiveReportId':3,'baseCurrent':False},
          {'parentReportId':3,'correctiveReportId':4,'baseCurrent':False},
          {'parentReportId':8,'correctiveReportId':9,'baseCurrent':True}]
    monkeypatch.setattr(tools,'_get',lambda p:json.dumps({'status':'ok','data':rows})
                        if p.endswith('applied-corrections') else json.dumps({'status':'ok','data':[]}))
    result=json.loads(tools.workflow_applied_corrections.invoke({'employee_id':1,'report_id':2}))
    assert result['data']==rows[:2]
    assert result['execution_assessments']==[{'report_id':2,'state':'has_successor'}, {'report_id':3,'state':'has_successor'}]
    assert result['scope']['complete_lineage'] is False
    assert result['read_context']=={'backend_reads':3,'atomic_snapshot':False,
                                   'fact_read_succeeded':True,'assessment_before_output_filter':True}

@pytest.mark.parametrize('status',['unavailable','upstream_error','not_found'])
def test_failed_fact_read_cannot_prove_expiry(monkeypatch,status):
    result=invoke(monkeypatch,[{'parentReportId':1,'correctiveReportId':2,'baseCurrent':False}],{'status':status})
    assert result['execution_assessments'][0]['state']=='unknown'

@pytest.mark.parametrize('status',['forbidden','unauthenticated'])
def test_revocation_discards_lineage(monkeypatch,status):
    assert invoke(monkeypatch,[{'parentReportId':1,'correctiveReportId':2}],{'status':status})=={'status':status}

def test_concurrent_lineage_change_returns_unknown_without_stale_data(monkeypatch):
    row={'parentReportId':1,'correctiveReportId':2,'baseCurrent':True}
    changed={**row,'baseCurrent':False}
    responses=iter([{'status':'ok','data':[row]}, {'status':'ok','data':[]},
                    {'status':'ok','data':[changed]}])
    monkeypatch.setattr(tools,'_get',lambda _:json.dumps(next(responses)))
    result=json.loads(tools.workflow_applied_corrections.invoke({'employee_id':1}))
    assert result['status']=='state_changed'
    assert 'data' not in result and 'execution_assessments' not in result

@pytest.mark.parametrize('last,expected', [({'status':'forbidden'},'forbidden'),
    ({'status':'unauthenticated'},'unauthenticated'), ({'status':'unavailable'},'state_unknown')])
def test_recheck_failure_discards_prior_reads(monkeypatch,last,expected):
    responses=iter([{'status':'ok','data':[{'parentReportId':1,'correctiveReportId':2}]},
                    {'status':'ok','data':[]}, last])
    monkeypatch.setattr(tools,'_get',lambda _:json.dumps(next(responses)))
    result=json.loads(tools.workflow_applied_corrections.invoke({'employee_id':1}))
    assert result['status']==expected and 'data' not in result

def test_registration_identity_and_invalid_id(monkeypatch):
    t=tools.workflow_applied_corrections
    assert t in agent.WORKFLOW_TOOLS and MAPPING['get_applied_corrections']==t
    monkeypatch.setattr(tools,'_get',lambda _:pytest.fail('invalid ID must not issue a request'))
    assert json.loads(t.invoke({'employee_id':0}))['status']=='invalid_argument'
    call=AIMessage(content='',tool_calls=[{'name':t.name,'args':{'employee_id':1},'id':'c'}])
    assert agent._unverified_workflow_calls({'messages':[HumanMessage(content='查林舟'),call]})
    assert not agent._unverified_workflow_calls({'messages':[HumanMessage(content='员工编号1'),call]})
