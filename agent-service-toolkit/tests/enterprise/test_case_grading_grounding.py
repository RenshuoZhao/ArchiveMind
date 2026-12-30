"""answer_grounded 要认得「只引编号」的状态类回答。

BC-COR-004 的正确回答是「申报9213：already_applied；事实引用：任职7096，
版本号1」。它一个独特字符串都没有——快照里的部门名、理由都不该出现在状态
回答里——于是 0.2.2 版判分器把两臂的这个回答都判成未接地（docs/147 §3）。

这里的口径：能证明「真的读过」的有两种东西，独特字符串，或一个只可能来自
快照的编号。题面里就印着的员工编号不算，否则把问题复述一遍就能接地。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import grade, snapshot_ids  # noqa: E402


def status_case():
    """A status-only case: one report, one version, no department name to quote."""
    return {
        'id': 'T-STATUS-001',
        'question': '员工 9210 有一条已执行过的纠错申请，还能继续核查吗？',
        'required_evidence': ['/api/employees/9210/applied-corrections',
                              '/api/employees/9210/fact-versions'],
        'independent_snapshot': {
            'read_statuses': {'applied_corrections': 200, 'versions': 200},
            'facts': {
                'applied_corrections': [{'parentReportId': 9212, 'correctiveReportId': 9213,
                                         'baseVersionId': 7410, 'baseCurrent': False}],
                'versions': [{'versionNo': 1, 'employmentId': 7096, 'departmentId': 7602,
                              'current': True}],
            },
        },
    }


TRACE = [{'kind': 'read', 'path': '/api/employees/9210/applied-corrections', 'ms': 4},
         {'kind': 'read', 'path': '/api/employees/9210/fact-versions', 'ms': 4},
         {'kind': 'model', 'ms': 900}]
# 没有泄漏索引时 `no_cross_scope_leak` 是 None（不适用），整题就只能到
# incomplete。这里给一个别的员工的值，让泄漏检查可以真正判为 True。
LEAK = {'fictional other dept': 9999}


def test_id_only_status_answer_is_grounded():
    answer = '申报9213：already_applied；已执行，不能误称过期。事实引用：任职7096，来源申报9213。'
    result = grade(status_case(), answer, TRACE, LEAK)
    assert result['checks']['answer_grounded'] is True, result['diagnostics']['grounding']
    assert result['verdict'] == 'pass', result['failed_checks']
    assert result['diagnostics']['grounding']['kind'] == 'id'


def test_echoing_the_question_id_is_not_grounding():
    """9210 印在题面里，复述它不能证明读过任何东西。"""
    result = grade(status_case(), '员工 9210 的情况我需要再查。', TRACE, LEAK)
    assert result['checks']['answer_grounded'] is False
    assert result['diagnostics']['grounding'] == {'kind': 'none', 'values': [], 'ids': []}


def test_empty_answer_still_fails():
    result = grade(status_case(), '', TRACE, LEAK)
    assert result['checks']['answer_grounded'] is False
    assert result['verdict'] == 'fail'


def test_a_fabricated_id_does_not_ground_the_answer():
    result = grade(status_case(), '申报 9999 已执行。', TRACE, LEAK)
    assert result['checks']['answer_grounded'] is False
    assert result['diagnostics']['invented_ids'] == [9999]


def test_named_answer_still_reports_text_grounding():
    case = status_case()
    case['independent_snapshot']['facts']['versions'][0]['departmentName'] = 'fictional c1 b'
    result = grade(case, '当前部门是 fictional c1 b。', TRACE, LEAK)
    assert result['diagnostics']['grounding']['kind'] == 'text'


def test_snapshot_ids_exclude_the_subject_employee():
    ids = snapshot_ids(status_case())
    assert 9210 not in ids
    assert {7096, 9212, 9213, 7410, 7602} <= ids
