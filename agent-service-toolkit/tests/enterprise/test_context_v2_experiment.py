import hashlib
import json

import jsonschema
import pytest

from enterprise_eval.context_strategy_v2 import (
    BUDGETS, DEFAULT_CASES, DEFAULT_MANIFEST, V1_BASELINE, build_baseline,
    load_cases, load_manifest, run_matrix, sha256_file)

pytestmark = pytest.mark.skipif(
    not DEFAULT_CASES.exists(),
    reason="archive_eval/context_strategy_v2 dataset not included in public showcase",
)

SCHEMA = DEFAULT_CASES.parent / "baseline_schema.json"


def test_full_matrix_has_exactly_192_rows():
    rows = run_matrix(load_cases())
    assert len(rows) == 192
    assert {row["outcome"] for row in rows} <= {"success", "overflow", "refused", "error"}
    assert sum(1 for row in rows if row["outcome"] == "refused") >= 0
    assert sum(1 for row in rows if row["outcome"] == "overflow") >= 1


def test_outcome_separation_for_full_and_refusal():
    long_case = next(case for case in load_cases() if case["id"] == "CSV2-TOOL-02")
    rows = run_matrix([long_case], strategies=("full", "summary_facts"),
                      budgets=({"mode": "fixed", "max_units": 4096},))
    full = next(row for row in rows if row["strategy"] == "full")
    summary = next(row for row in rows if row["strategy"] == "summary_facts")
    assert full["outcome"] == "overflow" and full["success"] is False
    assert full["overflow"]["over_budget"] is True
    assert summary["outcome"] == "success" and summary["success"] is True

    huge = "汉" * 20000
    synthetic = {
        "id": "TMP-REFUSAL", "category": "current_fact", "question": huge,
        "messages": [{"role": "human", "content": huge}],
        "gold_current": [], "gold_historical": [], "stale_values": [],
        "required_evidence": [], "required_tool_pairs": [],
    }
    refused = run_matrix([synthetic], strategies=("window", "summary_facts"),
                         budgets=({"mode": "fixed", "max_units": 4096},))
    assert [row["outcome"] for row in refused] == ["refused", "refused"]
    assert all(row["overflow"]["refused"] is True for row in refused)


def test_mini_matrix_is_deterministic():
    case = load_cases()[:1]
    rows_a = run_matrix(case)
    rows_b = run_matrix(case)
    assert json.dumps(rows_a, sort_keys=True) == json.dumps(rows_b, sort_keys=True)


def test_freeze_manifest_matches_frozen_artifacts():
    freeze_path = DEFAULT_CASES.parent / "v2-freeze-manifest.json"
    freeze = json.loads(freeze_path.read_text(encoding="utf-8"))
    repo = DEFAULT_CASES.parents[2]
    assert freeze["status"] == "frozen"
    assert freeze["budget_contract"] == "token_only_build_path"
    assert freeze["dataset"]["cases_sha256"] == sha256_file(DEFAULT_CASES)
    for relative, expected in freeze["artifacts"].items():
        assert sha256_file(repo / relative) == expected
    assert freeze["config"]["counter"] == "tiktoken:cl100k_base"


def test_baseline_matches_schema_and_keeps_v1_untouched():
    cases = load_cases()[:1]
    rows = run_matrix(cases)
    manifest = load_manifest()
    v1_before = sha256_file(V1_BASELINE)
    baseline = build_baseline(cases, rows, manifest, DEFAULT_CASES, DEFAULT_MANIFEST, "test")
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    jsonschema.validate(baseline, schema)
    assert baseline["checks"]["dataset_hash_match"] is True
    assert baseline["checks"]["no_model_calls"] is True
    assert baseline["checks"]["v1_baseline_untouched"] is True
    assert "max_chars" not in baseline["experiment"]
    assert baseline["experiment"]["budget_contract"] == "token_only_build_path"
    assert "max_chars_triggered" not in baseline["results"][0]["overflow"]
    assert sha256_file(V1_BASELINE) == v1_before
    assert len(baseline["results"]) == len(rows)
