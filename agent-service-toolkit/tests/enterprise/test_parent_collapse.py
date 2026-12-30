import copy

import pytest

from enterprise_agents.chunks import chunk_documents
from enterprise_agents.knowledge import collapse_by_parent, retrieve
from test_hybrid_knowledge import Embeddings, doc


def rows(*specs):
    """specs: (id, source_id, version, sha, score) -> ranked rows with provenance."""
    built = []
    for identity, source_id, version, sha, score in specs:
        built.append({'id': identity, 'title': source_id, 'content': identity, 'score': score,
                      'provenance': {'source_id': source_id, 'source_version': version,
                                     'source_sha256': sha, 'chunk_index': 0, 'chunk_count': 1}})
    return sorted(built, key=lambda row: (-row['score'], row['id']))


def test_single_parent_multiple_chunks_keeps_only_one(tmp_path):
    corpus = [doc('LONG', '材料核验条款。\n' * 200), doc('SHORT', '另一制度。')]
    result = retrieve('材料核验', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, limit=3)
    parents = [row['provenance']['source_id'] for row in result]
    assert parents.count('LONG') == 1
    assert len(parents) == len(set(parents))
    assert result[0]['retrieval']['parent_collapse']['dropped'] > 0


def test_clause_level_corpus_groups_by_declared_parent():
    """条款化语料：同 parent 的多节必须折叠成一条。

    构建器（scripts/knowledge_build/build_corpus.py）把每篇制度拆成若干节，
    每节的 id 是 `<parent>#sNN`，父文档写在 `parent_id` 里。若 chunks.py 不认这个字段，
    provenance.source_id 会退化成节 id，折叠永远不触发——这正是新语料首次接入时
    同一篇制度占满 top-3 的原因。
    """
    clause = '调岗须核验原部门权限交接记录。'
    corpus = [
        doc('POL-X#s01', clause, parent_id='POL-X'),
        doc('POL-X#s02', clause, parent_id='POL-X'),
        doc('POL-X#s03', clause, parent_id='POL-X'),
        doc('POL-Y', '另一份制度的条款。'),
    ]
    result = retrieve('调岗 权限交接', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, limit=3)
    parents = [row['provenance']['source_id'] for row in result]
    assert parents.count('POL-X') == 1
    assert len(parents) == len(set(parents))
    # 节 id 仍可回指，只是不再作为折叠键
    assert result[0]['provenance']['clause_id'] == result[0]['id']


def test_interleaved_parents_keep_the_best_chunk_each():
    ranked = rows(
        ('c1', 'A', '1', 'h', 9.0),
        ('c2', 'B', '1', 'h', 8.0),
        ('c3', 'A', '1', 'h', 7.0),
        ('c4', 'C', '1', 'h', 6.0),
        ('c5', 'B', '1', 'h', 5.0),
    )
    selected = collapse_by_parent(ranked, limit=3)
    assert [row['id'] for row in selected] == ['c1', 'c2', 'c4']
    assert {row['provenance']['source_id'] for row in selected} == {'A', 'B', 'C'}


def test_parent_limit_two_keeps_two_chunks_per_parent():
    ranked = rows(
        ('c1', 'A', '1', 'h', 9.0), ('c2', 'B', '1', 'h', 8.0),
        ('c3', 'A', '1', 'h', 7.0), ('c4', 'A', '1', 'h', 6.0),
    )
    selected = collapse_by_parent(ranked, limit=3, parent_limit=2)
    assert [row['id'] for row in selected] == ['c1', 'c2', 'c3']
    assert selected[0]['retrieval']['parent_collapse']['distinct_parents'] == 2


def test_same_source_id_with_different_version_is_not_collapsed():
    ranked = rows(
        ('v1c1', 'POL-X', '1', 'same', 9.0),
        ('v2c1', 'POL-X', '2', 'same', 8.0),
        ('v1c2', 'POL-X', '1', 'same', 7.0),
    )
    selected = collapse_by_parent(ranked, limit=3)
    assert [row['id'] for row in selected] == ['v1c1', 'v2c1']


def test_same_source_id_with_different_digest_is_not_collapsed():
    ranked = rows(
        ('h1c1', 'POL-Y', '1', 'digest-a', 9.0),
        ('h2c1', 'POL-Y', '1', 'digest-b', 8.0),
        ('h1c2', 'POL-Y', '1', 'digest-a', 7.0),
    )
    selected = collapse_by_parent(ranked, limit=3)
    assert [row['id'] for row in selected] == ['h1c1', 'h2c1']


def test_equal_scores_keep_the_incoming_order():
    ranked = [
        {'id': 'b1', 'score': 1.0, 'provenance': {'source_id': 'B'}},
        {'id': 'a1', 'score': 1.0, 'provenance': {'source_id': 'A'}},
        {'id': 'a2', 'score': 1.0, 'provenance': {'source_id': 'A'}},
    ]
    selected = collapse_by_parent(ranked, limit=3)
    assert [row['id'] for row in selected] == ['b1', 'a1']


def test_diagnostics_count_dropped_and_distinct_parents():
    ranked = rows(
        ('c1', 'A', '1', 'h', 9.0), ('c2', 'A', '1', 'h', 8.0),
        ('c3', 'A', '1', 'h', 7.0), ('c4', 'B', '1', 'h', 6.0),
        ('c5', 'A', '1', 'h', 5.0),
    )
    selected = collapse_by_parent(ranked, limit=3)
    detail = selected[0]['retrieval']['parent_collapse']
    assert detail == {'parent_limit': 1, 'distinct_parents': 2, 'dropped': 3}
    assert all(row['retrieval']['parent_collapse'] == detail for row in selected)


@pytest.mark.parametrize('method', ['bm25', 'vector', 'hybrid'])
def test_all_three_unreranked_paths_collapse(method, tmp_path):
    corpus = [doc('LONG', '材料核验条款。\n' * 200), doc('OTHER', '另一制度。')]
    kwargs = {} if method == 'bm25' else {'embedder': Embeddings(), 'cache_path': tmp_path / 'v.db'}
    result = retrieve('材料核验', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, limit=3, method=method, **kwargs)
    parents = [row['provenance']['source_id'] for row in result]
    assert len(parents) == len(set(parents))
    assert all('parent_collapse' in row['retrieval'] for row in result)


def test_existing_retrieval_metadata_is_preserved(tmp_path):
    corpus = [doc('A', 'alpha 正文'), doc('B', '语义内容')]
    result = retrieve('alpha', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, limit=3, method='hybrid',
                      embedder=Embeddings(), cache_path=tmp_path / 'v.db')
    for row in result:
        assert row['retrieval']['method'] == 'hybrid_rrf'
        assert 'bm25_rank' in row['retrieval'] and 'vector_rank' in row['retrieval']
        assert row['retrieval']['model_id'] == Embeddings.identity
        assert row['retrieval']['parent_collapse']['parent_limit'] == 1


def test_source_rows_are_never_mutated():
    ranked = rows(('c1', 'A', '1', 'h', 9.0), ('c2', 'A', '1', 'h', 8.0))
    before = copy.deepcopy(ranked)
    selected = collapse_by_parent(ranked, limit=3)
    assert ranked == before
    assert selected[0] is not ranked[0]
    assert selected[0]['content'] == ranked[0]['content']
    assert selected[0]['provenance'] == ranked[0]['provenance']
    assert selected[0]['score'] == ranked[0]['score']


def test_no_backfill_when_parents_are_insufficient():
    ranked = rows(('c1', 'A', '1', 'h', 9.0), ('c2', 'A', '1', 'h', 8.0),
                  ('c3', 'A', '1', 'h', 7.0))
    selected = collapse_by_parent(ranked, limit=3)
    assert len(selected) == 1
    assert selected[0]['id'] == 'c1'


def test_tail_passage_stays_retrievable_after_collapse():
    text = ('本节说明普通办理流程。\n' * 120) + '唯一尾部条款：远程调岗需要专人核验授权原件。'
    corpus = [doc('long', text), doc('distractor', '采购流程与设备登记。')]
    result = retrieve('远程调岗 授权原件', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, limit=3)
    assert any('唯一尾部条款' in row['content'] for row in result)


def test_multi_chunk_evidence_loss_is_visible_and_recoverable_by_parent_limit():
    """Documents whose answer spans two chunks lose one under parent_limit=1.

    Recorded as a known limitation of the default; the corpus here is synthetic.
    """
    content = ('甲部分：材料核验须提供原件。\n' * 20) + ('乙部分：权限审批须留存书面记录。\n' * 20)
    corpus = [doc('HALF', content), doc('OTHER', '与本题无关的制度。')]

    def parents(limit_per_parent):
        got = retrieve('材料核验 原件 权限审批 书面记录', business='material_review', role='HR',
                       as_of='2025-01-01', corpus=corpus, limit=2, parent_limit=limit_per_parent)
        return [(row['provenance']['source_id'], row['content'][:4]) for row in got]

    one = parents(1)
    two = parents(2)
    assert [parent for parent, _ in one].count('HALF') == 1
    assert [parent for parent, _ in two].count('HALF') == 2
