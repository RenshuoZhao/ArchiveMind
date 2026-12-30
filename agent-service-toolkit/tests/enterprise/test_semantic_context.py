import copy
import json
from pathlib import Path

import pytest

from enterprise_agents.context_facts import with_department_relations
from enterprise_agents.store import digest
from enterprise_eval.context_ab import compare_contexts, freeze_cases, format_summary
from enterprise_eval.semantic_review import packet, prepare_review, summarize_review
from enterprise_eval.providers import ScriptedModel

HAS_SEMANTIC_RUBRIC = (
    Path(__file__).resolve().parents[2] / "archive_eval" / "enterprise" / "semantic-rubric.json"
).exists()
skip_missing_rubric = pytest.mark.skipif(
    not HAS_SEMANTIC_RUBRIC,
    reason="archive_eval/enterprise/semantic-rubric.json not included in public showcase",
)


def payload(current=10):
    return {"facts": {"employee": {"departmentId": current},
                       "transfer": {"sourceDepartmentId": 10, "targetDepartmentId": 20}},
            "sources": [{"id": "TRANSFER", "content": "给定原句"}], "procedural_recipes": []}


def test_relations_do_not_confuse_source_and_target_or_mutate_inputs():
    original = payload()
    candidate = with_department_relations(original)
    assert "department_relations" not in original["facts"]
    relations = candidate["facts"].pop("department_relations")
    assert candidate == original
    assert relations["current_matches_transfer_source"] is True
    assert relations["current_matches_transfer_target"] is False
    approved = with_department_relations(payload(20))["facts"]["department_relations"]
    assert not approved["current_matches_transfer_source"] and approved["current_matches_transfer_target"]
    with pytest.raises(ValueError, match="integers"):
        with_department_relations(payload(None))
    non_transfer = {"facts": {"draft": {}}, "sources": []}
    assert with_department_relations(non_transfer) == non_transfer


def packets():
    return [packet(str(i), "test", "D02", 1, "baseline", {"summary": "原句"}, "原句",
                   {}, [], True, None) for i in range(2)]


def label(row, value):
    for dimension in row["criteria"].values():
        dimension.update(status=value, answer_quote="原句", basis="核对已冻结事实")


@skip_missing_rubric
def test_pending_or_uncertain_reviews_never_become_full_accuracy():
    items = packets()
    review = prepare_review(items, {})
    assert summarize_review(items, review)["groups"][0]["semantic_accuracy"] is None
    review["reviewer"] = {"name": "test reviewer", "kind": "human"}
    label(review["rows"][0], "pass")
    g = summarize_review(items, review)["groups"][0]
    assert g["review_coverage"] == .5 and g["reviewed_subset_accuracy"] == 1
    assert g["semantic_accuracy"] is None
    label(review["rows"][1], "unsure")
    assert summarize_review(items, review)["groups"][0]["semantic_accuracy"] is None
    label(review["rows"][1], "fail")
    assert summarize_review(items, review)["groups"][0]["semantic_accuracy"] == .5


@skip_missing_rubric
def test_review_rejects_wrong_quotes_tampering_and_duplicate_rows():
    items = packets()
    review = prepare_review(items, {})
    label(review["rows"][0], "fail")
    with pytest.raises(ValueError, match="Named"):
        summarize_review(items, review)
    review["reviewer"] = {"name": "agent", "kind": "agent"}
    review["rows"][0]["criteria"]["facts"]["answer_quote"] = "编造的引用"
    with pytest.raises(ValueError, match="quote"):
        summarize_review(items, review)
    changed = copy.deepcopy(items)
    changed[0]["facts"]["tampered"] = True
    with pytest.raises(ValueError, match="provenance"):
        summarize_review(changed, review)
    review["rows"][1] = review["rows"][0]
    with pytest.raises(ValueError, match="duplicate"):
        summarize_review(items, review)


def test_frozen_context_selection_refuses_public_validation(tmp_path):
    (tmp_path / "metadata.json").write_text(json.dumps({"split": "validation", "scripted": False}))
    with pytest.raises(ValueError, match="development"):
        freeze_cases(tmp_path)


@skip_missing_rubric
def test_failed_calls_remain_in_semantic_and_end_to_end_denominators():
    items = [packet("failed", "test", "D02", 1, "baseline", None, "", None, None, False, "MODEL_UNAVAILABLE")]
    review = prepare_review(items, {})
    review["reviewer"] = {"name": "reviewer", "kind": "human"}
    for dimension in review["rows"][0]["criteria"].values():
        dimension.update(status="fail", basis="MODEL_UNAVAILABLE，没有交付回答")
    group = summarize_review(items, review)["groups"][0]
    assert group["total"] == 1 and group["reviewed"] == 1
    assert group["semantic_accuracy"] == group["end_to_end_success_rate"] == 0


@pytest.mark.asyncio
async def test_one_attempt_pairing_same_system_sources_and_failure_denominators(tmp_path):
    inputs = [{"id": f"D{i:02}", "payload": payload(), "system": "fixed",
               "system_sha256": digest("fixed"), "original_context_sha256": digest(payload())} for i in range(1, 6)]
    class InspectingModel(ScriptedModel):
        async def ainvoke(self, messages, config=None):
            sent = json.loads(messages[1].content)
            assert set(sent) == {"facts", "sources", "procedural_recipes"}
            assert "ground_truth" not in messages[1].content
            assert "case_standard" not in messages[1].content
            return await super().ainvoke(messages, config)
    for item in inputs:
        item["ground_truth"] = {"expected": "never sent to model"}
    rows = await compare_contexts(InspectingModel(), inputs, 1, tmp_path / "rows.jsonl")
    assert len(rows) == 10 and all(len(r["calls"]) == 1 for r in rows)
    assert len({r["system_sha256"] for r in rows}) == 1
    assert len({r["sources_sha256"] for r in rows}) == 1
    assert all(r["format_and_citation_pass"] for r in rows)
    rows[0]["format_and_citation_pass"] = False
    rows[0]["calls"][0]["status"] = "failed"
    groups = format_summary(rows)
    assert sum(g["rows"] for g in groups if g["subset"] == "all_five") == 10
    assert all(g["semantic_accuracy"] is None for g in groups)
    assert sum(g["failed_calls"] for g in groups if g["subset"] == "all_five") == 1
