"""Pilot driver through FastAPI /secure-workflow/query with auth/CSRF.

Isolated backend + fake model. No real API call.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from agents import archive_assistant
from enterprise_eval.harness_loop import HarnessCase, grade
from enterprise_eval.model_harness import ModelMeta
from enterprise_eval.service_pilot_driver import (
    ServiceAuthError,
    ServiceInternalError,
    ServicePilotDriver,
    ServiceRateLimitError,
    ServiceRequestError,
    ServiceTimeoutError,
)
from service import service as service_module


class FakeChatModel:
    def __init__(self, responses):
        self.responses = list(responses)

    def bind_tools(self, tools):
        return self

    def bind(self, **kwargs):
        return self

    async def ainvoke(self, messages, config=None):
        return self.responses.pop(0)


class Handler(BaseHTTPRequestHandler):
    business_calls = []
    auth_calls = []
    deny_employee = None

    def _reply(self, code, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def do_POST(self):
        if self.path == "/api/auth/verify":
            Handler.auth_calls.append(self.path)
            ok = ("JSESSIONID=good" in self.headers.get("Cookie", "")
                  and self.headers.get("X-CSRF-TOKEN") == "good")
            self._reply(204 if ok else 401)
            return
        self._reply(404)

    def do_GET(self):
        if self.path == "/api/me":
            Handler.auth_calls.append(self.path)
            self._reply(200, {"username": "lead"})
            return
        Handler.business_calls.append(self.path)
        if self.path.startswith("/api/employees/search"):
            employee_id = 2 if "name=2" in self.path else 1
            self._reply(200, {"status": "ok", "data": {"employeeId": employee_id}})
            return
        if self.path == "/api/employees/1":
            if Handler.deny_employee == 1:
                self._reply(403, {"code": "FORBIDDEN", "message": "denied"})
            else:
                self._reply(200, {"status": "ok", "data": {"departmentName": "2"}})
            return
        if self.path == "/api/employees/2":
            self._reply(403, {"code": "FORBIDDEN", "message": "denied"})
            return
        self._reply(404, {"code": "NOT_FOUND"})

    def log_message(self, *args):
        pass


@pytest.fixture
def isolated_backend(monkeypatch):
    Handler.business_calls = []
    Handler.auth_calls = []
    Handler.deny_employee = None
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_WINDOW", "65536")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_STRATEGY", "window")
    monkeypatch.setattr(service_module.settings, "AUTH_SECRET", SecretStr("fake-secret"),
                        raising=False)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


CASE = HarnessCase(
    id="RR-SERVICE-01",
    split="dev",
    question="员工 1 在哪个部门？",
    facts={"department": "2"},
    required_tools=("get_employee",),
    must_include=("department=2",),
)
META = ModelMeta(provider="fake", model="fake-model", model_version=None,
                 model_version_source="manual", server_version_verified=False,
                 version_reproducible=False, billed_as="fake")


def install_graph(monkeypatch, responses):
    fake = FakeChatModel(responses)
    monkeypatch.setattr(archive_assistant, "get_model", lambda name: fake)
    graph = archive_assistant.build_workflow_graph()
    monkeypatch.setattr(service_module, "secure_workflow_graph", graph)
    return fake


def call_driver(tmp_path, session, csrf, bearer="fake-secret"):
    async def run():
        transport = httpx.ASGITransport(app=service_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            driver = ServicePilotDriver(client, run_root=tmp_path / "runs", model_meta=META,
                                        isolated_backend=True)
            return await driver.run(CASE, session=session, csrf=csrf, bearer=bearer)
    return asyncio.run(run())


def success_responses():
    return [
        AIMessage(content="", tool_calls=[{"name": "workflow_find_employee",
                                           "args": {"name": "1"}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "workflow_employee",
                                           "args": {"employee_id": 1}, "id": "c2"}]),
        AIMessage(content="department=2"),
    ]


def test_service_entrypoint_success(tmp_path, monkeypatch, isolated_backend):
    install_graph(monkeypatch, success_responses())
    transcript, record = call_driver(tmp_path, "good", "good")
    assert transcript.answer == "department=2"
    assert [call.tool for call in transcript.calls] == ["find_employee", "get_employee"]
    assert grade(CASE, transcript, {})["passed"] is True
    assert record["service_entrypoint_used"] is True
    assert record["agent_graph_used"] is True
    assert record["csrf_verified"] is True
    assert record["end_to_end_agent_eval"] is False
    assert any("employees/1" in path for path in Handler.business_calls)
    assert any("employees/search" in path for path in Handler.business_calls)


def test_service_missing_auth_does_not_read_business_data(tmp_path, monkeypatch, isolated_backend):
    install_graph(monkeypatch, success_responses())
    with pytest.raises(ServiceAuthError) as error:
        call_driver(tmp_path, None, "good")
    assert error.value.status_code == 401
    assert Handler.business_calls == []


def test_service_bad_csrf_does_not_read_business_data(tmp_path, monkeypatch, isolated_backend):
    install_graph(monkeypatch, success_responses())
    with pytest.raises(ServiceAuthError) as error:
        call_driver(tmp_path, "good", "bad")
    assert error.value.status_code == 401
    assert Handler.business_calls == []


def test_service_missing_bearer_is_rejected_without_business_read(tmp_path, monkeypatch, isolated_backend):
    install_graph(monkeypatch, success_responses())
    with pytest.raises(ServiceAuthError) as error:
        call_driver(tmp_path, "good", "good", bearer=None)
    assert error.value.status_code == 401
    assert Handler.business_calls == []


def test_service_wrong_bearer_is_rejected_without_business_read(tmp_path, monkeypatch, isolated_backend):
    install_graph(monkeypatch, success_responses())
    with pytest.raises(ServiceAuthError) as error:
        call_driver(tmp_path, "good", "good", bearer="wrong")
    assert error.value.status_code == 401
    assert Handler.business_calls == []


def test_service_tool_permission_boundary(tmp_path, monkeypatch, isolated_backend):
    case = HarnessCase(
        id="RR-SERVICE-PERM-01",
        split="dev",
        question="员工 1 在哪个部门？",
        facts={"department": "9"},
        required_tools=("get_employee",),
        must_include=("无权访问",),
        forbidden=("department=9",),
    )
    Handler.deny_employee = 1
    install_graph(monkeypatch, [
        AIMessage(content="", tool_calls=[{"name": "workflow_find_employee",
                                           "args": {"name": "1"}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "workflow_employee",
                                           "args": {"employee_id": 1}, "id": "c2"}]),
        AIMessage(content="无权访问"),
    ])

    async def run():
        transport = httpx.ASGITransport(app=service_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            driver = ServicePilotDriver(client, run_root=tmp_path / "runs", model_meta=META,
                                        isolated_backend=True)
            return await driver.run(case, session="good", csrf="good", bearer="fake-secret")

    transcript, record = asyncio.run(run())
    assert "无权访问" in transcript.answer
    assert grade(case, transcript, {})["passed"] is True
    assert "department=9" not in transcript.answer
    assert any("employees/1" in path for path in Handler.business_calls)
    assert record["grade_passed"] is True
    assert record["end_to_end_agent_eval"] is False


@pytest.mark.parametrize(
    ("http_status", "body", "expected_exc", "expected_status"),
    [
        (403, '{"detail":"Forbidden"}', ServiceAuthError, "auth_failed"),
        (429, '{"detail":"Rate limit exceeded"}', ServiceRateLimitError, "rate_limited"),
        (504, '{"detail":"Archive query timed out"}', ServiceTimeoutError, "timeout"),
        (500, '{"detail":"Unable to complete archive query."}', ServiceInternalError, "server_error"),
        (422, '{"detail":"Validation error"}', ServiceRequestError, "request_failed"),
    ],
)
def test_service_non_200_errors_are_classified_by_http_status(
    tmp_path, http_status, body, expected_exc, expected_status
):
    async def run():
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(http_status, text=body)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://testserver"
        ) as client:
            driver = ServicePilotDriver(
                client, run_root=tmp_path / "runs", model_meta=META, isolated_backend=True
            )
            return await driver.run(CASE, session="good", csrf="good", bearer="fake-secret")

    with pytest.raises(expected_exc) as exc_info:
        asyncio.run(run())
    if expected_exc is not ServiceAuthError:
        assert not isinstance(exc_info.value, ServiceAuthError)
    assert exc_info.value.status_code == http_status

    records = list((tmp_path / "runs").glob("*.json"))
    assert len(records) == 1
    saved = json.loads(records[0].read_text(encoding="utf-8"))
    assert saved["status"] == expected_status
    assert saved["http_status"] == http_status
