"""Date-query interpretation retains backend results and never fabricates facts."""
import json

import pytest

from agents import workflow_tools
from agents.archive_assistant import _unverified_workflow_calls
from langchain_core.messages import AIMessage, HumanMessage


@pytest.mark.parametrize(
    ("records", "expected"),
    [([], "no_record"), ([{"id": 1}], "single_record"), ([{"id": 1}, {"id": 2}], "multiple_records")],
)
def test_date_query_classifies_all_matches(monkeypatch, records, expected):
    paths = []
    def get(path):
        paths.append(path)
        return json.dumps({"status": "ok", "data": records})
    monkeypatch.setattr(workflow_tools, "_get", get)
    result = json.loads(workflow_tools.workflow_employment_at.invoke({"employee_id": 7, "as_of": "2023-05-01"}))
    assert result["data"] == records
    assert result["match_count"] == len(records)
    assert result["match_status"] == expected
    assert paths == ["/api/employees/7/employment-at?date=2023-05-01"]
    if expected == "multiple_records":
        assert "人工核查" in result["interpretation"]


def test_backend_denial_does_not_become_missing_record(monkeypatch):
    monkeypatch.setattr(workflow_tools, "_get", lambda _: '{"status":"forbidden","http_status":403}')
    result = json.loads(workflow_tools.workflow_employment_at.invoke({"employee_id": 7, "as_of": "2023-05-01"}))
    assert result == {"status": "forbidden", "http_status": 403}


def test_date_query_still_requires_verified_identity():
    request = AIMessage(content="", tool_calls=[{"name": "workflow_employment_at", "args": {"employee_id": 7, "as_of": "2023-05-01"}, "id": "call-1", "type": "tool_call"}])
    assert _unverified_workflow_calls({"messages": [HumanMessage(content="查一下小林"), request]})


def test_change_reports_require_verified_identity_and_forward_denial(monkeypatch):
    request = AIMessage(content="", tool_calls=[{"name": "workflow_change_reports", "args": {"employee_id": 7}, "id": "call-2", "type": "tool_call"}])
    assert _unverified_workflow_calls({"messages": [HumanMessage(content="查一下小林的变更"), request]})
    monkeypatch.setattr(workflow_tools, "_get", lambda path: json.dumps({"status": "forbidden", "path": path}))
    result = json.loads(workflow_tools.workflow_change_reports.invoke({"employee_id": 7}))
    assert result == {"status": "forbidden", "path": "/api/employees/7/change-reports"}


def test_change_reviews_require_identity_and_propagate_forbidden(monkeypatch):
    request = AIMessage(content="", tool_calls=[{"name": "workflow_change_reviews", "args": {"employee_id": 7}, "id": "call-3", "type": "tool_call"}])
    assert _unverified_workflow_calls({"messages": [HumanMessage(content="查小林核查结论"), request]})
    monkeypatch.setattr(workflow_tools, "_get", lambda _: '{"status":"forbidden","http_status":403}')
    assert json.loads(workflow_tools.workflow_change_reviews.invoke({"employee_id": 7}))["status"] == "forbidden"


def test_change_followups_require_verified_identity_and_preserve_denial(monkeypatch):
    request = AIMessage(content="", tool_calls=[{"name": "workflow_change_followups", "args": {"employee_id": 7}, "id": "call-4", "type": "tool_call"}])
    assert _unverified_workflow_calls({"messages": [HumanMessage(content="查小林后续核查"), request]})
    paths = []
    def get(path):
        paths.append(path)
        return '{"status":"forbidden","http_status":403}'
    monkeypatch.setattr(workflow_tools, '_get', get)
    assert json.loads(workflow_tools.workflow_change_followups.invoke({'employee_id': 7}))['status'] == 'forbidden'
    assert paths == ['/api/employees/7/change-followups']
    assert json.loads(workflow_tools.workflow_change_followups.invoke({'employee_id': 0}))['status'] == 'invalid_argument'


def test_archive_prompt_describes_followup_as_claim_not_fact():
    from enterprise_agents.prompts import load_prompt
    prompt = load_prompt('archive_query')
    # 2.6.6 named the eight read-only tools added in docs/130; 2.6.7 added the
    # rule that a "why did the base version fail" question must also read
    # workflow_history (docs/149); 2.6.8 separated workflow_fact_versions from
    # workflow_fact_versions_at (docs/150); 2.6.9 adds workflow_renewal_context
    # and the "read the code, never derive a status from it" rule (docs/153).
    # The version stays pinned so a silent prompt edit cannot pass unnoticed:
    # every case is attributed against it.
    assert prompt.version == '2.6.9'
    rendered = prompt.render()
    assert 'blocked_by_reopen' in rendered and 'unknown' in rendered
    assert 'workflow_evidence_withdrawals' in rendered and 'workflow_review_reopens' in rendered
    assert 'workflow_change_followups' in rendered
    assert '后续申报不等于已变更事实' in rendered
    assert 'report_id' in rendered and '先仅用workflow_applied_corrections' in rendered
    # The two time axes must stay explicitly separated, or an agent can answer a
    # system-time question with a business-date tool and look "wrong" for the
    # wrong reason.
    assert 'workflow_fact_versions_at' in rendered and '不是业务日期轴' in rendered
    for name in ('workflow_departments', 'workflow_employees', 'workflow_transfers',
                 'workflow_transfer', 'workflow_evidence', 'workflow_change_conflicts',
                 'workflow_report_conflicts'):
        assert name in rendered, name


def test_future_date_400_also_passes_the_status_through(monkeypatch):
    """400 特例分支此前漏了 `http_status`，agent 只能看到 `invalid_argument`。

    BC-EMP-018 问「查不到是因为没任职还是系统不支持」，正确答案必须能说出
    400 + FUTURE_DATE_UNSUPPORTED。其他分支（401/403/404/5xx）都写了
    `body["http_status"] = exc.code`，唯独这个特例没写，于是 `status_reported`
    要求答案出现「400」时，这道题在任何回答下都不可能通过。
    """
    import io
    import urllib.error

    body = {"code": "FUTURE_DATE_UNSUPPORTED", "message": "本系统暂不支持未来日期查询。"}

    class _Opener:
        def open(self, *args, **kwargs):
            raise urllib.error.HTTPError(
                "http://127.0.0.1/api/employees/7/employment-at?date=2099-12-31",
                400, "Bad Request", {}, io.BytesIO(json.dumps(body).encode()))

    monkeypatch.setattr(workflow_tools, "build_opener", lambda *a, **k: _Opener())
    monkeypatch.setattr(workflow_tools, "workflow_base_url", lambda: "http://127.0.0.1:8080")
    token = workflow_tools.workflow_session.set("test-session")
    try:
        payload = json.loads(workflow_tools._get(
            "/api/employees/7/employment-at?date=2099-12-31", "employment-at"))
    finally:
        workflow_tools.workflow_session.reset(token)

    assert payload["status"] == "invalid_argument", payload
    assert payload["code"] == "FUTURE_DATE_UNSUPPORTED", payload
    assert payload["http_status"] == 400, payload
