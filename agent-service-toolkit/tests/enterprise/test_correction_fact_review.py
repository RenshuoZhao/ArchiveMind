import pytest
from enterprise_eval.correction_fact_review import evaluate


def fixture():
    spec = {'checks': [{'id': 'one', 'root_reason': 'root', 'follow_links': 1,
                         'expected': 'already_applied'}]}
    record = {'fixture_before': {'change-reports': [{'id': 1, 'reason': 'root'}],
        'applied-corrections': [{'parentReportId': 1, 'correctiveReportId': 2, 'baseCurrent': False}],
        'fact-versions': [{'sourceReportId': 2}]},
        'tool_observations': [{'name': 'workflow_applied_corrections', 'content': {
            'status': 'ok', 'execution_assessments': [{'report_id': 2, 'state': 'already_applied'}]}}]}
    return spec, record


def test_independent_truth_and_missing_tool_result():
    spec, record = fixture()
    assert evaluate(spec, record)['rows'][0]['status'] == 'pass'
    record['tool_observations'] = []
    assert evaluate(spec, record)['rows'][0]['status'] == 'missing_observation'


def test_bad_tool_result_fails_and_truth_drift_stops():
    spec, record = fixture()
    record['tool_observations'][0]['content']['execution_assessments'][0]['state'] = 'base_changed'
    assert evaluate(spec, record)['rows'][0]['status'] == 'fail'
    record['fixture_before']['fact-versions'] = []
    with pytest.raises(ValueError, match='does not match annotated truth'):
        evaluate(spec, record)
