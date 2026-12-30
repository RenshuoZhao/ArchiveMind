import copy
import sqlite3

import pytest

from enterprise_agents.knowledge import retrieve, retrieve_configured


def doc(id, content, **changes):
    return dict(id=id, title=id, content=content, roles=['HR'], domains=['material_review'],
                valid_from='2020-01-01', valid_to=None, version='1') | changes


class Embeddings:
    identity = 'test-model-v1'
    def __init__(self): self.calls = []
    def embed(self, text, *, query=False):
        self.calls.append((text, query))
        if query: return [1., 0.]
        return [0., 1.] if 'alpha' in text else [1., 0.]


def search(query='alpha', **kwargs):
    return retrieve(query, business='material_review', role='HR', as_of='2025-01-01', **kwargs)


def test_hybrid_fuses_different_rankings_and_keeps_original_sources(tmp_path):
    corpus = [doc('A', 'alpha'), doc('B', '语义同义内容')]
    before = copy.deepcopy(corpus)
    lexical = search(corpus=corpus)
    semantic = search(corpus=corpus, method='vector', embedder=Embeddings(), cache_path=tmp_path/'vectors.db')
    hybrid = search(corpus=corpus, method='hybrid', embedder=Embeddings(), cache_path=tmp_path/'vectors.db')
    assert lexical[0]['id'] == 'A' and semantic[0]['id'] == 'B'
    assert hybrid[0]['score'] == pytest.approx(1/61 + 1/62)
    assert hybrid[0]['retrieval']['bm25_rank'] == 1
    assert hybrid[0]['retrieval']['vector_rank'] == 2
    assert corpus == before
    assert all(row['content'] == corpus[i]['content'] for i, row in enumerate(hybrid))


def test_acl_domain_and_version_filter_before_embedding_or_topk(tmp_path):
    corpus = [doc('old', '秘密过期', valid_to='2025-01-01'),
              doc('new', '有效正文', valid_from='2025-01-01'),
              doc('private', '秘密管理', roles=['ADMIN']),
              doc('other', '秘密其他业务', domains=['audit_analysis'])]
    embedder = Embeddings()
    result = search(corpus=corpus, method='hybrid', embedder=embedder,
                    cache_path=tmp_path/'v.db', limit=1)
    assert [r['id'] for r in result] == ['new']
    assert not any('秘密' in text for text, _ in embedder.calls)
    assert len(embedder.calls) == 2
    with sqlite3.connect(tmp_path/'v.db') as db:
        assert db.execute('SELECT count(*) FROM vectors').fetchone()[0] == 1


def test_cached_vectors_never_bypass_later_acl_changes(tmp_path):
    corpus = [doc('source', '正文')]
    embedder = Embeddings()
    search(corpus=corpus, method='vector', embedder=embedder, cache_path=tmp_path/'v.db')
    count = len(embedder.calls)
    corpus[0]['roles'] = ['ADMIN']
    assert search(corpus=corpus, method='vector', embedder=embedder, cache_path=tmp_path/'v.db') == []
    assert len(embedder.calls) == count


def test_cache_reuses_content_and_invalidates_on_revision_or_model(tmp_path):
    corpus = [doc('source', '正文')]
    embedder = Embeddings()
    for _ in range(2):
        search(corpus=corpus, method='vector', embedder=embedder, cache_path=tmp_path/'v.db')
    assert sum(not query for _, query in embedder.calls) == 1
    corpus[0].update(version='2', content='新正文')
    search(corpus=corpus, method='vector', embedder=embedder, cache_path=tmp_path/'v.db')
    embedder.identity = 'test-model-v2'
    search(corpus=corpus, method='vector', embedder=embedder, cache_path=tmp_path/'v.db')
    assert sum(not query for _, query in embedder.calls) == 3


@pytest.mark.parametrize('vector', [[float('nan'), 1], [0, 0], [1, 2, 3]])
def test_invalid_or_incompatible_vectors_fail_without_lexical_fallback(tmp_path, vector):
    class Bad(Embeddings):
        def embed(self, text, *, query=False): return [1., 0.] if query else vector
    with pytest.raises(ValueError):
        search(corpus=[doc('source', '正文')], method='hybrid', embedder=Bad(), cache_path=tmp_path/'v.db')


def test_missing_model_only_affects_explicit_vector_modes(monkeypatch, tmp_path):
    # 受控语料：只有 HR 可见。EMPLOYEE 在该域候选为 0，这条分支必须在初始化 embedding
    # 之前返回，否则「缺模型」会盖掉「本来就没权限」这个更该给出的结论。
    # 之前用打包语料跑这条，EMPLOYEE 恰好 0 条，测试压根没走到 embedding 检查。
    corpus = [doc('POL-HR-ONLY', '材料核验要求。', roles=['HR'])]
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'hybrid')
    monkeypatch.setenv('ENTERPRISE_POLICY_EMBEDDER', 'local')
    monkeypatch.delenv('ENTERPRISE_EMBEDDING_DIR', raising=False)
    from enterprise_agents import knowledge
    knowledge.policy_embedder.cache_clear()
    # 匹配报错信息，证明失败来自「缺 embedding 模型」而不是任意 ValueError。
    with pytest.raises(ValueError, match='local embedding directory not configured'):
        retrieve_configured('材料', business='material_review', role='HR', as_of='2025-01-01',
                            cache_path=tmp_path/'v.db', corpus=corpus)
    assert retrieve_configured('材料', business='material_review', role='EMPLOYEE',
                               as_of='2025-01-01', cache_path=tmp_path/'v.db', corpus=corpus) == []
    assert not (tmp_path/'v.db').exists()
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'bm25')
    assert retrieve_configured('材料', business='material_review', role='HR', as_of='2025-01-01',
                               cache_path=tmp_path/'v.db', corpus=corpus)


def test_invalid_acl_metadata_fails_closed():
    with pytest.raises(ValueError):
        search(corpus=[doc('bad', '正文', roles='NOT_HR')])


@pytest.mark.parametrize('limit', [-1, 0, 21, True])
def test_invalid_topk_cannot_widen_results(limit):
    with pytest.raises(ValueError): search(corpus=[], limit=limit)
