"""The three ported RRSI regularizers, checked against the behaviour they claim."""
import pytest

from enterprise_eval.harness_loop import HarnessCase, Workspace
from enterprise_eval.harness_session import load_edits, run_session
from enterprise_eval.rrsi_schedule import budget_table, edit_budget
from enterprise_eval.rrsi_selection import (RrsiConfig, cost_rule, estimate_delta, judge,
                                            novelty, relative_cost_change)

BASELINE = Workspace(prompt="你是人事档案助手。", tool_description="get_employee(employee_id) 读取员工。")

CONTEXT_CASE = HarnessCase(id="D01", split="dev", question="哪个部门，何时生效？",
                           facts={"department": "2", "effective": "2024-03-01"},
                           must_include=("department=2", "effective=2024-03-01"))
SKILL_CASE = HarnessCase(id="D03", split="dev", question="适用边界？",
                         facts={"department": "2"}, requires_skill_scope=True,
                         must_include=("scope=declared",))
# Two cases nothing in the workspace can fix, so a context patch moves dev from 0/3 to 1/3
# and the score gain stays inside a large delta.
UNFIXABLE = [
    HarnessCase(id="D02", split="dev", question="依据哪条制度？", facts={"a": "1"},
                must_include=("policy=POL-1",)),
    HarnessCase(id="D04", split="dev", question="另一条制度？", facts={"b": "2"},
                must_include=("policy=POL-2",)),
]
THREE_CASES = [CONTEXT_CASE] + UNFIXABLE
# Two cases nothing in the workspace can fix, so a context patch moves dev from 0/3 to 1/3
# and the score gain stays inside a large delta.
UNFIXABLE = [
    HarnessCase(id="D02", split="dev", question="依据哪条制度？", facts={"a": "1"},
                must_include=("policy=POL-1",)),
    HarnessCase(id="D04", split="dev", question="另一条制度？", facts={"b": "2"},
                must_include=("policy=POL-2",)),
]
THREE_CASES = [CONTEXT_CASE] + UNFIXABLE


# --- schedule -------------------------------------------------------------------------

def test_the_budget_starts_wide_and_anneals_down():
    table = budget_table(6, 1, 3)
    assert table[0] == 3 and table[-1] == 2
    assert table == sorted(table, reverse=True), "b_t must be non-increasing"


def test_the_last_round_reaches_the_minimum():
    assert edit_budget(20, 20, 1, 4) == 1
    assert edit_budget(0, 20, 1, 4) == 4


def test_a_zero_length_run_does_not_divide_by_zero():
    assert edit_budget(0, 0, 1, 4) == 4


# --- delta ----------------------------------------------------------------------------

def test_the_noise_floor_grows_when_evidence_is_thin():
    """Three cases cannot resolve what 178 trials can — the floor has to say so."""
    thin = estimate_delta(0.87, 3)
    thick = estimate_delta(0.87, 178)
    assert thin > thick
    assert thick < 0.06 < thin


def test_delta_is_bounded_even_for_degenerate_inputs():
    assert estimate_delta(0.0, 0) == 1.0
    assert estimate_delta(1.0, 10) >= 0.0


# --- selection ------------------------------------------------------------------------

def test_a_gain_above_delta_must_pay_for_its_cost():
    config = RrsiConfig(delta=0.05, beta0=0.10, beta1=10.0)
    ok, why = cost_rule(0.20, 0.05, 0, config.delta, config)
    assert ok and "预算" in why
    bad, why = cost_rule(0.20, 5.0, 0, config.delta, config)
    assert not bad and ">" in why


def test_a_gain_inside_delta_is_judged_by_the_shaped_score():
    """RRSI's coding instance sets w_s = 0: inside the band, a score gain alone is not enough."""
    config = RrsiConfig(delta=0.40, w_s=0.0, w_c=1.0, w_n=1.0)
    ok, why = cost_rule(0.30, 0.0, 0, config.delta, config)
    assert not ok and "整形分" in why
    # A token saving clears it without any score gain.
    saving, _ = cost_rule(0.30, -0.20, 0, config.delta, config)
    assert saving


def test_novelty_counts_only_structural_components():
    assert novelty(["skill"], {}) == 1
    assert novelty(["context_mgmt", "prompt"], {}) == 0
    assert novelty(["skill"], {"skill": 1}) == 0


def test_relative_cost_change_is_relative():
    assert relative_cost_change(120, 100) == pytest.approx(0.2)
    assert relative_cost_change(120, 0) == 0.0


def test_the_floor_rejects_a_score_below_the_best_seen():
    decision = judge(score=0.5, cost=100, incumbent_score=0.5, incumbent_cost=100,
                     s_star=0.9, components=["prompt"], config=RrsiConfig(delta=0.2))
    assert not decision.admissible
    assert "噪声下限" in decision.reason


def test_a_domain_guard_blocks_a_candidate_that_otherwise_passes():
    decision = judge(score=0.9, cost=100, incumbent_score=0.5, incumbent_cost=100,
                     s_star=0.9, components=["prompt"],
                     config=RrsiConfig(delta=0.2, beta0=10, beta1=10),
                     guard_failures=["回归退化 2→1"])
    assert not decision.admissible and "守卫" in decision.reason


def test_an_admissible_candidate_says_why():
    decision = judge(score=0.9, cost=100, incumbent_score=0.5, incumbent_cost=100,
                     s_star=0.9, components=["prompt"],
                     config=RrsiConfig(delta=0.2, beta0=10, beta1=10))
    assert decision.admissible and decision.reason.startswith("可接受")


# --- end to end -----------------------------------------------------------------------

def test_a_within_band_gain_is_rejected_when_it_buys_nothing(tmp_path):
    """dev +1/3 = 0.33 sits inside delta 0.40, costs nothing new, touches no new machinery.

    The old rule (`dev delta > 0`) would have accepted this. That is exactly the noise the
    floor exists to reject.
    """
    config = RrsiConfig(delta=0.40, w_s=0.0, w_c=1.0, w_n=1.0)
    summary = run_session(THREE_CASES, BASELINE, tmp_path / "s", rrsi=config, b_max=1)
    assert summary["rounds"] == 1 and summary["stopped_by"] == "rrsi_rejected"
    entry = load_edits(tmp_path / "s")[0]
    assert entry["accepted"] is False and entry["reason"] == "rrsi_rejected"
    assert entry["rrsi"]["admissible"] is False


def test_a_within_band_gain_is_admitted_when_it_touches_new_machinery(tmp_path):
    """Same band, but the edit touches `skill`, which is structural in RRSI's vocabulary.

    w_c is set to 0 here to isolate the novelty term; this is not a recommended config, it
    is a probe of one mechanism.
    """
    config = RrsiConfig(delta=0.60, w_s=0.0, w_c=0.0, w_n=1.0)
    summary = run_session([SKILL_CASE], BASELINE, tmp_path / "s", rrsi=config, b_max=1)
    entry = load_edits(tmp_path / "s")[0]
    assert entry["accepted"] is True
    assert entry["rrsi"]["novelty"] == 1


def test_a_gain_above_the_floor_is_still_accepted(tmp_path):
    config = RrsiConfig(delta=0.10, beta0=10.0, beta1=10.0)
    summary = run_session([CONTEXT_CASE], BASELINE, tmp_path / "s", rrsi=config, b_max=1)
    assert summary["rounds"] == 1
    assert load_edits(tmp_path / "s")[0]["accepted"] is True


def test_the_session_records_which_regularizers_were_active(tmp_path):
    summary = run_session([CONTEXT_CASE], BASELINE, tmp_path / "s",
                          rrsi=RrsiConfig(delta=0.10), b_max=1)
    assert summary["rrsi"]["delta"] == 0.10 and summary["rrsi"]["cost_unit"] == "instruction_chars"
    assert "s_star" in summary


def test_without_rrsi_the_old_rule_still_applies(tmp_path):
    """Backwards compatibility: no config means the previous behaviour, unchanged."""
    summary = run_session([CONTEXT_CASE], BASELINE, tmp_path / "s")
    assert summary["rrsi"] is None
    assert load_edits(tmp_path / "s")[0]["reason"] == "dev_gain"
