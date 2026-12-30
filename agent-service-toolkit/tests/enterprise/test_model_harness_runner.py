"""Fake-model tests for the model harness runner and whitelist projections.

No API calls. The fake client only returns scripted responses.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from enterprise_eval.budget import BudgetExceeded, BudgetTracker, PriceTable, Usage
from enterprise_eval.case_projection import (agent_input, assert_safe, find_metadata_leaks,
                                             proposer_input)
from enterprise_eval.harness_loop import HarnessCase, Workspace
from enterprise_eval.model_harness import (EmptyAnswerError, FakeModelClient, FakeToolExecutor,
                                           IndependentToolLoopRunner, ModelMeta, ModelResponse,
                                           ToolCallRequest, ToolValidationError,
                                           WorkflowToolExecutor)

GET_EMPLOYEE_SPEC = {"type": "function", "function": {
    "name": "get_employee",
    "description": "Read an employee.",
    "parameters": {"type": "object",
                   "properties": {"employee_id": {"type": "integer"},
                                  "as_of": {"type": "string"}},
                   "required": ["employee_id"]},
}}

BASELINE = Workspace(
    prompt="你是人事档案助手。只依据读取到的数据回答，不猜测。",
    tool_description="get_employee(employee_id) 读取员工基本信息。get_evidence(employee_id) 读取材料。",
    context_policy="window",
    retrieval_topk=3,
)
CASE = HarnessCase(
    id="RR-DEV-TEST-01",
    split="dev",
    question="该员工在哪个部门？",
    facts={"department": "2", "effective": "2024-03-01"},
    must_include=("department=2",),
    forbidden=("department=9",),
)
META = ModelMeta(provider="fake", model="fake-model", model_version=None,
                 model_version_source="manual", server_version_verified=False,
                 version_reproducible=False, billed_as="fake")


def budget(cap=100.0) -> BudgetTracker:
    table = PriceTable(
        off_peak={"cache_hit_input": 0.003, "cache_miss_input": 0.15, "output": 0.60},
        peak={"cache_hit_input": 0.006, "cache_miss_input": 0.30, "output": 1.20},
        fx_rate_cny_per_usd=7.2, pricing_sha256="fake-pricing",
    )
    return BudgetTracker(cap_cny=cap, price_table=table)


def responses() -> list[ModelResponse]:
    return [
        ModelResponse(content="", tool_calls=(ToolCallRequest(
            name="get_employee", arguments={"employee_id": 1}, id="call-1"),),
            usage=Usage(input_tokens=100, output_tokens=10, total_tokens=110)),
        ModelResponse(content="department=2", usage=Usage(input_tokens=120, output_tokens=5,
                                                          total_tokens=125)),
    ]


def test_agent_projection_is_question_only():
    assert agent_input(CASE) == {"question": CASE.question}
    assert find_metadata_leaks(agent_input(CASE), CASE) == []
    payload = {"must_include": ["department=2"], "question": CASE.question}
    assert "key:must_include" in find_metadata_leaks(payload, CASE)
    with pytest.raises(ValueError):
        assert_safe(payload, CASE)


def test_proposer_projection_excludes_case_metadata():
    payload = proposer_input(CASE, failure_code="CONTEXT_FACT_MISSING",
                             failure_detail="department", allowed_surfaces=("context",))
    assert set(payload) == {"question", "failure_code", "failure_detail", "allowed_surfaces"}
    assert find_metadata_leaks(payload, CASE) == []
    assert CASE.id not in json.dumps(payload, ensure_ascii=False)


def test_fake_model_runner_writes_transcript_and_record(tmp_path):
    client = FakeModelClient(responses())
    tools = FakeToolExecutor([GET_EMPLOYEE_SPEC],
                             {"get_employee": lambda args: "department=2"})
    runner = IndependentToolLoopRunner(client=client, tools=tools, budget=budget(),
                                       run_root=tmp_path / "runs", model_meta=META)
    transcript, record = runner.run(CASE, BASELINE)
    assert transcript.answer == "department=2"
    assert [call.tool for call in transcript.calls] == ["get_employee"]
    assert record["case_id"] == CASE.id
    assert record["scope"] == "independent_tool_loop"
    assert record["agent_graph_used"] is False
    assert record["end_to_end_agent_eval"] is False
    assert record["tool_calls"] == 1
    assert record["usage"]["input_tokens"] == 220
    assert record["estimated_cost_cny"] > 0
    assert (tmp_path / "runs").exists()
    assert json.loads(open(record["record_path"], encoding="utf-8").read())["case_id"] == CASE.id
    # The Agent sees the question, not case ID / grading metadata.
    prompt_blob = json.dumps(client.messages, ensure_ascii=False)
    assert CASE.id not in prompt_blob
    for key in ("facts", "must_include", "forbidden", "target_surface", "category",
                "provenance", "cluster_id", "split", "required_tools"):
        assert f'"{key}"' not in prompt_blob
    assert "department=9" not in prompt_blob


def test_budget_stops_before_the_first_call(tmp_path):
    client = FakeModelClient(responses())
    tools = FakeToolExecutor([GET_EMPLOYEE_SPEC],
                             {"get_employee": lambda args: "department=2"})
    runner = IndependentToolLoopRunner(client=client, tools=tools, budget=budget(cap=1e-9),
                                       run_root=tmp_path / "runs", model_meta=META)
    with pytest.raises(BudgetExceeded):
        runner.run(CASE, BASELINE)
    assert client.calls == []
    records = list((tmp_path / "runs").glob("*.json"))
    assert len(records) == 1
    record = json.loads(records[0].read_text(encoding="utf-8"))
    assert record["status"] == "aborted"
    assert record["notes"] == "budget_exceeded"


def test_empty_answer_is_failed_not_completed(tmp_path):
    client = FakeModelClient([ModelResponse(content="", usage=Usage(input_tokens=10,
                                                                   output_tokens=0,
                                                                   total_tokens=10))])
    tools = FakeToolExecutor([GET_EMPLOYEE_SPEC], {"get_employee": lambda args: "x"})
    runner = IndependentToolLoopRunner(client=client, tools=tools, budget=budget(),
                                       run_root=tmp_path / "runs", model_meta=META)
    with pytest.raises(EmptyAnswerError):
        runner.run(CASE, BASELINE)
    record = json.loads(next((tmp_path / "runs").glob("*.json")).read_text(encoding="utf-8"))
    assert record["status"] == "failed"
    assert record["notes"] == "empty_answer"


def test_unknown_tool_and_bad_arguments_are_rejected_before_execution(tmp_path):
    bad_name = FakeModelClient([ModelResponse(
        content="", tool_calls=(ToolCallRequest(name="delete_employee",
                                                arguments={"employee_id": 1}),),
        usage=Usage(input_tokens=10, output_tokens=1, total_tokens=11))])
    tools = FakeToolExecutor([GET_EMPLOYEE_SPEC], {"get_employee": lambda args: "x"})
    runner = IndependentToolLoopRunner(client=bad_name, tools=tools, budget=budget(),
                                       run_root=tmp_path / "bad-name", model_meta=META)
    with pytest.raises(ToolValidationError):
        runner.run(CASE, BASELINE)
    assert tools.calls == []
    record = json.loads(next((tmp_path / "bad-name").glob("*.json")).read_text(encoding="utf-8"))
    assert record["status"] == "failed"
    assert "tool_validation_error" in record["notes"]

    bad_args = FakeModelClient([ModelResponse(
        content="", tool_calls=(ToolCallRequest(
            name="get_employee", arguments={"employee_id": "not-an-int"}),),
        usage=Usage(input_tokens=10, output_tokens=1, total_tokens=11))])
    tools2 = FakeToolExecutor([GET_EMPLOYEE_SPEC], {"get_employee": lambda args: "x"})
    runner2 = IndependentToolLoopRunner(client=bad_args, tools=tools2, budget=budget(),
                                        run_root=tmp_path / "bad-args", model_meta=META)
    with pytest.raises(ToolValidationError):
        runner2.run(CASE, BASELINE)
    assert tools2.calls == []


def test_workflow_executor_maps_canonical_names_without_api():
    handlers = {
        "employee": lambda employee_id: f"employee={employee_id}",
        "employment_at": lambda employee_id, as_of: f"at={employee_id}:{as_of}",
        "evidence": lambda employee_id, evidence_ids=None: f"evidence={employee_id}",
    }
    executor = WorkflowToolExecutor(handlers=handlers)
    assert {spec["function"]["name"] for spec in executor.specs()} == {"get_employee", "get_evidence"}
    assert executor.execute("get_employee", {"employee_id": 2}) == "employee=2"
    assert executor.execute("get_employee", {"employee_id": 2, "as_of": "2026-01-01"}) == "at=2:2026-01-01"
    assert executor.execute("get_evidence", {"employee_id": 2}) == "evidence=2"
