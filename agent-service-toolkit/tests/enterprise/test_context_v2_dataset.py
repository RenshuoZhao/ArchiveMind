import hashlib
import json

import pytest

from enterprise_eval import context_metrics as metrics
from enterprise_eval.context_strategy_v2 import (
    DEFAULT_CASES, DEFAULT_MANIFEST, SYSTEM, load_cases, load_manifest,
    to_messages, validate_case, sha256_file)

pytestmark = pytest.mark.skipif(
    not DEFAULT_CASES.exists(),
    reason="archive_eval/context_strategy_v2 dataset not included in public showcase",
)


def test_dataset_shape_and_manifest_hash():
    cases = load_cases(DEFAULT_CASES)
    manifest = load_manifest(DEFAULT_MANIFEST)
    assert len(cases) == 12
    assert manifest["dataset_version"] == "CSV2-20261128-v1"
    assert manifest["status"] == "frozen"
    assert manifest["sha256"] == sha256_file(DEFAULT_CASES)
    assert manifest["cases"] == 12
    assert manifest["categories"] == {
        "change_tracking": 3, "current_fact": 3, "historical_fact": 2,
        "multi_turn": 2, "tool_integrity": 2}
    assert len(manifest["per_case"]) == 12


def test_each_case_is_frozen_traceable_and_within_target():
    cases = load_cases(DEFAULT_CASES)
    for case in cases:
        assert case["version"] == "CSV2-20261128-v1"
        assert case["status"] == "frozen"
        messages = to_messages(case["messages"])
        validate_case(case, messages)
        units = metrics.context_units(SYSTEM, messages, "")
        assert case["token_profile"]["measured"] == units["total"]
        assert case["token_profile"]["measured_chars"] == units["chars_total"]
        assert case["token_profile"]["target_min"] <= units["total"] <= case["token_profile"]["target_max"]
        assert case["provenance"]["source"] == "new v2 authoring"
        assert case["labels"]["human_semantic_label"] is None


def test_manifest_per_case_hashes_match_file():
    manifest = load_manifest(DEFAULT_MANIFEST)
    raw_lines = [line for line in DEFAULT_CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_lines) == 12
    for line, item in zip(raw_lines, manifest["per_case"]):
        assert hashlib.sha256(line.encode()).hexdigest() == item["sha256"]


def test_long_cases_cover_16384_without_a_character_budget_contract():
    cases = load_cases(DEFAULT_CASES)
    long_cases = [case for case in cases if case["token_profile"]["measured"] > 16384]
    assert len(long_cases) >= 2
    manifest = load_manifest(DEFAULT_MANIFEST)
    assert "max_chars" not in manifest
    assert manifest["budget_contract"] == "token_only_build_path"
    assert all(case["token_profile"]["measured_chars"] > 0 for case in cases)


def test_questions_do_not_leak_evidence_ids_or_answer_paths():
    for case in load_cases(DEFAULT_CASES):
        question = case["question"]
        assert "SRC:" not in question
        for group in case["required_evidence"]:
            for source in group:
                assert source not in question
        for fact in case["gold_current"] + case["gold_historical"]:
            assert fact["path"] not in question
