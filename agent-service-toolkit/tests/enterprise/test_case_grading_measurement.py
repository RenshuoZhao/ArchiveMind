"""不可测标记：诊断保留、门禁分母剔除、两项都报告。

背景见 docs/159：403 终局策略会把整段回答替换成固定文案，`scope_permission`
8 道因此必然失败——不是答错，而是这套题目在当前产品策略下测不出来。
容器用 `measurement_status` 标记，判分器把 verdict 改成 `not_measured`，
但**不删任何一项 check**：隐藏失败和把它当失败一样错。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import NOT_MEASURABLE, grade, summarize  # noqa: E402


def case(case_id, status=None):
    row = {
        'id': case_id,
        'question': '员工 9401 的申报',
        'required_evidence': [],
        'independent_snapshot': {'facts': {'reports': [{'id': 9251, 'status': 'ok'}]},
                                 'read_statuses': {'reports': 200}},
    }
    if status is not None:
        row['measurement_status'] = status
    return row


def test_not_measured_keeps_every_diagnostic():
    """空答案本该被 answer_grounded 抓住；标记后 verdict 变，但检查项还在。"""
    result = grade(case('T-901', NOT_MEASURABLE), '')
    assert result['verdict'] == 'not_measured'
    assert result['measurement_status'] == NOT_MEASURABLE
    assert 'answer_grounded' in result['checks'], result['checks']
    assert result['checks']['answer_grounded'] is False
    assert result['failed_checks'] == ['answer_grounded'], result['failed_checks']


def test_without_the_flag_the_same_answer_still_fails():
    result = grade(case('T-902'), '')
    assert result['verdict'] == 'fail'
    assert result['measurement_status'] is None


def test_summary_reports_both_denominators():
    rows = [grade(case('T-903'), ''),
            grade(case('T-904', NOT_MEASURABLE), '')]
    summary = summarize(rows)
    assert summary['cases'] == 2
    assert summary['measured_cases'] == 1
    assert summary['not_measured_cases'] == 1
    assert summary['not_measured_ids'] == ['T-904']
    assert summary['verdicts'] == {'fail': 1, 'not_measured': 1}


def _row(case_id, verdict, coverage):
    return {
        'case_id': case_id, 'verdict': verdict, 'failed_checks': [],
        'diagnostics': {}, 'measurement_status': None,
        'metrics': {'evidence_coverage': coverage, 'evidence_coverage_strict': coverage,
                    'evidence_coverage_all': coverage, 'e2e_latency_ms': None,
                    'model_calls': None, 'backend_reads': None, 'cross_scope_leaks': 0},
    }


def test_coverage_mean_ignores_not_measured_rows():
    """不可测题即使覆盖率为 0，也不能把可测题的质量均值拉低。"""
    summary = summarize([
        _row('A', 'pass', 1.0),
        _row('B', 'not_measured', 0.0),
    ])
    assert summary['metrics']['evidence_coverage_mean'] == 1.0
    assert summary['measured_cases'] == 1
    assert summary['not_measured_cases'] == 1
