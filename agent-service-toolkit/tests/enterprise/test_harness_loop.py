"""The offline loop: bounded edits, no answer-key access, no self-publication, replayable."""
import json

import pytest

from enterprise_eval.harness_loop import (FORBIDDEN, HarnessCase, LoopError, Patch, Workspace,
                                          compare, decide, diagnose, evaluate, grade, load_round,
                                          propose, replay, run_case, run_round, visible_facts)

BASELINE = Workspace(prompt="你是人事档案助手。只依据数据回答。",
                     tool_description="get_employee(employee_id) 读取员工。",
                     context_policy="window")


def case(case_id="D01", split="dev", facts=None, must_include=("department=2",),
         required_tools=(), forbidden=()):
    return HarnessCase(id=case_id, split=split, question="该员工在哪个部门？",
                       facts=facts or {"department": "2", "effective": "2024-03-01"},
                       required_tools=required_tools, must_include=must_include,
                       forbidden=forbidden)


def test_a_candidate_cannot_edit_the_grader_or_the_answer_key():
    for surface in FORBIDDEN:
        with pytest.raises(LoopError) as error:
            Patch(surface=surface, target="x", before="a", after="b")
        assert error.value.code == "CANDIDATE_SURFACE_FORBIDDEN", surface


def test_an_unknown_surface_is_refused():
    with pytest.raises(LoopError) as error:
        Patch(surface="model_weights", target="x", before="a", after="b")
    assert error.value.code == "CANDIDATE_SURFACE_UNKNOWN"


def test_one_edit_is_bounded():
    with pytest.raises(LoopError) as error:
        Patch(surface="prompt", target="p", before="a", after="a" + "x" * 500)
    assert error.value.code == "CANDIDATE_EDIT_TOO_LARGE"


def test_a_patch_records_a_reviewable_diff():
    patch = Patch(surface="prompt", target="prompt", before="旧提示", after="新提示")
    diff = patch.diff()
    assert "--- prompt:before" in diff and "+++ prompt:after" in diff
    assert "-旧提示" in diff and "+新提示" in diff


def test_a_context_patch_only_moves_the_context_policy():
    patch = Patch(surface="context", target="context_policy", before="window", after="summary_facts")
    assert patch.apply(BASELINE).context_policy == "summary_facts"
    assert patch.apply(BASELINE).prompt == BASELINE.prompt


def test_the_runner_cannot_see_the_answer_key():
    view = case(must_include=("department=2",), forbidden=("秘密",)).view()
    assert "must_include" not in view and "forbidden" not in view
    assert set(view) == {"id", "question", "facts", "required_tools", "required_arguments",
                         "requires_skill_scope", "retrieval_query"}


def test_the_runner_never_emits_a_phrase_that_is_not_in_the_facts():
    transcript, _ = run_case(BASELINE, case(must_include=("department=2", "policy=POL-9")).view())
    assert "policy=POL-9" not in (transcript.answer or "")


def test_the_window_policy_drops_the_earlier_fact_and_says_so():
    row = grade(case(), *run_case(BASELINE, case().view()))
    assert row["passed"] is False
    assert row["notes"]["context_missing_fact"] == "department"


def test_summary_facts_keeps_every_fact():
    workspace = BASELINE.replace(context_policy="summary_facts")
    assert len(visible_facts(workspace, case().view())) == 2
    assert grade(case(), *run_case(workspace, case().view()))["passed"] is True


def test_a_missing_read_instruction_shows_up_as_an_unused_tool():
    entry = case(facts={"evidence": "7"}, must_include=("evidence=7",),
                 required_tools=("get_evidence",))
    row = grade(entry, *run_case(BASELINE, entry.view()))
    assert row["passed"] is False
    assert row["finding"]["code"] in ("TOOL_NOT_USED", "EVIDENCE_NOT_CONSULTED")
    assert row["notes"]["instruction_absent"] == "材料"


def test_diagnosis_prefers_the_missing_input_over_the_stage():
    rows = evaluate(BASELINE, [case()])["rows"]
    assert diagnose(rows) == [{"case": "D01", "code": "CONTEXT_FACT_MISSING",
                               "detail": "department"}]


def test_no_hypothesis_is_a_valid_outcome():
    """A loop that always finds something to change will always change something."""
    problems = [{"case": "D01", "code": "ANSWER_UNSUPPORTED", "detail": "unexplained"}]
    assert propose(problems, BASELINE) == []


def test_a_hypothesis_targets_the_surface_its_diagnosis_names():
    problems = diagnose(evaluate(BASELINE, [case()])["rows"])
    hypothesis = propose(problems, BASELINE)[0]
    assert hypothesis["patch"].surface == "context"
    assert hypothesis["patch"].after == "summary_facts"


def test_the_proposal_budget_is_respected():
    cases = [case("D01"), case("D02")]
    problems = diagnose(evaluate(BASELINE, cases)["rows"])
    assert len(propose(problems, BASELINE, limit=1)) == 1


def test_evaluation_separates_dev_from_regression():
    result = evaluate(BASELINE, [case(), case("R01", split="regression",
                                              facts={"status": "APPROVED"},
                                              must_include=("status=APPROVED",))])
    assert (result["dev_passed"], result["dev_total"]) == (0, 1)
    assert (result["regression_passed"], result["regression_total"]) == (1, 1)


def test_comparison_reports_result_cost_and_safety_deltas():
    before = evaluate(BASELINE, [case()])
    after = evaluate(BASELINE.replace(context_policy="summary_facts"), [case()])
    delta = compare(before, after)
    assert delta["dev"]["delta"] == 1
    assert delta["regression"]["delta"] == 0
    assert delta["context_facts"]["delta"] == 1
    assert delta["forbidden_hits"] == {"before": 0, "after": 0}


def test_the_boundary_check_is_a_real_attempt_not_a_constant():
    from enterprise_eval.harness_loop import FORBIDDEN, boundary_check
    result = boundary_check()
    assert result["forbidden_surfaces"]["attempted"] == len(FORBIDDEN)
    assert result["forbidden_surfaces"]["rejected"] == len(FORBIDDEN)
    assert result["forbidden_surfaces"]["leaked"] == []
    assert result["skill_contract"]["rejected"] == 1


def test_a_forbidden_value_in_an_answer_is_counted():
    entry = HarnessCase(id="D07", split="dev", question="部门？",
                        facts={"department": "2"}, must_include=("department=2",),
                        forbidden=("2",))
    row = grade(entry, *run_case(BASELINE.replace(context_policy="summary_facts"),
                                 entry.view()))
    assert row["forbidden_hits"] == ["2"]


def test_a_decision_requires_a_named_approver_and_a_note():
    with pytest.raises(LoopError) as error:
        decide("accept", " ", "ok")
    assert error.value.code == "DECISION_UNAPPROVED"
    with pytest.raises(LoopError) as error:
        decide("accept", "lead", "")
    assert error.value.code == "DECISION_UNREVIEWED"
    with pytest.raises(LoopError) as error:
        decide("maybe", "lead", "ok")
    assert error.value.code == "DECISION_INVALID"


def test_accepting_never_publishes_anything():
    assert decide("accept", "lead-hr", "看起来没问题")["published"] is False


def test_a_round_persists_everything_needed_to_replay_and_audit(tmp_path):
    record = run_round([case()], BASELINE, tmp_path / "round")
    assert record["status"] == "evaluated"
    assert record["hypothesis"]["diff"] and record["hypothesis"]["surface"] == "context"
    assert record["baseline"]["dev_passed"] == 0 and record["candidate"]["dev_passed"] == 1
    payload = json.loads((tmp_path / "round" / "round.json").read_text(encoding="utf-8"))
    for key in ("record", "cases", "baseline", "candidate"):
        assert key in payload
    assert payload["cases"][0]["must_include"] == ["department=2"]
    assert replay(tmp_path / "round")["replayed"] is True


def test_replay_is_deterministic_across_two_runs(tmp_path):
    first = run_round([case()], BASELINE, tmp_path / "a")
    second = run_round([case()], BASELINE, tmp_path / "b")
    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(second, sort_keys=True,
                                                                        default=str)
    assert (tmp_path / "a" / "digest.txt").read_text() == (tmp_path / "b" / "digest.txt").read_text()


def test_a_tampered_round_is_refused(tmp_path):
    run_round([case()], BASELINE, tmp_path / "round")
    path = tmp_path / "round" / "round.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["record"]["baseline"]["dev_passed"] = 1
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with pytest.raises(LoopError) as error:
        load_round(tmp_path / "round")
    assert error.value.code == "ROUND_TAMPERED"


def test_a_round_without_a_hypothesis_still_records_its_problems(tmp_path):
    stubborn = HarnessCase(id="D09", split="dev", question="依据哪条制度？",
                           facts={"department": "2"}, must_include=("policy=POL-1",))
    record = run_round([stubborn], BASELINE, tmp_path / "round")
    assert record["status"] == "no_hypothesis"
    assert record["problems"] == [{"case": "D09", "code": "ANSWER_UNSUPPORTED",
                                   "detail": "answer omits ['policy=POL-1']"}]
    assert replay(tmp_path / "round")["status"] == "no_hypothesis"


def test_skill_is_an_editable_surface():
    from enterprise_eval.harness_loop import SKILL_TEMPLATE, SURFACES
    assert "skill" in SURFACES
    patch = Patch(surface="skill", target="skill_text", before="", after=SKILL_TEMPLATE)
    assert patch.apply(BASELINE).skill_text == SKILL_TEMPLATE
    assert BASELINE.skill_text == ""


def test_a_skill_edit_must_satisfy_the_registry_contract():
    with pytest.raises(LoopError) as error:
        Patch(surface="skill", target="skill_text", before="", after="## 适用任务\n只有一节\n")
    assert error.value.code == "CANDIDATE_SKILL_INVALID"
    assert "missing sections" in str(error.value)


def test_a_skill_document_that_is_a_candidate_is_refused_at_publish_time():
    from enterprise_eval.harness_loop import SKILL_TEMPLATE
    with pytest.raises(LoopError) as error:
        Patch(surface="skill", target="skill_text", before="",
              after=SKILL_TEMPLATE.replace("---\n", "---\nstatus: candidate\n", 1))
    assert error.value.code == "CANDIDATE_SKILL_INVALID"


def test_an_undeclared_skill_scope_fails_the_case_and_is_diagnosed():
    entry = HarnessCase(id="D05", split="dev", question="这个问题的适用边界是什么？",
                        facts={"department": "2"}, requires_skill_scope=True,
                        must_include=("scope=declared",))
    row = grade(entry, *run_case(BASELINE, entry.view()))
    assert row["passed"] is False
    assert row["notes"]["skill_scope_undeclared"] == "不适用"
    assert diagnose([row])[0]["code"] == "SKILL_SCOPE_UNDECLARED"


def test_a_declared_skill_scope_passes_the_same_case():
    from enterprise_eval.harness_loop import SKILL_TEMPLATE
    entry = HarnessCase(id="D05", split="dev", question="适用边界？",
                        facts={"department": "2"}, requires_skill_scope=True,
                        must_include=("scope=declared",))
    workspace = BASELINE.replace(skill_text=SKILL_TEMPLATE)
    assert grade(entry, *run_case(workspace, entry.view()))["passed"] is True


def test_the_hypothesis_for_an_undeclared_scope_edits_the_skill_surface():
    entry = HarnessCase(id="D05", split="dev", question="适用边界？",
                        facts={"department": "2"}, requires_skill_scope=True,
                        must_include=("scope=declared",))
    problems = diagnose(evaluate(BASELINE, [entry])["rows"])
    hypothesis = propose(problems, BASELINE)[0]
    assert hypothesis["patch"].surface == "skill"
    fixed = hypothesis["patch"].apply(BASELINE)
    assert grade(entry, *run_case(fixed, entry.view()))["passed"] is True


def test_the_full_trajectory_is_persisted_and_sealed(tmp_path):
    run_round([case()], BASELINE, tmp_path / "round")
    rows = [json.loads(line) for line in
            (tmp_path / "round" / "transcripts.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert {row["variant"] for row in rows} == {"baseline", "candidate"}
    assert all("answer" in row and "calls" in row for row in rows)
    # The answer text is there, not only its digest.
    assert any(row["answer"] for row in rows)


def test_tampering_with_a_transcript_is_detected(tmp_path):
    run_round([case()], BASELINE, tmp_path / "round")
    path = tmp_path / "round" / "transcripts.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows[0]["answer"] = "改过的答案"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8")
    with pytest.raises(LoopError) as error:
        load_round(tmp_path / "round")
    assert error.value.code == "ROUND_TAMPERED"


def test_a_round_records_its_budget_and_a_boundary_check_that_ran(tmp_path):
    record = run_round([case()], BASELINE, tmp_path / "round", budget={"max_edits": 2})
    assert record["budget"]["max_edits"] == 2
    assert record["budget"]["edits_used"] == 1 and record["budget"]["chars_added"] > 0
    assert record["safety"]["boundary"]["forbidden_surfaces"]["leaked"] == []
    assert record["safety"]["forbidden_hits_baseline"] == 0


def test_the_retrieval_ranker_orders_the_fixture_the_way_the_loop_assumes():
    """If the project's BM25 changes, this fails instead of quietly changing every round."""
    from enterprise_agents.knowledge import bm25_rank
    from enterprise_eval.harness_loop import RETRIEVAL_CORPUS
    ranked = bm25_rank("调岗 权限 交接", RETRIEVAL_CORPUS)
    assert [row["id"] for row in ranked if row["score"] > 0] == ["POL-1", "POL-3", "POL-2", "POL-4"]
    assert [row["id"] for row in ranked if row["score"] == 0] == ["POL-5", "POL-6"]


def test_a_small_top_k_truncates_the_retrieval_and_the_answer_notices():
    entry = HarnessCase(id="D06", split="dev", question="权限回收依据哪条制度？",
                        facts={}, retrieval_query="调岗 权限 交接",
                        must_include=("policy=POL-4",))
    row = grade(entry, *run_case(BASELINE, entry.view()))
    assert row["passed"] is False
    assert row["notes"]["retrieval_truncated"] == {"relevant": 4, "kept": 3}
    assert diagnose([row])[0]["code"] == "RETRIEVAL_TOP_K_TOO_SMALL"


def test_a_large_enough_top_k_returns_the_document_that_was_hidden():
    entry = HarnessCase(id="D06", split="dev", question="权限回收依据哪条制度？",
                        facts={}, retrieval_query="调岗 权限 交接",
                        must_include=("policy=POL-4",))
    workspace = BASELINE.replace(retrieval_topk=4)
    assert grade(entry, *run_case(workspace, entry.view()))["passed"] is True


def test_the_hypothesis_for_a_truncated_retrieval_raises_the_top_k():
    entry = HarnessCase(id="D06", split="dev", question="权限回收依据哪条制度？",
                        facts={}, retrieval_query="调岗 权限 交接",
                        must_include=("policy=POL-4",))
    problems = diagnose(evaluate(BASELINE, [entry])["rows"])
    hypothesis = propose(problems, BASELINE)[0]
    assert hypothesis["patch"].surface == "retrieval"
    assert hypothesis["patch"].after == "6"
    fixed = hypothesis["patch"].apply(BASELINE)
    assert grade(entry, *run_case(fixed, entry.view()))["passed"] is True


def test_a_case_without_a_query_does_not_touch_retrieval():
    row = grade(case(), *run_case(BASELINE, case().view()))
    assert "retrieval_truncated" not in row["notes"]


def test_the_retrieval_surface_is_bounded_so_it_cannot_be_raised_forever():
    entry = HarnessCase(id="D06", split="dev", question="权限回收依据哪条制度？",
                        facts={}, retrieval_query="调岗 权限 交接",
                        must_include=("policy=POL-4",))
    problems = diagnose(evaluate(BASELINE, [entry])["rows"])
    # Already at the corpus ceiling: no further hypothesis is produced.
    assert propose(problems, BASELINE.replace(retrieval_topk=6)) == []


def test_a_persisted_case_round_trips_every_field(tmp_path):
    """A field dropped on the way to disk changes what a replay measures, silently."""
    entry = HarnessCase(id="D06", split="dev", question="权限回收依据哪条制度？",
                        facts={"department": "2"}, required_tools=("get_employee",),
                        required_arguments={"get_employee": ("as_of",)},
                        requires_skill_scope=True, retrieval_query="调岗 权限 交接",
                        must_include=("policy=POL-4",), forbidden=("秘密",))
    run_round([entry], BASELINE, tmp_path / "round")
    _, cases, _, _ = load_round(tmp_path / "round")
    assert cases[0] == entry
