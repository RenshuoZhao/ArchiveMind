"""覆盖率现在问两个问题：读过这个路径吗，以及请求真的到了后端吗。

两处修正（docs/151）：

1. **检索类路径映射不出来**。`workflow_search_evidence` 的查询词是自由文本，
   轨迹按隐私规则不收自由文本，于是这条调用一个路径都拼不出，
   BC-EVD-009/010/011/012 的检索证据永远算没读。现在轨迹只留
   `query_sha256`（16 位十六进制摘要），题面里的明文查询词在比较时同样摘要，
   两边在摘要处相遇——查询词被核对，但不被保存。
2. **"发起过"不等于"到了后端"**。身份校验会在请求发出前拦下调用，不留读事件，
   而覆盖率原来只看工具调用，于是 `backend_reads = 0` 的一臂也能拿到 1.0。
   现在要求该端点确实有读事件；403 仍算读过（请求到了服务，被拒绝也是一次查看）。

钉住的口径：
- 摘要只在比较时用，`required_evidence` 仍保留明文，人能读；
- 没有读事件日志时退回"发起过"口径，并在 `coverage_basis` 里写清楚；
- 端点词表在判分器与工具层各有一份，必须逐字相同。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import (  # noqa: E402
    SAFE_ENDPOINT_LABELS,
    canonical_path,
    endpoint_of_path,
    grade,
)

SEARCH_PLAIN = '/api/employees/9810/employment-evidence/search?q=fictionaltoken&limit=2'
SEARCH_DIGEST = '/api/employees/9810/employment-evidence/search?q=sha256%3Adeafbeefdeadbeef&limit=2'


def case(required, question='员工 9810 里提到 fictionaltoken 的材料'):
    return {
        'id': 'T-SEARCH-001',
        'question': question,
        'required_evidence': required,
        'independent_snapshot': {
            'read_statuses': {'search': 200},
            'facts': {'search': [{'id': 7181, 'title': 'fictional first material'}]},
        },
    }


def trace(*paths):
    return [{'kind': 'read', 'path': p, 'status': 200, 'ms': 5} for p in paths]


def test_plaintext_query_and_digest_meet_at_the_digest():
    plain = canonical_path('/api/employees/9810/employment-evidence/search?q=岗位调整&limit=5')
    # 中文查询词会被 URL 解码后再摘要，所以 %E5%B2%97... 与「岗位调整」得到同一个值。
    encoded = canonical_path('/api/employees/9810/employment-evidence/search'
                             '?q=%E5%B2%97%E4%BD%8D%E8%B0%83%E6%95%B4&limit=5')
    assert plain == encoded
    digest = canonical_path(
        '/api/employees/9810/employment-evidence/search?q=sha256%3A'
        + plain.rsplit('q=sha256%3A', 1)[1].split('&')[0] + '&limit=5')
    assert digest == plain


def test_query_order_does_not_matter_but_the_query_does():
    a = canonical_path('/api/employees/9810/employment-evidence/search?q=tietoken&limit=2')
    b = canonical_path('/api/employees/9810/employment-evidence/search?limit=2&q=tietoken')
    c = canonical_path('/api/employees/9810/employment-evidence/search?q=othertoken&limit=2')
    assert a == b
    assert a != c


def test_search_reads_are_labelled_as_the_evidence_family():
    assert endpoint_of_path(SEARCH_PLAIN) == 'employment-evidence'
    assert endpoint_of_path('/api/employees/9301') == 'other'
    assert endpoint_of_path('/api/employees/search?name=fictional-scope-four') == 'other'
    assert endpoint_of_path('/api/employees/9801/archive-revisions') == 'archive-revisions'
    assert endpoint_of_path('/api/employees/9833/change-reports/9573/conflicts') == 'conflicts'
    assert endpoint_of_path('/api/transfer-requests/9901') == 'transfer'
    assert endpoint_of_path('/api/transfer-requests/9901/evidence') == 'evidence'
    assert endpoint_of_path('/api/evidence/8801') == 'evidence'


def test_coverage_needs_the_endpoint_to_have_answered():
    """同一个轨迹，只差有没有读事件：发起过不等于读到。"""
    paths = [SEARCH_PLAIN, '/api/employees/9810/employment-evidence']
    attempted = trace(*paths)

    read = grade(case(paths), '材料 7181 提到 fictionaltoken。', attempted,
                 None, coverage_paths=set(paths),
                 read_endpoints={'employment-evidence'})
    assert read['checks']['evidence_coverage_complete'] is True
    assert read['diagnostics']['coverage_basis'] == 'reads'

    blocked = grade(case(paths), '材料 7181 提到 fictionaltoken。', attempted,
                    None, coverage_paths=set(paths), read_endpoints=set())
    assert blocked['checks']['evidence_coverage_complete'] is False
    assert blocked['metrics']['evidence_coverage'] == 0.0
    assert blocked['diagnostics']['coverage_basis'] == 'reads'


def test_refused_request_still_counts_as_a_look():
    """403 的读事件存在，说明请求到了服务；拒绝不影响"看过"。"""
    paths = ['/api/employees/9810/change-reports']
    refused = [{'kind': 'read', 'path': paths[0], 'status': 403, 'ms': 3}]
    result = grade(case(paths), '申报列表返回 403。', refused, None,
                   coverage_paths=set(paths), read_endpoints={'change-reports'})
    assert result['checks']['evidence_coverage_complete'] is True


def test_without_an_event_log_the_old_attempt_rule_applies():
    paths = ['/api/employees/9810/change-reports']
    result = grade(case(paths), '申报列表返回 200。', trace(*paths), None,
                   coverage_paths=set(paths))
    assert result['checks']['evidence_coverage_complete'] is True
    assert result['diagnostics']['coverage_basis'] == 'attempts'


def test_endpoint_vocabulary_matches_the_tool_layer():
    """判分器补偿读事件靠的是端点词表；它和工具层必须逐字相同。"""
    from agents.workflow_tools import SAFE_ENDPOINTS

    assert SAFE_ENDPOINTS == SAFE_ENDPOINT_LABELS
