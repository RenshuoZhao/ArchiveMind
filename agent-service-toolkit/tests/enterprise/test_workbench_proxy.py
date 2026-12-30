from service.workbench import body_limit


def test_only_the_upload_path_gets_the_larger_body_cap():
    assert body_limit("material-tasks/upload") == 3_000_000
    assert body_limit("material-tasks") == 100_000


def test_the_cap_is_an_exact_path_match():
    # A prefix or traversal variant must not inherit the upload allowance.
    assert body_limit("material-tasks/upload/extra") == 100_000
    assert body_limit("material-tasks/upload/../employees") == 100_000
    assert body_limit("") == 100_000


def test_workbench_conversation_stream_emits_trace_tokens_and_done(monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
    from service import service
    from service.service import app

    async def fake_verify(_request):
        return ("sess-stream", "hr_user", "HR", 1001)

    class FakeGraph:
        async def astream(self, _input, _config, stream_mode=None):
            call_msg = AIMessage(
                content="",
                tool_calls=[{"id": "tc_1", "name": "workflow_employee", "args": {"employee_id": 1001}}],
            )
            yield ("updates", {"model": {"messages": [call_msg]}})
            tool_msg = ToolMessage(
                content=json.dumps({"status": "ok", "data": {"id": 1001, "name": "保密姓名"}}),
                tool_call_id="tc_1",
                name="workflow_employee",
            )
            yield ("updates", {"tools": {"messages": [tool_msg]}})
            yield ("messages", (AIMessageChunk(content="员工"), {"langgraph_node": "model"}))
            yield ("messages", (AIMessageChunk(content="档案正常。"), {"langgraph_node": "model"}))
            yield ("updates", {"model": {"messages": [AIMessage(content="员工档案正常。")]}})

    monkeypatch.setattr(service, "_verify_workflow_session", fake_verify)
    monkeypatch.setattr(service, "secure_workflow_graph", FakeGraph())
    monkeypatch.setenv("ARCHIVE_WORKFLOW_TRANSPORT", "direct")

    client = TestClient(app)
    with client.stream(
        "POST",
        "/workbench/agent/conversation-stream",
        json={"message": "查询员工编号 1001", "include_trace": True},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        raw = "".join(resp.iter_text())

    events = []
    for block in raw.strip().split("\n\n"):
        evt = "message"
        data = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                evt = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        events.append((evt, json.loads(data)))

    names = [e[0] for e in events]
    assert names == ["status", "trace", "trace", "token", "token", "done"]
    assert events[1][1]["type"] == "tool_call"
    assert events[1][1]["tool"] == "workflow_employee"
    assert events[1][1]["arguments"] == {"employee_id": 1001}
    assert events[2][1]["type"] == "tool_result"
    assert events[2][1]["status"] == "ok"
    assert "保密姓名" not in raw
    assert "".join(e[1]["content"] for e in events if e[0] == "token") == "员工档案正常。"
    assert events[-1][1]["answer"]["content"] == "员工档案正常。"
    assert events[-1][1]["clarification_pending"] is False

