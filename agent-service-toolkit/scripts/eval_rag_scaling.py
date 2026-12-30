"""Empirical RAG scalability curve benchmark (100 -> 100,000 corpus documents).

Measures how ArchiveMind's in-process ACL pre-filter + dynamic `chunk_documents` +
BM25 + SQLite `VectorCache` (`query_vector @ vector` exact scan) scales across
corpus sizes from 100 to 100,000 entries, capturing wall-clock P50/P95 latency,
stage breakdown, and `tracemalloc` peak memory allocation to identify the exact
architecture inflection point for offline indexing / dedicated vector DB migration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enterprise_agents.chunks import chunk_documents  # noqa: E402
from enterprise_agents.embeddings import VectorCache  # noqa: E402
from enterprise_agents.knowledge import (  # noqa: E402
    DEFAULT_CORPUS,
    eligible_documents,
    load_corpus,
    retrieve,
)
from enterprise_agents.pgvector_store import (  # noqa: E402
    PgVectorPolicyStore,
    chunk_content_sha,
    format_pgvector,
)


class _DeterministicEmbedder:
    """Fast L2-normalized deterministic embedder matching BGE-small 512d vector layout."""

    def __init__(self, dim: int = 512):
        self.dim = dim
        self.identity = f"scaling-probe-deterministic-{dim}d-v1"

    def embed(self, text: str, *, query: bool = False) -> np.ndarray:
        seed = int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "little")
        rng = np.random.default_rng(seed)
        vec = rng.standard_normal(self.dim, dtype=np.float32)
        return vec / np.linalg.norm(vec)

    def embed_many(self, texts: list[str]) -> list[np.ndarray]:
        return [self.embed(t) for t in texts]


def _load_base_docs() -> list[dict]:
    ext = ROOT.parents[1] / "knowledge" / "corpus" / "policies.generated.json"
    if ext.is_file():
        return load_corpus(ext)
    return load_corpus(DEFAULT_CORPUS)


def build_scaled_corpus(
    base_docs: list[dict], target_size: int, *, selectivity: float = 0.5
) -> tuple[list[dict], str]:
    """Scale real corpus cleanly with configurable ACL pass rate (e.g. 0.50 or 0.05)."""
    docs: list[dict] = []
    stride = max(1, int(round(1.0 / max(0.01, min(1.0, selectivity)))))
    for i in range(target_size - 1):
        src = base_docs[i % len(base_docs)]
        eligible = (i % stride) == 0
        docs.append(
            {
                "id": f"SCALE-{i:06d}",
                "parent_id": f"PARENT-{i // 2:06d}",
                "version": "1",
                "title": f"{src.get('title', '制度')[:40]}-{i}",
                "content": (src.get("content") or "人事档案调动与审查规范条款。")[:260],
                "valid_from": "2020-01-01",
                "valid_to": None if eligible else "2022-01-01",
                "roles": ["HR", "ADMIN"] if eligible else ["ADMIN"],
                "domains": ["material_review"] if eligible else ["audit_analysis"],
                "tier": "policy",
            }
        )
    needle_id = f"SCALE-NEEDLE-{target_size}"
    docs.append(
        {
            "id": needle_id,
            "parent_id": needle_id,
            "version": "1",
            "title": "特殊调岗证明核验唯一识别条款",
            "content": "当员工发生跨部门异动且材料包含特殊加盖电子印章校验码 ZQ-9981 时，须核验原部门权限回收回执并保留调岗审批快照。",
            "valid_from": "2020-01-01",
            "valid_to": None,
            "roles": ["HR", "ADMIN"],
            "domains": ["material_review"],
            "tier": "policy",
        }
    )
    return docs, needle_id


def _pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def run_scaling_experiment(scales: tuple[int, ...] = (100, 778, 2000, 5000, 10000, 25000, 50000, 100000)) -> dict:
    base_docs = _load_base_docs()
    embedder = _DeterministicEmbedder(dim=512)
    orig_cap = os.environ.get("ENTERPRISE_POLICY_MAX_CHUNKS")
    os.environ["ENTERPRISE_POLICY_MAX_CHUNKS"] = "100000"
    queries = [
        "跨部门异动特殊加盖电子印章校验码 ZQ-9981",
        "调岗审批与权限回收回执核验",
        "人事档案材料缺失证明如何办理",
    ]

    results = []
    try:
        for size in scales:
            corpus, needle_id = build_scaled_corpus(base_docs, size)
            with tempfile.TemporaryDirectory() as tmp:
                cache_path = Path(tmp) / "scale-vectors.sqlite3"
                # Warm VectorCache once for steady-state query measurement
                eligible = eligible_documents(corpus, business="material_review", role="HR", as_of="2025-04-01")
                chunked = chunk_documents(eligible)
                cache = VectorCache(cache_path)
                # Populate vectors fast in bulk without N-by-N overhead for synthetic timing benchmark
                keys = [
                    hashlib.sha256(
                        (embedder.identity + "\n" + json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))).encode()
                    ).hexdigest()
                    for d in chunked
                ]
                zero_vec = embedder.embed("warm-corpus-template")
                rows = [(k, 512, zero_vec.tobytes()) for k in keys[:-1]]
                needle_vec = embedder.embed(chunked[-1]["title"] + "\n" + chunked[-1]["content"])
                rows.append((keys[-1], 512, needle_vec.tobytes()))
                with cache.connect() as db:
                    db.executemany("INSERT OR REPLACE INTO vectors VALUES (?,?,?)", rows)

                # Benchmark stage timings + BM25 + Hybrid WITHOUT tracemalloc overhead
                tier_queries = queries if size < 25000 else queries[:2]
                bm25_ms: list[float] = []
                hybrid_ms: list[float] = []
                stage_acl_chunk_ms: list[float] = []
                gold_hit = False

                for idx, q in enumerate(tier_queries):
                    t_a0 = time.perf_counter()
                    elig = eligible_documents(corpus, business="material_review", role="HR", as_of="2025-04-01")
                    _ = chunk_documents(elig)
                    stage_acl_chunk_ms.append((time.perf_counter() - t_a0) * 1000.0)

                    t0 = time.perf_counter()
                    r_bm25 = retrieve(q, business="material_review", role="HR", as_of="2025-04-01",
                                      corpus=corpus, method="bm25", limit=3)
                    bm25_ms.append((time.perf_counter() - t0) * 1000.0)
                    if idx == 0 and any(row["id"] == needle_id for row in r_bm25):
                        gold_hit = True

                    t1 = time.perf_counter()
                    _ = retrieve(q, business="material_review", role="HR", as_of="2025-04-01",
                                 corpus=corpus, method="hybrid", embedder=embedder, cache_path=cache_path, limit=3)
                    hybrid_ms.append((time.perf_counter() - t1) * 1000.0)

                # Separate 1-query heap peak measurement via tracemalloc
                tracemalloc.start()
                tracemalloc.reset_peak()
                _ = retrieve(queries[0], business="material_review", role="HR", as_of="2025-04-01",
                             corpus=corpus, method="hybrid", embedder=embedder, cache_path=cache_path, limit=3)
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                point = {
                    "corpus_docs": size,
                    "eligible_chunks": len(chunked),
                    "gold_needle_hit_r3": gold_hit,
                    "acl_chunk_p50_ms": _pct(stage_acl_chunk_ms, 50),
                    "bm25_p50_ms": _pct(bm25_ms, 50),
                    "bm25_p95_ms": _pct(bm25_ms, 95),
                    "hybrid_warm_p50_ms": _pct(hybrid_ms, 50),
                    "hybrid_warm_p95_ms": _pct(hybrid_ms, 95),
                    "peak_heap_mb": round(peak_bytes / (1024 * 1024), 2),
                }
                print(f"[scale={size}] bm25_p50={point['bm25_p50_ms']}ms hybrid_p50={point['hybrid_warm_p50_ms']}ms heap={point['peak_heap_mb']}MB", file=sys.stderr, flush=True)
                results.append(point)
    finally:
        if orig_cap is None:
            os.environ.pop("ENTERPRISE_POLICY_MAX_CHUNKS", None)
        else:
            os.environ["ENTERPRISE_POLICY_MAX_CHUNKS"] = orig_cap

    inflection_200ms = next((r["corpus_docs"] for r in results if r["hybrid_warm_p95_ms"] >= 200.0), None)
    inflection_1000ms = next((r["corpus_docs"] for r in results if r["hybrid_warm_p95_ms"] >= 1000.0), None)
    return {
        "benchmark": "rag_scaling_curve_v1",
        "notes": "Steady-state warm SQLite VectorCache (512-dim float32), 50% ACL eligibility pass rate, Python exact cosine + dynamic chunking",
        "inflection_hybrid_p95_ge_200ms_at_docs": inflection_200ms,
        "inflection_hybrid_p95_ge_1000ms_at_docs": inflection_1000ms,
        "points": results,
    }


def run_pgvector_scaling_experiment(
    *,
    dsn: str,
    scales: tuple[int, ...] = (100, 778, 2000, 5000, 10000, 25000, 50000, 100000),
    selectivity: float = 0.5,
    hnsw_m: int = 16,
    ef_construction: int = 64,
    ef_search: int = 64,
    iterative_scan: str = "relaxed_order",
) -> dict:
    """Measure PostgreSQL + pgvector HNSW (ACL pre-filtered) across corpus scales 100 -> 100k."""
    base_docs = _load_base_docs()
    embedder = _DeterministicEmbedder(dim=512)
    orig_cap = os.environ.get("ENTERPRISE_POLICY_MAX_CHUNKS")
    os.environ["ENTERPRISE_POLICY_MAX_CHUNKS"] = "100000"
    queries = [
        "跨部门异动特殊加盖电子印章校验码 ZQ-9981",
        "调岗审批与权限回收回执核验",
        "人事档案材料缺失证明如何办理",
    ]
    needle_query = queries[0]
    needle_vec = embedder.embed(needle_query, query=True)

    results = []
    try:
        for size in scales:
            table = f"scale_bench_{size}"
            corpus, needle_id = build_scaled_corpus(base_docs, size, selectivity=selectivity)
            all_chunks = chunk_documents(corpus)
            store = PgVectorPolicyStore(
                dsn=dsn,
                dimensions=512,
                hnsw_m=hnsw_m,
                ef_construction=ef_construction,
                ef_search=ef_search,
                iterative_scan=iterative_scan,
                table=table,
                init_schema=False,
            )
            try:
                with store.db() as conn:
                    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                    conn.execute(
                        f"""
                        CREATE TABLE {table} (
                            embedder_id   TEXT NOT NULL,
                            chunk_id      TEXT NOT NULL,
                            content_sha   TEXT NOT NULL,
                            source_id     TEXT NOT NULL,
                            version       TEXT NOT NULL,
                            title         TEXT NOT NULL,
                            content       TEXT NOT NULL,
                            tier          TEXT NOT NULL DEFAULT 'policy',
                            roles         TEXT[] NOT NULL,
                            domains       TEXT[] NOT NULL,
                            valid_from    DATE NOT NULL,
                            valid_to      DATE,
                            metadata_json TEXT NOT NULL,
                            embedding     vector(512) NOT NULL,
                            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            PRIMARY KEY (embedder_id, chunk_id)
                        )
                        """
                    )

                rng = np.random.default_rng(42 + size)
                raw = rng.standard_normal((len(all_chunks), 512)).astype(np.float32)
                norms = np.linalg.norm(raw, axis=1, keepdims=True)
                vecs = raw / norms
                # Align the needle chunk vector closely with needle_query to verify ANN recall@3.
                vecs[-1] = needle_vec

                t_build0 = time.perf_counter()
                # Bulk load via PostgreSQL COPY FROM STDIN (production best practice before building HNSW).
                copy_sql = (
                    f"COPY {table} (embedder_id, chunk_id, content_sha, source_id, version, title, "
                    "content, tier, roles, domains, valid_from, valid_to, metadata_json, embedding) FROM STDIN"
                )
                with store.db() as conn:
                    with conn.cursor().copy(copy_sql) as copy:
                        for chunk, vec in zip(all_chunks, vecs):
                            prov = chunk.get("provenance") or {}
                            source_id = prov.get("source_id") or chunk["id"]
                            copy.write_row(
                                (
                                    embedder.identity,
                                    chunk["id"],
                                    chunk_content_sha(embedder.identity, chunk),
                                    source_id,
                                    chunk["version"],
                                    chunk["title"],
                                    chunk["content"],
                                    chunk.get("tier") or "policy",
                                    list(chunk["roles"]),
                                    list(chunk["domains"]),
                                    chunk["valid_from"],
                                    chunk.get("valid_to"),
                                    json.dumps(chunk, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                                    format_pgvector(vec),
                                )
                            )
                t_idx0 = time.perf_counter()
                with store.db() as conn:
                    conn.execute("SET LOCAL maintenance_work_mem = '512MB'")
                    conn.execute(
                        f"CREATE INDEX idx_{table}_hnsw ON {table} "
                        f"USING hnsw (embedding vector_cosine_ops) "
                        f"WITH (m = {hnsw_m}, ef_construction = {ef_construction})"
                    )
                    conn.execute(f"CREATE INDEX idx_{table}_roles ON {table} USING GIN (roles)")
                    conn.execute(f"CREATE INDEX idx_{table}_domains ON {table} USING GIN (domains)")
                    conn.execute(
                        f"CREATE INDEX idx_{table}_scope_dates ON {table} (embedder_id, tier, valid_from, valid_to)"
                    )
                    conn.execute(f"ANALYZE {table}")
                index_build_s = round(time.perf_counter() - t_idx0, 2)
                build_s = round(time.perf_counter() - t_build0, 2)

                vec_ms: list[float] = []
                hybrid_ms: list[float] = []
                pg_exec_ms: list[float] = []
                plan_uses_hnsw = False
                gold_hit_vec = False
                gold_hit_hybrid = False

                # Warm connection pool & index pages once
                _ = retrieve(
                    needle_query,
                    business="material_review",
                    role="HR",
                    as_of="2025-04-01",
                    corpus=None,
                    method="vector",
                    embedder=embedder,
                    vector_backend="pgvector",
                    pgvector_store=store,
                    limit=3,
                )

                # Server-side EXPLAIN ANALYZE timing (isolates pure PostgreSQL HNSW latency from Tailscale RTT)
                explain_sql = f"""
                    EXPLAIN (ANALYZE, FORMAT JSON)
                    SELECT chunk_id, metadata_json, 1.0 - (embedding <=> %s::vector) AS cosine_score
                    FROM {table}
                    WHERE embedder_id = %s
                      AND %s = ANY(roles)
                      AND %s = ANY(domains)
                      AND valid_from <= %s::date
                      AND (valid_to IS NULL OR %s::date < valid_to)
                    ORDER BY embedding <=> %s::vector
                    LIMIT 48
                """
                q_lits = [format_pgvector(embedder.embed(q, query=True)) for q in queries]
                for _ in range(5):
                    for qlit in q_lits:
                        with store.db() as conn:
                            conn.execute(f"SET LOCAL hnsw.ef_search = {ef_search}")
                            res = conn.execute(
                                explain_sql,
                                (qlit, embedder.identity, "HR", "material_review", "2025-04-01", "2025-04-01", qlit),
                            ).fetchall()
                        plan_json = res[0]["QUERY PLAN"][0]
                        pg_exec_ms.append(float(plan_json["Execution Time"]))
                        if f"idx_{table}_hnsw" in json.dumps(plan_json):
                            plan_uses_hnsw = True

                for _rep in range(3):
                    for idx, q in enumerate(queries):
                        t0 = time.perf_counter()
                        r_vec = retrieve(
                            q,
                            business="material_review",
                            role="HR",
                            as_of="2025-04-01",
                            corpus=None,
                            method="vector",
                            embedder=embedder,
                            vector_backend="pgvector",
                            pgvector_store=store,
                            limit=3,
                        )
                        vec_ms.append((time.perf_counter() - t0) * 1000.0)
                        if idx == 0 and any(row["id"] == needle_id for row in r_vec):
                            gold_hit_vec = True

                        t1 = time.perf_counter()
                        r_hyb = retrieve(
                            q,
                            business="material_review",
                            role="HR",
                            as_of="2025-04-01",
                            corpus=None,
                            method="hybrid",
                            embedder=embedder,
                            vector_backend="pgvector",
                            pgvector_store=store,
                            limit=3,
                        )
                        hybrid_ms.append((time.perf_counter() - t1) * 1000.0)
                        if idx == 0 and any(row["id"] == needle_id for row in r_hyb):
                            gold_hit_hybrid = True

                # Verify unauthorized ACL still returns 0 rows
                t_u0 = time.perf_counter()
                unauth = retrieve(
                    needle_query,
                    business="audit_analysis",
                    role="EMPLOYEE",
                    as_of="2025-04-01",
                    corpus=None,
                    method="hybrid",
                    embedder=embedder,
                    vector_backend="pgvector",
                    pgvector_store=store,
                    limit=3,
                )
                unauth_ms = round((time.perf_counter() - t_u0) * 1000.0, 2)
                assert unauth == []

                tracemalloc.start()
                tracemalloc.reset_peak()
                _ = retrieve(
                    needle_query,
                    business="material_review",
                    role="HR",
                    as_of="2025-04-01",
                    corpus=None,
                    method="hybrid",
                    embedder=embedder,
                    vector_backend="pgvector",
                    pgvector_store=store,
                    limit=3,
                )
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                point = {
                    "corpus_docs": size,
                    "selectivity": selectivity,
                    "copy_plus_index_seconds": build_s,
                    "hnsw_index_build_seconds": index_build_s,
                    "plan_uses_hnsw": plan_uses_hnsw,
                    "gold_needle_hit_r3_vector": gold_hit_vec,
                    "gold_needle_hit_r3_hybrid": gold_hit_hybrid,
                    "pg_server_exec_p50_ms": _pct(pg_exec_ms, 50),
                    "pg_server_exec_p95_ms": _pct(pg_exec_ms, 95),
                    "vector_e2e_p50_ms": _pct(vec_ms, 50),
                    "vector_e2e_p95_ms": _pct(vec_ms, 95),
                    "hybrid_e2e_p50_ms": _pct(hybrid_ms, 50),
                    "hybrid_e2e_p95_ms": _pct(hybrid_ms, 95),
                    "unauthorized_ms": unauth_ms,
                    "peak_heap_mb": round(peak_bytes / (1024 * 1024), 2),
                }
                print(
                    f"[pgvector scale={size}] pg_exec_p95={point['pg_server_exec_p95_ms']}ms "
                    f"hybrid_e2e_p95={point['hybrid_e2e_p95_ms']}ms hnsw={plan_uses_hnsw} "
                    f"idx_s={index_build_s}s heap={point['peak_heap_mb']}MB hit={gold_hit_hybrid}",
                    file=sys.stderr,
                    flush=True,
                )
                results.append(point)
            finally:
                try:
                    with store.db() as conn:
                        conn.execute(f"DROP TABLE IF EXISTS {table}")
                except Exception:
                    pass
                store.close()
    finally:
        if orig_cap is None:
            os.environ.pop("ENTERPRISE_POLICY_MAX_CHUNKS", None)
        else:
            os.environ["ENTERPRISE_POLICY_MAX_CHUNKS"] = orig_cap

    return {
        "benchmark": "rag_scaling_pgvector_hnsw_v1",
        "hnsw": {
            "m": hnsw_m,
            "ef_construction": ef_construction,
            "ef_search": ef_search,
            "iterative_scan": iterative_scan,
        },
        "selectivity": selectivity,
        "points": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="RAG scalability curve benchmark (SQLite Exact vs PostgreSQL pgvector HNSW).")
    parser.add_argument("--backend", choices=("sqlite", "pgvector", "compare"), default="sqlite")
    parser.add_argument("--pgvector-dsn", default=os.getenv("ENTERPRISE_PGVECTOR_DSN") or os.getenv("ENTERPRISE_LEDGER_DSN"))
    parser.add_argument("--selectivity", type=float, default=0.5)
    parser.add_argument("--scales", default="100,778,2000,5000,10000,25000,50000,100000")
    args = parser.parse_args()

    scales = tuple(int(x.strip()) for x in args.scales.split(",") if x.strip())
    if args.backend == "sqlite":
        out = run_scaling_experiment(scales=scales)
    elif args.backend == "pgvector":
        if not args.pgvector_dsn:
            raise SystemExit("--pgvector-dsn or ENTERPRISE_PGVECTOR_DSN is required for pgvector benchmark")
        out = run_pgvector_scaling_experiment(dsn=args.pgvector_dsn, scales=scales, selectivity=args.selectivity)
    else:
        if not args.pgvector_dsn:
            raise SystemExit("--pgvector-dsn or ENTERPRISE_PGVECTOR_DSN is required for compare mode")
        out = {
            "sqlite": run_scaling_experiment(scales=scales),
            "pgvector": run_pgvector_scaling_experiment(dsn=args.pgvector_dsn, scales=scales, selectivity=args.selectivity),
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
