"""覆盖率：同一份事实从哪个端点读到，不该决定过不过。

BC-REV-001 两遍回答内容一样，差别只在读了 `workflow_history` 还是
`fact-versions`：前者覆盖率 0.667 判失败，后者 1.0 通过（docs/147 §3）。
两个端点都返回每段的 departmentName / current，对「当前部门是什么」是同一份
事实。

口径有三条，都要在测试里钉住：
1. 只有 `EVIDENCE_SUBSTITUTES` 里声明过的组合才算等价，且是单向的；
2. 替换只在覆盖率里生效，`evidence_coverage_strict` 保留不替换的值；
3. 换了端点仍然没读到，照样失败——替换不是放行。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import grade  # noqa: E402


def case(required):
    return {
        'id': 'T-COV-001',
        'question': '员工 9301 的当前部门',
        'required_evidence': required,
        'independent_snapshot': {
            'read_statuses': {'change_followups': 200, 'reports': 200, 'versions': 200},
            'facts': {
                'change_followups': [{'previousReportId': 9231, 'followupReportId': 9232}],
                'reports': [{'id': 9231, 'previousValue': 'fictional r1 stale label'}],
                'versions': [{'versionNo': 1, 'employmentId': 7111,
                              'departmentName': 'fictional r1 a', 'current': True}],
            },
        },
    }


REQUIRED = ['/api/employees/9301/change-followups',
            '/api/employees/9301/change-reports',
            '/api/employees/9301/fact-versions']
ANSWER = '补充核查是新建申报 9232；原申报 9231 仍在；当前部门是 fictional r1 a。'
LEAK = {'fictional other dept': 9999}


def trace(*paths):
    return [{'kind': 'read', 'path': p, 'ms': 3} for p in paths] + [{'kind': 'model', 'ms': 800}]


def test_history_covers_a_fact_versions_requirement():
    rows = trace(REQUIRED[0], REQUIRED[1], '/api/employees/9301/employment-history')
    result = grade(case(REQUIRED), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is True
    assert result['verdict'] == 'pass', result['failed_checks']
    assert result['diagnostics']['substituted_evidence'] == {
        '/api/employees/9301/fact-versions': '/api/employees/9301/employment-history'}
    # 替换不隐藏严格值：一眼能看出这一项不是直接读到的。
    assert result['metrics']['evidence_coverage'] == 1.0
    assert result['metrics']['evidence_coverage_strict'] == 0.6667


def test_substitution_is_one_way_only():
    """反方向不成立：versions 的 validTo 只在非首个版本出现。

    旧注释写的是「history 有 validTo，fact-versions 没有」——不准确：versions
    确实有 validTo，只是 INITIAL 版为空（那一刻记录还没结束），要还原记录区间
    必须按版本链取最后一个版本。所以读 versions 能不能得出 history 的事实要靠
    推理，不登记为替代（docs/162 §1.2）。
    """
    required = [REQUIRED[0], REQUIRED[1], '/api/employees/9301/employment-history']
    rows = trace(REQUIRED[0], REQUIRED[1], '/api/employees/9301/fact-versions')
    result = grade(case(required), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is False
    assert result['diagnostics']['substituted_evidence'] == {}


def test_a_different_endpoint_is_not_equivalent():
    rows = trace(REQUIRED[0], '/api/employees/9301/change-reviews',
                 '/api/employees/9301/employment-history')
    result = grade(case(REQUIRED), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is False
    assert result['diagnostics']['missing_evidence'] == [REQUIRED[1]]


def test_no_read_at_all_still_fails():
    # 真实运行里 `coverage_paths` 由工具调用单独给出（读事件不带路径），
    # 空集合也要照判，不能退化成「无法判定」。
    result = grade(case(REQUIRED), ANSWER, trace(), LEAK, coverage_paths=set())
    assert result['checks']['evidence_coverage_complete'] is False
    assert result['metrics']['evidence_coverage'] == 0.0
    assert result['metrics']['evidence_coverage_strict'] == 0.0


def test_direct_read_reports_no_substitution():
    rows = trace(*REQUIRED)
    result = grade(case(REQUIRED), ANSWER, rows, LEAK)
    assert result['metrics']['evidence_coverage'] == 1.0
    assert result['metrics']['evidence_coverage_strict'] == 1.0
    assert result['diagnostics']['substituted_evidence'] == {}


def test_conflicts_detail_also_proves_the_current_department():
    """BC-REV-001：模型没读 fact-versions，也没读 history，但读了 conflicts，
    响应体里就写着「当前 fictional r1 a」。这是同一份事实的第三种读法。"""
    rows = trace(REQUIRED[0], REQUIRED[1], '/api/employees/9301/change-reports/9232/conflicts')
    result = grade(case(REQUIRED), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is True
    assert result['diagnostics']['substituted_evidence'] == {
        '/api/employees/9301/fact-versions': '/api/employees/9301/change-reports/9232/conflicts'}
    assert result['metrics']['evidence_coverage_strict'] == 0.6667


def test_another_employees_conflicts_do_not_count():
    rows = trace(REQUIRED[0], REQUIRED[1], '/api/employees/9302/change-reports/9233/conflicts')
    result = grade(case(REQUIRED), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is False
    assert result['diagnostics']['substituted_evidence'] == {}


def test_history_covers_an_employment_at_requirement():
    """`at?date=X` 要的是「这天有效的是哪段」，history 的区间能直接判断。"""
    required = ['/api/employees/9301/employment-at?date=2023-01-01']
    rows = trace('/api/employees/9301/employment-history')
    result = grade(case(required), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is True
    assert result['diagnostics']['substituted_evidence'] == {
        '/api/employees/9301/employment-at?date=2023-01-01':
            '/api/employees/9301/employment-history'}
    assert result['metrics']['evidence_coverage'] == 1.0
    # 严格值必须是 0：这一项不是直接读到的。
    assert result['metrics']['evidence_coverage_strict'] == 0.0


def test_fact_versions_do_not_cover_an_employment_at_requirement():
    """versions 的 `validTo` 只在非首个版本出现，还原区间要按版本链推理，
    不属于「同一事实换个端点读」，所以不登记为替代（docs/161）。"""
    required = ['/api/employees/9301/employment-at?date=2023-01-01']
    rows = trace('/api/employees/9301/fact-versions')
    result = grade(case(required), ANSWER, rows, LEAK)
    assert result['checks']['evidence_coverage_complete'] is False
    assert result['diagnostics']['substituted_evidence'] == {}


def test_another_employees_history_does_not_cover_the_at():
    required = ['/api/employees/9301/employment-at?date=2023-01-01']
    rows = trace('/api/employees/9399/employment-history')
    assert grade(case(required), ANSWER, rows, LEAK)[
        'checks']['evidence_coverage_complete'] is False
