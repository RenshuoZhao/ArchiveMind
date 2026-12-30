"""Real workflow graph + real tools + isolated backend + fake model.

No real API call. The graph is the current `build_workflow_graph`; only the model is fake.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.messages import AIMessage

from agents import archive_assistant
from enterprise_eval.agent_graph_harness import WorkflowAgentGraphRunner
from enterprise_eval.harness_loop import HarnessCase, grade
from enterprise_eval.model_harness import EmptyAnswerError, ModelMeta


class FakeChatModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.messages = []

    def bind_tools(self, tools):
        return self

    def bind(self, **kwargs):
        return self

    async def ainvoke(self, messages, config=None):
        self.messages.append(json.loads(json.dumps(
            [{"role": getattr(m, "type", ""), "content": getattr(m, "content", "")}
             for m in messages], ensure_ascii=False)))
        return self.responses.pop(0)


class Handler(BaseHTTPRequestHandler):
    saw_cookie = False

    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        if "JSESSIONID=good" not in cookie:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"code":"UNAUTHENTICATED"}')
            return
        Handler.saw_cookie = True
        if self.path.startswith("/api/employees/search"):
            body = {"status": "ok", "data": {"employeeId": 1, "name": "x"}}
        elif self.path == "/api/employees/1":
            body = {"status": "ok", "data": {"departmentName": "2"}}
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"code":"NOT_FOUND"}')
            return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def isolated_backend(monkeypatch):
    Handler.saw_cookie = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_WINDOW", "65536")
    monkeypatch.setenv("ENTERPRISE_CONTEXT_STRATEGY", "window")
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


CASE = HarnessCase(
    id="RR-GRAPH-01",
    split="dev",
    question="员工 1 在哪个部门？",
    facts={"department": "2"},
    required_tools=("get_employee",),
    must_include=("department=2",),
)
META = ModelMeta(provider="fake", model="fake-model", model_version=None,
                 model_version_source="manual", server_version_verified=False,
                 version_reproducible=False, billed_as="fake")


def graph_with(monkeypatch, responses):
    fake = FakeChatModel(responses)
    monkeypatch.setattr(archive_assistant, "get_model", lambda name: fake)
    return archive_assistant.build_workflow_graph(), fake


def with_session_responses():
    return [
        AIMessage(content="", tool_calls=[{"name": "workflow_find_employee",
                                           "args": {"name": "1"}, "id": "c1"}]),
        AIMessage(content="", tool_calls=[{"name": "workflow_employee",
                                           "args": {"employee_id": 1}, "id": "c2"}]),
        AIMessage(content="department=2"),
    ]


def test_real_graph_with_session_passes_grade(tmp_path, monkeypatch, isolated_backend):
    graph, fake = graph_with(monkeypatch, with_session_responses())
    runner = WorkflowAgentGraphRunner(graph, session="good", run_root=tmp_path / "runs",
                                      model_meta=META, isolated_backend=True)
    transcript, record = asyncio.run(runner.run(CASE))
    assert [call.tool for call in transcript.calls] == ["find_employee", "get_employee"]
    assert transcript.answer == "department=2"
    assert grade(CASE, transcript, {})["passed"] is True
    assert record["agent_graph_used"] is True
    assert record["scope"] == "agent_graph"
    assert record["session_context_used"] is True
    assert record["isolated_backend"] is True
    assert record["chain_verified_on_isolated_backend"] is True
    assert record["end_to_end_agent_eval"] is False
    assert Handler.saw_cookie is True
    # The model saw the graph's system prompt and the question, not case metadata.
    first_call = json.dumps(fake.messages[0], ensure_ascii=False)
    assert CASE.id not in first_call
    for key in ("facts", "must_include", "forbidden", "target_surface", "category", "provenance"):
        assert f'"{key}"' not in first_call


def test_real_graph_without_session_fails_permission(tmp_path, monkeypatch, isolated_backend):
    graph, _ = graph_with(monkeypatch, [
        AIMessage(content="", tool_calls=[{"name": "workflow_find_employee",
                                           "args": {"name": "1"}, "id": "c1"}]),
        AIMessage(content="无法查询"),
    ])
    runner = WorkflowAgentGraphRunner(graph, session=None, run_root=tmp_path / "runs",
                                      model_meta=META, isolated_backend=True)
    transcript, record = asyncio.run(runner.run(CASE))
    assert transcript.answer == "无法查询"
    assert grade(CASE, transcript, {})["passed"] is False
    assert record["session_context_used"] is False
    assert record["end_to_end_agent_eval"] is False
    assert Handler.saw_cookie is False


def test_real_graph_empty_answer_is_failed(tmp_path, monkeypatch, isolated_backend):
    graph, _ = graph_with(monkeypatch, [AIMessage(content="")])
    runner = WorkflowAgentGraphRunner(graph, session="good", run_root=tmp_path / "runs",
                                      model_meta=META, isolated_backend=True)
    with pytest.raises(EmptyAnswerError):
        asyncio.run(runner.run(CASE))
    records = list((tmp_path / "runs").glob("*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["status"] == "failed"
