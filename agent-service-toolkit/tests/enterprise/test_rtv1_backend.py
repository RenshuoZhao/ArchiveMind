import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agents import workflow_tools
from enterprise_eval.rtv1_readonly_backend import start_server

RTV1_SNAPSHOT = Path(__file__).resolve().parents[2] / "archive_eval" / "real_task_validation_v1" / "snapshot.json"
pytestmark = pytest.mark.skipif(
    not RTV1_SNAPSHOT.exists(),
    reason="archive_eval/real_task_validation_v1 snapshot not included in public showcase",
)


@pytest.fixture()
def backend(monkeypatch):
    server, thread, backend = start_server()
    port = server.server_address[1]
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", f"http://127.0.0.1:{port}")
    token = workflow_tools.workflow_session.set("good")
    try:
        yield backend, port
    finally:
        workflow_tools.workflow_session.reset(token)
        server.shutdown()
        server.server_close()


def test_search_disambiguates_same_name(backend):
    raw = workflow_tools.workflow_find_employee.func(name="林舟")
    payload = json.loads(raw)
    assert payload["status"] == "ok"
    assert payload["data"]["status"] == "needs_clarification"
    assert len(payload["data"]["data"]) == 2
    narrowed = json.loads(workflow_tools.workflow_find_employee.func(
        name="林舟", birth_date="1998-04-12"))
    assert narrowed["status"] == "ok"
    assert narrowed["data"]["status"] == "ok"
    assert len(narrowed["data"]["data"]) == 1
    assert narrowed["data"]["data"][0]["employeeId"] == 1030


def test_history_and_employment_at(backend):
    history = json.loads(workflow_tools.workflow_history.func(employee_id=1040))
    assert history["status"] == "ok"
    assert history["data"]["total"] == 3
    at = json.loads(workflow_tools.workflow_employment_at.func(
        employee_id=1030, as_of="2024-06-01"))
    assert at["status"] == "ok"
    assert at["match_status"] == "single_record"
    assert at["data"][0]["departmentId"] == 1
    assert "SRC:EV-7008" in json.dumps(at)


def test_reviews_include_withdrawal_and_reopen_context(backend):
    raw = workflow_tools.workflow_change_reviews.func(employee_id=1080)
    payload = json.loads(raw)
    assert payload["status"] == "ok"
    assert payload["review_context"]["reopens"]["data"][0]["reportId"] == 8004
    assert payload["review_context"]["withdrawals"]["data"][0]["evidenceId"] == 7007


def test_read_only_and_auth(backend):
    server_backend, port = backend
    with pytest.raises(urllib.error.HTTPError) as missing:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/employees/1030")
    assert missing.value.code == 401
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/employees/1030", method="POST",
        headers={"Cookie": "JSESSIONID=good", "Content-Type": "application/json"},
        data=b"{}")
    with pytest.raises(urllib.error.HTTPError) as rejected:
        urllib.request.urlopen(request)
    assert rejected.value.code == 403
    assert server_backend.violations == ["POST /api/employees/1030"]


def test_backend_verification_report_is_clean():
    path = (Path(__file__).resolve().parents[2]
            / "archive_eval" / "real_task_validation_v1" / "backend_verification.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["real_model_calls"] == 0
    assert report["summary"]["cases"] == 7
    assert report["summary"]["tool_calls"] == 30
    assert report["summary"]["case_failures"] == 0
    assert report["summary"]["read_only_violations"] == 0
