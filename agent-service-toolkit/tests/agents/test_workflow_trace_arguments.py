"""轨迹里的 `arguments` 只留判分要用的标识，不留自由文本。

覆盖率是拿 `tool_calls[*].args` 反推“读了哪个端点”的（`run_adapter.TOOL_READS`）。
白名单少一个键，工具就映射不出路径，一次真实读取会被记成没读：
`workflow_report_conflicts` 少 `report_id`、`workflow_fact_versions_at` 少
`system_time`，BC-REV-001 与 BC-STF-001 都踩过（docs/148）。

口径：整数标识和模型自选的时点可以进轨迹，人名 / 检索词 / 生日一律不进。
"""
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402

from service.service import _safe_workflow_trace  # noqa: E402


def trace_for(name, args):
    call = AIMessage(content='', tool_calls=[{'name': name, 'args': args, 'id': 'call'}])
    reply = ToolMessage(content='{"status":"ok","data":[]}', tool_call_id='call')
    return _safe_workflow_trace([call, reply])


def test_report_id_survives_so_conflicts_can_be_mapped():
    trace = trace_for('workflow_report_conflicts', {'employee_id': 9301, 'report_id': 9232})
    assert trace[0]['arguments'] == {'employee_id': 9301, 'report_id': 9232}


def test_system_time_survives_so_fact_versions_at_can_be_mapped():
    trace = trace_for('workflow_fact_versions_at',
                      {'employee_id': 9611, 'system_time': '2026-03-01T09:00:00'})
    assert trace[0]['arguments']['system_time'] == '2026-03-01T09:00:00'


def test_free_text_never_enters_the_trace():
    trace = trace_for('workflow_search_evidence',
                      {'employee_id': 9401, 'query': '劳动合同', 'name': '林舟',
                       'birth_date': '1990-01-01', 'note': '业务原文'})
    # 检索词本身不进轨迹，只留摘要：少了它这条调用映射不出路径
    # （BC-EVD-009/010/011/012 的检索证据永远算没读），留着原文又违反隐私规则。
    assert trace[0]['arguments'] == {
        'employee_id': 9401,
        'query_sha256': 'sha256:' + hashlib.sha256('劳动合同'.encode('utf-8')).hexdigest()[:16]}
    assert '劳动合同' not in json.dumps(trace, ensure_ascii=False)
    assert '林舟' not in json.dumps(trace, ensure_ascii=False)
    assert '1990-01-01' not in json.dumps(trace, ensure_ascii=False)
    assert '业务原文' not in json.dumps(trace, ensure_ascii=False)


def test_the_query_digest_is_blank_insensitive_and_tool_scoped():
    padded = trace_for('workflow_search_evidence', {'employee_id': 9401, 'query': ' 岗位调整 '})
    plain = trace_for('workflow_search_evidence', {'employee_id': 9401, 'query': '岗位调整'})
    assert padded[0]['arguments']['query_sha256'] == plain[0]['arguments']['query_sha256']
    # 只有检索工具带摘要；别的工具即便带 query 也不进轨迹。
    other = trace_for('workflow_change_reports', {'employee_id': 9401, 'query': '岗位调整'})
    assert 'query_sha256' not in other[0]['arguments']


def test_a_bad_system_time_is_dropped_not_coerced():
    trace = trace_for('workflow_fact_versions_at', {'employee_id': 1, 'system_time': '昨天下午'})
    assert 'system_time' not in trace[0]['arguments']


def test_non_positive_ids_are_dropped():
    trace = trace_for('workflow_report_conflicts', {'employee_id': 0, 'report_id': -1})
    assert trace[0]['arguments'] == {}


def test_find_employee_keeps_only_length_and_digest():
    """身份解析的参数必须留痕，但不能留明文。

    2026-11-25 排查：模型把整句话当成姓名传给 `workflow_find_employee` 时，
    后端只会静默返回 not_found，轨迹里又连姓名都没有，事后无法区分
    「库里没有这个人」和「传进来的不是姓名」。这里固定折中口径：
    只留长度与摘要，2 字的姓名与 7 字的整句在轨迹上可区分。
    """
    trace = trace_for('workflow_find_employee', {'name': '纪川的员工档案'})
    args = trace[0]['arguments']
    assert args['name_len'] == 7
    assert args['name_sha256'] == 'sha256:' + hashlib.sha256(
        '纪川的员工档案'.encode('utf-8')).hexdigest()[:16]
    assert '纪川的员工档案' not in json.dumps(trace, ensure_ascii=False)


def test_find_employee_does_not_add_length_for_blank_name():
    trace = trace_for('workflow_find_employee', {'name': '   '})
    assert trace[0]['arguments'] == {}
