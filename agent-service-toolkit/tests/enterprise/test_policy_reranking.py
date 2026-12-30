import copy

import numpy as np
import pytest

from enterprise_agents.chunks import chunk_documents
from enterprise_agents.knowledge import retrieve, retrieve_configured
from enterprise_agents.reranking import mmr_select
from test_hybrid_knowledge import doc, Embeddings


def ranked_candidates():
    rows = chunk_documents([doc('A', 'a' * 1000), doc('B', '不同来源。'), doc('C', '另一来源。')])
    rows.sort(key=lambda r: (r['provenance']['source_id'], r['provenance']['chunk_index']))
    for i, row in enumerate(rows): row['score'] = 1/(i+1)
    return rows


def test_mmr_preserves_best_hit_and_original_sources_but_caps_each_parent():
    rows = ranked_candidates()
    before = copy.deepcopy(rows)
    vectors = {r['id']: np.array([1., 0.]) if r['provenance']['source_id']=='A'
               else np.array([0., 1.]) for r in rows}
    selected = mmr_select(rows, vectors, limit=3)
    assert selected[0]['id'] == rows[0]['id']
    assert {r['provenance']['source_id'] for r in selected} == {'A','B','C'}
    assert rows == before
    for row in selected:
        original = next(r for r in rows if r['id']==row['id'])
        assert row['content'] == original['content'] and row['provenance'] == original['provenance']
        assert row['retrieval']['rerank']['parent_limit'] == 1


def test_parent_cap_is_strict_and_configurable_without_duplicate_backfill():
    rows = [r for r in ranked_candidates() if r['provenance']['source_id']=='A']
    vectors = {r['id']: np.array([1., 0.]) for r in rows}
    assert len(mmr_select(rows, vectors, limit=3)) == 1
    assert len(mmr_select(rows, vectors, limit=3, parent_limit=2)) == 2


def test_mmr_reduces_semantic_redundancy_even_when_parents_differ():
    rows = chunk_documents([doc('A', '第一来源'), doc('B', '相似来源'), doc('C', '互补来源')])
    vectors = {rows[0]['id']: np.array([1.,0.]), rows[1]['id']: np.array([1.,0.]),
               rows[2]['id']: np.array([0.,1.])}
    result = mmr_select(rows, vectors, limit=2)
    assert [r['id'] for r in result] == ['A','C']
    assert result == mmr_select(rows, vectors, limit=2)


@pytest.mark.parametrize('method', ['vector','hybrid'])
def test_real_retrieval_filtering_still_precedes_diversity_selection(tmp_path, method):
    private = doc('secret', '秘密' * 30000, roles=['ADMIN'])
    corpus = [private, doc('long', '材料核验。' * 120), doc('other', '相关材料提交。')]
    embedder = Embeddings()
    rows = retrieve('材料', business='material_review', role='HR', as_of='2025-01-01',
        corpus=corpus, method=method, rerank='mmr', embedder=embedder, cache_path=tmp_path/'v.db')
    assert {r['provenance']['source_id'] for r in rows} == {'long','other'}
    assert not any('秘密' in text for text,_ in embedder.calls)
    assert all('rerank' in r['retrieval'] for r in rows)


def test_bad_rerank_configuration_never_silently_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL','bm25')
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK','mmr')
    with pytest.raises(ValueError):
        retrieve_configured('材料', business='material_review', role='HR', as_of='2025-01-01', cache_path=tmp_path/'v.db')
    with pytest.raises(ValueError):
        retrieve('材料', business='material_review', role='HR', as_of='2025-01-01', method='hybrid',rerank='unknown')


@pytest.mark.parametrize('parent_limit', [0,4,True])
def test_invalid_parent_budget(parent_limit):
    with pytest.raises(ValueError): mmr_select([], {}, limit=3, parent_limit=parent_limit)


@pytest.mark.asyncio
async def test_configured_mmr_reaches_business_graph_citations_and_events(monkeypatch, tmp_path):
    from enterprise_agents import knowledge
    from enterprise_agents.engine import Engine
    from enterprise_agents.store import Ledger
    from test_enterprise import Business, Model, create
    import json
    # 受控语料：一条现行、一条已失效、一条属别的业务域。
    # 断言的是「MMR 之后排名第一的制度就是引用依据」，不应由打包语料的词表决定。
    corpus = [
        dict(id="POL-ACCESS-2", version="1", title="调岗权限交接 现行版",
             content="调岗办理前，原部门须回收系统访问资格并完成交接确认。",
             roles=["HR"], domains=["access_handover"],
             valid_from="2025-01-01", valid_to=None, tier="policy"),
        dict(id="POL-ACCESS-1", version="1", title="调岗权限交接 旧版",
             content="调岗办理前，原部门须回收系统访问资格并完成交接确认。",
             roles=["HR"], domains=["access_handover"],
             valid_from="2024-01-01", valid_to="2025-01-01", tier="policy"),
        dict(id="POL-ACCESS-9", version="1", title="调岗交接登记表填写说明",
             content="交接登记表按季度归档。",
             roles=["HR"], domains=["access_handover"],
             valid_from="2024-01-01", valid_to=None, tier="policy"),
        dict(id="POL-AUDIT-1", version="1", title="审计只读",
             content="审计分析仅授予 ADMIN 只读权限。",
             roles=["ADMIN"], domains=["audit_analysis"],
             valid_from="2020-01-01", valid_to=None, tier="policy"),
    ]
    monkeypatch.setattr(knowledge, 'load_corpus', lambda *args, **kwargs: corpus)
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL','hybrid')
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK','mmr')
    monkeypatch.setenv('ENTERPRISE_EMBEDDING_DIR',str(tmp_path/'local-model'))
    monkeypatch.setattr(knowledge,'local_embedder',lambda _:Embeddings())
    ledger=Ledger(tmp_path/'tasks.sqlite3')
    task=create(ledger)
    # 引用规则显式指定为「排序最前的制度来源」，而不是来源列表的最后一条。
    result=await Engine(ledger,Model(cite='first_policy')).run(task['id'],'hr','HR',0,Business().get)
    assert result['state']=='WAITING_CONFIRMATION'
    value=json.loads(result['result_json'])
    assert any(c['source_id']=='POL-ACCESS-2' for c in value['assessment']['citations'])
    event=next(e for e in ledger.events(task['id']) if e['name']=='POLICY_RETRIEVED')
    assert event['detail']['rankings'][0]['rerank']['strategy']=='mmr_v1'
    assert event['detail']['source_spans'][0]['source_id']=='POL-ACCESS-2'
