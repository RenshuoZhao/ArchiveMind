"""Local cross-encoder and deterministic MMR over authorized candidates.

Input source IDs, content and provenance are never rewritten.
"""
import os

import numpy as np

from enterprise_agents.embeddings import onnx_intra_threads, onnx_providers

# Single budget source. The manifest must declare exactly this pair limit, and both
# the query-only and pair checks below use it so the two limits cannot drift apart.
MAX_PAIR_TOKENS = 512
# Reserve room for the document so an oversized query fails with its own message
# instead of being reported as a pair-budget violation.
MIN_DOCUMENT_TOKENS = 64


def configured_rerank_batch_size(*, using_cuda=False, precision=None):
    """Batch size for cross-encoder scoring; defaults to 16 on CUDA FP16/FP32, 1 on CPU/INT8."""
    raw = (os.getenv('ENTERPRISE_POLICY_RERANK_BATCH_SIZE') or '').strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError('ENTERPRISE_POLICY_RERANK_BATCH_SIZE must be an integer') from None
        if not 1 <= value <= 64:
            raise ValueError('ENTERPRISE_POLICY_RERANK_BATCH_SIZE out of range')
        return value
    if using_cuda and str(precision or '').strip().lower() in {'fp16', 'fp32'}:
        return 16
    return 1


class LocalCrossEncoder:
    """Local ONNX sequence classifier; model assets must match their manifest."""
    def __init__(self, directory, *, device=None, batch_size=None):
        import hashlib
        import json
        from pathlib import Path
        import onnxruntime as ort
        from tokenizers import Tokenizer

        root = Path(directory).resolve(strict=True)
        manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
        if manifest.get('max_tokens') != MAX_PAIR_TOKENS:
            raise ValueError('unsupported reranker configuration')
        for name in ('tokenizer.json', 'model.onnx'):
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != manifest['files'][name]:
                raise ValueError('reranker asset hash mismatch')
        self.identity = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        self.precision = manifest.get('precision')
        self.tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
        # Reject over-budget pairs explicitly, including tokenizers whose JSON
        # was saved with truncation or padding enabled.
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        token_to_id = getattr(self.tokenizer, 'token_to_id', None)
        pad_id = None
        if callable(token_to_id):
            for tok in ('<pad>', '[PAD]'):
                candidate = token_to_id(tok)
                if isinstance(candidate, int):
                    pad_id = candidate
                    break
        self.pad_token_id = 0 if pad_id is None else pad_id
        options = ort.SessionOptions()
        options.intra_op_num_threads = onnx_intra_threads()
        providers = onnx_providers(device=device, precision=self.precision, ort_module=ort)
        self.session = ort.InferenceSession(str(root / 'model.onnx'), sess_options=options, providers=providers)
        get_active = getattr(self.session, 'get_providers', None)
        self.active_providers = list(get_active()) if callable(get_active) else list(providers)
        self.using_cuda = 'CUDAExecutionProvider' in self.active_providers
        self.batch_size = batch_size

    def score(self, query, documents):
        """Score each (query, document) pair, truncating documents that do not fit.

        Returns ``(scores, meta)`` where ``meta[i]`` is ``{'truncated': bool, 'tokens': int}``.

        A query that cannot fit is still rejected: it is the caller's intent and silently
        shortening it would change what was asked. A document that does not fit is truncated
        *for scoring only* — the caller keeps the original text, so provenance and stored
        content are unchanged; ``meta`` records that the score came from a prefix.
        """
        scores, meta = [], []
        inputs = {item.name for item in self.session.get_inputs()}
        if not {'input_ids', 'attention_mask'} <= inputs or inputs - {'input_ids', 'attention_mask', 'token_type_ids'}:
            raise ValueError('unsupported reranker inputs')
        # Check the query once, before pairing, so an oversized question is diagnosable.
        if len(self.tokenizer.encode(query).ids) > MAX_PAIR_TOKENS - MIN_DOCUMENT_TOKENS:
            raise ValueError('reranker query exceeds token budget: 查询过长，超出重排模型输入预算')
        if not documents:
            return scores, meta
        prepared = []
        for document in documents:
            encoded, truncated = self._fit(query, document)
            prepared.append(encoded)
            meta.append({'truncated': truncated, 'tokens': len(encoded.ids)})
        bs = (self.batch_size if self.batch_size is not None
              else configured_rerank_batch_size(using_cuda=self.using_cuda, precision=self.precision))
        if bs <= 1 or len(prepared) <= 1:
            for encoded in prepared:
                values = {'input_ids': [encoded.ids], 'attention_mask': [encoded.attention_mask],
                          'token_type_ids': [encoded.type_ids]}
                result = np.asarray(self.session.run(
                    None, {key: np.asarray(values[key], dtype=np.int64) for key in inputs})[0])
                if result.size != 1 or not np.isfinite(result).all():
                    raise ValueError('invalid reranker output')
                scores.append(float(result.reshape(-1)[0]))
            return scores, meta
        for start in range(0, len(prepared), bs):
            chunk = prepared[start:start + bs]
            max_len = max(len(item.ids) for item in chunk)
            pad_id = self.pad_token_id
            values = {
                'input_ids': [list(item.ids) + [pad_id] * (max_len - len(item.ids)) for item in chunk],
                'attention_mask': [list(item.attention_mask) + [0] * (max_len - len(item.attention_mask)) for item in chunk],
                'token_type_ids': [list(item.type_ids) + [0] * (max_len - len(item.type_ids)) for item in chunk],
            }
            result = np.asarray(self.session.run(
                None, {key: np.asarray(values[key], dtype=np.int64) for key in inputs})[0])
            flat = result.reshape(-1)
            if flat.size != len(chunk) or not np.isfinite(flat).all():
                raise ValueError('invalid reranker output')
            scores.extend(float(v) for v in flat)
        return scores, meta

    def _fit(self, query, document):
        """Encode ``(query, document)`` once when it fits, or binary-search the longest prefix.

        Binary search rather than a character estimate: the tokenizer decides the boundary,
        and a fixed chars-per-token ratio is exactly the guess this guard exists to avoid.
        """
        encoded = self.tokenizer.encode(query, document)
        if len(encoded.ids) <= MAX_PAIR_TOKENS:
            return encoded, False
        low, high, best = 0, len(document), 0
        while low <= high:
            middle = (low + high) // 2
            candidate = document[:middle]
            if len(self.tokenizer.encode(query, candidate).ids) <= MAX_PAIR_TOKENS:
                best, low = middle, middle + 1
            else:
                high = middle - 1
        return self.tokenizer.encode(query, document[:best]), True


def configured_rerank_pool(limit):
    """Cross-encoder candidate pool size; default 16..48 balances CPU latency and MRR."""
    raw = (os.getenv('ENTERPRISE_POLICY_RERANK_POOL') or '').strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError('ENTERPRISE_POLICY_RERANK_POOL must be an integer') from None
        if not limit <= value <= 80:
            raise ValueError('ENTERPRISE_POLICY_RERANK_POOL out of range')
        return value
    return min(48, max(16, 3 * limit))


def cross_encoder_select(query, ranked, scorer, *, limit, parent_limit=1, pool_size=None):
    if type(parent_limit) is not int or not 1 <= parent_limit <= 3:
        raise ValueError('invalid parent document limit')
    if pool_size is None:
        pool_size = configured_rerank_pool(limit)
    elif type(pool_size) is not int or not limit <= pool_size <= 80:
        raise ValueError('invalid rerank pool size')
    pool = ranked[:pool_size]
    scores, meta = scorer.score(query, [row['content'] for row in pool])
    if len(scores) != len(pool) or len(meta) != len(pool) or any(not np.isfinite(score) for score in scores):
        raise ValueError('invalid reranker scores')
    ordered = sorted(enumerate(zip(pool, scores)), key=lambda item: (-item[1][1], item[0]))
    selected, counts = [], {}
    for index, (row, score) in ordered:
        provenance = row['provenance']
        parent = (provenance['source_id'], provenance['source_version'],
                  provenance.get('parent_sha256') or provenance['source_sha256'])
        if counts.get(parent, 0) >= parent_limit:
            continue
        counts[parent] = counts.get(parent, 0) + 1
        # `truncated`/`tokens` describe what the model actually saw; the returned row keeps the
        # full original content, so a truncated score is visible without altering the source.
        detail = {'strategy': 'cross_encoder', 'model_id': scorer.identity, 'base_rank': index + 1,
                  'selected_rank': len(selected) + 1, 'score': float(score), 'pool_size': len(pool),
                  'parent_limit': parent_limit, 'truncated': meta[index]['truncated'],
                  'tokens': meta[index]['tokens']}
        selected.append({**row, 'retrieval': {**row.get('retrieval', {}), 'rerank': detail}})
        if len(selected) == limit:
            break
    return selected


def mmr_select(ranked, vectors, *, limit, parent_limit=1):
    if type(parent_limit) is not int or not 1 <= parent_limit <= 3:
        raise ValueError('invalid parent document limit')
    pool = ranked[:min(80, max(24, 8 * limit))]
    selected, remaining, counts = [], list(enumerate(pool)), {}
    while remaining and len(selected) < limit:
        options = []
        for index, row in remaining:
            parent = (row['provenance']['source_id'], row['provenance']['source_version'],
                      row['provenance'].get('parent_sha256') or row['provenance']['source_sha256'])
            if counts.get(parent, 0) >= parent_limit:
                continue
            similarity = max((float(vectors[row['id']] @ vectors[other['id']])
                              for _, other, _ in selected), default=0.)
            redundancy = max(0., min(1., similarity))
            value = .7 / (index + 1) - .3 * redundancy
            if not np.isfinite(value):
                raise ValueError('invalid MMR similarity')
            options.append((value, -index, row['id'], parent, redundancy))
        if not options:
            break  # The parent cap is strict; never backfill duplicate parents.
        value, negative_index, identity, parent, redundancy = max(options)
        index = -negative_index
        row = pool[index]
        selected.append((index, row, {'strategy': 'mmr_v1', 'base_rank': index + 1,
            'selected_rank': len(selected) + 1, 'mmr_score': value, 'redundancy': redundancy,
            'relevance_weight': .7, 'parent_limit': parent_limit, 'pool_size': len(pool)}))
        counts[parent] = counts.get(parent, 0) + 1
        remaining = [(i, candidate) for i, candidate in remaining if candidate['id'] != identity]
    return [{**row, 'retrieval': {**row.get('retrieval', {}), 'rerank': detail}}
            for _, row, detail in selected]
