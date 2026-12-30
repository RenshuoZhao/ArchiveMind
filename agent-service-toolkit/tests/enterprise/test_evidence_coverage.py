import pytest

from enterprise_eval.evidence_coverage import evidence_recall


def test_alternative_sources_and_rank_limit():
    result = evidence_recall([["a", "a-alt"], ["b"]], ["a-alt", "a-alt", "b"], k=2,
                             retrieval_complete=True)
    assert result == {"status": "measured", "recall_at_k": 0.5, "covered": 1,
                      "required": 2, "missing_groups": [1]}
    assert evidence_recall([["a", "a-alt"], ["b"]], ["a-alt", "b"], k=2,
                           retrieval_complete=True)["recall_at_k"] == 1


def test_failure_is_unknown_but_empty_success_is_zero():
    assert evidence_recall([["a"]], None, k=1, retrieval_complete=False)["recall_at_k"] is None
    assert evidence_recall([["a"]], ["a"], k=1, retrieval_complete=False)["status"] == "unknown"
    assert evidence_recall([["a"]], [], k=1, retrieval_complete=True)["recall_at_k"] == 0


@pytest.mark.parametrize("groups,retrieved,k", [([], [], 1), ([[]], [], 1),
    ([["a"]], [], 0), ([["a"]], "a", 1), (["a"], [], 1)])
def test_invalid_contract_is_rejected(groups, retrieved, k):
    with pytest.raises(ValueError):
        evidence_recall(groups, retrieved, k=k, retrieval_complete=True)
