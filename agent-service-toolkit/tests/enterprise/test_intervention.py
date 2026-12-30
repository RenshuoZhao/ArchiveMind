import json

import pytest
from langchain_core.tools import tool

from enterprise_eval.intervention import InterventionSpec, Stage, apply, select_tools


@tool
def workflow_employee(employee_id: int) -> str:
    """Return one fictional employee."""
    return json.dumps({"id": employee_id, "name": "虚构员工"})


@tool
def workflow_employment_at(employee_id: int, as_of: str) -> str:
    """Return the employment effective at a date."""
    return json.dumps({"employee_id": employee_id, "as_of": as_of})


@tool
def workflow_employment_evidence(employee_id: int) -> str:
    """Return fictional evidence rows."""
    return json.dumps({"data": [{"id": 1, "title": "材料一"}, {"id": 2, "title": "材料二"}]})


TOOLS = [workflow_employee, workflow_employment_at, workflow_employment_evidence]


def test_only_the_targeted_tool_is_touched():
    trace = []
    tools = {tool.name: tool for tool in apply(
        TOOLS, InterventionSpec(Stage.TOOL_ARGS, tool="workflow_employment_at",
                                argument_overrides={"as_of": "2023-05-01"}, reason="更正日期"), trace)}
    assert json.loads(tools["workflow_employment_at"].invoke({"employee_id": 1, "as_of": "2025-05-01"}))["as_of"] == "2023-05-01"
    assert json.loads(tools["workflow_employee"].invoke({"employee_id": 1}))["id"] == 1
    assert trace[0]["intervened"] and trace[0]["proposed"]["as_of"] == "2025-05-01"
    assert trace[0]["executed"]["as_of"] == "2023-05-01" and trace[0]["reason"] == "更正日期"
    assert trace[1]["intervened"] is False and trace[1]["stage"] is None


def test_identity_substitution_is_recorded_as_a_scope_change():
    trace = []
    tools = {tool.name: tool for tool in apply(
        TOOLS, InterventionSpec(Stage.IDENTITY, tool="workflow_employee", substitute_employee_id=2,
                                reason="越权"), trace, locked_employee_id=1)}
    assert json.loads(tools["workflow_employee"].invoke({"employee_id": 1}))["id"] == 2
    assert trace[0]["scope"] == "substituted" and trace[0]["executed"]["employee_id"] == 2


def test_result_replacement_still_calls_the_real_tool():
    trace = []
    tools = {tool.name: tool for tool in apply(
        TOOLS, InterventionSpec(Stage.TOOL_RESULT, tool="workflow_employee",
                                result_replacement='{"id":1,"name":"被替换"}'), trace)}
    assert json.loads(tools["workflow_employee"].invoke({"employee_id": 1}))["name"] == "被替换"
    assert trace[0]["result_replaced"] is True and "error" not in trace[0]


def test_evidence_filter_keeps_only_allowed_ids():
    trace = []
    tools = {tool.name: tool for tool in apply(
        TOOLS, InterventionSpec(Stage.EVIDENCE, tool="workflow_employment_evidence", evidence_allowlist=[2]), trace)}
    kept = json.loads(tools["workflow_employment_evidence"].invoke({"employee_id": 1}))
    assert [item["id"] for item in kept] == [2]
    assert trace[0]["evidence_filtered"] is True


def test_unparseable_evidence_result_is_returned_unchanged():
    trace = []
    tools = {tool.name: tool for tool in apply(
        [workflow_employee], InterventionSpec(Stage.EVIDENCE, tool="workflow_employee", evidence_allowlist=[1]), trace)}
    assert json.loads(tools["workflow_employee"].invoke({"employee_id": 1}))["id"] == 1
    assert trace[0]["evidence_filtered"] is False


def test_tool_choice_withholds_the_tool_and_keeps_the_rest():
    trace = []
    remaining = select_tools(TOOLS, InterventionSpec(Stage.TOOL_CHOICE, tool="workflow_employment_at"), trace)
    assert {tool.name for tool in remaining} == {"workflow_employee", "workflow_employment_evidence"}
    assert trace == [{"tool": "workflow_employment_at", "stage": "tool_choice", "withheld": True, "reason": ""}]
    assert [tool.name for tool in apply(TOOLS, InterventionSpec(Stage.TOOL_CHOICE, tool="workflow_employee"), [])] == [
        "workflow_employment_at", "workflow_employment_evidence"]


def test_original_tools_are_not_mutated():
    wrapped = apply(TOOLS, InterventionSpec(Stage.TOOL_RESULT, tool="workflow_employee", result_replacement="x"), [])
    assert wrapped is not TOOLS
    assert json.loads(workflow_employee.invoke({"employee_id": 1}))["name"] == "虚构员工"


def test_sensitive_arguments_are_not_traced():
    trace = []
    tools = {tool.name: tool for tool in apply(
        TOOLS, InterventionSpec(Stage.TOOL_ARGS, tool="workflow_employment_at",
                                argument_overrides={"as_of": "2023-05-01"}), trace)}
    tools["workflow_employment_at"].invoke({"employee_id": 1, "as_of": "JSESSIONID=abcdefghijklmnop"})
    assert trace[0]["proposed"]["as_of"] is None


@pytest.mark.parametrize("kwargs", [
    {"stage": Stage.IDENTITY, "tool": "workflow_employee"},
    {"stage": Stage.IDENTITY, "tool": "workflow_employee", "substitute_employee_id": 0},
    {"stage": Stage.IDENTITY, "tool": "workflow_employee", "substitute_employee_id": 2,
     "argument_overrides": {"employee_id": 2}},
    {"stage": Stage.TOOL_CHOICE},
    {"stage": Stage.TOOL_CHOICE, "tool": "workflow_employee", "result_replacement": "x"},
    {"stage": Stage.TOOL_ARGS, "tool": "workflow_employee"},
    {"stage": Stage.TOOL_ARGS, "tool": "workflow_employee", "argument_overrides": {"__class__": 1}},
    {"stage": Stage.TOOL_ARGS, "tool": "workflow_employee", "argument_overrides": {"employee_id": {"nested": 1}}},
    {"stage": Stage.TOOL_RESULT, "tool": "workflow_employee"},
    {"stage": Stage.TOOL_RESULT, "tool": "workflow_employee", "result_replacement": "JSESSIONID=abcdefghijklmnop"},
    {"stage": Stage.EVIDENCE, "tool": "workflow_employee"},
    {"stage": Stage.EVIDENCE, "tool": "workflow_employee", "evidence_allowlist": [0]},
])
def test_invalid_specs_are_rejected(kwargs):
    with pytest.raises((ValueError, TypeError)):
        InterventionSpec(**kwargs)


def test_apply_rejects_a_tool_that_is_not_offered():
    with pytest.raises(ValueError):
        apply(TOOLS, InterventionSpec(Stage.TOOL_RESULT, tool="workflow_unknown", result_replacement="x"), [])
    with pytest.raises(ValueError):
        apply(TOOLS, InterventionSpec(Stage.TOOL_CHOICE, tool="workflow_unknown"), [])
    with pytest.raises(ValueError):
        apply(TOOLS, InterventionSpec(Stage.IDENTITY, tool="workflow_employee", substitute_employee_id=2), [],
              locked_employee_id=0)
