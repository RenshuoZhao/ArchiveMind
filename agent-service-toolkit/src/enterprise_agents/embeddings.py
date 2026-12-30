"""Local CPU BGE inference and a small exact-vector SQLite cache.

No downloads, network calls, credentials or business authorization live here.
Callers must filter candidates before passing texts or cache keys to this layer.
"""
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import numpy as np


def onnx_intra_threads():
    """Thread count for CPU ONNX Runtime sessions; honors ENTERPRISE_ONNX_THREADS if set."""
    raw = (os.getenv('ENTERPRISE_ONNX_THREADS') or '').strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError('ENTERPRISE_ONNX_THREADS must be an integer') from None
        if not 1 <= value <= 16:
            raise ValueError('ENTERPRISE_ONNX_THREADS out of range')
        return value
    return min(4, max(2, os.cpu_count() or 2))


def onnx_device():
    """Target ONNX Runtime device policy: auto (CUDA for FP16/FP32), cuda, or cpu."""
    raw = (os.getenv('ENTERPRISE_ONNX_DEVICE') or 'auto').strip().lower()
    if raw not in {'auto', 'cuda', 'cpu'}:
        raise ValueError('ENTERPRISE_ONNX_DEVICE must be auto, cuda, or cpu')
    return raw


def onnx_providers(*, device=None, precision=None, ort_module=None):
    """Select ONNX Runtime execution providers with safe CUDA preload and INT8 CPU guard."""
    if ort_module is None:
        import onnxruntime as ort_module
    mode = onnx_device() if device is None else str(device).strip().lower()
    if mode not in {'auto', 'cuda', 'cpu'}:
        raise ValueError('ENTERPRISE_ONNX_DEVICE must be auto, cuda, or cpu')
    if mode == 'cpu':
        return ['CPUExecutionProvider']
    preload = getattr(ort_module, 'preload_dlls', None)
    if callable(preload):
        try:
            preload()
        except Exception:
            pass
    get_avail = getattr(ort_module, 'get_available_providers', None)
    available = set(get_avail()) if callable(get_avail) else {'CPUExecutionProvider'}
    has_cuda = 'CUDAExecutionProvider' in available
    if mode == 'cuda':
        if not has_cuda:
            raise RuntimeError('CUDAExecutionProvider is not available')
        return ['CUDAExecutionProvider', 'CPUExecutionProvider']
    # In auto mode, only accelerate FP16/FP32 graphs on CUDA; INT8 DynamicQuantizeLinear
    # models bounce between CPU and GPU and run faster directly on CPUExecutionProvider.
    if has_cuda and str(precision or '').strip().lower() in {'fp16', 'fp32'}:
        return ['CUDAExecutionProvider', 'CPUExecutionProvider']
    return ['CPUExecutionProvider']


def normalize(vector):
    value = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(value)
    if value.ndim != 1 or not len(value) or not np.isfinite(value).all() or not np.isfinite(norm) or norm <= 0:
        raise ValueError('invalid embedding vector')
    return value / norm


class LocalBGE:
    def __init__(self, directory):
        from tokenizers import Tokenizer
        import onnxruntime as ort
        root = Path(directory).resolve(strict=True)
        manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
        if manifest['pooling'] != 'cls_l2' or manifest['max_tokens'] != 512:
            raise ValueError('unsupported local embedding configuration')
        for name in ('config.json', 'tokenizer.json', 'tokenizer_config.json', 'onnx/model_quantized.onnx'):
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != manifest['files'][name]:
                raise ValueError('embedding asset hash mismatch')
        self.identity = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        self.metadata = manifest
        self.tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = onnx_intra_threads()
        self.session = ort.InferenceSession(str(root / 'onnx/model_quantized.onnx'),
            sess_options=options, providers=['CPUExecutionProvider'])

    def embed(self, text, *, query=False):
        if not isinstance(text, str) or not text.strip() or len(text) > 6000:
            raise ValueError('embedding input exceeds text budget')
        if query:
            text = self.metadata['query_prefix'] + text
        encoded = self.tokenizer.encode(text)
        # Retrieval chunks must fit intact; never silently remove evidence text.
        if encoded.overflowing:
            raise ValueError('embedding text exceeds token budget')
        values = {'input_ids': encoded.ids, 'attention_mask': encoded.attention_mask,
                  'token_type_ids': encoded.type_ids}
        inputs = {item.name: np.asarray([values[item.name]], dtype=np.int64)
                  for item in self.session.get_inputs()}
        hidden = self.session.run(None, inputs)[0]
        return normalize(hidden[0, 0])


class VectorCache:
    """Persistence only: cosine ranking still scans the authorized candidate set."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, dimension INTEGER NOT NULL, vector BLOB NOT NULL)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def documents(self, docs, embedder):
        """Batch variant of document(); misses are embedded in embedder-sized windows."""
        docs = list(docs)
        if not docs:
            return []
        keys = [hashlib.sha256((embedder.identity + '\n' + json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(',', ':'))).encode()).hexdigest()
            for doc in docs]
        cached = self._fetch(keys)
        missing_keys, missing_texts = [], []
        for key, doc in zip(keys, docs):
            if key not in cached:
                missing_keys.append(key)
                missing_texts.append(doc['title'] + '\n' + doc['content'])
        if missing_texts:
            batch = getattr(embedder, 'embed_many', None)
            vectors = batch(missing_texts) if callable(batch) else [embedder.embed(t) for t in missing_texts]
            if len(vectors) != len(missing_texts):
                raise ValueError('embedding provider returned the wrong number of vectors')
            rows = []
            for key, vector in zip(missing_keys, vectors):
                value = normalize(np.asarray(vector, dtype=np.float32))
                cached[key] = value
                rows.append((key, len(value), value.tobytes()))
            with self.connect() as db:
                db.executemany('INSERT OR REPLACE INTO vectors VALUES (?,?,?)', rows)
        return [cached[key] for key in keys]

    def _fetch(self, keys):
        found = {}
        with self.connect() as db:
            for start in range(0, len(keys), 500):
                window = keys[start:start + 500]
                marks = ','.join('?' * len(window))
                for key, dimension, blob in db.execute(
                        'SELECT key,dimension,vector FROM vectors WHERE key IN (%s)' % marks, window):
                    value = np.frombuffer(blob, dtype=np.float32)
                    if len(value) != dimension:
                        raise ValueError('corrupt vector cache')
                    found[key] = normalize(value)
        return found

    def document(self, doc, embedder):
        payload = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        key = hashlib.sha256((embedder.identity + '\n' + payload).encode()).hexdigest()
        with self.connect() as db:
            row = db.execute('SELECT dimension,vector FROM vectors WHERE key=?', (key,)).fetchone()
            if row:
                value = np.frombuffer(row[1], dtype=np.float32)
                if len(value) != row[0]:
                    raise ValueError('corrupt vector cache')
                return normalize(value)
            value = normalize(embedder.embed(doc['title'] + '\n' + doc['content']))
            db.execute('INSERT OR REPLACE INTO vectors VALUES (?,?,?)', (key, len(value), value.tobytes()))
            return value
