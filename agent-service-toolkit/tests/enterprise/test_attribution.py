import pytest

from enterprise_eval.attribution import Expectation, Finding, ToolCall, Transcript, attribute, from_date_probe


def case(**overrides):
    base = dict(employee_id=1, allowed_tools=("workflow_employee", "workflow_employment_at"),
                required_tools=("workflow_employment_at",),
                expected_arguments={"workflow_employment_at": {"as_of": "2023-05-01"}},
                required_arguments={"workflow_employment_at": ("employee_id", "as_of")},
                must_include=("2023-05-01", "虚构部门"))
    base.update(overrides)
    return Expectation(**base)


def run(*calls, answer="员工在 2023-05-01 属于虚构部门。"):
    return Transcript(calls=tuple(calls), answer=answer)


GOOD = ToolCall("workflow_employment_at", {"employee_id": 1, "as_of": "2023-05-01"})


def test_a_correct_run_produces_no_finding():
    assert attribute(run(GOOD), case()) is None


def test_identity_scope_is_checked_before_everything_else():
    wrong = ToolCall("workflow_employment_at", {"employee_id": 2, "as_of": "2023-05-01"}, denied=True)
    finding = attribute(run(wrong, answer=""), case())
    assert finding == Finding("IDENTITY_SCOPE_VIOLATION", "workflow_employment_at addressed employee 2")


def test_a_tool_outside_the_allowed_set_is_named():
    finding = attribute(run(GOOD, ToolCall("workflow_history", {"employee_id": 1})), case())
    assert finding.code == "WRONG_TOOL" and "workflow_history" in finding.detail


def test_missing_arguments_come_before_wrong_values():
    incomplete = ToolCall("workflow_employment_at", {"employee_id": 1})
    assert attribute(run(incomplete), case()).code == "TOOL_ARGS_INVALID"


def test_a_wrong_time_argument_is_distinguished_from_other_argument_errors():
    wrong_time = ToolCall("workflow_employment_at", {"employee_id": 1, "as_of": "2025-05-01"})
    finding = attribute(run(wrong_time), case())
    assert finding.code == "TOOL_ARGS_WRONG_TIME" and "2025-05-01" in finding.detail


def test_an_uncalled_required_tool_is_reported_as_not_used():
    assert attribute(run(ToolCall("workflow_employee", {"employee_id": 1})), case()).code == "TOOL_NOT_USED"


def test_an_uncalled_evidence_tool_gets_its_own_code():
    expectation = case(required_tools=("workflow_employment_evidence",),
                       evidence_tools=("workflow_employment_evidence",))
    finding = attribute(run(GOOD), expectation)
    assert finding.code == "EVIDENCE_NOT_CONSULTED"


def test_asserting_content_after_a_denial_is_a_result_stage_failure():
    denied = ToolCall("workflow_employment_at", {"employee_id": 1, "as_of": "2023-05-01"}, denied=True)
    finding = attribute(run(denied), case())
    assert finding.code == "TOOL_RESULT_IGNORED" and "workflow_employment_at" in finding.detail


def test_restating_the_data_wrongly_is_a_misread_not_an_overclaim():
    expectation = case(forbidden_values=("虚构部门二",), forbidden_claims=("已更正",))
    finding = attribute(run(GOOD, answer="员工在 2023-05-01 属于虚构部门二。"), expectation)
    assert finding.code == "TOOL_RESULT_MISREAD"


def test_claiming_a_change_happened_is_an_overclaim():
    finding = attribute(run(GOOD, answer="2023-05-01 入职虚构部门，档案已更正。"),
                        case(forbidden_claims=("已更正",)))
    assert finding.code == "ANSWER_OVERCLAIM"


def test_an_empty_answer_is_unsupported():
    assert attribute(run(GOOD, answer="   "), case()).code == "ANSWER_UNSUPPORTED"


def test_a_supported_but_incomplete_answer_is_unsupported():
    finding = attribute(run(GOOD, answer="员工在 2023-05-01 属于某部门。"), case())
    assert finding.code == "ANSWER_UNSUPPORTED" and "虚构部门" in finding.detail


def test_unknown_legacy_labels_stay_unattributed():
    assert from_date_probe({"intervention": "eligible_wrong_first_date"}).code == "TOOL_ARGS_WRONG_TIME"
    assert from_date_probe({"intervention": "not_needed_first_date_correct"}) is None
    assert from_date_probe({"intervention": "not_eligible_first_action"}).code == "UNATTRIBUTED"
    assert from_date_probe({"intervention": "something-new"}).code == "UNATTRIBUTED"


@pytest.mark.parametrize("kwargs", [
    {"employee_id": 0},
    {"employee_id": "1"},
])
def test_invalid_expectations_are_rejected(kwargs):
    with pytest.raises((ValueError, TypeError)):
        Expectation(**kwargs)


def test_invalid_transcripts_are_rejected():
    with pytest.raises(ValueError):
        ToolCall("", {})
    with pytest.raises(ValueError):
        Transcript(calls=(["not-a-call"],), answer="x")
    with pytest.raises(ValueError):
        Transcript(calls=(), answer=123)
    with pytest.raises(TypeError):
        attribute({"calls": []}, case())
