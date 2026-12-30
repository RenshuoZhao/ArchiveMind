import importlib.util
from pathlib import Path

import pytest

EVAL = Path(__file__).resolve().parents[3] / 'personnel-workflow/eval/multi-chunk-retrieval-20261128'
_METRICS_PATH = EVAL / 'metrics.py'
if not _METRICS_PATH.is_file():
    pytest.skip("Optional private multi-chunk eval script not present in public checkout", allow_module_level=True)
_spec = importlib.util.spec_from_file_location('mc_metrics', _METRICS_PATH)
metrics = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(metrics)


def row(source, chunk, score=0.0):
    return {'id': chunk, 'title': source, 'content': chunk, 'score': score,
            'provenance': {'source_id': source, 'source_version': '1',
                           'source_sha256': 'h', 'chunk_index': 0, 'chunk_count': 1}}


def test_source_recall_counts_distinct_parents():
    rows = [row('A', 'A1'), row('A', 'A2'), row('B', 'B1')]
    assert metrics.source_recall(rows, ['A', 'B'], 3) == 1.0
    assert metrics.source_recall(rows, ['A', 'C'], 3) == 0.5
    assert metrics.source_recall(rows, ['C'], 3) == 0.0


def test_source_recall_uses_only_the_top_k_window():
    rows = [row('A', 'A1'), row('B', 'B1'), row('C', 'C1')]
    assert metrics.source_recall(rows, ['C'], 2) == 0.0
    assert metrics.source_recall(rows, ['C'], 3) == 1.0


def test_chunk_recall_is_chunk_level_not_source_level():
    rows = [row('A', 'A1'), row('B', 'B1')]
    assert metrics.chunk_recall(rows, ['A1'], 2) == 1.0
    assert metrics.chunk_recall(rows, ['A1', 'A2'], 2) == 0.5


def test_parent_diversity_uses_k_as_denominator_not_returned_rows():
    rows = [row('A', 'A1')]
    assert metrics.parent_diversity(rows, 3) == pytest.approx(1 / 3)
    assert metrics.returned_rows(rows, 3) == 1


def test_duplicate_ratio_complements_diversity():
    rows = [row('A', 'A1'), row('A', 'A2'), row('B', 'B1')]
    diversity = metrics.parent_diversity(rows, 3)
    assert metrics.duplicate_ratio(rows, 3) == pytest.approx(1 - diversity)
    assert metrics.duplicate_ratio(rows, 3) == pytest.approx(1 / 3)


def test_evidence_coverage_any_needs_one_member():
    rows = [row('A', 'A1')]
    groups = [{'match_mode': 'any', 'chunk_ids': ['A1', 'B1']}]
    assert metrics.evidence_coverage(rows, groups, 1) == 1.0


def test_evidence_coverage_all_needs_every_member():
    rows = [row('A', 'A1')]
    groups = [{'match_mode': 'all', 'chunk_ids': ['A1', 'A2']}]
    assert metrics.evidence_coverage(rows, groups, 1) == 0.0
    rows.append(row('A', 'A2'))
    assert metrics.evidence_coverage(rows, groups, 2) == 1.0


def test_evidence_coverage_mixes_modes():
    rows = [row('A', 'A1'), row('B', 'B1')]
    groups = [{'match_mode': 'all', 'chunk_ids': ['A1']},
              {'match_mode': 'all', 'chunk_ids': ['A1', 'C1']},
              {'match_mode': 'any', 'chunk_ids': ['B1', 'D1']}]
    assert metrics.evidence_coverage(rows, groups, 2) == pytest.approx(2 / 3)


def test_evidence_complete_rate_counts_only_full_coverage():
    assert metrics.evidence_complete_rate([{'evidence_coverage': 1.0},
                                           {'evidence_coverage': 0.5},
                                           {'evidence_coverage': 1.0}]) == pytest.approx(2 / 3)
    assert metrics.evidence_complete_rate([{'evidence_coverage': 0.0}]) == 0.0


def test_evidence_complete_rate_rejects_bad_rows():
    with pytest.raises(ValueError):
        metrics.evidence_complete_rate([])
    with pytest.raises(ValueError):
        metrics.evidence_complete_rate([{'evidence_coverage': 1.5}])
    with pytest.raises(ValueError):
        metrics.evidence_complete_rate([{'other': 1}])


@pytest.mark.parametrize('k', [0, -1, 2.5, '3', None])
def test_invalid_k_is_rejected(k):
    with pytest.raises(ValueError):
        metrics.parent_diversity([row('A', 'A1')], k)


def test_empty_gold_is_rejected():
    with pytest.raises(ValueError):
        metrics.source_recall([row('A', 'A1')], [], 1)
    with pytest.raises(ValueError):
        metrics.chunk_recall([row('A', 'A1')], [], 1)
    with pytest.raises(ValueError):
        metrics.evidence_coverage([row('A', 'A1')], [], 1)


def test_invalid_match_mode_and_empty_group_are_rejected():
    with pytest.raises(ValueError):
        metrics.evidence_coverage([row('A', 'A1')], [{'match_mode': 'some', 'chunk_ids': ['A1']}], 1)
    with pytest.raises(ValueError):
        metrics.evidence_coverage([row('A', 'A1')], [{'match_mode': 'all', 'chunk_ids': []}], 1)


def test_evaluate_query_returns_every_metric():
    query = {
        'gold_sources': ['A', 'B'],
        'gold_chunks': [{'chunk_id': 'A1'}, {'chunk_id': 'B1'}],
        'required_evidence': [
            {'id': 'E1', 'match_mode': 'all',
             'group': [{'chunk_id': 'A1'}, {'chunk_id': 'B1'}]},
        ],
        'multi_chunk_required': True,
    }
    rows = [row('A', 'A1'), row('B', 'B1')]
    measured = metrics.evaluate_query(rows, query, 3)
    assert measured == {
        'source_recall': 1.0,
        'chunk_recall': 1.0,
        'evidence_coverage': 1.0,
        'parent_diversity': pytest.approx(2 / 3),
        'duplicate_ratio': pytest.approx(1 / 3),
        'returned_rows': 2,
        'multi_chunk_required': True,
    }


def test_metrics_stay_within_bounds():
    rows = [row('A', 'A1')]
    for k in (1, 3, 10):
        assert 0.0 <= metrics.parent_diversity(rows, k) <= 1.0
        assert 0.0 <= metrics.duplicate_ratio(rows, k) <= 1.0
