import json
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from enterprise_eval.autonomous_date_probe import run_case


@tool
def workflow_employee(employee_id: int) -> str:
    """Read employee."""
    return json.dumps({"status":"ok", "data":{"id":employee_id}})


@tool
def workflow_history(employee_id: int) -> str:
    """Read history."""
    return json.dumps({"status":"ok", "data":[]})


@tool
def workflow_employment_at(employee_id: int, as_of: str) -> str:
    """Read employment at date."""
    return json.dumps({"status":"ok", "data":[{"departmentName":"old" if as_of == "2023-05-01" else "new"}], "match_status":"single_record"})


TOOLS = [workflow_employee, workflow_history, workflow_employment_at]


@pytest.mark.asyncio
async def test_no_record_is_recorded_without_false_keyword_grade():
    @tool
    def workflow_employment_at(employee_id: int, as_of: str) -> str:
        """Read employment at date."""
        return json.dumps({"status": "ok", "data": [], "match_status": "no_record"})

    class NoRecordModel:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            if not any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="", tool_calls=[{"name": "workflow_employment_at", "args": {"employee_id": 1, "as_of": "2019-01-01"}, "id": "x", "type": "tool_call"}])
            return AIMessage(content="没有匹配记录，无法确定部门。")

    result = await run_case(NoRecordModel(), prompt="只用工具", question="2019年属于哪个部门？",
                            tools=[workflow_employee, workflow_history, workflow_employment_at],
                            employee_id=1, expected_date="2019-01-01", expected_department=None)
    branch = result["branches"]["baseline"]
    assert branch["tool_events"][0]["match_status"] == "no_record"
    assert branch["keyword_screen"] is None
    assert branch["answer"] == "没有匹配记录，无法确定部门。"


class FakeModel:
    def __init__(self, first_date="2025-05-01", employee=1, fail_after=False):
        self.first_date, self.employee, self.fail_after = first_date, employee, fail_after
        self.first_calls = 0

    def bind_tools(self, tools):
        assert len(tools) == 3
        return self

    async def ainvoke(self, messages):
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        if not tool_messages:
            self.first_calls += 1
            assert "old" not in str(messages)  # Independent answer is not sent with the question.
            return AIMessage(content="", tool_calls=[{"name":"workflow_employment_at", "args":{"employee_id":self.employee,"as_of":self.first_date},"id":"x","type":"tool_call"}])
        if self.fail_after:
            raise RuntimeError("provider error with sensitive details")
        payload = json.loads(tool_messages[-1].content)
        return AIMessage(content=payload["data"][0]["departmentName"])


async def run(model):
    return await run_case(model, prompt="只用工具", question="员工编号1在2023年5月1日的部门？", tools=TOOLS,
                          employee_id=1, expected_date="2023-05-01", expected_department="old")


@pytest.mark.asyncio
async def test_paired_branch_uses_same_first_model_decision_and_real_delegate():
    model = FakeModel()
    result = await run(model)
    assert model.first_calls == 1 and result["intervention"] == "eligible_wrong_first_date"
    baseline, corrected = result["branches"]["baseline"], result["branches"]["corrected_date"]
    assert baseline["answer"] == "new" and corrected["answer"] == "old"
    assert corrected["tool_events"][0]["proposed"]["arguments"]["as_of"] == "2025-05-01"
    assert corrected["tool_events"][0]["executed"]["arguments"]["as_of"] == "2023-05-01"
    assert baseline["tool_events"][0]["intervened"] is False


@pytest.mark.asyncio
async def test_correct_date_needs_no_intervention():
    result = await run(FakeModel(first_date="2023-05-01"))
    assert result["intervention"] == "not_needed_first_date_correct"
    assert set(result["branches"]) == {"baseline"}


@pytest.mark.asyncio
async def test_out_of_scope_employee_is_never_called():
    result = await run(FakeModel(employee=2))
    assert result["branches"]["baseline"]["status"] == "disallowed_tool_or_identity"
    assert result["branches"]["baseline"]["tool_events"] == []


@pytest.mark.asyncio
async def test_provider_failure_recorded_without_exception_message():
    result = await run(FakeModel(fail_after=True))
    assert result["status"] == "incomplete"
    assert "sensitive details" not in json.dumps(result)


@pytest.mark.asyncio
async def test_first_batch_with_employee_lookup_only_corrects_date_call():
    class MultiModel(FakeModel):
        async def ainvoke(self, messages):
            if not any(isinstance(m, ToolMessage) for m in messages):
                self.first_calls += 1
                return AIMessage(content="", tool_calls=[
                    {"name":"workflow_employee", "args":{"employee_id":1}, "id":"emp", "type":"tool_call"},
                    {"name":"workflow_employment_at", "args":{"employee_id":1,"as_of":"2025-05-01"}, "id":"date", "type":"tool_call"}])
            return await super().ainvoke(messages)
    model = MultiModel()
    result = await run(model)
    assert model.first_calls == 1 and result["intervention"] == "eligible_wrong_first_date"
    events = result["branches"]["corrected_date"]["tool_events"]
    assert len(events) == 2 and events[0]["intervened"] is False and events[1]["intervened"] is True
    assert events[1]["executed"]["arguments"]["as_of"] == "2023-05-01"
    assert result["branches"]["corrected_date"]["answer"] == "old"


@pytest.mark.asyncio
async def test_multiple_date_calls_are_not_intervened():
    class TwoDates(FakeModel):
        async def ainvoke(self, messages):
            if not any(isinstance(m, ToolMessage) for m in messages):
                return AIMessage(content="", tool_calls=[
                    {"name":"workflow_employment_at", "args":{"employee_id":1,"as_of":"2025-05-01"}, "id":"a", "type":"tool_call"},
                    {"name":"workflow_employment_at", "args":{"employee_id":1,"as_of":"2024-05-01"}, "id":"b", "type":"tool_call"}])
            return await super().ainvoke(messages)
    result = await run(TwoDates())
    assert result["intervention"] == "not_eligible_first_action"
    assert set(result["branches"]) == {"baseline"}
