from enterprise_agents.retrieval_planner import merge_policies, supplementary_query
from enterprise_agents.knowledge import retrieve
from test_hybrid_knowledge import doc


def test_followup_is_fixed_and_only_for_uncovered_known_finding():
    assert supplementary_query(['MISSING_EMPLOYMENT_SOURCES'], [{'content': '权限规则'}]) == '材料 证明'
    assert supplementary_query(['MISSING_EMPLOYMENT_SOURCES'], [{'content': '材料规则'}]) is None
    assert supplementary_query(['untrusted user text'], []) is None


def test_merge_preserves_best_hits_and_includes_new_source_with_budget():
    first = [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}]
    second = [{'id': 'b', 'content': '材料'}, {'id': 'd', 'content': '材料规定'}]
    assert [x['id'] for x in merge_policies(first, second, terms=('材料', '证明'))] == ['a', 'b', 'd']


def test_irrelevant_or_duplicate_followup_does_not_displace_originals():
    first = [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}]
    second = [{'id': 'a', 'content': '材料'}, {'id': 'd', 'content': '权限规定'}]
    assert merge_policies(first, second, terms=('材料', '证明')) == first


def test_invalid_source_budget_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        merge_policies([], [], terms=('材料',), limit=0)


def test_followup_respects_parent_cap_and_backfills_originals():
    def chunk(identity, parent, content='权限'):
        return {'id': identity, 'content': content, 'provenance': {
            'source_id': parent, 'source_version': '1', 'source_sha256': 'hash'}}
    first = [chunk('a1', 'a'), chunk('b1', 'b'), chunk('c1', 'c')]
    duplicate_parent = chunk('a2', 'a', '补充材料')
    new_parent = chunk('d1', 'd', '补充材料')
    assert [p['id'] for p in merge_policies(first, [duplicate_parent], terms=('材料',), parent_limit=1)] == ['a1', 'b1', 'c1']
    assert [p['id'] for p in merge_policies(first, [duplicate_parent, new_parent], terms=('材料',), parent_limit=1)] == ['a1', 'b1', 'd1']
    assert [p['id'] for p in merge_policies(first, [duplicate_parent], terms=('材料',), parent_limit=2)] == ['a1', 'b1', 'a2']


def test_actual_followup_reapplies_acl_and_effective_date():
    corpus = [doc('public', '补充材料证明规则'), doc('private', '材料证明秘密', roles=['ADMIN']),
              doc('expired', '材料证明旧制度', valid_to='2024-01-01')]
    query = supplementary_query(['MISSING_EMPLOYMENT_SOURCES'], [{'content': '权限'}])
    rows = retrieve(query, business='material_review', role='HR', as_of='2025-01-01', corpus=corpus)
    assert [row['id'] for row in rows] == ['public']
