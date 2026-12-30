"""Context compression must drop text, never facts, and never break tool pairing."""
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from enterprise_agents.context_engine import group_turns, recent_messages
from enterprise_agents.context_strategies import (
    STRATEGIES, build, extract_facts, render_facts, retrieve_trace)
from enterprise_agents.store import LedgerError
from enterprise_agents.token_counter import counter_name


def turn(question, tool, args, result, answer=None, call_id=None):
    call_id = call_id or f"call-{question}"
    group = [HumanMessage(content=question),
             AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": call_id}]),
             ToolMessage(content=json.dumps(result, ensure_ascii=False), tool_call_id=call_id,
                         name=tool)]
    if answer:
        group.append(AIMessage(content=answer))
    return group


def conversation():
    """Three early turns with a stale value, then the current one, then the question.

    Turn 1 reads department 1, turn 3 reads department 2. Anything that quotes turn 1
    after turn 3 is answering about the past as if it were the present.
    """
    messages = []
    messages += turn("查员工 1 当前部门", "get_employee", {"employee_id": 1},
                     {"id": 1, "departmentId": 1, "name": "张三"}, "当前在部门 1。")
    messages += turn("看他的任职历史", "get_history", {"employee_id": 1},
                     {"records": [{"id": 11}, {"id": 12}]}, "有 2 条任职记录。")
    messages += turn("再确认一次部门", "get_employee", {"employee_id": 1},
                     {"id": 1, "departmentId": 2, "name": "张三"}, "部门已变更为 2。")
    messages += turn("他的材料齐不齐", "get_evidence", {"employee_id": 1},
                     {"items": [{"id": 7}]}, "有 1 份材料。")
    messages += turn("那现在该给他开哪个部门的门禁？", "get_employee", {"employee_id": 1},
                     {"id": 1, "departmentId": 2, "name": "张三"})
    return messages


def test_all_four_strategies_produce_a_plan_with_a_closed_report():
    messages = conversation()
    for strategy in STRATEGIES:
        plan = build(strategy, "system", messages, 20000)
        assert plan.report["strategy"] == strategy
        assert plan.report["counter"] == counter_name()
        assert plan.report["provider_token_count"] is None
        assert plan.report["context_sha256"]
        assert plan.report["units_after"] > 0


def test_report_keeps_all_historical_keys_and_adds_the_live_counter():
    plan = build("summary_facts", "system", conversation(), 20000, query="部门")
    historical = {"strategy", "turns_total", "turns_kept", "turns_summarised",
                  "turns_omitted", "trace_fetches", "facts_kept", "facts_superseded",
                  "tool_pairs_kept", "units_before", "units_after", "max_units",
                  "over_budget", "compression_ratio", "counter", "provider_token_count",
                  "context_sha256"}
    assert historical <= set(plan.report)
    assert plan.report["counter"] == counter_name()
    assert plan.report["provider_token_count"] is None


def test_full_history_is_returned_unchanged_and_is_allowed_to_exceed_the_budget():
    messages = conversation()
    plan = build("full", "system", messages, 10)
    assert plan.messages == messages
    assert plan.context_text == ""
    # It overflows, and says so, instead of pretending to fit.
    assert plan.report["over_budget"] is True
    assert plan.report["turns_kept"] == plan.report["turns_total"]


def test_the_window_strategy_is_the_existing_sliding_window():
    messages = conversation()
    plan = build("window", "system", messages, 20000)
    assert plan.messages == recent_messages("system", messages, 20000)
    assert plan.context_text == ""


def test_every_strategy_keeps_tool_calls_and_replies_paired():
    messages = conversation()
    for strategy in STRATEGIES:
        plan = build(strategy, "system", messages, 20000, query="部门")
        # group_turns raises CONTEXT_PROTOCOL_INVALID on any orphan call or reply.
        groups = group_turns(plan.messages)
        calls = sum(len(m.tool_calls) for m in plan.messages if isinstance(m, AIMessage))
        replies = sum(1 for m in plan.messages if isinstance(m, ToolMessage))
        assert calls == replies == plan.report["tool_pairs_kept"], strategy
        assert sum(len(g) for g in groups) == len(plan.messages)


def test_a_summary_records_actions_and_never_values():
    messages = conversation()
    plan = build("summary_facts", "system", messages, 20000)
    summary = plan.context_text.split("[当前事实]")[0]
    assert "get_employee" in summary and "get_history" in summary
    # The tool names survive; the values do not. A value in the summary could not be
    # traced to a source and could not be invalidated by a later read.
    assert "departmentId" not in summary


def test_the_latest_read_supersedes_the_earlier_one_instead_of_both_surviving():
    messages = conversation()
    plan = build("summary_facts", "system", messages, 20000)
    facts = {f["path"]: f for f in plan.report["facts"]}
    assert facts["departmentId"]["value"] == "2"
    assert plan.report["facts_superseded"] >= 1
    superseded = [s for s in plan.report["superseded"] if s["path"] == "departmentId"]
    assert [s["value"] for s in superseded] == ["1"]
    # The stale value is disclosed as stale, not quietly quoted as current.
    assert "[已失效取值]" in plan.context_text
    assert "departmentId = 2" in plan.context_text


def test_every_fact_points_back_to_the_message_it_came_from():
    messages = conversation()
    groups = group_turns(messages)
    facts, _ = extract_facts(groups)
    flattened = [m for group in groups for m in group]
    for fact in facts:
        source = fact["source"]
        message = flattened[source["message"]]
        assert isinstance(message, ToolMessage)
        assert message.tool_call_id == source["call_id"]
        assert message.name == source["tool"]
        if fact["path"].endswith("[]"):
            # A list length is derived, not quoted, so check it against the real array.
            node = json.loads(message.content)
            for key in fact["path"][:-2].split("."):
                node = node[key]
            assert fact["value"] == str(len(node))
        else:
            assert fact["value"] in message.content


def test_a_list_is_summarised_by_length_rather_than_indexed():
    messages = conversation()
    facts = {f["path"]: f["value"] for f in extract_facts(group_turns(messages))[0]}
    assert facts["records[]"] == "2"
    assert not any(path.startswith("records[0]") for path in facts)


def test_trace_retrieval_brings_back_a_whole_turn_when_the_question_touches_it():
    messages = conversation()
    plan = build("summary_trace", "system", messages, 20000, query="材料")
    assert plan.report["trace_fetches"] == 1
    assert plan.report["trace_turns"] == [3]
    # The recovered turn arrives as real messages, not as a summary line.
    assert any(isinstance(m, ToolMessage) and m.name == "get_evidence" for m in plan.messages)
    assert "- 第4轮：" not in plan.context_text


def test_trace_retrieval_stays_quiet_when_nothing_matches():
    messages = conversation()
    plan = build("summary_trace", "system", messages, 20000, query="完全不相关的词")
    assert plan.report["trace_fetches"] == 0
    assert plan.report["turns_summarised"] == 4


def test_trace_retrieval_returns_whole_turns_only():
    messages = conversation()
    groups = group_turns(messages)
    fetched = retrieve_trace(groups, [0, 1, 2, 3], "部门")
    for turn_index in fetched:
        assert len(groups[turn_index]) >= 3


def test_a_summary_that_does_not_fit_is_refused_rather_than_truncated():
    messages = conversation()
    with pytest.raises(LedgerError) as error:
        build("summary_facts", "system" * 4000, messages, 400)
    assert error.value.code == "CONTEXT_BUDGET_EXCEEDED"


def test_an_unknown_strategy_is_refused():
    with pytest.raises(LedgerError) as error:
        build("magic", "system", conversation(), 20000)
    assert error.value.code == "CONTEXT_STRATEGY_UNKNOWN"


def test_an_orphan_tool_reply_is_rejected_before_any_compression():
    messages = [HumanMessage(content="问题"),
                ToolMessage(content="{}", tool_call_id="missing", name="get_employee")]
    with pytest.raises(LedgerError) as error:
        build("summary_facts", "system", messages, 20000)
    assert error.value.code == "CONTEXT_PROTOCOL_INVALID"


def test_the_rendered_facts_are_stable_and_ordered_by_last_read():
    messages = conversation()
    facts, superseded = extract_facts(group_turns(messages))
    rendered = render_facts(facts, superseded)
    assert rendered.splitlines()[0].startswith("[当前事实]")
    assert rendered.count("departmentId = 2") == 1
    assert render_facts(facts, superseded) == rendered


def _probe_graph(monkeypatch):
    """A graph whose model only records what it was sent."""
    from langchain_core.tools import tool

    from agents import archive_assistant

    @tool
    def probe() -> str:
        """Read a synthetic fixture value."""
        return json.dumps({"departmentId": 2, "name": "张三"}, ensure_ascii=False)

    class Recorder:
        def __init__(self):
            self.seen = []

        def bind_tools(self, tools):
            return self

        def bind(self, **options):
            return self

        async def ainvoke(self, messages, config):
            self.seen.append(messages)
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content="已根据本轮结果回答")
            return AIMessage(content="", tool_calls=[{"id": "probe-1", "name": "probe", "args": {}}])

    model = Recorder()
    monkeypatch.setattr(archive_assistant, "get_model", lambda _: model)
    return archive_assistant, model, probe


@pytest.mark.asyncio
async def test_the_runtime_keeps_the_window_unless_a_strategy_is_asked_for(monkeypatch):
    monkeypatch.delenv("ENTERPRISE_CONTEXT_STRATEGY", raising=False)
    module, model, probe = _probe_graph(monkeypatch)
    graph = module.build_archive_graph("system", [probe], verify_workflow=True)
    result = await graph.ainvoke({"messages": [HumanMessage(content="员工编号1查询")]})
    assert "context_report" not in result
    assert "[当前事实]" not in str(model.seen[0][0].content)


@pytest.mark.asyncio
async def test_a_requested_strategy_reaches_the_system_prompt_and_reports_itself(monkeypatch):
    monkeypatch.setenv("ENTERPRISE_CONTEXT_STRATEGY", "summary_facts")
    module, model, probe = _probe_graph(monkeypatch)
    graph = module.build_archive_graph("system", [probe], verify_workflow=True)
    result = await graph.ainvoke({"messages": [HumanMessage(content="员工编号1查询"),
                                               AIMessage(content="旧答"),
                                               HumanMessage(content="他的部门是哪个")]})
    report = result["context_report"]
    assert report["strategy"] == "summary_facts"
    assert report["counter"] == counter_name()
    # The compressed block rides in the system prompt, never in a synthetic user turn.
    assert "[当前事实]" in str(model.seen[0][0].content)
    assert all(not isinstance(m, HumanMessage) or "当前事实" not in str(m.content)
               for m in model.seen[0])


def _synonym_conversation():
    messages = []
    messages += turn("查员工 1030 当前部门", "workflow_employee", {"employee_id": 1030},
                     {"status": "ok", "departmentId": 2}, "该员工目前归属研发二部。")
    messages += turn("看那次凭证撤回记录", "workflow_evidence_withdrawals", {"employee_id": 1030},
                     {"status": "ok", "withdrawals": [{"id": 7007, "note": "公章模糊需重传"}]},
                     "2025年因公章模糊被撤回，需重传盖章页。")
    messages += turn("查一下他的过往职务迁移轨迹", "workflow_history", {"employee_id": 1030},
                     {"status": "ok", "records": [{"dept": 1}, {"dept": 2}]}, "共有两段调动履历。")
    messages += turn("最后确认一下当前在职状态", "workflow_employee", {"employee_id": 1030},
                     {"status": "ok", "active": True}, "目前正常在职。")
    return messages


def test_trace_retrieval_bm25_matches_and_filters_unrelated_turns():
    messages = _synonym_conversation()
    matched = build("summary_trace", "system", messages, 20000,
                    query="workflow_evidence_withdrawals", trace_retrieval="bm25")
    assert matched.report["trace_retrieval"] == "bm25"
    assert matched.report["trace_turns"] == [1]

    unrelated = build("summary_trace", "system", messages, 20000,
                      query="今天食堂几点开饭", trace_retrieval="bm25")
    assert unrelated.report["trace_fetches"] == 0
    assert unrelated.report["trace_turns"] == []


def test_trace_retrieval_hybrid_recovers_synonym_caches_vectors_and_gates_unrelated(tmp_path):
    from enterprise_agents.embeddings import VectorCache

    class StubEmbedder:
        identity = "stub-bge-v1"

        def __init__(self):
            self.doc_calls = 0
            self.query_calls = 0

        def embed(self, text, query=False):
            if query:
                self.query_calls += 1
                if "退回作废" in text or "打回" in text:
                    return [0.0, 1.0, 0.0]
                return [0.0, 0.0, 1.0]
            raise AssertionError("cache.documents() should batch via embed_many")

        def embed_many(self, texts):
            self.doc_calls += len(texts)
            vectors = []
            for text in texts:
                assert "departmentId" not in text and "7007" not in text
                if "撤回" in text:
                    vectors.append([0.0, 1.0, 0.0])
                else:
                    vectors.append([1.0, 0.0, 0.0])
            return vectors

    messages = _synonym_conversation()
    embedder = StubEmbedder()
    cache = VectorCache(tmp_path / "trace_vectors.sqlite3")

    assert build("summary_trace", "system", messages, 20000,
                 query="之前交的证明为什么被打回作废了？", trace_retrieval="lexical").report["trace_turns"] == []

    first = build("summary_trace", "system", messages, 20000,
                  query="之前交的证明为什么被打回作废了？",
                  trace_retrieval="hybrid", trace_embedder=embedder,
                  trace_cache=cache, trace_semantic_threshold=0.50)
    assert first.report["trace_retrieval"] == "hybrid"
    assert first.report["trace_turns"] == [1]
    assert embedder.doc_calls == 3

    second = build("summary_trace", "system", messages, 20000,
                   query="今天食堂几点开饭",
                   trace_retrieval="hybrid", trace_embedder=embedder,
                   trace_cache=cache, trace_semantic_threshold=0.50)
    assert second.report["trace_fetches"] == 0
    assert second.report["trace_turns"] == []
    # Unchanged earlier turns hit VectorCache on subsequent turns; only the new query embeds.
    assert embedder.doc_calls == 3
    assert embedder.query_calls == 2


def test_trace_retrieval_hybrid_degrades_gracefully_to_bm25_on_embedder_failure(monkeypatch):
    class BrokenEmbedder:
        identity = "broken"

        def embed(self, text, query=False):
            raise RuntimeError("embedding service down")

    monkeypatch.setenv("ENTERPRISE_TRACE_RETRIEVAL", "hybrid")
    messages = _synonym_conversation()
    plan = build("summary_trace", "system", messages, 20000,
                 query="workflow_evidence_withdrawals", trace_embedder=BrokenEmbedder())
    assert plan.report["trace_retrieval"] == "bm25_fallback"
    assert plan.report["trace_fallback_reason"] == "RuntimeError"
    assert plan.report["trace_turns"] == [1]

    with pytest.raises(ValueError, match="trace retrieval"):
        retrieve_trace(group_turns(messages), [0, 1, 2], "撤回", method="invalid_mode")
