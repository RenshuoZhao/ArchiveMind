"""Remote embedding provider for the Alibaba Bailian (DashScope) endpoint.

This is the only place in the policy retrieval chain that performs a network
call or holds credentials. Callers must still filter candidates before passing
texts here, exactly as with the local provider.
"""
import hashlib
import os
import threading

import numpy as np

from enterprise_agents.embeddings import normalize

BATCH_LIMIT = 10
MAX_CHARS = 6000


class EmbeddingUnavailable(RuntimeError):
    """Raised when the remote provider cannot return a usable vector."""


class BailianEmbedding:
    def __init__(self, *, api_key, base_url, model, dimensions=None,
                 client=None, batch_limit=BATCH_LIMIT):
        if not api_key or not base_url or not model:
            raise ValueError('bailian embedding requires api_key, base_url and model')
        if dimensions is not None and (type(dimensions) is not int or dimensions <= 0):
            raise ValueError('bailian embedding dimensions must be a positive integer')
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.model = model
        self.dimensions = dimensions
        self.batch_limit = batch_limit
        self.metadata = {'provider': 'bailian', 'model': model, 'dimensions': dimensions,
                         'base_url': self.base_url}
        self.identity = hashlib.sha256(json_identity(self.metadata).encode()).hexdigest()
        self._client_instance = client
        self._client_lock = threading.Lock()
        self._cache = {}
        self._cache_lock = threading.Lock()

    def client(self):
        if self._client_instance is None:
            with self._client_lock:
                if self._client_instance is None:
                    from openai import OpenAI
                    self._client_instance = OpenAI(api_key=self.api_key, base_url=self.base_url,
                                                   timeout=30.0, max_retries=0)
        return self._client_instance

    def embed(self, text, *, query=False):
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARS:
            raise ValueError('embedding input exceeds text budget')
        cached = self._cached(text)
        if cached is not None:
            return cached
        return self.embed_many([text])[0]

    def embed_many(self, texts):
        values = list(texts)
        if not values:
            return []
        for text in values:
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARS:
                raise ValueError('embedding input exceeds text budget')
        out = []
        for start in range(0, len(values), self.batch_limit):
            window = values[start:start + self.batch_limit]
            out.extend(self._request(window))
        with self._cache_lock:
            for text, vector in zip(values, out):
                self._cache[text] = vector
        return out

    def _request(self, texts):
        kwargs = {'model': self.model, 'input': texts, 'encoding_format': 'float'}
        if self.dimensions:
            kwargs['dimensions'] = self.dimensions
        try:
            response = self.client().embeddings.create(**kwargs)
        except Exception as error:
            raise EmbeddingUnavailable(
                'bailian embedding request failed: %s: %s'
                % (type(error).__name__, str(error)[:200])) from error
        ordered = sorted(response.data, key=lambda item: item.index)
        if len(ordered) != len(texts):
            raise EmbeddingUnavailable('bailian embedding returned %d vectors for %d inputs'
                                       % (len(ordered), len(texts)))
        vectors = []
        for item in ordered:
            try:
                value = normalize(np.asarray(item.embedding, dtype=np.float32))
            except Exception as error:
                raise EmbeddingUnavailable('bailian embedding returned an invalid vector: %s'
                                           % error) from error
            if self.dimensions and value.shape[0] != self.dimensions:
                raise EmbeddingUnavailable('bailian embedding dimension %d does not match %d'
                                           % (value.shape[0], self.dimensions))
            vectors.append(value)
        return vectors

    def _cached(self, text):
        with self._cache_lock:
            return self._cache.get(text)


def json_identity(metadata):
    return '\n'.join('%s=%s' % (key, metadata[key]) for key in sorted(metadata))


def from_env(environ=None):
    environ = environ if environ is not None else os.environ
    key = (environ.get('DASHSCOPE_API_KEY') or '').strip()
    base_url = (environ.get('DASHSCOPE_BASE_URL') or '').strip()
    model = (environ.get('DASHSCOPE_EMBEDDING_MODEL') or '').strip()
    raw_dimensions = (environ.get('DASHSCOPE_EMBEDDING_DIMENSIONS') or '').strip()
    if not key or not base_url or not model:
        raise ValueError('bailian embedding is selected but DASHSCOPE_API_KEY, '
                         'DASHSCOPE_BASE_URL or DASHSCOPE_EMBEDDING_MODEL is missing')
    dimensions = None
    if raw_dimensions:
        try:
            dimensions = int(raw_dimensions)
        except ValueError as error:
            raise ValueError('DASHSCOPE_EMBEDDING_DIMENSIONS must be an integer') from error
    return BailianEmbedding(api_key=key, base_url=base_url, model=model, dimensions=dimensions)
