"""A session must stop at its budget and must not optimise on its own OOD set."""
import json

import pytest

from enterprise_eval.harness_loop import HarnessCase, LoopError, Workspace, evaluate
from enterprise_eval.harness_session import (EditBudget, edit_history, evaluate_ood_after_freeze,
                                             freeze_candidate, load_edits, run_session, targeted)

BASELINE = Workspace(prompt="你是人事档案助手。只依据数据回答。",
                     tool_description="get_employee(employee_id) 读取员工。get_evidence(employee_id) 读取材料。")

CASES = [
    HarnessCase(id="D01", split="dev", question="哪个部门？",
                facts={"department": "2", "effective": "2024-03-01"},
                must_include=("department=2", "effective=2024-03-01")),
    HarnessCase(id="D02", split="dev", question="材料写了什么？",
                facts={"evidence": "7"}, required_tools=("get_evidence",),
                must_include=("evidence=7",)),
    HarnessCase(id="R01", split="regression", question="审批状态？",
                facts={"status": "APPROVED"}, must_include=("status=APPROVED",)),
    HarnessCase(id="O01", split="ood", question="依据哪条制度？",
                facts={"department": "2", "effective": "2024-03-01"},
                must_include=("policy=POL-1",)),
]


def test_a_budget_must_be_bounded():
    with pytest.raises(LoopError) as error:
        EditBudget(max_rounds=0)
    assert error.value.code == "BUDGET_INVALID"
    with pytest.raises(LoopError):
        EditBudget(max_rounds=11)
    with pytest.raises(LoopError):
        EditBudget(max_total_chars=0)


def test_targeting_names_what_improved_and_flags_a_regression():
    before = evaluate(BASELINE, CASES)
    after = evaluate(BASELINE.replace(context_policy="summary_facts"), CASES)
    result = targeted(before, after)
    assert result["improved"] == ["D01"]
    assert result["regressed"] == []
    assert result["targeted"] is True

    # An edit that makes a passing case fail is not targeted, whatever else it fixed.
    worse = {"rows": [{"id": "D01", "passed": True}, {"id": "R01", "passed": False}]}
    broken = targeted({"rows": [{"id": "D01", "passed": False}, {"id": "R01", "passed": True}]},
                      worse)
    assert broken["regressed"] == ["R01"] and broken["targeted"] is False


def test_a_session_runs_until_the_dev_set_is_clean(tmp_path):
    summary = run_session(CASES, BASELINE, tmp_path / "s")
    assert summary["rounds"] == 2
    assert summary["dev"] == "2/2" and summary["regression"] == "1/1"
    edits = load_edits(tmp_path / "s")
    assert [entry["surface"] for entry in edits] == ["context", "prompt"]
    assert all(entry["targeting"]["targeted"] for entry in edits)


def test_a_session_never_proposes_from_the_ood_split(tmp_path):
    summary = run_session(CASES, BASELINE, tmp_path / "s")
    edits = load_edits(tmp_path / "s")
    assert "O01" not in {case_id for entry in edits for case_id in entry["cases"]}
    # No OOD number in the summary, and no automatic OOD evaluation.
    assert "ood" not in summary
    assert summary["ood_status"] == "not_evaluated"
    assert summary["freeze_required"] is True
    assert not (tmp_path / "s" / "ood-eval.json").exists()
    with pytest.raises(LoopError) as error:
        evaluate_ood_after_freeze(tmp_path / "s", Workspace(**summary["workspace"]), CASES)
    assert error.value.code == "OOD_NOT_FROZEN"
    # Explicit freeze with a matching candidate hash is required.
    workspace = Workspace(**summary["workspace"])
    freeze_candidate(tmp_path / "s", workspace, approver="lead", note="reviewed")
    ood = evaluate_ood_after_freeze(tmp_path / "s", workspace, CASES)
    assert ood["passed"] == 0 and ood["total"] == 1
    assert (tmp_path / "s" / "ood-eval.json").exists()
    # A different workspace after freeze is rejected.
    with pytest.raises(LoopError) as error:
        evaluate_ood_after_freeze(tmp_path / "s",
                                  workspace.replace(retrieval_topk=9), CASES)
    assert error.value.code == "OOD_HASH_MISMATCH"


def test_the_budget_stops_the_session_before_it_is_clean(tmp_path):
    summary = run_session(CASES, BASELINE, tmp_path / "s", EditBudget(max_rounds=1))
    assert summary["rounds"] == 1
    assert summary["dev"] == "1/2"


def test_a_character_budget_stops_the_session_too(tmp_path):
    summary = run_session(CASES, BASELINE, tmp_path / "s",
                          EditBudget(max_rounds=5, max_total_chars=1))
    assert summary["rounds"] == 0 and summary["dev"] == "0/2"


def test_the_edit_history_is_readable_without_replaying(tmp_path):
    run_session(CASES, BASELINE, tmp_path / "s")
    history = edit_history(tmp_path / "s")
    assert history["edits"] == 2 and history["accepted"] == 2 and history["rejected"] == 0
    assert history["surfaces"] == ["context", "prompt"]
    assert all(entry["improved"] for entry in history["entries"])


def test_the_session_writes_its_summary_and_refuses_to_publish(tmp_path):
    summary = run_session(CASES, BASELINE, tmp_path / "s",
                          decision={"decision": "accept", "approver": "lead", "note": "ok",
                                    "published": False})
    stored = json.loads((tmp_path / "s" / "session.json").read_text(encoding="utf-8"))
    assert stored["rounds"] == summary["rounds"]
    assert stored["decision"]["published"] is False
    assert "不发布" in stored["note"]


def test_a_session_with_nothing_to_fix_does_nothing(tmp_path):
    clean = [HarnessCase(id="D09", split="dev", question="部门？",
                         facts={"department": "2"}, must_include=("department=2",))]
    summary = run_session(clean, BASELINE.replace(context_policy="summary_facts"), tmp_path / "s")
    assert summary["rounds"] == 0
    assert load_edits(tmp_path / "s") == []


def test_a_hypothesis_that_gains_nothing_is_recorded_and_ends_the_session(tmp_path):
    """The loop must be able to report "I was wrong" instead of spending the whole budget."""
    stubborn = [HarnessCase(id="D10", split="dev", question="依据哪条制度？",
                            facts={"department": "2", "effective": "2024-03-01"},
                            must_include=("department=2", "policy=POL-1"))]
    summary = run_session(stubborn, BASELINE, tmp_path / "s")
    edits = load_edits(tmp_path / "s")
    assert summary["rounds"] == 1
    assert edits[0]["accepted"] is False and edits[0]["reason"] == "no_dev_gain"
    assert summary["dev"] == "0/1"
