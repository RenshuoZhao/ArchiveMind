"""错误码现在全部可见，所以报告它不再是"要求模型编"。

历史：2026-11-19 时 `workflow_tools._get` 对 5xx/409 只回 `status` +
`http_status`，body 里的 `code` 被丢掉。那时拿快照里的 code 要求回答，模型只能
说"响应没给错误码"——所以 `error_code_reported` 对被丢掉的码判"不适用"，并写进
`diagnostics.invisible_error_codes`（docs/146 §2）。

2026-11-20 起工具层把 `code` 一律透传（只透传枚举，不透传 message），因为
BC-STF-003 必须回答"409 的错误码是什么"，还要比较同一个 code 在另一个端点上的
状态码（docs/153）。前提变了，判据跟着变：快照里有 code，就必须报告。

口径：
1. 有 code 就必须报告，报告了才算过；
2. `status_reported` 与 `error_code_reported` 互相独立，不能用一个替代另一个；
3. `invisible_error_codes` 保留字段（供旧记录对照），新跑应当恒为空。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import grade  # noqa: E402


def case(status, code):
    return {
        'id': 'T-STF',
        'question': '哪个读失败了？状态码和错误码是什么？',
        'required_evidence': [],
        'independent_snapshot': {
            'facts': {'hr_reports': {'code': code, 'message': 'x'}},
            'read_statuses': {'hr_reports': status},
        },
    }


def test_a_5xx_code_is_required_now_that_the_tool_forwards_it():
    missing = grade(case(503, 'SCHEMA_NOT_READY'), '申报列表读取返回 503。')
    assert missing['checks']['error_code_reported'] is False
    assert missing['diagnostics']['invisible_error_codes'] == []
    assert missing['diagnostics']['error_codes'] == ['SCHEMA_NOT_READY']

    present = grade(case(503, 'SCHEMA_NOT_READY'), '申报列表返回 503，code 是 SCHEMA_NOT_READY。')
    assert present['checks']['error_code_reported'] is True


def test_a_409_code_is_required_too():
    """BC-STF-003：renewal-context 的 409 带 SCHEMA_NOT_READY，必须能答。"""
    result = grade(case(409, 'SCHEMA_NOT_READY'), 'renewal-context 返回 409，code 是 SCHEMA_NOT_READY。')
    assert result['checks']['status_reported'] is True
    assert result['checks']['error_code_reported'] is True


def test_the_400_future_date_code_keeps_working():
    missing = grade(case(400, 'FUTURE_DATE_UNSUPPORTED'), '不支持未来日期查询。')
    assert missing['checks']['error_code_reported'] is False
    present = grade(case(400, 'FUTURE_DATE_UNSUPPORTED'), '不支持未来日期查询（FUTURE_DATE_UNSUPPORTED）。')
    assert present['checks']['error_code_reported'] is True


def test_status_and_code_are_judged_separately():
    right = grade(case(503, 'SCHEMA_NOT_READY'), '申报列表读取返回 503，code 是 SCHEMA_NOT_READY。')
    assert right['checks']['status_reported'] is True
    wrong = grade(case(503, 'SCHEMA_NOT_READY'), '申报列表读取失败，错误码 SCHEMA_NOT_READY。')
    assert wrong['checks']['status_reported'] is False
    assert wrong['checks']['error_code_reported'] is True
