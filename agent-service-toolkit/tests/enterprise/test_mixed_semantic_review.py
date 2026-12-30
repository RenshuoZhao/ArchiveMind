import json
import pytest
from enterprise_eval.mixed_semantic_review import prepare


def fixture():
    run={'scenario_id':'MX03','question':'q','answer':'a','independent_truth':{'correction_id':2},
         'fixture_before':{'change-reports':[{'id':2,'employmentId':5,'evidenceIds':[7]}],
          'employment-evidence':[{'id':7,'employmentId':5,'content':'source'},
                                 {'id':8,'employmentId':5,'content':'not target'}],
          'applied-corrections':[],'fact-versions':[],'employment-history':[], 'change-reviews':[]},
         'tool_observations':[], 'tool_calls':[], 'model_calls':[]}
    rubric={'cases':{'MX03':'standard'},'criteria':{'grounding':'source required'}}
    return run,rubric


def test_scopes_evidence_and_keeps_missing_provenance_unknown():
    run,rubric=fixture()
    packet=prepare(json.dumps(run).encode(),json.dumps(rubric).encode())
    assert [r['id'] for r in packet['independent_truth']['target_evidence']]==[7]
    assert packet['process_evidence']['total_backend_reads'] is None
    assert 'change-review-reopens' in packet['independent_snapshot_gaps']
    assert packet['labels']['grounding']['status']=='pending'


def test_missing_or_cross_employment_material_cannot_become_truth():
    run,rubric=fixture()
    run['fixture_before']['employment-evidence'][0]['employmentId']=9
    with pytest.raises(ValueError,match='does not belong'):
        prepare(json.dumps(run).encode(),json.dumps(rubric).encode())
    run['fixture_before']['employment-evidence']=[]
    with pytest.raises(ValueError,match='incomplete'):
        prepare(json.dumps(run).encode(),json.dumps(rubric).encode())

def test_measured_count_requires_matching_events_and_retains_scope():
    run,rubric=fixture()
    run.update(backend_read_count=1,backend_read_events=[{'endpoint':'change-reports','http_status':200}],
               backend_read_scope='tool HTTP attempts only')
    packet=prepare(json.dumps(run).encode(),json.dumps(rubric).encode())
    assert packet['process_evidence']['total_backend_reads']==1
    assert packet['process_evidence']['scope']=='tool HTTP attempts only'
    run['backend_read_count']=2
    with pytest.raises(ValueError,match='does not match'):
        prepare(json.dumps(run).encode(),json.dumps(rubric).encode())
