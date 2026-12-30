import hashlib
from types import SimpleNamespace

import numpy as np
import pytest

from enterprise_agents import knowledge
from enterprise_agents.embeddings import VectorCache, normalize
from enterprise_agents.embeddings_remote import (
    BailianEmbedding, EmbeddingUnavailable, from_env)


class FakeEmbeddings:
    def __init__(self, dimension=512, fail_after=None):
        self.dimension = dimension
        self.fail_after = fail_after
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise RuntimeError('upstream unavailable')
        model = kwargs.get('model') or ''
        data = []
        for index, text in enumerate(kwargs['input']):
            seed = int(hashlib.sha256((model + '\x00' + text).encode('utf-8')).hexdigest()[:8], 16)
            vector = np.random.default_rng(seed).normal(size=self.dimension).astype(np.float32)
            data.append(SimpleNamespace(index=index, embedding=vector.tolist()))
        return SimpleNamespace(data=data, usage=None)


class FakeClient:
    def __init__(self, **kwargs):
        self.embeddings = FakeEmbeddings(**kwargs)


def make(provider=None, **kwargs):
    client = FakeClient(**kwargs)
    embedder = BailianEmbedding(api_key='sk-test', base_url='https://example.invalid/compatible-mode/v1',
                                model='text-embedding-v3', dimensions=512, client=client)
    return embedder, client


def test_identity_covers_provider_model_dimensions_and_endpoint():
    base = dict(api_key='k', base_url='https://a/v1', model='text-embedding-v3', dimensions=512)
    assert (BailianEmbedding(**base).identity
            == BailianEmbedding(**base, client=FakeClient()).identity)
    other_model = BailianEmbedding(**{**base, 'model': 'text-embedding-v4'})
    other_dim = BailianEmbedding(**{**base, 'dimensions': 1024})
    other_url = BailianEmbedding(**{**base, 'base_url': 'https://b/v1'})
    assert len({BailianEmbedding(**base).identity, other_model.identity,
                other_dim.identity, other_url.identity}) == 4


def test_embed_returns_normalised_requested_dimension():
    embedder, client = make()
    vector = embedder.embed('年休假按累计工作年限确定。')
    assert vector.shape == (512,)
    assert abs(float(np.linalg.norm(vector)) - 1.0) < 1e-5
    assert client.embeddings.calls[0]['dimensions'] == 512


def test_embed_many_batches_at_the_provider_limit():
    embedder, client = make()
    texts = ['第%d条政策说明' % i for i in range(23)]
    vectors = embedder.embed_many(texts)
    assert len(vectors) == 23
    assert [len(call['input']) for call in client.embeddings.calls] == [10, 10, 3]
    assert all(vector.shape == (512,) for vector in vectors)


def test_query_prefix_is_not_sent_to_the_remote_provider():
    embedder, client = make()
    text = '累计工作满一年不满十年有几天年假'
    embedder.embed(text, query=True)
    assert client.embeddings.calls[0]['input'] == [text]


def test_dimensions_are_omitted_when_not_configured():
    client = FakeClient()
    embedder = BailianEmbedding(api_key='k', base_url='https://a/v1',
                                model='text-embedding-v3', dimensions=None, client=client)
    embedder.embed('政策文本')
    assert 'dimensions' not in client.embeddings.calls[0]


def test_client_failure_becomes_embedding_unavailable():
    embedder, _ = make(fail_after=0)
    with pytest.raises(EmbeddingUnavailable):
        embedder.embed('政策文本')


def test_dimension_mismatch_is_rejected():
    embedder, _ = make(dimension=256)
    with pytest.raises(EmbeddingUnavailable):
        embedder.embed('政策文本')


def test_repeated_text_is_served_from_cache():
    embedder, client = make()
    first = embedder.embed('同一条政策文本')
    second = embedder.embed('同一条政策文本')
    assert len(client.embeddings.calls) == 1
    assert np.allclose(first, second)


def test_empty_batch_is_allowed():
    embedder, client = make()
    assert embedder.embed_many([]) == []
    assert client.embeddings.calls == []


def test_input_budget_is_enforced():
    embedder, _ = make()
    with pytest.raises(ValueError):
        embedder.embed('')
    with pytest.raises(ValueError):
        embedder.embed('x' * 6001)


def test_from_env_requires_all_three_settings():
    good = {'DASHSCOPE_API_KEY': 'sk-x', 'DASHSCOPE_BASE_URL': 'https://a/v1',
            'DASHSCOPE_EMBEDDING_MODEL': 'text-embedding-v3',
            'DASHSCOPE_EMBEDDING_DIMENSIONS': '512'}
    embedder = from_env(good)
    assert embedder.dimensions == 512 and embedder.model == 'text-embedding-v3'
    for missing in ('DASHSCOPE_API_KEY', 'DASHSCOPE_BASE_URL', 'DASHSCOPE_EMBEDDING_MODEL'):
        with pytest.raises(ValueError):
            from_env({**good, missing: ''})


def test_vector_cache_keeps_providers_apart(tmp_path):
    first, first_client = make()
    second = BailianEmbedding(api_key='k', base_url='https://a/v1', model='text-embedding-v4',
                              dimensions=512, client=FakeClient())
    cache = VectorCache(tmp_path / 'vectors.sqlite3')
    doc = {'id': 'POL-1', 'title': '年休假', 'content': '累计工作满一年不满十年，年休假五天。'}
    one = cache.documents([doc], first)[0]
    two = cache.documents([doc], second)[0]
    assert len(first_client.embeddings.calls) == 1
    assert not np.allclose(one, two)
    assert np.allclose(cache.documents([doc], first)[0], one)


def test_vector_cache_batches_misses_and_reuses_hits(tmp_path):
    embedder, client = make()
    cache = VectorCache(tmp_path / 'vectors.sqlite3')
    docs = [{'id': 'POL-%d' % i, 'title': 't%d' % i, 'content': 'c%d' % i} for i in range(12)]
    cache.documents(docs, embedder)
    assert [len(call['input']) for call in client.embeddings.calls] == [10, 2]
    cache.documents(docs, embedder)
    assert len(client.embeddings.calls) == 2


def test_vector_cache_works_with_an_embedder_without_batching(tmp_path):
    class Single:
        identity = 'single'
        calls = 0

        def embed(self, text, *, query=False):
            type(self).calls += 1
            return normalize(np.array([1.0, 2.0, 3.0], dtype=np.float32))

    cache = VectorCache(tmp_path / 'vectors.sqlite3')
    docs = [{'id': 'A', 'title': 'a', 'content': 'a'}, {'id': 'B', 'title': 'b', 'content': 'b'}]
    vectors = cache.documents(docs, Single())
    assert len(vectors) == 2 and Single.calls == 2


@pytest.fixture
def clean_env(monkeypatch):
    for name in ('ENTERPRISE_POLICY_EMBEDDER', 'ENTERPRISE_POLICY_RETRIEVAL',
                 'ENTERPRISE_POLICY_RERANK', 'ENTERPRISE_EMBEDDING_DIR',
                 'DASHSCOPE_API_KEY', 'DASHSCOPE_BASE_URL',
                 'DASHSCOPE_EMBEDDING_MODEL', 'DASHSCOPE_EMBEDDING_DIMENSIONS'):
        monkeypatch.delenv(name, raising=False)
    knowledge.policy_embedder.cache_clear()
    yield monkeypatch
    clear = getattr(knowledge.policy_embedder, 'cache_clear', None)
    if clear:
        clear()


def test_default_provider_is_bailian(clean_env):
    assert knowledge.configured_embedder() == 'bailian'


def test_missing_local_directory_is_reported(clean_env):
    clean_env.setenv('ENTERPRISE_POLICY_EMBEDDER', 'local')
    with pytest.raises(ValueError, match='local embedding directory not configured'):
        knowledge.policy_embedder()


def test_missing_bailian_config_without_local_backup_is_reported(clean_env):
    with pytest.raises(ValueError, match='bailian embedding is selected'):
        knowledge.policy_embedder()


def test_unknown_provider_is_rejected(clean_env):
    clean_env.setenv('ENTERPRISE_POLICY_EMBEDDER', 'openai')
    with pytest.raises(ValueError):
        knowledge.policy_embedder()


def test_retrieval_falls_back_to_local_bge_before_bm25(clean_env, tmp_path):
    class BrokenRemote:
        identity = 'broken-bailian'

        def embed(self, text, *, query=False):
            raise EmbeddingUnavailable('bailian timeout')

    class BackupLocal:
        identity = 'backup-local-bge'

        def __init__(self):
            self.calls = 0

        def embed(self, text, *, query=False):
            self.calls += 1
            return normalize(np.array([1.0, 0.0, 0.0], dtype=np.float32))

    backup = BackupLocal()
    clean_env.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'hybrid')
    clean_env.setenv('ENTERPRISE_POLICY_EMBEDDER', 'bailian')
    clean_env.setenv('ENTERPRISE_EMBEDDING_DIR', str(tmp_path))
    clean_env.setattr(knowledge, 'policy_embedder', lambda: BrokenRemote())
    clean_env.setattr(knowledge, 'local_fallback_embedder', lambda: backup)
    rows = knowledge.retrieve_configured('设备交接 序列号', business='material_review',
                                         role='HR', as_of='2025-04-01',
                                         cache_path=str(tmp_path / 'vectors.sqlite3'))
    assert rows
    assert backup.calls >= 2
    assert all(row['retrieval']['fallback'] == 'local_bge' for row in rows)
    assert all(row['retrieval']['reason'] == 'embedding_unavailable' for row in rows)
    assert all(row['retrieval']['model_id'] == 'backup-local-bge' for row in rows)


def test_retrieval_falls_back_to_bm25_when_both_remote_and_local_fail(clean_env, tmp_path):
    class Broken:
        identity = 'broken'

        def embed(self, text, *, query=False):
            raise EmbeddingUnavailable('down')

    clean_env.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'vector')
    clean_env.setattr(knowledge, 'policy_embedder', lambda: Broken())
    rows = knowledge.retrieve_configured('设备交接 序列号', business='material_review',
                                         role='HR', as_of='2025-04-01',
                                         cache_path=str(tmp_path / 'vectors.sqlite3'))
    assert rows
    assert all(row['retrieval']['fallback'] == 'bm25' for row in rows)
    assert all(row['retrieval']['reason'] == 'embedding_unavailable' for row in rows)
