"""Domain and graph integration with scripted model messages, not model quality tests."""
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agents import archive_assistant as module
from archive_domain import tools
from archive_domain.build_demo import build


@pytest.fixture
def archive_db(tmp_path, monkeypatch):
    path = tmp_path / "archive.db"
    build(path)
    monkeypatch.setattr(tools, "DEFAULT_DB", path)
    # Python default arguments were bound at definition time; direct wrappers use this env
    # through explicit injection below rather than mutating the original teaching database.
    monkeypatch.setattr(module.domain, "find_person", lambda name, birth_date=None: tools_find(name, birth_date, db_path=path))
    monkeypatch.setattr(module.domain, "query_events", lambda person_id, event_type=None, as_of=None: tools_events(person_id, event_type, as_of, db_path=path))
    return path


tools_find = tools.find_person
tools_events = tools.query_events


def test_temporal_boundary_and_identity(archive_db):
    assert tools_find("林舟", db_path=archive_db)["status"] == "needs_clarification"
    before = tools_events("P001", "employment", "2024-02-29", db_path=archive_db)
    after = tools_events("P001", "employment", "2024-03-01", db_path=archive_db)
    assert before["data"][0]["organization"] == "青石研究所"
    assert after["data"][0]["organization"] == "松林技术中心"
    assert tools_events("P005", "employment", "2026-10-28", db_path=archive_db)["status"] == "needs_verification"


@pytest.mark.asyncio
async def test_graph_runs_model_tool_model_loop(archive_db, monkeypatch):
    class ScriptedModel:
        def __init__(self):
            self.calls = 0
        def bind_tools(self, registered):
            assert {t.name for t in registered} == {"find_person", "query_events", "get_change_log", "get_evidence"}
            return self
        async def ainvoke(self, messages, config):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{"name":"find_person", "args":{"name":"林舟"}, "id":"t1", "type":"tool_call"}])
            assert isinstance(messages[-1], ToolMessage)
            assert json.loads(messages[-1].content)["status"] == "needs_clarification"
            return AIMessage(content="有同名人员，请提供出生日期。")
    model = ScriptedModel()
    monkeypatch.setattr(module, "get_model", lambda _: model)
    graph = module.build_archive_graph(module.RELIABLE_PROMPT)
    result = await graph.ainvoke({"messages":[HumanMessage(content="林舟在哪里工作？")]}, {"configurable":{}})
    assert model.calls == 2
    assert "出生日期" in result["messages"][-1].content
    assert any(isinstance(m, ToolMessage) for m in result["messages"])
