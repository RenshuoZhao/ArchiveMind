"""The parts of the answerer that decide *when to stop* and *what to carry over*.

Both were added for the P2 batch (docs/182) and both are spend/ledger decisions,
so they are asserted rather than eyeballed:

1. Cost is list price from the pinned table, peak windows included.
2. A missing usage block costs zero -- never an estimate.
3. Resume reads completed (case, iteration) pairs from a partial file.
4. Resume refuses nothing at read time but the caller checks batch identity;
   here we assert the pairs it hands back.
5. Orphan ledger files (capture rows with no answer) are dropped and counted,
   because re-running that sample would otherwise duplicate `call_seq 1..n`.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'run_case_pair.py'

pytestmark = pytest.mark.skipif(
    not SCRIPT.exists(),
    reason="scripts/run_case_pair.py not included in public showcase",
)


@pytest.fixture(scope='module')
def runner():
    spec = importlib.util.spec_from_file_location('run_case_pair_under_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PRICING = {
    'schema': 'eval.pricing/v1',
    'models': {'deepseek-flash': {
        'off_peak': {'cache_hit_input': 0.003, 'cache_miss_input': 0.15, 'output': 0.60},
        'peak': {'cache_hit_input': 0.006, 'cache_miss_input': 0.30, 'output': 1.20},
    }},
    'aliases': {'deepseek-chat': {'billed_as': 'deepseek-flash'}},
}


def test_alias_resolves_to_the_billed_model(runner, tmp_path):
    path = tmp_path / 'pricing.json'
    path.write_text(json.dumps(PRICING), encoding='utf-8')
    off_peak, peak = runner._load_rates(str(path), 'deepseek-chat')
    assert off_peak['cache_miss_input'] == 0.15
    assert peak['cache_miss_input'] == 0.30


def test_cost_splits_cache_hits_from_misses(runner):
    off_peak, peak = PRICING['models']['deepseek-flash']['off_peak'], PRICING['models']['deepseek-flash']['peak']
    usage = {'input_tokens': 1_000_000, 'cache_hit_tokens': 900_000, 'output_tokens': 0}
    # 0.9M at 0.003 + 0.1M at 0.15 = 0.0027 + 0.015
    assert runner._sample_cost(usage, datetime(2026, 11, 22, 12, tzinfo=timezone.utc),
                               off_peak, peak) == pytest.approx(0.0177, rel=1e-6)


def test_peak_window_doubles_the_price(runner):
    off_peak, peak = PRICING['models']['deepseek-flash']['off_peak'], PRICING['models']['deepseek-flash']['peak']
    usage = {'input_tokens': 1_000_000, 'cache_hit_tokens': 0, 'output_tokens': 0}
    # 2026-11-20 is a Friday; 02:00 UTC is inside the first peak window.
    peak_cost = runner._sample_cost(usage, datetime(2026, 11, 20, 2, tzinfo=timezone.utc), off_peak, peak)
    off_cost = runner._sample_cost(usage, datetime(2026, 11, 20, 12, tzinfo=timezone.utc), off_peak, peak)
    assert peak_cost == pytest.approx(off_cost * 2)
    # ... and the same clock time on a Saturday is off-peak.
    weekend = runner._sample_cost(usage, datetime(2026, 11, 21, 2, tzinfo=timezone.utc), off_peak, peak)
    assert weekend == pytest.approx(off_cost)


def test_missing_usage_costs_zero_not_an_estimate(runner):
    off_peak, peak = PRICING['models']['deepseek-flash']['off_peak'], PRICING['models']['deepseek-flash']['peak']
    assert runner._sample_cost(None, datetime(2026, 11, 20, 2, tzinfo=timezone.utc), off_peak, peak) == 0.0


def test_resume_reads_completed_pairs(runner, tmp_path):
    partial = tmp_path / 'partial.jsonl'
    partial.write_text('\n'.join([
        json.dumps({'kind': 'metadata', 'tag': 'candidate'}),
        json.dumps({'kind': 'case', 'case_id': 'BC-EMP-002', 'iteration': 1}),
        json.dumps({'kind': 'case', 'case_id': 'BC-EMP-002', 'iteration': 2}),
        json.dumps({'kind': 'case', 'case_id': 'BC-EVD-001', 'iteration': 1}),
    ]) + '\n', encoding='utf-8')
    done, rows = runner._completed_pairs(str(partial))
    assert done == {('BC-EMP-002', 1), ('BC-EMP-002', 2), ('BC-EVD-001', 1)}
    assert len(rows) == 3 and 'metadata' not in {r['kind'] for r in rows}


def test_orphan_capture_files_are_dropped_and_counted(runner, tmp_path):
    root = tmp_path / 'capture'
    run = 'scope-test'
    keep = root / run / 'candidate' / 'BC-EMP-002' / 'iter-1.jsonl'
    orphan = root / run / 'candidate' / 'BC-EMP-002' / 'iter-2.jsonl'
    keep.parent.mkdir(parents=True)
    keep.write_text('{"call_seq":1}\n{"call_seq":2}\n', encoding='utf-8')
    orphan.write_text('{"call_seq":1}\n', encoding='utf-8')

    dropped = runner._drop_orphan_captures(root, run, 'candidate', ['BC-EMP-002'], 3,
                                          {('BC-EMP-002', 1)})
    assert keep.exists(), 'a sample that already has an answer keeps its evidence'
    assert not orphan.exists(), 'a sample with no answer loses its half-written ledger'
    assert dropped == [{'path': str(orphan), 'records_dropped': 1}]


def test_orphan_cleanup_touches_nothing_it_does_not_own(runner, tmp_path):
    root = tmp_path / 'capture'
    unrelated = root / 'other-run' / 'candidate' / 'BC-EMP-002' / 'iter-2.jsonl'
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text('{"call_seq":1}\n', encoding='utf-8')
    assert runner._drop_orphan_captures(root, 'scope-test', 'candidate', ['BC-EMP-002'], 3, set()) == []
    assert unrelated.exists()
