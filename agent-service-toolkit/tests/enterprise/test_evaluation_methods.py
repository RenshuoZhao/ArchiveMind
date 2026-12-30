from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from enterprise_agents.store import digest, encode
from enterprise_agents.context_facts import with_department_relations
from enterprise_eval.judge import prelabel
from enterprise_eval.pairwise import prepare_pairs, summarize_pairs
from enterprise_eval.replay import output_check, replay_ledger, replay_run
from enterprise_eval.semantic_review import packet, prepare_review
from enterprise_eval.statistics import cluster_interval, kappa, paired_delta, review_agreement
from test_enterprise import Business, Model, create

HAS_SEMANTIC_RUBRIC = (
    Path(__file__).resolve().parents[2] / "archive_eval" / "enterprise" / "semantic-rubric.json"
).exists()
skip_missing_rubric = pytest.mark.skipif(
    not HAS_SEMANTIC_RUBRIC,
    reason="archive_eval/enterprise/semantic-rubric.json not included in public showcase",
)


def packets():
    facts = {"value": 1, "employee": {"departmentId": 10},
             "transfer": {"sourceDepartmentId": 10, "targetDepartmentId": 20}}
    derived = with_department_relations({"facts": facts, "sources": []})["facts"]
    return [packet(f"{case}/{variant}", "model", case, 1, variant, {"summary": "给定原句"}, "给定原句",
        deepcopy(derived if variant == "structured" else facts),
        [{"id": "P", "content": "给定原句"}], True, None)
        for case in ("D01", "D02") for variant in ("baseline", "structured")]


def completed_review(items, name, labels, kind="human"):
    review = prepare_review(items, {})
    review["reviewer"] = {"name": name, "kind": kind}
    for row, status in zip(review["rows"], labels):
        for criterion in row["criteria"].values():
            criterion.update(status=status, answer_quote="给定原句", basis="对照给定事实")
    return review


def test_bootstrap_clusters_repeats_instead_of_counting_them_as_independent_cases():
    original = {"D01": [0, 0], "D02": [1, 1]}
    repeated = {"D01": [0] * 20, "D02": [1] * 20}
    a = cluster_interval(original, resamples=1000, seed=1)
    b = cluster_interval(repeated, resamples=1000, seed=1)
    assert a["estimate"] == .5 and a["ci"] == [0, 1]
    assert a["ci"] == b["ci"] and b["unique_cases"] == 2 and b["observations"] == 40


def test_degenerate_or_one_case_is_not_a_false_certainty_interval():
    a = cluster_interval({"D01": [1], "D02": [1]}, resamples=100)
    assert a["ci"] is None and a["degenerate_empirical_interval"] == [1, 1]
    assert cluster_interval({"D01": [0, 1]}, resamples=100)["ci"] is None
    assert cluster_interval({}, resamples=100)["estimate"] is None
    with pytest.raises(ValueError):
        cluster_interval({"D01": [float("nan")]})


def test_paired_delta_resamples_matched_differences_and_refuses_missing_rows():
    a = {("D01", 1): 0, ("D01", 2): 0, ("D02", 1): 1, ("D02", 2): 1}
    b = {key: 1 for key in a}
    result = paired_delta(a, b, resamples=1000)
    assert result["estimate"] == .5 and result["ci"] == [0, 1]
    with pytest.raises(ValueError, match="matched"):
        paired_delta(a, {("D01", 1): 1})


def test_kappa_matches_hand_calculation_and_handles_single_class():
    result = kappa(["pass", "pass", "fail", "fail"], ["pass", "fail", "fail", "fail"])
    assert result["observed_agreement"] == .75 and result["expected_agreement"] == .5
    assert result["kappa"] == .5
    assert kappa(["pass", "pass"], ["pass", "pass"])["kappa"] is None
    assert kappa([], [])["kappa"] is None


@skip_missing_rubric
def test_real_human_agreement_and_model_calibration_are_separate():
    items = packets()
    a = completed_review(items, "A", ["pass", "pass", "fail", "fail"])
    b = completed_review(items, "B", ["pass", "fail", "fail", "fail"])
    result = review_agreement(items, a, b)
    assert result["dimensions"]["facts"]["kappa"] == .5
    b["rows"][0]["criteria"]["facts"]["status"] = "pending"
    assert review_agreement(items, a, b)["dimensions"]["facts"]["unresolved_pairs"] == 1
    b["reviewer"]["kind"] = "agent"
    with pytest.raises(ValueError, match="real human"):
        review_agreement(items, a, b)
    calibration = review_agreement(items, a, b, calibration=True)
    assert calibration["kind"] == "judge_human_calibration"
    with pytest.raises(ValueError, match="distinct"):
        review_agreement(items, a, completed_review(items, " a ", ["pass"] * 4))


@skip_missing_rubric
def test_blind_pairing_hides_arm_names_checks_evidence_and_preserves_pending_labels():
    items = packets()
    blind, mapping, review = prepare_pairs(items, "model:baseline", "model:structured")
    assert "model:baseline" not in json.dumps(blind) and "profile" not in json.dumps(blind)
    summary = summarize_pairs(blind, mapping, review)
    assert summary["coverage"] == 0 and summary["elo"] is None
    review["reviewer"] = {"name": "reviewer", "kind": "human"}
    for row in review["rows"]:
        m = next(m for m in mapping if m["pair_id"] == row["pair_id"])
        row.update(winner="A" if m["A_arm"] == "model:baseline" else "B", basis="同一事实下回答更完整")
    assert summarize_pairs(blind, mapping, review)["elo"]["ratings"]["model:baseline"] > 1000
    changed = deepcopy(items)
    changed[1]["facts"]["value"] = 2
    with pytest.raises(ValueError, match="same complete"):
        prepare_pairs(changed, "model:baseline", "model:structured")


@skip_missing_rubric
def test_blind_pairs_reject_unmatched_and_duplicate_votes():
    items = packets()
    with pytest.raises(ValueError, match="unmatched"):
        prepare_pairs(items[:-1], "model:baseline", "model:structured")
    blind, mapping, review = prepare_pairs(items, "model:baseline", "model:structured")
    review["rows"][1] = deepcopy(review["rows"][0])
    with pytest.raises(ValueError, match="duplicate"):
        summarize_pairs(blind, mapping, review)


def test_replay_does_not_strip_fences_or_claim_unknown_sources_valid():
    raw = "```json\n{}\n```"
    call = {"status": "completed", "output_preview": raw, "output_sha256": hashlib.sha256(raw.encode()).hexdigest()}
    checked = output_check(call, None)
    assert checked["schema_pass"] is False and checked["citations_pass"] is None
    call["output_sha256"] = "changed"
    with pytest.raises(ValueError, match="hash"):
        output_check(call, [])
    assert output_check({"status": "failed"}, None)["output_available"] is False


@pytest.mark.asyncio
async def test_forensic_replay_reads_saved_spans_without_rerunning_model_or_business(tmp_path):
    from enterprise_agents.engine import Engine
    from enterprise_agents.store import Ledger
    store, model = Ledger(tmp_path / "ledger.sqlite3"), Model()
    task = create(store)
    ready = await Engine(store, model).run(task["id"], "hr", "HR", 0, Business().get)
    result = replay_ledger(store.path, task["id"], "hr")
    assert result["model_calls"] == result["business_writes"] == 0
    assert model.calls == 1 and result["snapshots"] and result["spans"]
    assert store.get(task["id"], "hr")["state"] == ready["state"]
    with pytest.raises(ValueError, match="owner"):
        replay_ledger(store.path, task["id"], "other")


@skip_missing_rubric
@pytest.mark.asyncio
async def test_judge_preserves_human_labels_and_rejects_invented_answer_quotes():
    from types import SimpleNamespace
    class Judge:
        async def ainvoke(self, messages, config):
            assert "model:baseline" not in messages[-1].content
            return SimpleNamespace(content=json.dumps({k: {"status": "pass", "answer_quote": "不存在的原句", "basis": "核对"}
                for k in ("facts", "policy", "decision", "grounding", "scope")}), usage_metadata={})
    items = packets()
    result = await prelabel(Judge(), items, [items[0]["id"]], "model:judge", {})
    assert not result["calls"][0]["accepted"]
    assert result["review"]["reviewer"]["kind"] == "agent"
    assert all(d["status"] == "pending" for d in result["review"]["rows"][0]["criteria"].values())


def test_structured_decoding_payload_is_explicit_and_keeps_non_thinking_option(monkeypatch):
    import langchain_openai
    from enterprise_eval.contracts import ModelProfile
    from enterprise_eval.providers import build_model
    monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **kw: kw)
    for mode, key in [("vllm-guided-json", "guided_json"), ("vllm-structured-outputs", "structured_outputs")]:
        p = ModelProfile(id="test", model="qwen", base_url="http://127.0.0.1:8000/v1",
                         structured_output=mode, enable_thinking=False)
        body = build_model(p)["extra_body"]
        assert key in body and body["chat_template_kwargs"]["enable_thinking"] is False
    with pytest.raises(ValueError):
        ModelProfile(id="test", model="qwen", base_url="http://localhost:8000", structured_output="guess")
