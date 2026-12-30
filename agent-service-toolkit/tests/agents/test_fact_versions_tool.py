"""`workflow_fact_versions` 与 `workflow_fact_versions_at` 是两个问题。

BC-STF-001 连着三次运行都选了 `_at`：它传一个自己编的系统时间，拿回空数组，
于是回答「事实版本读取成功、数据为空」——而真实版本表里有版本 1
（部门 fictional fault a）。根因不只是提示词含糊：**当时根本没有读
`/fact-versions` 的工具**，唯一读它的是 `workflow_applied_corrections`，而那个
工具会把版本裁到纠错链路里（`complete_history: false`）。

这里钉住：工具存在、读的是哪条路径、身份校验覆盖它、路径能映射成覆盖率。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from agents import archive_assistant as agent  # noqa: E402
from agents import workflow_tools as tools  # noqa: E402
from enterprise_eval.run_adapter import TOOL_READS, probe_call  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402


def test_tool_reads_the_version_history_endpoint(monkeypatch):
    seen = []
    monkeypatch.setattr(tools, '_get', lambda path, event_name=None: seen.append((path, event_name)) or '{}')
    tools.workflow_fact_versions.invoke({'employee_id': 9611})
    assert seen == [('/api/employees/9611/fact-versions', 'fact-versions')]


def test_tool_is_registered_and_identity_checked():
    assert tools.workflow_fact_versions in agent.WORKFLOW_TOOLS
    call = AIMessage(content='', tool_calls=[{'name': 'workflow_fact_versions',
                                              'args': {'employee_id': 9611}, 'id': 'c'}])
    # 题面没给编号时，这个工具和别的员工级工具一样被拦住。
    assert agent._unverified_workflow_calls({'messages': [HumanMessage(content='查一下事实版本'), call]})
    assert not agent._unverified_workflow_calls({'messages': [HumanMessage(content='员工编号9611'), call]})


def test_invalid_id_never_issues_a_request(monkeypatch):
    monkeypatch.setattr(tools, '_get', lambda *_a, **_k: pytest.fail('invalid id must not read'))
    assert json.loads(tools.workflow_fact_versions.invoke({'employee_id': 0}))['status'] == 'invalid_argument'


def test_reader_maps_to_a_coverage_path():
    assert TOOL_READS['workflow_fact_versions']({'employee_id': 9611}) == {
        '/api/employees/9611/fact-versions'}
    assert probe_call('/api/employees/9611/fact-versions') == {
        'name': 'workflow_fact_versions', 'args': {'employee_id': 9611}}


def test_trace_keeps_the_tool_name():
    from service.service import _safe_workflow_trace
    from langchain_core.messages import ToolMessage
    call = AIMessage(content='', tool_calls=[{'name': 'workflow_fact_versions',
                                              'args': {'employee_id': 9611}, 'id': 'c'}])
    trace = _safe_workflow_trace([call, ToolMessage(content='{"status":"ok","data":[]}', tool_call_id='c')])
    assert trace[0]['tool'] == 'workflow_fact_versions'


def test_prompt_separates_the_two_reads():
    from enterprise_agents.prompts import load_prompt
    text = ' '.join(load_prompt('archive_query').constraints)
    assert 'workflow_fact_versions（当前版本历史）' in text
    assert 'workflow_fact_versions_at' in text
    assert '不能代替版本历史' in text
