import pytest

from enterprise_agents.agentic_rag import (Assessment, Budget, Plan, coverage_assess, model_plan, run,
                                           rule_plan)

DOC = lambda i, text: {"id": f"P{i}", "title": "制度", "content": text}


def retriever(table):
    calls = []

    def retrieve(query):
        calls.append(query)
        return table.get(query, [])
    retrieve.calls = calls
    return retrieve


def test_a_question_without_a_rule_term_does_not_retrieve():
    retrieve = retriever({})
    outcome = run("员工编号 1001 现在在哪个部门？", plan=rule_plan, retrieve=retrieve)
    assert outcome.stop_reason == "not_needed"
    assert outcome.sources == () and retrieve.calls == []
    assert outcome.steps[0].reason


def test_one_round_is_enough_when_the_source_covers_the_question():
    question = "调岗审批流程有哪些要求？"
    retrieve = retriever({question: [DOC(1, "调岗审批流程要求原部门与新部门共同确认，并保留审批依据。")]})
    outcome = run(question, plan=rule_plan, retrieve=retrieve, assess=coverage_assess)
    assert outcome.stop_reason == "sufficient"
    assert [s["id"] for s in outcome.sources] == ["P1"]
    assert outcome.steps[0].added_ids == ("P1",)


def test_a_second_round_uses_a_rewritten_query():
    table = {"调岗审批流程": [DOC(1, "无关内容：办公用品领用。")],
             "调岗 审批 要求": [DOC(2, "调岗审批要求原部门确认，并保留依据。")]}
    plans = iter([Plan(True, ("调岗审批流程",), "首轮"), Plan(True, ("调岗 审批 要求",), "改写")])
    retrieve = retriever(table)
    outcome = run("调岗审批流程有哪些要求？", plan=lambda q, seen: next(plans), retrieve=retrieve)
    assert outcome.stop_reason == "sufficient"
    assert [s["id"] for s in outcome.sources] == ["P1", "P2"]
    assert len(outcome.steps) == 2 and outcome.steps[1].queries == ("调岗 审批 要求",)


def test_the_same_query_is_never_retrieved_twice():
    retrieve = retriever({"调岗审批流程": [DOC(1, "无关内容")]})
    plans = iter([Plan(True, ("调岗审批流程",), "首轮"), Plan(True, ("调岗审批流程",), "重复")])
    outcome = run("调岗审批流程有哪些要求？", plan=lambda q, seen: next(plans), retrieve=retrieve)
    assert retrieve.calls == ["调岗审批流程"]
    assert outcome.stop_reason == "no_new_query"


def test_the_source_budget_caps_what_is_kept():
    question = "制度要求是什么？"
    retrieve = retriever({question: [DOC(i, "制度要求") for i in range(1, 8)]})
    outcome = run(question, plan=rule_plan, retrieve=retrieve,
                  assess=lambda q, s: Assessment(False, "继续"), budget=Budget(rounds=1, sources=3))
    assert len(outcome.sources) == 3
    assert outcome.stop_reason == "budget"


def test_the_round_budget_stops_an_unsatisfied_loop():
    plans = iter([Plan(True, (f"查询{i}",), f"第{i}轮") for i in range(1, 5)])
    retrieve = retriever({f"查询{i}": [DOC(i, f"制度要求 {i}")] for i in range(1, 5)})
    outcome = run("制度要求是什么？", plan=lambda q, seen: next(plans), retrieve=retrieve,
                  assess=lambda q, s: Assessment(False, "仍然不足"), budget=Budget(rounds=2, queries_per_round=1))
    assert outcome.stop_reason == "budget"
    assert len(outcome.steps) == 2
    assert retrieve.calls == ["查询1", "查询2"], "a fourth query exists but the budget stops the loop"


def test_a_broken_planner_is_reported_and_keeps_what_was_already_found():
    def broken(question, seen):
        raise RuntimeError("planner unavailable")

    outcome = run("调岗审批流程", plan=broken, retrieve=retriever({}),
                  seen=[DOC(9, "已确认来源")])
    assert outcome.stop_reason == "planner_failed"
    assert [s["id"] for s in outcome.sources] == ["P9"]


def test_a_failing_retriever_is_reported_rather_than_raised():
    def boom(query):
        raise TimeoutError("upstream")

    outcome = run("调岗审批流程", plan=rule_plan, retrieve=boom)
    assert outcome.stop_reason == "retrieval_failed"
    assert outcome.sources == ()


def test_a_planner_that_declines_the_second_round_stops_cleanly():
    plans = iter([Plan(True, ("调岗审批流程",), "首轮"), Plan(False, (), "已有足够背景")])
    outcome = run("调岗审批流程有哪些要求？", plan=lambda q, seen: next(plans),
                  retrieve=retriever({"调岗审批流程": [DOC(1, "无关")]}),
                  assess=lambda q, s: Assessment(False, "不足"))
    assert outcome.stop_reason == "planner_declined"
    assert len(outcome.steps) == 1


def test_rule_plan_only_retrieves_for_rule_like_questions():
    assert rule_plan("调岗审批流程是什么", ()) .needs_retrieval is True
    assert rule_plan("员工 1001 的部门", ()).needs_retrieval is False


def test_coverage_needs_at_least_two_shared_terms():
    source = [DOC(1, "调岗审批流程要求")]
    assert coverage_assess("调岗审批流程", source).sufficient is True
    assert coverage_assess("调岗 财务 报销", source).sufficient is False
    assert coverage_assess("调岗审批流程", []).sufficient is False


class StubModel:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer

        class Message:
            content = answer
        return Message()


def test_model_plan_parses_strict_json_only():
    model = StubModel('{"needs_retrieval": true, "queries": ["调岗审批流程"], "reason": "制度问题"}')
    plan = model_plan(model, "调岗审批流程是什么", ())
    assert plan == Plan(True, ("调岗审批流程",), "制度问题")
    assert "JSON" in model.prompts[0]


def test_model_plan_returns_none_for_unusable_output():
    assert model_plan(StubModel("我觉得需要查一下"), "问题", ()) is None
    assert model_plan(StubModel('{"needs_retrieval": "yes"}'), "问题", ()) is None
    assert model_plan(StubModel('{"needs_retrieval": true, "queries": []}'), "问题", ()) is None
    assert model_plan(StubModel(RuntimeError("offline")), "问题", ()) is None


def test_a_model_planner_can_drive_the_loop():
    model = StubModel('{"needs_retrieval": true, "queries": ["调岗审批流程"], "reason": "需要依据"}')
    outcome = run("调岗审批流程有哪些要求？", plan=lambda q, seen: model_plan(model, q, seen),
                  retrieve=retriever({"调岗审批流程": [DOC(1, "调岗审批流程要求共同确认")]}))
    assert outcome.stop_reason == "sufficient"


@pytest.mark.parametrize("field,value", [("rounds", 0), ("rounds", 5), ("queries_per_round", 0),
                                         ("queries_per_round", 4), ("sources", 0), ("sources", 11)])
def test_budget_rejects_out_of_range_values(field, value):
    with pytest.raises(ValueError):
        Budget(**{field: value})


def test_empty_question_is_rejected():
    with pytest.raises(ValueError):
        run("  ", plan=rule_plan, retrieve=retriever({}))
