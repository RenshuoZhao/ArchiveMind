"""Small corpus BM25 retrieval, with ACL and effective-version filtering BEFORE ranking."""
import json
import math
import os
import re
from collections import Counter
from datetime import date
from functools import lru_cache
from pathlib import Path


DEFAULT_CORPUS = Path(__file__).parent / "knowledge" / "policies.json"


def corpus_path():
    """知识库文件位置。设置 ENTERPRISE_POLICY_CORPUS 时用它，否则回落内置 policies.json。

    相对路径按当前工作目录解析；文件不存在直接报错，不静默回落——
    否则配错路径会表现为“检索不到东西”而不是“配置错了”。
    """
    raw = os.getenv("ENTERPRISE_POLICY_CORPUS", "").strip()
    if not raw:
        return DEFAULT_CORPUS
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        raise ValueError(f"policy corpus not found: {path}")
    return path


def load_corpus(path=None):
    target = Path(path) if path is not None else corpus_path()
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("policy corpus must be a list")
    return payload


def tokens(text):
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.lower())
    return [t for word in words for t in
            ([word[i:i + 2] for i in range(len(word) - 1)] if re.fullmatch(r"[\u3400-\u9fff]+", word) else [word])]


DEFAULT_TIER_WEIGHTS = {"policy": 1.0, "law": 1.0}
DEFAULT_TIER_QUOTA = {"policy": 2, "law": 1}


def tier_weights():
    """分层权重：业务制度优先，法规依据降权。

    语料只有一层时（旧库 4 条全部无 tier）落到 1.0，排序与加分层前完全一致。
    设置 ENTERPRISE_POLICY_TIER_WEIGHTS='policy=1,law=1' 可关闭分层。
    """
    raw = os.getenv("ENTERPRISE_POLICY_TIER_WEIGHTS", "").strip()
    if not raw:
        return dict(DEFAULT_TIER_WEIGHTS)
    weights = {}
    for item in raw.split(","):
        name, separator, value = item.partition("=")
        if not separator or not name.strip():
            raise ValueError("invalid policy tier weights")
        try:
            weight = float(value)
        except ValueError:
            raise ValueError("invalid policy tier weights") from None
        if not 0 < weight <= 1:
            raise ValueError("policy tier weight must be in (0, 1]")
        weights[name.strip()] = weight
    if not weights:
        raise ValueError("invalid policy tier weights")
    return weights


def apply_tier_weights(rows):
    """按 tier 加权后重排。

    分数只用于排序，原始分留在 raw_score，避免下游把加权分当相似度用。
    同一 tier 内部的相对顺序不变，所以单层语料的结果与加分层前一模一样。
    """
    weights = tier_weights()
    weighted = []
    for row in rows:
        tier = row.get("tier") or "policy"
        weight = weights.get(tier, 1.0)
        retrieval = dict(row.get("retrieval") or {})
        retrieval.update({"tier": tier, "tier_weight": weight})
        weighted.append({**row, "raw_score": row["score"],
                         "score": row["score"] * weight, "retrieval": retrieval})
    return sorted(weighted, key=lambda x: (-x["score"], x["id"]))


def parent_identity(row):
    provenance = row.get("provenance") or {}
    return (provenance.get("source_id") or row["id"], provenance.get("source_version"),
            provenance.get("parent_sha256") or provenance.get("source_sha256"))


def tier_quota():
    """分层配额：top-k 里各层最多占几席。

    只加权会让制度占满全部名额（实测 limit=8 时法规一条都进不来），
    而「制度说怎么做、法规说依据」需要两者同时在场。
    配额按配置顺序排先后，取不满的层由后面按分数的行补齐，
    所以配额是上限而不是硬塞。设 none 可关闭。
    """
    raw = os.getenv("ENTERPRISE_POLICY_TIER_QUOTA", "").strip()
    if not raw:
        return dict(DEFAULT_TIER_QUOTA)
    if raw.lower() in {"none", "off"}:
        return None
    quota = {}
    for item in raw.split(","):
        name, separator, value = item.partition("=")
        if not separator or not name.strip() or not value.strip().isdigit():
            raise ValueError("invalid policy tier quota")
        quota[name.strip()] = int(value)
    if not quota or sum(quota.values()) < 1:
        raise ValueError("invalid policy tier quota")
    return quota


def apply_tier_quota(rows, limit):
    """按配额重排，不截断——截断交给 collapse_by_parent，parent 折叠仍生效。"""
    quota = tier_quota()
    if not quota or len({row.get("tier") or "policy" for row in rows}) < 2:
        return rows  # 单层语料没有可分配的席位，保持原序
    picked, used, parents = [], set(), set()
    for tier, count in quota.items():
        for row in rows:
            if count <= 0:
                break
            if row["id"] in used or (row.get("tier") or "policy") != tier:
                continue
            parent = parent_identity(row)
            if parent in parents:
                continue
            picked.append(row)
            used.add(row["id"])
            parents.add(parent)
            count -= 1
    picked.extend(row for row in rows if row["id"] not in used)
    return picked


def eligible_documents(corpus, *, business, role, as_of):
    if date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError('retrieval date must be YYYY-MM-DD')
    docs = []
    for doc in corpus:
        if any(not isinstance(doc.get(k), list) or not all(isinstance(v, str) for v in doc[k])
               for k in ('roles', 'domains')):
            raise ValueError('invalid retrieval access metadata')
        if any(not isinstance(doc.get(k), str) or not doc[k] for k in ('id', 'title', 'content', 'version')):
            raise ValueError('invalid retrieval source metadata')
        if date.fromisoformat(doc['valid_from']).isoformat() != doc['valid_from']:
            raise ValueError('source date must be YYYY-MM-DD')
        if doc['valid_to'] is not None:
            if date.fromisoformat(doc['valid_to']).isoformat() != doc['valid_to']:
                raise ValueError('source date must be YYYY-MM-DD')
            if doc['valid_to'] <= doc['valid_from']:
                raise ValueError('invalid source effective interval')
        if (role in doc['roles'] and business in doc['domains'] and
                doc['valid_from'] <= as_of and (not doc['valid_to'] or as_of < doc['valid_to'])):
            docs.append(doc)
    return docs


def bm25_rank(query, docs):
    """Score only the already-authorized corpus, including its IDF statistics."""
    counts = [Counter(tokens(d['title'] + d['content'])) for d in docs]
    doc_lens = [sum(c.values()) for c in counts]
    average = sum(doc_lens) / max(1, len(counts))
    q_terms = set(tokens(query))
    # Precompute document frequencies once (O(|Q| * N)) instead of inside the doc loop (O(|Q| * N^2)).
    dfs = {t: sum(1 for c in counts if t in c) for t in q_terms}
    idfs = {t: math.log(1 + (len(docs) - freq + .5) / (freq + .5)) for t, freq in dfs.items()}
    scores = []
    for doc, c, dl in zip(docs, counts, doc_lens):
        score = 0
        norm = 1.2 * (.25 + .75 * dl / max(1, average))
        for t in q_terms:
            f = c[t]
            if f:
                score += idfs[t] * f * 2.2 / (f + norm)
        scores.append({**doc, 'score': round(score, 6)})
    return sorted(scores, key=lambda x: (-x['score'], x['id']))


def collapse_by_parent(rows, limit, parent_limit=1):
    """Keep at most parent_limit chunks per parent document, in rank order.

    A parent is (source_id, source_version, source_sha256), so a revised version of
    the same source stays a separate document. Never backfills: a scope with fewer
    distinct parents than limit returns fewer rows. Original rows are not mutated.
    """
    if type(parent_limit) is not int or not 1 <= parent_limit <= 3:
        raise ValueError('invalid parent document limit')
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('invalid retrieval limit')
    selected, counts, dropped = [], {}, 0
    for row in rows:
        provenance = row.get('provenance') or {}
        parent = (provenance.get('source_id') or row['id'],
                  provenance.get('source_version'),
                  provenance.get('parent_sha256') or provenance.get('source_sha256'))
        if counts.get(parent, 0) >= parent_limit:
            dropped += 1
            continue
        counts[parent] = counts.get(parent, 0) + 1
        selected.append(row)
        if len(selected) == limit:
            break
    detail = {'parent_limit': parent_limit, 'distinct_parents': len(counts), 'dropped': dropped}
    return [{**row, 'retrieval': {**(row.get('retrieval') or {}), 'parent_collapse': detail}}
            for row in selected]


def configured_top_k():
    """Retrieval depth. Default 3 keeps the previous behaviour; opt in via env."""
    raw = os.getenv('ENTERPRISE_POLICY_TOP_K', '3').strip()
    try:
        value = int(raw)
    except ValueError:
        raise ValueError('ENTERPRISE_POLICY_TOP_K must be an integer') from None
    if not 1 <= value <= 20:
        raise ValueError('ENTERPRISE_POLICY_TOP_K out of range')
    return value


HEADER_MARKERS = ('演示与知识库测试', '不构成法律意见', '本文为演示')


def configured_drop_headers():
    return os.getenv('ENTERPRISE_POLICY_DROP_HEADERS', 'false').strip().lower() == 'true'


def is_document_header(row):
    """A chunk that is only a document title plus a disclaimer, with no substance."""
    text = (row.get('content') or '').strip()
    if not text.startswith('#'):
        return False
    head = text[:200]
    return any(marker in head for marker in HEADER_MARKERS)


def _pgvector_retrieve(query, *, business, role, as_of, limit, method, embedder,
                       pgvector_store, rerank, parent_limit, reranker, tiers,
                       docs=None, sync_pgvector=False):
    from enterprise_agents.embeddings import normalize

    if embedder is None or pgvector_store is None:
        raise ValueError('embedding model and pgvector store required')
    if rerank == 'mmr':
        raise ValueError('MMR is only supported with the sqlite vector backend')
    if date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError('retrieval date must be YYYY-MM-DD')
    if docs is not None and sync_pgvector:
        pgvector_store.upsert_chunks(docs, embedder)
    if docs is None:
        has_eligible = getattr(pgvector_store, 'has_eligible', None)
        if callable(has_eligible) and not has_eligible(
            embedder_id=embedder.identity,
            business=business,
            role=role,
            as_of=as_of,
            tiers=tiers,
        ):
            return []
    query_vector = normalize(embedder.embed(query, query=True))
    candidate_k = max(48, limit * 12)
    semantic = pgvector_store.search_semantic(
        query_vector,
        embedder_id=embedder.identity,
        business=business,
        role=role,
        as_of=as_of,
        limit=candidate_k,
        tiers=tiers,
    )
    if docs is not None:
        allowed_ids = {d['id'] for d in docs}
        semantic = [row for row in semantic if row['id'] in allowed_ids]
    if not semantic:
        return []
    semantic = apply_tier_quota(apply_tier_weights(semantic), limit)
    if method == 'vector':
        if rerank == 'cross_encoder':
            if reranker is None:
                raise ValueError('local reranker required')
            from enterprise_agents.reranking import cross_encoder_select
            return cross_encoder_select(query, semantic, reranker, limit=limit, parent_limit=parent_limit)
        return collapse_by_parent(semantic, limit, parent_limit)

    lexical_pool = docs if docs is not None else semantic
    lexical = apply_tier_quota(apply_tier_weights(bm25_rank(query, lexical_pool)), limit)
    bm25_ranks = {doc['id']: i + 1 for i, doc in enumerate(lexical)}
    vec_ranks = {doc['id']: i + 1 for i, doc in enumerate(semantic)}
    by_id = {doc['id']: doc for doc in semantic}
    if docs is not None:
        for doc in docs:
            by_id.setdefault(doc['id'], doc)
    miss_bm25 = len(lexical) + 1
    miss_vec = len(semantic) + 1
    fused = []
    for doc_id, doc in by_id.items():
        b_rank = bm25_ranks.get(doc_id, miss_bm25)
        v_rank = vec_ranks.get(doc_id, miss_vec)
        base_meta = dict(doc.get('retrieval') or {})
        base_meta.update({
            'method': 'hybrid_rrf',
            'backend': 'pgvector_hnsw',
            'bm25_rank': b_rank,
            'vector_rank': v_rank,
            'model_id': embedder.identity,
        })
        fused.append({
            **doc,
            'score': 1 / (60 + b_rank) + 1 / (60 + v_rank),
            'retrieval': base_meta,
        })
    ranked = apply_tier_quota(
        apply_tier_weights(sorted(fused, key=lambda x: (-x['score'], x['id']))), limit)
    if rerank == 'cross_encoder':
        if reranker is None:
            raise ValueError('local reranker required')
        from enterprise_agents.reranking import cross_encoder_select
        return cross_encoder_select(query, ranked, reranker, limit=limit, parent_limit=parent_limit)
    return collapse_by_parent(ranked, limit, parent_limit)


def retrieve(query, *, business, role, as_of, limit=3, corpus=None,
             method='bm25', embedder=None, cache_path=None, rerank='none', parent_limit=1,
             reranker=None, tiers=None, vector_backend='sqlite', pgvector_store=None,
             sync_pgvector=False):
    if method not in {'bm25', 'vector', 'hybrid'} or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('invalid retrieval configuration')
    if vector_backend not in {'sqlite', 'pgvector'}:
        raise ValueError('invalid policy vector backend')
    if rerank not in {'none', 'mmr', 'cross_encoder'} or (rerank == 'mmr' and method == 'bm25'):
        raise ValueError('MMR requires vector or hybrid retrieval')
    if type(parent_limit) is not int or not 1 <= parent_limit <= 3:
        raise ValueError('invalid parent document limit')
    if tiers is not None:
        if not isinstance(tiers, (set, frozenset, list, tuple)) or not tiers:
            raise ValueError('invalid retrieval tier filter')
    if not isinstance(query, str) or not query.strip() or len(query) > 3000:
        raise ValueError('invalid retrieval query')
    if vector_backend == 'pgvector' and method in {'vector', 'hybrid'} and corpus is None:
        return _pgvector_retrieve(
            query,
            business=business,
            role=role,
            as_of=as_of,
            limit=limit,
            method=method,
            embedder=embedder,
            pgvector_store=pgvector_store,
            rerank=rerank,
            parent_limit=parent_limit,
            reranker=reranker,
            tiers=tiers,
            docs=None,
            sync_pgvector=False,
        )
    corpus = corpus if corpus is not None else load_corpus()
    docs = eligible_documents(corpus, business=business, role=role, as_of=as_of)
    if tiers is not None:
        # 「制度是口径、法规是依据」是同一次检索的两种产出，
        # 需要纯法条时显式只要 law，不要靠排序去猜。
        docs = [d for d in docs if (d.get('tier') or 'policy') in tiers]
    if not docs:
        return []  # Do not even initialize embeddings for an unauthorized scope.
    if len({d['id'] for d in docs}) != len(docs):
        raise ValueError('duplicate eligible source IDs')
    from enterprise_agents.chunks import chunk_documents
    docs = chunk_documents(docs)
    if configured_drop_headers():
        docs = [d for d in docs if not is_document_header(d)]
        if not docs:
            return []
    if vector_backend == 'pgvector' and method in {'vector', 'hybrid'}:
        return _pgvector_retrieve(
            query,
            business=business,
            role=role,
            as_of=as_of,
            limit=limit,
            method=method,
            embedder=embedder,
            pgvector_store=pgvector_store,
            rerank=rerank,
            parent_limit=parent_limit,
            reranker=reranker,
            tiers=tiers,
            docs=docs,
            sync_pgvector=sync_pgvector,
        )
    lexical = apply_tier_quota(apply_tier_weights(bm25_rank(query, docs)), limit)
    if method == 'bm25':
        if rerank == 'cross_encoder':
            if reranker is None: raise ValueError('local reranker required')
            from enterprise_agents.reranking import cross_encoder_select
            return cross_encoder_select(query, lexical, reranker, limit=limit, parent_limit=parent_limit)
        return collapse_by_parent(lexical, limit, parent_limit)
    from enterprise_agents.embeddings import VectorCache, normalize
    if embedder is None or cache_path is None:
        raise ValueError('local embedding model and cache path required')
    cache = VectorCache(cache_path)
    query_vector = normalize(embedder.embed(query, query=True))
    doc_vectors = cache.documents(docs, embedder)
    semantic, vectors = [], {}
    for doc, vector in zip(docs, doc_vectors):
        if vector.shape != query_vector.shape:
            raise ValueError('embedding dimension mismatch')
        vectors[doc['id']] = vector
        semantic.append({**doc, 'score': float(query_vector @ vector),
                         'retrieval': {'method': 'vector', 'model_id': embedder.identity}})
    semantic.sort(key=lambda x: (-x['score'], x['id']))
    semantic = apply_tier_quota(apply_tier_weights(semantic), limit)
    if method == 'vector':
        if rerank == 'cross_encoder':
            if reranker is None: raise ValueError('local reranker required')
            from enterprise_agents.reranking import cross_encoder_select
            return cross_encoder_select(query, semantic, reranker, limit=limit, parent_limit=parent_limit)
        if rerank == 'mmr':
            from enterprise_agents.reranking import mmr_select
            return mmr_select(semantic, vectors, limit=limit, parent_limit=parent_limit)
        return collapse_by_parent(semantic, limit, parent_limit)
    # RRF avoids comparing incomparable BM25 and cosine score scales.
    ranks = [{doc['id']: i + 1 for i, doc in enumerate(ranking)} for ranking in (lexical, semantic)]
    fused = [{**doc, 'score': sum(1 / (60 + rank[doc['id']]) for rank in ranks),
              'retrieval': {'method': 'hybrid_rrf', 'bm25_rank': ranks[0][doc['id']],
                            'vector_rank': ranks[1][doc['id']], 'model_id': embedder.identity}}
             for doc in docs]
    ranked = apply_tier_quota(
        apply_tier_weights(sorted(fused, key=lambda x: (-x['score'], x['id']))), limit)
    if rerank == 'cross_encoder':
        if reranker is None: raise ValueError('local reranker required')
        from enterprise_agents.reranking import cross_encoder_select
        return cross_encoder_select(query, ranked, reranker, limit=limit, parent_limit=parent_limit)
    if rerank == 'mmr':
        from enterprise_agents.reranking import mmr_select
        return mmr_select(ranked, vectors, limit=limit, parent_limit=parent_limit)
    return collapse_by_parent(ranked, limit, parent_limit)


def configured_method():
    method = os.getenv('ENTERPRISE_POLICY_RETRIEVAL', 'bm25')
    if method not in {'bm25', 'vector', 'hybrid'}:
        raise ValueError('invalid policy retrieval method')
    return method


def configured_vector_backend():
    backend = (os.getenv('ENTERPRISE_POLICY_VECTOR_BACKEND', 'sqlite') or 'sqlite').strip().lower()
    if backend not in {'sqlite', 'pgvector'}:
        raise ValueError('invalid policy vector backend')
    return backend


@lru_cache(maxsize=2)
def pgvector_store(dsn=None):
    from enterprise_agents.pgvector_store import PgVectorPolicyStore
    return PgVectorPolicyStore(dsn=dsn)


def configured_rerank():
    value = os.getenv('ENTERPRISE_POLICY_RERANK', 'none')
    if value not in {'none', 'mmr', 'cross_encoder'}:
        raise ValueError('invalid policy rerank configuration')
    if value == 'mmr' and configured_method() == 'bm25':
        raise ValueError('MMR requires vector or hybrid retrieval')
    return value


@lru_cache(maxsize=2)
def local_embedder(directory):
    from enterprise_agents.embeddings import LocalBGE
    return LocalBGE(directory)


@lru_cache(maxsize=2)
def local_reranker(directory):
    from enterprise_agents.reranking import LocalCrossEncoder
    return LocalCrossEncoder(directory)


def configured_embedder():
    return (os.getenv('ENTERPRISE_POLICY_EMBEDDER', 'bailian') or 'bailian').strip().lower()


def local_fallback_embedder():
    """Optional local ONNX BGE backup embedder used when remote primary is unavailable."""
    directory = (os.environ.get('ENTERPRISE_EMBEDDING_DIR') or '').strip()
    if not directory:
        return None
    return local_embedder(directory)


@lru_cache(maxsize=2)
def policy_embedder():
    """Selected embedding provider; Alibaba Bailian API is the default with local BGE backup."""
    explicit = (os.getenv('ENTERPRISE_POLICY_EMBEDDER') or '').strip().lower()
    provider = explicit or 'bailian'
    if provider == 'local':
        directory = os.environ.get('ENTERPRISE_EMBEDDING_DIR')
        if not directory:
            raise ValueError('local embedding directory not configured')
        return local_embedder(directory)
    if provider == 'bailian':
        from enterprise_agents.embeddings_remote import from_env
        try:
            return from_env()
        except ValueError:
            # When using the implicit default (unset env) in an offline/local-only setup,
            # allow falling back to local ONNX BGE if ENTERPRISE_EMBEDDING_DIR is configured.
            if not explicit:
                backup = local_fallback_embedder()
                if backup is not None:
                    return backup
            raise
    raise ValueError('invalid policy embedding provider')


def retrieve_configured(query, *, cache_path, **kwargs):
    method = configured_method()
    rerank = configured_rerank()
    vector_backend = configured_vector_backend()
    parent_limit = int(os.getenv('ENTERPRISE_POLICY_PARENT_LIMIT', '1'))
    if method == 'bm25' and rerank == 'none':
        return retrieve(query, parent_limit=parent_limit, **kwargs)
    explicit_corpus = kwargs.pop('corpus', None)
    scorer = None
    if rerank == 'cross_encoder':
        directory = os.environ.get('ENTERPRISE_RERANKER_DIR')
        if not directory: raise ValueError('local reranker directory not configured')
        scorer = local_reranker(directory)
    if method == 'bm25':
        corpus = explicit_corpus if explicit_corpus is not None else load_corpus()
        docs = eligible_documents(corpus, business=kwargs['business'], role=kwargs['role'], as_of=kwargs['as_of'])
        if not docs:
            return []
        return retrieve(query, method=method, corpus=docs, rerank=rerank, reranker=scorer,
                        parent_limit=parent_limit, **kwargs)

    active_store = pgvector_store() if vector_backend == 'pgvector' else None
    if vector_backend == 'pgvector' and explicit_corpus is None:
        docs = None
    else:
        corpus = explicit_corpus if explicit_corpus is not None else load_corpus()
        docs = eligible_documents(corpus, business=kwargs['business'], role=kwargs['role'], as_of=kwargs['as_of'])
        if not docs:
            return []

    from enterprise_agents.embeddings_remote import EmbeddingUnavailable
    primary = policy_embedder()
    try:
        return retrieve(query, method=method, corpus=docs, embedder=primary,
                        cache_path=cache_path, rerank=rerank, parent_limit=parent_limit,
                        reranker=scorer, vector_backend=vector_backend,
                        pgvector_store=active_store, **kwargs)
    except EmbeddingUnavailable:
        # Tier-1 failover: degrade from remote Bailian API to local ONNX BGE backup when configured,
        # preserving vector/hybrid + MMR/Cross-Encoder quality without external network calls.
        if configured_embedder() != 'local':
            try:
                backup = local_fallback_embedder()
            except Exception:
                backup = None
            if backup is not None and backup is not primary:
                try:
                    rows = retrieve(query, method=method, corpus=docs, embedder=backup,
                                    cache_path=cache_path, rerank=rerank, parent_limit=parent_limit,
                                    reranker=scorer, vector_backend=vector_backend,
                                    pgvector_store=active_store, **kwargs)
                    return [{**row, 'retrieval': {**(row.get('retrieval') or {}),
                                                 'fallback': 'local_bge', 'reason': 'embedding_unavailable'}}
                            for row in rows]
                except Exception:
                    pass
        # Tier-2 failover: a retrieval outage must not take the whole answer down; degrade to the
        # already-authorized lexical ranking and say so in the row metadata.
        bm25_docs = docs
        if bm25_docs is None:
            bm25_docs = eligible_documents(load_corpus(), business=kwargs['business'],
                                           role=kwargs['role'], as_of=kwargs['as_of'])
            if not bm25_docs:
                return []
        rows = retrieve(query, method='bm25', corpus=bm25_docs,
                        rerank='none' if rerank == 'mmr' else rerank,
                        reranker=scorer if rerank == 'cross_encoder' else None,
                        parent_limit=parent_limit, **kwargs)
        return [{**row, 'retrieval': {**(row.get('retrieval') or {}),
                                     'fallback': 'bm25', 'reason': 'embedding_unavailable'}}
                for row in rows]
