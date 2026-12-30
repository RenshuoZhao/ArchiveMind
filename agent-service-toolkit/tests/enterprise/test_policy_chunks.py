import copy
import hashlib

import pytest

from enterprise_agents.chunks import chunk_documents
from enterprise_agents.knowledge import retrieve
from enterprise_agents.engine import validate_assessment
from test_hybrid_knowledge import doc, Embeddings


def test_long_unicode_text_keeps_full_coverage_exact_offsets_and_stable_ids():
    text = ('第一段说明。\r\n包含😀和任职条件。' * 110) + '最终需要引用的条款。'
    source = doc('long-source', text)
    before = copy.deepcopy(source)
    rows = chunk_documents([source])
    covered = set()
    assert len(rows) > 1 and rows == chunk_documents([source])
    assert len({r['id'] for r in rows}) == len(rows)
    for index, row in enumerate(rows):
        p = row['provenance']
        assert row['content'] == text[p['char_start']:p['char_end']]
        assert 0 < len(row['content']) <= 320 and len(row['id']) <= 100
        assert p['source_id'] == 'long-source' and p['chunk_index'] == index
        assert p['source_sha256'] == hashlib.sha256(text.encode()).hexdigest()
        assert p['chunk_count'] == len(rows)
        covered.update(range(p['char_start'], p['char_end']))
    assert covered == set(range(len(text)))
    assert rows[-1]['provenance']['char_end'] == len(text)
    assert source == before


def test_short_documents_keep_source_ids_and_long_source_edits_change_chunk_ids():
    short = chunk_documents([doc('short', '短文。')])[0]
    assert short['id'] == 'short' and short['provenance']['char_start'] == 0
    original = doc('long', 'a' * 700)
    old_ids = {r['id'] for r in chunk_documents([original])}
    original['content'] += '新增'
    assert not old_ids.intersection(r['id'] for r in chunk_documents([original]))
    original['content'] = 'a' * 700
    original['version'] = '2'
    assert not old_ids.intersection(r['id'] for r in chunk_documents([original]))


def test_acl_filter_precedes_chunking_and_embedding(tmp_path):
    private = doc('private', '秘密' * 30000, roles=['ADMIN'])
    active = doc('public', '材料核验。' * 150)
    for method in ('bm25', 'vector', 'hybrid'):
        rows = retrieve('材料核验', business='material_review', role='HR', as_of='2025-01-01',
            method=method, corpus=[private, active], embedder=Embeddings(), cache_path=tmp_path/'v.db')
        assert rows and all(r['provenance']['source_id'] == 'public' for r in rows)
        assert all('秘密' not in r['content'] for r in rows)


def test_tail_passage_is_retrievable_and_citations_are_chunk_scoped():
    text = ('本节说明普通办理流程。\n' * 120) + '唯一尾部条款：远程调岗需要专人核验授权原件。'
    rows = retrieve('远程调岗 授权原件', business='material_review', role='HR', as_of='2025-01-01',
                    corpus=[doc('long', text), doc('distractor', '采购流程与设备登记。')], limit=3)
    target = next(r for r in rows if '唯一尾部条款' in r['content'])
    valid = {'summary': '只验证片段引用。', 'observations': [], 'uncertainties': [],
             'suggested_next_steps': ['人工核验。'],
             'citations': [{'source_id': target['id'], 'quote': '远程调岗需要专人核验授权原件。'}]}
    import json
    assert validate_assessment(json.dumps(valid, ensure_ascii=False), rows)
    valid['citations'][0]['source_id'] = 'long'
    with pytest.raises(ValueError):
        validate_assessment(json.dumps(valid, ensure_ascii=False), rows)
    valid['citations'][0] = {'source_id': target['id'], 'quote': '采购流程与设备登记。'}
    with pytest.raises(ValueError):
        validate_assessment(json.dumps(valid, ensure_ascii=False), rows)


@pytest.mark.parametrize('max_chars,overlap', [(0, 0), (20, 20), (321, 0), (True, 0)])
def test_invalid_chunk_windows_are_rejected(max_chars, overlap):
    with pytest.raises(ValueError): chunk_documents([doc('x', '内容')], max_chars=max_chars, overlap=overlap)


def test_input_and_candidate_budgets_are_bounded(monkeypatch):
    # 该用例断言的是默认 512 上限；外部若设了 ENTERPRISE_POLICY_MAX_CHUNKS
    # （接入扩容语料时必然要设），必须先清掉，否则测的是配置而不是默认行为。
    monkeypatch.delenv('ENTERPRISE_POLICY_MAX_CHUNKS', raising=False)
    with pytest.raises(ValueError): chunk_documents([doc('long', 'a' * 50001)])
    with pytest.raises(ValueError): chunk_documents([doc('title', '正文', title='a' * 129)])
    with pytest.raises(ValueError): chunk_documents([doc(str(i), 'a' * 50000) for i in range(4)])


@pytest.mark.asyncio
async def test_business_graph_preserves_chunk_locations_and_validates_fragment_citations(monkeypatch, tmp_path):
    import importlib
    import json
    from enterprise_agents.store import Ledger
    from test_enterprise import Business, Model, create
    engine = importlib.import_module('enterprise_agents.engine')
    text = '调岗权限交接须保留来源记录，人工确认后再办理。\n' * 50
    corpus = [doc('LONG-POLICY', text, domains=['access_handover'])]
    def configured(query, *, cache_path, **kwargs):
        return retrieve(query, method='hybrid', corpus=corpus, embedder=Embeddings(),
                        cache_path=cache_path, **kwargs)
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'hybrid')
    monkeypatch.setattr(engine, 'retrieve_configured', configured)
    ledger = Ledger(tmp_path/'tasks.sqlite3')
    task = create(ledger)
    result = await engine.Engine(ledger, Model()).run(task['id'], 'hr', 'HR', 0, Business().get)
    assert result['state'] == 'WAITING_CONFIRMATION'
    value = json.loads(result['result_json'])
    chunks = [s for s in value['sources'] if 'provenance' in s]
    assert chunks and all(s['id'] != 'LONG-POLICY' for s in chunks)
    for source in chunks:
        p = source['provenance']
        assert p['source_id'] == 'LONG-POLICY'
        assert source['content'] == text[p['char_start']:p['char_end']]
    assert value['assessment']['citations'][0]['source_id'] in {s['id'] for s in chunks}
    event = next(e for e in ledger.events(task['id']) if e['name'] == 'POLICY_RETRIEVED')
    assert event['detail']['source_spans'] == [{'id': s['id'], **s['provenance']} for s in chunks]
