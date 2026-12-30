import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
import pytest

from enterprise_agents.context_engine import ContextBudget, prepare_context, recent_messages
from enterprise_agents.engine import Engine
from enterprise_agents.procedures import retrieve_memories, spec
from enterprise_agents.store import Ledger, LedgerError
from enterprise_agents.telemetry import read_task_spans
from enterprise_agents.token_counter import counter_name
from test_enterprise import Business, Model, create


@pytest.fixture
def store(tmp_path):
    return Ledger(tmp_path / "ledger.sqlite3")


def test_context_window_retains_sources_metrics_and_recoverable_original():
    history = [{"id": i, "detail": "任职说明" * 100} for i in range(30)]
    payload = {"facts": {"history": history, "metrics": {"employment_records": 30}},
               "sources": [{"id": "POLICY", "content": "必须保留的制度原文"}], "procedural_recipes": []}
    selected, info = prepare_context("system", payload, ContextBudget(window=4000, output=200, repair=200))
    assert len(payload["facts"]["history"]) == 30
    assert selected["facts"]["history"][-1]["id"] == 29
    assert len(selected["facts"]["history"]) < 30
    assert selected["facts"]["metrics"]["employment_records"] == 30
    assert selected["sources"] == payload["sources"]
    assert info["omitted_history_records"] > 0 and info["provider_token_count"] is None
    assert info["counter"] == counter_name()
    assert "context_history_window" in selected["facts"]


def test_character_cap_triggers_independently_of_the_token_window():
    payload = {"facts": {}, "sources": [{"id": "P", "content": "a" * 24001}],
               "procedural_recipes": []}
    # Well inside the token window, but over the 24,000-character cap.
    with pytest.raises(LedgerError, match="CONTEXT_BUDGET_EXCEEDED"):
        prepare_context("system", payload,
                        ContextBudget(window=16384, output=200, repair=200, max_chars=24000))


def test_token_window_triggers_below_the_character_cap():
    payload = {"facts": {}, "sources": [{"id": "P", "content": "档案" * 100}],
               "procedural_recipes": []}
    selected, info = prepare_context(
        "system", payload, ContextBudget(window=1000, output=100, repair=100, max_chars=24000))
    assert selected["sources"] == payload["sources"]
    assert info["selected_units"] <= 1000

    # 4,000 characters stay under max_chars=24,000, but exceed the token window.
    payload["sources"][0]["content"] = "档案" * 2000
    with pytest.raises(LedgerError, match="CONTEXT_BUDGET_EXCEEDED"):
        prepare_context("system", payload,
                        ContextBudget(window=1000, output=100, repair=100, max_chars=24000))


def test_context_removes_optional_memory_before_evidence_and_rejects_required_overflow():
    payload = {"facts": {"employee": {"id": 1}}, "sources": [{"id": "P", "content": "原文"}],
               "procedural_recipes": ["经验" * 300, "经验" * 300]}
    # Token-scale budget: each recipe is roughly 600 tokens.
    selected, info = prepare_context("system", payload, ContextBudget(window=900, output=200, repair=200))
    assert info["removed_memories"] >= 1 and selected["sources"] == payload["sources"]

    payload["sources"][0]["content"] = "重要原文" * 5000
    with pytest.raises(LedgerError, match="CONTEXT_BUDGET_EXCEEDED"):
        prepare_context("system", payload, ContextBudget(window=900, output=200, repair=200))


def test_tool_window_preserves_parallel_call_pairs_and_current_turn():
    latest = [HumanMessage(content="当前问题"), AIMessage(content="", tool_calls=[
        {"id": "a", "name": "query", "args": {}}, {"id": "b", "name": "query", "args": {}}]),
        ToolMessage(content="结果A", tool_call_id="a"), ToolMessage(content="结果B", tool_call_id="b")]
    messages = [HumanMessage(content="old" * 10000), AIMessage(content="旧答"), *latest]
    assert recent_messages("system", messages, 5000) == latest
    assert len(messages) == 6
    with pytest.raises(LedgerError, match="PROTOCOL"):
        recent_messages("system", [HumanMessage(content="问题"), ToolMessage(content="孤立", tool_call_id="unknown")])
    with pytest.raises(LedgerError, match="PROTOCOL"):
        recent_messages("system", latest[:-1])
    with pytest.raises(LedgerError, match="BUDGET"):
        recent_messages("system", [HumanMessage(content="当前大问题" * 1000)], 500)


def test_raw_context_ownership_expiry_restart_and_lease_fencing(store):
    task = create(store)
    token = store.claim(task["id"], "hr", 0)
    snapshot = store.save_context(task["id"], token, {"source": "原文"}, {"selected": True})
    assert Ledger(store.path).contexts(task["id"], "hr", snapshot)["original"] == {"source": "原文"}
    with pytest.raises(LedgerError, match="TASK_NOT_FOUND"):
        store.contexts(task["id"], "other", snapshot)
    store.cancel(task["id"], "hr", 1)
    with pytest.raises(LedgerError, match="LEASE_LOST"):
        store.save_context(task["id"], token, {})
    with store.db() as db:
        db.execute("UPDATE context_snapshot SET expires=0")
    with pytest.raises(LedgerError, match="CONTEXT_NOT_FOUND"):
        store.contexts(task["id"], "hr", snapshot)


@pytest.mark.asyncio
async def test_memory_hash_revocation_expiry_business_and_owner_boundaries(store):
    row = create(store)
    result = await Engine(store, Model()).run(row["id"], "hr", "HR", 0, Business().get)
    for code in ("DISTINGUISH_TRANSFER_DEPARTMENTS", "FOLLOW_RULE_BLOCKERS"):
        store.remember(row["id"], "hr", result["version"], code)
    found = retrieve_memories(store.memories("hr", "access_handover"), "当前来源目标部门", "access_handover", limit=1)
    assert len(found) == 1 and found[0]["code"] == "DISTINGUISH_TRANSFER_DEPARTMENTS"
    assert store.memories("other", "access_handover") == []
    assert retrieve_memories(store.memories("hr", "access_handover"), "部门", "material_review") == []
    with pytest.raises(LedgerError, match="RECIPE_INVALID"):
        store.remember(row["id"], "hr", result["version"], "STATE_SAMPLE_LIMIT")
    store.revoke_memory("hr", "access_handover", "FOLLOW_RULE_BLOCKERS")
    assert len(store.memories("hr", "access_handover")) == 1
    with store.db() as db:
        db.execute("UPDATE procedural_memory SET recipe_sha256='old-version'")
    assert retrieve_memories(store.memories("hr", "access_handover"), "部门", "access_handover") == []
    store.remember(row["id"], "hr", result["version"], "DISTINGUISH_TRANSFER_DEPARTMENTS")
    with store.db() as db:
        db.execute("UPDATE procedural_memory SET expires=?", (time.time() - 1,))
    assert store.memories("hr", "access_handover") == []


@pytest.mark.asyncio
async def test_source_authorization_is_rechecked_before_memory_reuse(store):
    from enterprise_agents.contracts import TaskInput
    source = create(store, "material_review")
    backend = Business()
    ready = await Engine(store, Model()).run(source["id"], "hr", "HR", 0, backend.get)
    store.remember(source["id"], "hr", ready["version"])
    other = store.create("hr", TaskInput(business="material_review", request_key="memory-current-2",
        material_id="22222222-2222-4222-8222-222222222222"))
    async def now_get(path):
        if path == "/api/material-tasks/11111111-1111-4111-8111-111111111111":
            raise LedgerError("BUSINESS_ACCESS_REFUSED", 403)
        return await backend.get(path)
    result = await Engine(store, Model()).run(other["id"], "hr", "HR", 0, now_get)
    assert json.loads(result["result_json"])["metrics"]["memory_selection"] == []


@pytest.mark.asyncio
async def test_context_and_otel_are_used_in_real_graph_with_parented_model_span(store):
    row = create(store)
    result = await Engine(store, Model()).run(row["id"], "hr", "HR", 0, Business().get)
    metrics = json.loads(result["result_json"])["metrics"]
    snapshot = store.contexts(row["id"], "hr", metrics["context_snapshot_id"])
    assert snapshot["selected"]["payload"]["facts"]["transfer"]["status"] == "APPROVED"
    spans = read_task_spans(store, row["id"])
    assert {s["name"] for s in spans} == {"enterprise.run", "node.collect", "node.retrieve", "node.reason", "node.validate", "model.invoke"}
    assert {s["trace_id"] for s in spans} == {metrics["trace_id"]}
    model = next(s for s in spans if s["name"] == "model.invoke")
    reason = next(s for s in spans if s["name"] == "node.reason")
    assert model["parent_span_id"] == reason["span_id"] and model["attributes"]["input_tokens"] == 100


@pytest.mark.asyncio
async def test_failed_graph_preserves_context_but_telemetry_never_exports_exception_text(store):
    class Broken:
        async def ainvoke(self, messages, config):
            raise RuntimeError("secret-cookie-and-api-key")
    row = create(store)
    with pytest.raises(LedgerError, match="MODEL_UNAVAILABLE"):
        await Engine(store, Broken()).run(row["id"], "hr", "HR", 0, Business().get)
    assert store.contexts(row["id"], "hr")
    spans = read_task_spans(store, row["id"])
    assert len([s for s in spans if s["name"] == "model.invoke"]) == 2
    assert "secret-cookie" not in json.dumps(spans)
    assert next(s for s in spans if s["name"] == "enterprise.run")["status"] == "ERROR"


@pytest.mark.asyncio
async def test_context_budget_failure_records_original_before_any_model_call(store, monkeypatch):
    monkeypatch.setenv("ENTERPRISE_CONTEXT_WINDOW", "2100")
    model, row = Model(), create(store)
    with pytest.raises(LedgerError, match="CONTEXT_BUDGET_EXCEEDED"):
        await Engine(store, model).run(row["id"], "hr", "HR", 0, Business().get)
    assert model.calls == 0
    snapshots = store.contexts(row["id"], "hr")
    assert snapshots[0]["metadata"]["error_code"] == "CONTEXT_BUDGET_EXCEEDED"


def test_api_snapshots_and_traces_enforce_owner_and_live_roles(store, monkeypatch):
    import asyncio
    monkeypatch.setenv("USE_FAKE_MODEL", "true")
    monkeypatch.setenv("DEFAULT_MODEL", "fake")
    from service import enterprise
    backend = Business()
    row = create(store, "audit_analysis")
    ready = asyncio.run(Engine(store, Model()).run(row["id"], "hr", "ADMIN", 0, backend.get))
    snapshot_id = json.loads(ready["result_json"])["metrics"]["context_snapshot_id"]
    caller = {"owner": "hr", "role": "ADMIN"}
    async def identity(_):
        return caller["owner"], caller["role"], backend.get
    monkeypatch.setattr(enterprise, "identity", identity)
    monkeypatch.setattr(enterprise, "ledger", lambda: store)
    app = FastAPI()
    enterprise.mount_enterprise(app)
    paths = [f'/workbench/operations/tasks/{row["id"]}/contexts',
             f'/workbench/operations/tasks/{row["id"]}/contexts/{snapshot_id}',
             f'/workbench/operations/tasks/{row["id"]}/traces']
    with TestClient(app) as client:
        for path in paths:
            assert client.get(path).status_code == 200
        caller["owner"] = "other"
        for path in paths:
            assert client.get(path).status_code == 404
        caller.update(owner="hr", role="HR")
        backend.role = "HR"
        for path in paths:
            assert client.get(path).status_code == 403


@pytest.mark.asyncio
async def test_workflow_graph_applies_window_without_splitting_current_tool_turn(monkeypatch):
    monkeypatch.setenv("USE_FAKE_MODEL", "true")
    monkeypatch.setenv("DEFAULT_MODEL", "fake")
    from agents import archive_assistant
    from langchain_core.tools import tool
    @tool
    def probe() -> str:
        """Read a synthetic fixture value."""
        return "当前授权查询结果"
    class Query:
        def __init__(self):
            self.seen = []
            self.limits = []
        def bind_tools(self, tools):
            return self
        def bind(self, **options):
            self.limits.append(options)
            return self
        async def ainvoke(self, messages, config):
            self.seen.append(messages)
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content="已根据本轮结果回答")
            return AIMessage(content="", tool_calls=[{"id": "probe-1", "name": "probe", "args": {}}])
    model = Query()
    monkeypatch.setattr(archive_assistant, "get_model", lambda _: model)
    graph = archive_assistant.build_archive_graph("system", [probe], verify_workflow=True)
    result = await graph.ainvoke({"messages": [HumanMessage(content="过期旧轮次" * 10000),
        AIMessage(content="旧答"), HumanMessage(content="员工编号1查询")]})
    assert result["messages"][-1].content == "已根据本轮结果回答"
    assert len(model.seen) == 2 and all(x == {"max_tokens": 1800} for x in model.limits)
    assert all("过期旧轮次" not in str(m.content) for messages in model.seen for m in messages)
    assert isinstance(model.seen[-1][-1], ToolMessage)
    assert model.seen[-1][-2].tool_calls[0]["id"] == model.seen[-1][-1].tool_call_id
