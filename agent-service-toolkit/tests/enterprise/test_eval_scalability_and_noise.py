"""Regression tests for scalability benchmark and dirty-input noise robustness harness."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def test_rag_scaling_smoke_100_to_1000():
    from eval_rag_scaling import run_scaling_experiment

    report = run_scaling_experiment(scales=(100, 1000))
    pts = report["points"]
    assert len(pts) == 2
    assert pts[0]["corpus_docs"] == 100
    assert pts[1]["corpus_docs"] == 1000
    assert all(p["gold_needle_hit_r3"] is True for p in pts)
    assert all(p["hybrid_warm_p95_ms"] > 0 for p in pts)


def test_noise_robustness_80_cases_all_axes():
    from eval_noise_robustness import main as run_noise

    report = run_noise()
    assert report["total_cases"] == 80
    axes = report["axes"]
    assert axes["pdf_kangxi_layout_noise"]["harness_nfkc_denoised_r1"] == 1.0
    assert axes["ocr_citation_fabrication_and_secrets"]["harness_citation_and_secret_block_rate"] == 1.0
    assert axes["expired_and_unauthorized_policy_decoys"]["harness_prefiltered_leak_rate"] == 0.0
    assert axes["malformed_dates_and_interval_conflicts"]["harness_deterministic_catch_rate"] == 1.0
