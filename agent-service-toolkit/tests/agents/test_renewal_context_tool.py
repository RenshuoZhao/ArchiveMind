"""BC-STF-003 问了 renewal-context 的状态码和错误码，而这两样都拿不到。

两处缺口，缺一不可：

1. **没有读端**：`/change-reports/{id}/renewal-context` 只有前端 `workbench.js`
   调，Agent 的 23 个工具里没有它，所以题目要求的证据在覆盖率里永远算"没读"。
2. **错误码被丢了**：`_get` 对 4xx/5xx 只回 `status` + `http_status`，body 里的
   `code`（如 `SCHEMA_NOT_READY`）被扔掉。这题要比较"同一个 code 在另一个端点
   上是不是同一个状态码"，拿不到 code 就无从比较。

这里钉住：工具存在、读的是哪条路径、身份校验覆盖它、错误码透传但 message 不透传。
"""
import io
import json
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from agents import archive_assistant as agent  # noqa: E402
from agents import workflow_tools as tools  # noqa: E402
from enterprise_eval.run_adapter import paths_from_call  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402


def test_tool_reads_the_renewal_context_endpoint(monkeypatch):
    seen = []
    monkeypatch.setattr(tools, '_get', lambda path, event_name=None: seen.append((path, event_name)) or '{}')
    tools.workflow_renewal_context.invoke({'employee_id': 9613, 'report_id': 9275})
    assert seen == [('/api/employees/9613/change-reports/9275/renewal-context', 'renewal-context')]


def test_tool_is_registered_identity_checked_and_covered(monkeypatch):
    assert tools.workflow_renewal_context in agent.WORKFLOW_TOOLS
    call = AIMessage(content='', tool_calls=[{'name': 'workflow_renewal_context',
                                              'args': {'employee_id': 9613, 'report_id': 9275},
                                              'id': 'c'}])
    assert agent._unverified_workflow_calls({'messages': [HumanMessage(content='查一下这条申报'), call]})
    assert not agent._unverified_workflow_calls({'messages': [HumanMessage(content='员工编号9613'), call]})
    # 覆盖率要把这次调用映射成题目要求的路径，否则读了也算没读。
    assert paths_from_call({'name': 'workflow_renewal_context',
                            'args': {'employee_id': 9613, 'report_id': 9275}}) == {
        '/api/employees/9613/change-reports/9275/renewal-context'}


def test_invalid_ids_never_issue_a_request(monkeypatch):
    monkeypatch.setattr(tools, '_get', lambda *_a, **_k: pytest.fail('invalid id must not read'))
    for args in ({'employee_id': 0, 'report_id': 9275}, {'employee_id': 9613, 'report_id': 0}):
        assert json.loads(tools.workflow_renewal_context.invoke(args))['status'] == 'invalid_argument'


def http_error(status, body):
    return HTTPError('http://127.0.0.1/x', status, 'err', {}, io.BytesIO(body.encode('utf-8')))


def test_error_code_and_message_are_both_forwarded(monkeypatch):
    """2026-11-23 契约：http_status、code 与 message 同时保留，状态码不变。"""
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:8081')

    class Opener:
        def open(self, request, timeout):
            raise http_error(409, json.dumps({'code': 'SCHEMA_NOT_READY',
                                              'message': '关联材料迁移尚未完成，请联系管理员核对。'}))

    monkeypatch.setattr(tools, 'build_opener', lambda *args: Opener())
    session = tools.workflow_session.set('s')
    try:
        payload = json.loads(tools._get('/api/employees/9613/change-reports/9275/renewal-context'))
    finally:
        tools.workflow_session.reset(session)
    assert payload == {'status': 'upstream_error', 'http_status': 409,
                       'code': 'SCHEMA_NOT_READY',
                       'message': '关联材料迁移尚未完成，请联系管理员核对。'}
    assert '迁移' in json.dumps(payload, ensure_ascii=False)


def test_a_non_enum_code_is_not_forwarded(monkeypatch):
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:8081')

    class Opener:
        def open(self, request, timeout):
            raise http_error(503, json.dumps({'code': '关联材料迁移尚未完成'}))

    monkeypatch.setattr(tools, 'build_opener', lambda *args: Opener())
    session = tools.workflow_session.set('s')
    try:
        payload = json.loads(tools._get('/api/employees/9611/change-reports'))
    finally:
        tools.workflow_session.reset(session)
    assert payload == {'status': 'upstream_error', 'http_status': 503}
