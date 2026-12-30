import pytest
import hashlib
import json
from types import SimpleNamespace
import numpy as np

from enterprise_agents.knowledge import retrieve
from enterprise_agents.reranking import LocalCrossEncoder
from test_hybrid_knowledge import doc, Embeddings


class Scorer:
    identity = 'scripted-test'
    def __init__(self): self.seen = []
    def score(self, query, documents):
        self.seen.extend(documents)
        scores = [10.0 if '目标' in text else 1.0 for text in documents]
        return scores, [{'truncated': False, 'tokens': 0} for _ in documents]


@pytest.mark.parametrize('method', ['bm25', 'vector', 'hybrid'])
def test_reranking_only_sees_authorized_chunks_and_preserves_source(tmp_path, method):
    scorer = Scorer()
    corpus = [doc('A', '普通材料'), doc('B', '目标材料'), doc('secret', '秘密材料', roles=['ADMIN'])]
    result = retrieve('材料', business='material_review', role='HR', as_of='2025-01-01',
                      corpus=corpus, method=method, rerank='cross_encoder', reranker=scorer,
                      embedder=Embeddings(), cache_path=tmp_path/'vectors.db')
    assert result[0]['id'] == 'B'
    assert all('秘密' not in text for text in scorer.seen)
    assert result[0]['content'] == '目标材料'
    assert result[0]['retrieval']['rerank']['model_id'] == 'scripted-test'
    assert result[0]['retrieval']['rerank']['truncated'] is False


def test_invalid_scores_fail_without_fallback():
    scorer = Scorer()
    scorer.score = lambda query, documents: ([float('nan')], [{'truncated': False, 'tokens': 0}])
    with pytest.raises(ValueError):
        retrieve('材料', business='material_review', role='HR', as_of='2025-01-01',
                 corpus=[doc('A', '材料')], rerank='cross_encoder', reranker=scorer)


def test_local_model_checks_assets_and_truncates_oversized_documents(tmp_path, monkeypatch):
    import tokenizers
    import onnxruntime
    tokenizer_bytes, model_bytes = b'test tokenizer', b'test model'
    (tmp_path/'tokenizer.json').write_bytes(tokenizer_bytes)
    (tmp_path/'model.onnx').write_bytes(model_bytes)
    (tmp_path/'manifest.json').write_text(json.dumps({'max_tokens': 512, 'files': {
        'tokenizer.json': hashlib.sha256(tokenizer_bytes).hexdigest(),
        'model.onnx': hashlib.sha256(model_bytes).hexdigest()}}))

    class Tokenizer:
        @classmethod
        def from_file(cls, path): return cls()
        def no_truncation(self): self.truncation_disabled = True
        def no_padding(self): self.padding_disabled = True
        def encode(self, query, document=None):
            # Mirrors the real tokenizers contract: pair is optional.
            if document is None:
                size = 500 if query == '超长问题' else 3
            else:
                size = 513 if document == 'long' else 3
            return SimpleNamespace(ids=[1]*size, attention_mask=[1]*size, type_ids=[0]*size)
    class Session:
        def __init__(self, *args, **kwargs): pass
        def get_inputs(self): return [SimpleNamespace(name='input_ids'), SimpleNamespace(name='attention_mask')]
        def run(self, _, inputs):
            assert all(value.dtype == np.int64 for value in inputs.values())
            return [np.array([[1.25]], dtype=np.float32)]
    monkeypatch.setattr(tokenizers, 'Tokenizer', Tokenizer)
    monkeypatch.setattr(onnxruntime, 'InferenceSession', Session)
    scorer = LocalCrossEncoder(tmp_path)
    assert scorer.tokenizer.truncation_disabled and scorer.tokenizer.padding_disabled
    scores, meta = scorer.score('问题', ['片段'])
    assert scores == [1.25] and meta == [{'truncated': False, 'tokens': 3}]
    # An oversized query is still rejected: shortening it would change what was asked.
    with pytest.raises(ValueError, match='reranker query exceeds token budget'):
        scorer.score('超长问题', ['片段'])
    # An oversized document is truncated for scoring only, and the truncation is reported.
    scores, meta = scorer.score('问题', ['long'])
    assert scores == [1.25] and meta == [{'truncated': True, 'tokens': 3}]
    (tmp_path/'model.onnx').write_bytes(b'tampered')
    with pytest.raises(ValueError, match='hash mismatch'):
        LocalCrossEncoder(tmp_path)


def test_onnx_intra_threads_and_rerank_pool_configuration(monkeypatch):
    from enterprise_agents.embeddings import onnx_intra_threads
    from enterprise_agents.reranking import configured_rerank_pool, cross_encoder_select

    monkeypatch.delenv('ENTERPRISE_ONNX_THREADS', raising=False)
    assert 2 <= onnx_intra_threads() <= 4
    monkeypatch.setenv('ENTERPRISE_ONNX_THREADS', '6')
    assert onnx_intra_threads() == 6
    monkeypatch.setenv('ENTERPRISE_ONNX_THREADS', '0')
    with pytest.raises(ValueError, match='out of range'):
        onnx_intra_threads()
    monkeypatch.setenv('ENTERPRISE_ONNX_THREADS', 'abc')
    with pytest.raises(ValueError, match='must be an integer'):
        onnx_intra_threads()

    monkeypatch.delenv('ENTERPRISE_POLICY_RERANK_POOL', raising=False)
    assert configured_rerank_pool(5) == 16
    assert configured_rerank_pool(8) == 24
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_POOL', '20')
    assert configured_rerank_pool(5) == 20
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_POOL', '3')
    with pytest.raises(ValueError, match='out of range'):
        configured_rerank_pool(5)
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_POOL', 'bad')
    with pytest.raises(ValueError, match='must be an integer'):
        configured_rerank_pool(5)
    monkeypatch.delenv('ENTERPRISE_POLICY_RERANK_POOL', raising=False)

    scorer = Scorer()
    corpus = [doc(f'D{i}', '目标' if i == 14 else '普通') for i in range(25)]
    ranked = retrieve('材料', business='material_review', role='HR', as_of='2025-01-01', corpus=corpus, limit=20)
    small = cross_encoder_select('材料', ranked, scorer, limit=5, pool_size=12)
    assert small[0]['retrieval']['rerank']['pool_size'] == 12
    assert len(scorer.seen) == 12
    with pytest.raises(ValueError, match='invalid rerank pool size'):
        cross_encoder_select('材料', ranked, scorer, limit=5, pool_size=True)


def test_bm25_configured_honors_parent_limit(monkeypatch, tmp_path):
    from enterprise_agents import knowledge
    from enterprise_agents.chunks import chunk_documents

    long_doc = doc('POL-LONG', ('第一条核验要求：' + '材料核对。' * 80))
    assert len(chunk_documents([long_doc])) >= 2
    monkeypatch.setenv('ENTERPRISE_POLICY_RETRIEVAL', 'bm25')
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK', 'none')
    monkeypatch.setenv('ENTERPRISE_POLICY_PARENT_LIMIT', '2')
    rows = knowledge.retrieve_configured(
        '材料',
        business='material_review',
        role='HR',
        as_of='2025-01-01',
        corpus=[long_doc],
        cache_path=tmp_path / 'unused.sqlite3',
        limit=5,
    )
    assert len(rows) >= 2


def test_onnx_device_providers_and_batch_size_configuration(monkeypatch):
    from enterprise_agents.embeddings import onnx_device, onnx_providers
    from enterprise_agents.reranking import configured_rerank_batch_size

    monkeypatch.delenv('ENTERPRISE_ONNX_DEVICE', raising=False)
    assert onnx_device() == 'auto'
    monkeypatch.setenv('ENTERPRISE_ONNX_DEVICE', 'CUDA')
    assert onnx_device() == 'cuda'
    monkeypatch.setenv('ENTERPRISE_ONNX_DEVICE', 'tpu')
    with pytest.raises(ValueError, match='ENTERPRISE_ONNX_DEVICE'):
        onnx_device()
    monkeypatch.delenv('ENTERPRISE_ONNX_DEVICE', raising=False)

    fake_cuda_ort = SimpleNamespace(
        preload_dlls=lambda: None,
        get_available_providers=lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'],
    )
    fake_cpu_ort = SimpleNamespace(
        preload_dlls=lambda: None,
        get_available_providers=lambda: ['CPUExecutionProvider'],
    )
    # In auto mode, only FP16/FP32 graphs use CUDA; legacy INT8/unspecified stays on CPU.
    assert onnx_providers(device='auto', precision='fp16', ort_module=fake_cuda_ort) == [
        'CUDAExecutionProvider', 'CPUExecutionProvider']
    assert onnx_providers(device='auto', precision='fp32', ort_module=fake_cuda_ort) == [
        'CUDAExecutionProvider', 'CPUExecutionProvider']
    assert onnx_providers(device='auto', precision='int8', ort_module=fake_cuda_ort) == ['CPUExecutionProvider']
    assert onnx_providers(device='auto', precision=None, ort_module=fake_cuda_ort) == ['CPUExecutionProvider']
    assert onnx_providers(device='cpu', precision='fp16', ort_module=fake_cuda_ort) == ['CPUExecutionProvider']
    assert onnx_providers(device='auto', precision='fp16', ort_module=fake_cpu_ort) == ['CPUExecutionProvider']
    with pytest.raises(RuntimeError, match='CUDAExecutionProvider is not available'):
        onnx_providers(device='cuda', precision='fp16', ort_module=fake_cpu_ort)

    monkeypatch.delenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE', raising=False)
    assert configured_rerank_batch_size(using_cuda=True, precision='fp16') == 16
    assert configured_rerank_batch_size(using_cuda=True, precision='int8') == 1
    assert configured_rerank_batch_size(using_cuda=False, precision='fp16') == 1
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE', '8')
    assert configured_rerank_batch_size(using_cuda=False, precision='int8') == 8
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE', '0')
    with pytest.raises(ValueError, match='out of range'):
        configured_rerank_batch_size(using_cuda=True, precision='fp16')
    monkeypatch.setenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE', 'bad')
    with pytest.raises(ValueError, match='must be an integer'):
        configured_rerank_batch_size(using_cuda=True, precision='fp16')


def test_local_cross_encoder_batched_cuda_uses_pad_token_id(tmp_path, monkeypatch):
    import tokenizers
    import onnxruntime

    tokenizer_bytes, model_bytes = b'test tokenizer', b'test fp16 model'
    (tmp_path / 'tokenizer.json').write_bytes(tokenizer_bytes)
    (tmp_path / 'model.onnx').write_bytes(model_bytes)
    (tmp_path / 'manifest.json').write_text(json.dumps({
        'max_tokens': 512,
        'precision': 'fp16',
        'files': {
            'tokenizer.json': hashlib.sha256(tokenizer_bytes).hexdigest(),
            'model.onnx': hashlib.sha256(model_bytes).hexdigest(),
        },
    }))

    class Tokenizer:
        @classmethod
        def from_file(cls, path): return cls()
        def no_truncation(self): pass
        def no_padding(self): pass
        def token_to_id(self, tok): return 1 if tok == '<pad>' else None
        def encode(self, query, document=None):
            if document is None:
                return SimpleNamespace(ids=[0, 5, 2], attention_mask=[1, 1, 1], type_ids=[0, 0, 0])
            size = {'short': 3, 'medium': 5, 'longer': 4}[document]
            return SimpleNamespace(ids=[0] + [9] * (size - 2) + [2], attention_mask=[1] * size, type_ids=[0] * size)

    captured_batches = []

    class Session:
        def __init__(self, *args, providers=None, **kwargs):
            self.providers = list(providers or ['CPUExecutionProvider'])
        def get_providers(self): return self.providers
        def get_inputs(self): return [SimpleNamespace(name='input_ids'), SimpleNamespace(name='attention_mask')]
        def run(self, _, inputs):
            captured_batches.append({k: v.copy() for k, v in inputs.items()})
            n = inputs['input_ids'].shape[0]
            return [np.arange(1, n + 1, dtype=np.float32).reshape(n, 1)]

    monkeypatch.setattr(tokenizers, 'Tokenizer', Tokenizer)
    monkeypatch.setattr(onnxruntime, 'InferenceSession', Session)
    monkeypatch.setattr(onnxruntime, 'get_available_providers', lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'])
    monkeypatch.setattr(onnxruntime, 'preload_dlls', lambda: None, raising=False)
    monkeypatch.delenv('ENTERPRISE_ONNX_DEVICE', raising=False)
    monkeypatch.delenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE', raising=False)

    scorer = LocalCrossEncoder(tmp_path, batch_size=2)
    assert scorer.using_cuda is True
    assert scorer.pad_token_id == 1
    scores, meta = scorer.score('问题', ['short', 'medium', 'longer'])
    assert scores == [1.0, 2.0, 1.0]
    assert [m['tokens'] for m in meta] == [3, 5, 4]
    assert len(captured_batches) == 2
    # First batch pads length 3 -> 5 with XLM-R <pad> id (1) and attention_mask 0.
    assert captured_batches[0]['input_ids'].tolist() == [[0, 9, 2, 1, 1], [0, 9, 9, 9, 2]]
    assert captured_batches[0]['attention_mask'].tolist() == [[1, 1, 1, 0, 0], [1, 1, 1, 1, 1]]
    assert captured_batches[1]['input_ids'].tolist() == [[0, 9, 9, 2]]
