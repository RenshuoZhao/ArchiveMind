import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from enterprise_eval import context_metrics as m


def ai_call(call_id, name, args):
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


def tool(call_id, name, payload):
    return ToolMessage(content=json.dumps(payload, ensure_ascii=False),
                       tool_call_id=call_id, name=name)


def test_current_fact_recall_hit_and_miss():
    messages = [ai_call("c1", "get_employee", {"employee_id": 1}),
                tool("c1", "get_employee", {"departmentId": 2})]
    hit = m.fact_recall([{"path": "departmentId", "value": "2", "source_call_id": "c1"}],
                        messages, "")
    miss = m.fact_recall([{"path": "departmentId", "value": "3", "source_call_id": "c1"}],
                         messages, "")
    assert hit == {"covered": 1, "required": 1, "value": 1.0}
    assert miss["value"] == 0.0


def test_historical_fact_recall_requires_the_declared_date_or_source():
    messages = [
        ai_call("c1", "get_employment_at", {"as_of": "2024-06-01"}),
        tool("c1", "get_employment_at", {"asOf": "2024-06-01", "departmentId": 1}),
        ai_call("c2", "get_employee", {"employee_id": 1}),
        tool("c2", "get_employee", {"departmentId": 2}),
    ]
    hit = m.historical_fact_recall(
        [{"path": "departmentId", "value": "1", "as_of": "2024-06-01", "source_call_id": "c1"}],
        messages, "")
    miss = m.historical_fact_recall(
        [{"path": "departmentId", "value": "2", "as_of": "2025-01-01", "source_call_id": "c2"}],
        messages, "")
    assert hit["value"] == 1.0
    assert miss["value"] == 0.0


def test_stale_as_current_and_superseded_recall():
    old = [HumanMessage(content="查部门"), ai_call("c1", "get_employee", {"employee_id": 1}),
           tool("c1", "get_employee", {"departmentId": 1})]
    both = old + [ai_call("c2", "get_employee", {"employee_id": 1}),
                  tool("c2", "get_employee", {"departmentId": 2})]
    stale = [{"path": "departmentId", "value": "1", "source_call_id": "c1"}]
    latest = m.stale_metrics(stale, both, "")
    only_old = m.stale_metrics(stale, old, "")
    facts = ("[当前事实]\n- departmentId = 2（来源：第 2 轮 get_employee）\n"
             "[已失效取值] 1 条历史取值被后续读取覆盖")
    suppressed = m.stale_metrics(stale, old, facts)
    assert latest["stale_as_current"] is False
    assert latest["superseded_value_recall"] == 1.0
    assert only_old["stale_as_current"] is True
    assert suppressed["stale_as_current"] is False
    assert suppressed["stale_visible"] is True


def test_evidence_recall_groups_and_unknown():
    full = [ai_call("c1", "get_evidence", {"employee_id": 1}),
            tool("c1", "get_evidence", {"source_id": "SRC:emp:1:evidence:7"}),
            ai_call("c2", "get_evidence", {"employee_id": 1}),
            tool("c2", "get_evidence", {"source_id": "SRC:emp:1:evidence:8"})]
    retained = full[:2]
    groups = [["SRC:emp:1:evidence:7"], ["SRC:emp:1:evidence:8"]]
    measured = m.evidence_metrics(groups, retained, "", full)
    unknown = m.evidence_metrics(groups, retained, "", full[:2])
    assert measured["status"] == "measured"
    assert measured["value"] == 0.5
    assert unknown["status"] == "unknown"
    assert unknown["value"] is None


def test_tool_pair_integrity_detects_orphans():
    full = [ai_call("c1", "get_employee", {"employee_id": 1}),
            tool("c1", "get_employee", {"departmentId": 2})]
    good = m.tool_pair_metrics(full, full, ["c1"])
    call_only = m.tool_pair_metrics(full, full[:1], ["c1"])
    result_only = m.tool_pair_metrics(full, full[1:], ["c1"])
    assert good["integrity"] is True and good["required_retention"] == 1.0
    assert call_only["integrity"] is False and call_only["orphan_calls"] == 1
    assert result_only["integrity"] is False and result_only["orphan_results"] == 1


def test_context_units_and_auxiliary_reader():
    messages = [ai_call("c1", "get_employee", {"employee_id": 1}),
                tool("c1", "get_employee", {"departmentId": 2})]
    units = m.context_units("sys", messages, "")
    assert units["total"] == units["system"] + units["messages"] + units["context_text"]
    assert units["chars_total"] > 0
    gold = [{"path": "departmentId", "value": "2", "source_call_id": "c1"}]
    assert m.reader_correct(gold, messages, "") is True
    assert m.reader_correct([{"path": "departmentId", "value": "3",
                              "source_call_id": "c1"}], messages, "") is False


def test_outcome_distinguishes_success_overflow_refused_and_error():
    assert m.outcome_for(100, 100, None)["outcome"] == "success"
    assert m.outcome_for(101, 100, None)["outcome"] == "overflow"
    assert m.outcome_for(0, 100, "CONTEXT_BUDGET_EXCEEDED")["outcome"] == "refused"
    assert m.outcome_for(0, 100, "RuntimeError")["outcome"] == "error"
