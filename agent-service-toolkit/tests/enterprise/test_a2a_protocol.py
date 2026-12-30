"""A2A protocol, roles, server and client — all offline, no port binding, no model."""
import json

import httpx
import pytest

from a2a import client as a2a_client
from a2a import protocol as p
from a2a.card import AgentCard, CardError, Skill, parse_card
from a2a.roles import ArchiveRole, ChangeRole, Outcome, ReaderError, summarise_history
from a2a.server import create_app
from a2a.store import TaskStore

SESSION = "abc123.session-token"

HISTORY = [
    {"id": 11, "employeeId": 1001, "departmentId": 1, "departmentName": "研发部",
     "validFrom": "2020-01-01", "validTo": "2023-01-01", "current": False},
    {"id": 12, "employeeId": 1001, "departmentId": 2, "departmentName": "产品部",
     "validFrom": "2023-01-01", "validTo": None, "current": True},
]
EVIDENCE = [{"id": 7, "employmentId": 11, "title": "劳动合同", "content": "研发部"}]
CONFLICTS = [
    {"reportId": 5, "employmentId": 12, "fieldName": "departmentId", "reportedValue": "3",
     "currentValue": "2", "evidenceCount": 0, "checkedAt": None,
     "signals": [{"code": "NO_EVIDENCE", "severity": "HIGH", "message": "无材料", "detail": None},
                 {"code": "VALUE_STALE", "severity": "MEDIUM", "message": "原值已变", "detail": None}]},
]


class FakeReader:
    """Records every business path so a test can assert the cost of one delegation."""

    def __init__(self, data=None, fail=None, business_role="HR"):
        self.data = data or {}
        self.fail = fail or {}
        self.business_role = business_role
        self.calls: list[str] = []

    async def get(self, path):
        self.calls.append(path)
        if path in self.fail:
            raise ReaderError(self.fail[path])
        if path == "/api/me":
            return {"username": "hr1", "role": self.business_role}
        if path in self.data:
            return self.data[path]
        raise ReaderError("NOT_FOUND")


def archive_data():
    return {"/api/employees/1001/employment-history": HISTORY,
            "/api/employees/1001/employment-evidence": EVIDENCE}


def build(tmp_path, role=None, data=None, fail=None, business_role="HR", name="tasks.sqlite3"):
    reader = FakeReader(data if data is not None else archive_data(), fail, business_role)
    app = create_app(role or ArchiveRole(), store=TaskStore(tmp_path / name),
                     url="http://127.0.0.1:8091", reader_factory=lambda _session: reader)
    return app, reader


async def rpc(app, payload, session=SESSION):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://peer") as http:
        headers = {"X-Archive-Session": session} if session else {}
        return await http.post("/", json=payload, headers=headers)


def send_body(text, message_id="msg-00000001", context_id=None, rpc_id="1"):
    message = {"role": "user", "messageId": message_id, "parts": [{"kind": "text", "text": text}]}
    if context_id:
        message["contextId"] = context_id
    return {"jsonrpc": "2.0", "id": rpc_id, "method": p.METHOD_SEND, "params": {"message": message}}


# --- envelope -----------------------------------------------------------------------------

def test_a_batch_request_is_refused_rather_than_half_executed():
    with pytest.raises(p.ProtocolError) as exc:
        p.parse_request([{"jsonrpc": "2.0", "id": 1, "method": p.METHOD_GET}])
    assert exc.value.code == p.INVALID_REQUEST


def test_a_missing_version_field_is_not_silently_accepted():
    with pytest.raises(p.ProtocolError) as exc:
        p.parse_request({"id": 1, "method": p.METHOD_GET, "params": {"id": "x"}})
    assert exc.value.code == p.INVALID_REQUEST


def test_an_unknown_method_is_method_not_found():
    with pytest.raises(p.ProtocolError) as exc:
        p.parse_request({"jsonrpc": "2.0", "id": 1, "method": "tasks/pushNotification/set"})
    assert exc.value.code == p.METHOD_NOT_FOUND


def test_params_must_be_an_object():
    with pytest.raises(p.ProtocolError) as exc:
        p.parse_request({"jsonrpc": "2.0", "id": 1, "method": p.METHOD_GET, "params": [1]})
    assert exc.value.code == p.INVALID_PARAMS


def test_an_oversize_body_is_refused_before_parsing():
    with pytest.raises(p.ProtocolError) as exc:
        p.decode(b"{" + b"a" * (p.MAX_BODY_BYTES + 1))
    assert exc.value.code == p.INVALID_REQUEST


def test_invalid_json_is_a_parse_error_not_an_internal_error():
    with pytest.raises(p.ProtocolError) as exc:
        p.decode(b"{not json")
    assert exc.value.code == p.PARSE_ERROR


def test_an_agent_role_message_cannot_be_delegated():
    with pytest.raises(p.ProtocolError) as exc:
        p.parse_message({"message": {"role": "agent", "messageId": "msg-00000001",
                                     "parts": [{"kind": "text", "text": "hi"}]}})
    assert exc.value.code == p.INVALID_PARAMS


def test_only_text_parts_are_accepted():
    with pytest.raises(p.ProtocolError):
        p.parse_message({"message": {"role": "user", "messageId": "msg-00000001",
                                     "parts": [{"kind": "file", "file": {}}]}})


def test_empty_and_oversize_text_are_refused():
    for text in ("", "x" * (p.MAX_TEXT_CHARS + 1)):
        with pytest.raises(p.ProtocolError):
            p.parse_message({"message": {"role": "user", "messageId": "msg-00000001",
                                         "parts": [{"kind": "text", "text": text}]}})


def test_a_message_id_must_be_well_formed_because_it_is_the_idempotency_key():
    with pytest.raises(p.ProtocolError):
        p.parse_message({"message": {"role": "user", "messageId": "short",
                                     "parts": [{"kind": "text", "text": "查询员工 1001"}]}})


def test_multiple_parts_are_joined_into_one_text():
    message = p.parse_message({"message": {"role": "user", "messageId": "msg-00000001", "parts": [
        {"kind": "text", "text": "查询"}, {"kind": "text", "text": "员工 1001"}]}})
    assert message.text == "查询\n员工 1001"


# --- card ---------------------------------------------------------------------------------

def valid_card():
    return {"name": "archive-query", "description": "只读档案查询", "url": "http://127.0.0.1:8091",
            "version": "0.1.0", "protocolVersion": p.PROTOCOL_VERSION,
            "capabilities": {"streaming": False},
            "skills": [{"id": "employment_history", "name": "任职历史", "description": "读取任职", "tags": ["employment"]}]}


def test_a_valid_card_is_accepted_and_unknown_keys_are_tolerated():
    payload = valid_card() | {"futureField": {"nested": True}}
    card = parse_card(payload)
    assert card.skill_ids == frozenset({"employment_history"})
    assert card.protocol_version == p.PROTOCOL_VERSION


def test_a_card_without_skills_is_not_a_capability_declaration():
    payload = valid_card() | {"skills": []}
    with pytest.raises(CardError) as exc:
        parse_card(payload)
    assert exc.value.code == "CARD_SKILLS_INVALID"


def test_a_skill_without_an_id_is_rejected():
    payload = valid_card() | {"skills": [{"name": "x", "description": "y"}]}
    with pytest.raises(CardError):
        parse_card(payload)


def test_duplicate_skill_ids_are_rejected():
    skill = {"id": "a", "name": "n", "description": "d"}
    with pytest.raises(CardError):
        parse_card(valid_card() | {"skills": [skill, skill]})


def test_a_non_boolean_capability_is_rejected():
    with pytest.raises(CardError) as exc:
        parse_card(valid_card() | {"capabilities": {"streaming": "yes"}})
    assert exc.value.code == "CARD_CAPABILITIES_INVALID"


def test_a_card_url_must_be_absolute_http():
    with pytest.raises(CardError):
        parse_card(valid_card() | {"url": "file:///etc/passwd"})


def test_the_served_card_declares_the_role_skills(tmp_path):
    app, _ = build(tmp_path)
    card = ArchiveRole().card("http://127.0.0.1:8091").as_dict()
    assert card["skills"][0]["id"] == "employment_history"
    assert app.title == "a2a-archive-query"


# --- store --------------------------------------------------------------------------------

def test_a_replayed_message_id_returns_the_original_task(tmp_path):
    store = TaskStore(tmp_path / "t.sqlite3")
    first = store.create(role="r", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    second = store.create(role="r", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    assert first["id"] == second["id"]
    assert len(store.recent("r")) == 1


def test_the_same_message_id_under_another_role_is_a_different_task(tmp_path):
    store = TaskStore(tmp_path / "t.sqlite3")
    a = store.create(role="r1", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    b = store.create(role="r2", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    assert a["id"] != b["id"]


def test_an_illegal_transition_does_not_write(tmp_path):
    store = TaskStore(tmp_path / "t.sqlite3")
    task = store.create(role="r", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    assert store.set_state(task["id"], "completed") is None
    assert store.get(task["id"])["state"] == "submitted"


def test_a_terminal_state_cannot_be_reopened(tmp_path):
    store = TaskStore(tmp_path / "t.sqlite3")
    task = store.create(role="r", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    store.set_state(task["id"], "canceled")
    assert store.set_state(task["id"], "working") is None
    assert store.get(task["id"])["state"] == "canceled"


def test_two_cancels_produce_one_winner(tmp_path):
    store = TaskStore(tmp_path / "t.sqlite3")
    task = store.create(role="r", message_id="msg-00000001", context_id="ctx-00000001", text="x")
    store.set_state(task["id"], "working")
    assert store.set_state(task["id"], "canceled") is not None
    assert store.set_state(task["id"], "canceled") is None


# --- server -------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_card_is_public_while_tasks_require_a_session(tmp_path):
    app, _ = build(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://peer") as http:
        card = await http.get("/.well-known/agent-card.json")
        anonymous = await http.post("/", json=send_body("查询员工 1001"))
    assert card.status_code == 200 and card.json()["name"] == "archive-query"
    assert anonymous.json()["error"]["code"] == p.UNAUTHENTICATED


@pytest.mark.asyncio
async def test_a_delegation_completes_and_returns_an_artifact(tmp_path):
    app, reader = build(tmp_path)
    body = (await rpc(app, send_body("查询员工 1001 的任职历史"))).json()
    assert body["result"]["status"]["state"] == "completed"
    assert "2 条任职记录" in body["result"]["artifacts"][0]["parts"][0]["text"]
    assert reader.calls == ["/api/me", "/api/employees/1001/employment-history",
                            "/api/employees/1001/employment-evidence"]


@pytest.mark.asyncio
async def test_replaying_a_delegation_does_not_read_the_backend_twice(tmp_path):
    app, reader = build(tmp_path)
    first = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    calls = len(reader.calls)
    second = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    assert second["id"] == first["id"]
    assert len(reader.calls) == calls


@pytest.mark.asyncio
async def test_a_missing_employee_id_is_rejected_not_guessed(tmp_path):
    app, reader = build(tmp_path)
    body = (await rpc(app, send_body("查一下张三的档案"))).json()["result"]
    assert body["status"]["state"] == "rejected"
    assert body["status"]["errorCode"] == "EMPLOYEE_ID_REQUIRED"
    assert reader.calls == ["/api/me"]


@pytest.mark.asyncio
async def test_two_employee_ids_in_one_delegation_are_ambiguous(tmp_path):
    app, _ = build(tmp_path)
    body = (await rpc(app, send_body("员工 1001 和员工 1002 都查"))).json()["result"]
    assert body["status"]["state"] == "rejected"
    assert body["status"]["errorCode"] == "EMPLOYEE_ID_AMBIGUOUS"


@pytest.mark.asyncio
async def test_a_business_role_that_may_not_read_is_rejected_before_any_employee_read(tmp_path):
    app, reader = build(tmp_path, business_role="EMPLOYEE")
    body = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    assert body["status"]["state"] == "rejected"
    assert body["status"]["errorCode"] == "ROLE_FORBIDDEN"
    assert reader.calls == ["/api/me"]


@pytest.mark.asyncio
async def test_an_unavailable_backend_fails_the_task_rather_than_rejecting_it(tmp_path):
    app, _ = build(tmp_path, fail={"/api/employees/1001/employment-history": "UNAVAILABLE"})
    body = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    assert body["status"]["state"] == "failed"
    assert body["status"]["errorCode"] == "BUSINESS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_a_refused_backend_read_is_reported_as_a_business_refusal(tmp_path):
    app, _ = build(tmp_path, fail={"/api/employees/1001/employment-history": "FORBIDDEN"})
    body = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    assert body["status"]["state"] == "rejected"
    assert body["status"]["errorCode"] == "BUSINESS_FORBIDDEN"


@pytest.mark.asyncio
async def test_an_unknown_task_id_is_task_not_found(tmp_path):
    app, _ = build(tmp_path)
    body = (await rpc(app, {"jsonrpc": "2.0", "id": 2, "method": p.METHOD_GET,
                            "params": {"id": "0" * 32}})).json()
    assert body["error"]["code"] == p.TASK_NOT_FOUND


@pytest.mark.asyncio
async def test_get_returns_the_stored_task_after_the_call_ended(tmp_path):
    app, _ = build(tmp_path)
    task = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    again = (await rpc(app, {"jsonrpc": "2.0", "id": 3, "method": p.METHOD_GET,
                             "params": {"id": task["id"]}})).json()["result"]
    assert again["status"]["state"] == "completed"


@pytest.mark.asyncio
async def test_cancelling_a_finished_task_is_refused(tmp_path):
    app, _ = build(tmp_path)
    task = (await rpc(app, send_body("查询员工 1001"))).json()["result"]
    body = (await rpc(app, {"jsonrpc": "2.0", "id": 4, "method": p.METHOD_CANCEL,
                            "params": {"id": task["id"]}})).json()
    assert body["error"]["code"] == p.TASK_NOT_CANCELABLE


@pytest.mark.asyncio
async def test_a_broken_jsonrpc_id_is_echoed_back_null_rather_than_guessed(tmp_path):
    app, _ = build(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://peer") as http:
        response = await http.post("/", content=b"{oops", headers={"X-Archive-Session": SESSION})
    body = response.json()
    assert response.status_code == 200 and body["error"]["code"] == p.PARSE_ERROR and body["id"] is None


@pytest.mark.asyncio
async def test_the_change_role_reports_signals_without_a_verdict(tmp_path):
    app, reader = build(tmp_path, role=ChangeRole(),
                        data={"/api/employees/1001/change-conflicts": CONFLICTS})
    body = (await rpc(app, send_body("核验员工 1001 的待核查变更"))).json()["result"]
    text = body["artifacts"][0]["parts"][0]["text"]
    assert body["status"]["state"] == "completed"
    assert "NO_EVIDENCE" in text and "不构成核查结论" in text
    assert reader.calls == ["/api/me", "/api/employees/1001/change-conflicts"]


# --- roles --------------------------------------------------------------------------------

def test_overlapping_intervals_are_reported_from_the_read_records_only():
    history = [{"id": 1, "validFrom": "2020-01-01", "validTo": "2022-01-01"},
               {"id": 2, "validFrom": "2021-01-01", "validTo": None}]
    summary = summarise_history(history, [])
    assert summary["overlapping_pairs"] == [[1, 2]]
    assert summary["open_ended_ids"] == [2]
    assert summary["records_without_evidence"] == [1, 2]


def test_a_rejected_outcome_carries_no_reads_because_nothing_was_read():
    assert Outcome("rejected", "x", {"reads": []}, "CODE").as_dict()["state"] == "rejected"


# --- client -------------------------------------------------------------------------------

def test_only_loopback_peers_are_accepted():
    assert a2a_client.loopback("http://127.0.0.1:8091/") == "http://127.0.0.1:8091"
    for bad in ("http://10.0.0.5:8091", "https://127.0.0.1:8091", "http://127.0.0.1:8091/agent",
                "http://user:pw@127.0.0.1:8091"):
        with pytest.raises(ValueError):
            a2a_client.loopback(bad)


@pytest.fixture
def patched_client(monkeypatch, tmp_path):
    app, reader = build(tmp_path)
    monkeypatch.setattr(a2a_client, "_client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), trust_env=False, follow_redirects=False, timeout=10))
    return reader


@pytest.mark.asyncio
async def test_discovery_then_delegation_over_the_real_client(patched_client):
    peer = await a2a_client.discover("http://127.0.0.1:8091")
    assert peer.supports("employment_history")
    task = await a2a_client.send(peer, "查询员工 1001 的任职历史", session=SESSION)
    assert a2a_client.state_of(task) == "completed"
    assert "2 条任职记录" in a2a_client.text_of(task)


@pytest.mark.asyncio
async def test_the_client_reports_a_protocol_refusal_as_a_code(monkeypatch, tmp_path):
    app, _ = build(tmp_path)
    monkeypatch.setattr(a2a_client, "_client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), trust_env=False, follow_redirects=False, timeout=10))
    peer = await a2a_client.discover("http://127.0.0.1:8091")
    with pytest.raises(a2a_client.A2AProtocolError) as exc:
        await a2a_client.get(peer, "0" * 32, session=SESSION)
    assert exc.value.code == p.TASK_NOT_FOUND


@pytest.mark.asyncio
async def test_an_unreachable_peer_is_unavailable_not_a_protocol_error(monkeypatch):
    def boom():
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(a2a_client, "_client", boom)
    with pytest.raises(a2a_client.A2AUnavailable):
        await a2a_client.discover("http://127.0.0.1:8099")


@pytest.mark.asyncio
async def test_an_incompatible_protocol_major_is_refused(monkeypatch):
    async def fake_get(self, url, headers=None):
        return httpx.Response(200, json=valid_card() | {"protocolVersion": "9.0.0"},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    with pytest.raises(a2a_client.A2AProtocolError) as exc:
        await a2a_client.discover("http://127.0.0.1:8091")
    assert exc.value.code == "UNSUPPORTED_PROTOCOL"


def test_the_served_card_round_trips_through_the_client_parser():
    card = AgentCard(name="n", description="d", url="http://127.0.0.1:1",
                     skills=(Skill("s", "n", "d"),))
    assert parse_card(json.loads(json.dumps(card.as_dict()))).skill_ids == frozenset({"s"})
