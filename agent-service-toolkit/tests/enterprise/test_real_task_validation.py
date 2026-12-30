import hashlib
import json

import pytest

from enterprise_eval.real_task_validation import (
    CASES, DATA_DIR, MANIFEST, SNAPSHOT, analyze_dropped_pairs, load_cases,
    load_evidence, load_manifest, load_snapshot, run_analysis, validate_dataset)

pytestmark = pytest.mark.skipif(
    not SNAPSHOT.exists(),
    reason="archive_eval/real_task_validation_v1 snapshot not included in public showcase",
)


def test_dataset_and_snapshot_validate():
    result = validate_dataset()
    assert result["ok"] is True, result["issues"]
    assert result["cases"] == 7
    assert result["evidence"] == 12
    assert len(load_cases()) == 7
    assert len(load_snapshot()["tables"]["employee"]) == 7
    assert len(load_evidence()) == 12


def test_manifest_hashes_and_categories():
    manifest = load_manifest()
    assert manifest["dataset_version"] == "RTV1-20261128-v1"
    assert manifest["cases_sha256"] == hashlib.sha256(CASES.read_bytes()).hexdigest()
    assert manifest["cases"] == 7
    assert manifest["categories"] == {
        "fact_conflict": 1, "material_backfill": 1, "multi_tool_association": 1,
        "multiple_transfers": 1, "review_state_fault": 1,
        "same_name_disambiguation": 1, "transfer_history": 1}
    lines = [line for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 7
    for line, item in zip(lines, manifest["per_case"]):
        assert hashlib.sha256(line.encode()).hexdigest() == item["sha256"]


def test_manifest_artifacts_match_files():
    manifest = load_manifest()
    assert manifest["freeze_id"] == "real-task-validation-v1-RTV1-20261128-v1-freeze1"
    for name, expected in manifest["artifacts"].items():
        assert hashlib.sha256((DATA_DIR / name).read_bytes()).hexdigest() == expected


def test_toolchain_support_matches_cases():
    support = json.loads((DATA_DIR / "toolchain_support.json").read_text(encoding="utf-8"))
    assert support["dataset_version"] == "RTV1-20261128-v1"
    assert len(support["cases"]) == 7
    for item in support["cases"]:
        assert item["static_supported"] is True
        assert item["runtime_verified"] is False
        for tool in item["expected_tools"]:
            assert tool in support["tools"]
    assert any("isolated HTTP fixture" in gap for gap in support["gaps"])


def test_dropped_pair_analysis_finds_window_loss_on_gold_trace():
    case = next(case for case in load_cases() if case["id"] == "RTV1-004")
    rows = analyze_dropped_pairs(case, budgets=(8192,),
                                 strategies=("summary_trace", "window"))
    window = next(row for row in rows if row["strategy"] == "window")
    summary = next(row for row in rows if row["strategy"] == "summary_trace")
    assert window["dropped_evidence_bearing"] >= 1
    assert window["dropped_gold_bearing"] >= 1
    assert "dropped" in summary
    # Do not assert strategy superiority; this is a gold-trace pre-flight only.


def test_full_analysis_report_has_expected_shape():
    report = run_analysis()
    assert report["schema_version"] == "real-task-validation-dropped-pairs/v1"
    assert report["real_model_calls"] == 0
    assert len(report["rows"]) == 42
    assert report["summary"]["rows_with_dropped_evidence"] >= 1
    assert (DATA_DIR / "dropped_pair_report.json").exists()
