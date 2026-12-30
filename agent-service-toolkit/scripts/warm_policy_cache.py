"""Pre-warm the on-disk SQLite VectorCache across all policy ACL scopes."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def warm_scopes(
    *,
    as_of: str = "2026-12-12",
    cache_path: Path | None = None,
    businesses: tuple[str, ...] = ("material_review", "access_handover", "audit_analysis", "hr_policy"),
    roles: tuple[str, ...] = ("HR", "ADMIN", "REVIEWER", "EMPLOYEE"),
) -> dict:
    """Populate exact-vector cache for every non-empty (business, role) slice."""
    from enterprise_agents.chunks import chunk_documents
    from enterprise_agents.embeddings import VectorCache
    from enterprise_agents.knowledge import (
        configured_drop_headers,
        configured_embedder,
        configured_method,
        eligible_documents,
        is_document_header,
        load_corpus,
        local_fallback_embedder,
        policy_embedder,
    )

    method = configured_method()
    if method == "bm25":
        return {"skipped": True, "reason": "method=bm25"}

    target_cache = cache_path or Path(
        os.getenv("ENTERPRISE_LEDGER_PATH", str(ROOT / ".local/enterprise-ledger.sqlite3"))
    ).with_suffix(".policy-vectors.sqlite3")
    corpus = load_corpus()
    embedder = policy_embedder()
    backup_embedder = None
    if configured_embedder() != "local":
        try:
            candidate = local_fallback_embedder()
            if candidate is not None and candidate is not embedder:
                backup_embedder = candidate
        except Exception:
            backup_embedder = None
    cache = VectorCache(target_cache)
    drop_headers = configured_drop_headers()

    started = time.perf_counter()
    seen_chunks = 0
    scopes = []
    for biz in businesses:
        for role in roles:
            eligible = eligible_documents(corpus, business=biz, role=role, as_of=as_of)
            if not eligible:
                continue
            chunks = chunk_documents(eligible)
            if drop_headers:
                chunks = [c for c in chunks if not is_document_header(c)]
            if not chunks:
                continue
            t0 = time.perf_counter()
            cache.documents(chunks, embedder)
            primary_ms = round((time.perf_counter() - t0) * 1000, 1)
            backup_ms = None
            if backup_embedder is not None:
                t1 = time.perf_counter()
                cache.documents(chunks, backup_embedder)
                backup_ms = round((time.perf_counter() - t1) * 1000, 1)
            seen_chunks += len(chunks)
            entry = {
                "business": biz,
                "role": role,
                "docs": len(eligible),
                "chunks": len(chunks),
                "elapsed_ms": primary_ms,
            }
            if backup_ms is not None:
                entry["backup_elapsed_ms"] = backup_ms
            scopes.append(entry)
    report = {
        "cache_path": str(target_cache),
        "embedder_provider": configured_embedder(),
        "embedder_identity": embedder.identity,
        "corpus_docs": len(corpus),
        "scopes_warmed": len(scopes),
        "total_scope_chunks_checked": seen_chunks,
        "total_seconds": round(time.perf_counter() - started, 3),
        "scopes": scopes,
    }
    if backup_embedder is not None:
        report["backup_embedder_identity"] = backup_embedder.identity
    return report


def warm_pgvector_corpus(*, dsn: str | None = None, prune: bool = True) -> dict:
    """Populate PostgreSQL pgvector HNSW table for both primary and backup embedders."""
    from enterprise_agents.chunks import chunk_documents
    from enterprise_agents.knowledge import (
        configured_drop_headers,
        configured_embedder,
        is_document_header,
        load_corpus,
        local_fallback_embedder,
        pgvector_store,
        policy_embedder,
    )

    corpus = load_corpus()
    chunks = chunk_documents(corpus)
    if configured_drop_headers():
        chunks = [c for c in chunks if not is_document_header(c)]

    store = pgvector_store(dsn)
    primary = policy_embedder()
    backup = None
    if configured_embedder() != "local":
        try:
            candidate = local_fallback_embedder()
            if candidate is not None and candidate is not primary:
                backup = candidate
        except Exception:
            backup = None

    started = time.perf_counter()
    primary_stats = store.upsert_chunks(chunks, primary, prune=prune)
    report = {
        "backend": "pgvector",
        "embedder_provider": configured_embedder(),
        "embedder_identity": primary.identity,
        "corpus_docs": len(corpus),
        "chunks_indexed": len(chunks),
        "primary": primary_stats,
    }
    if backup is not None:
        report["backup_embedder_identity"] = backup.identity
        report["backup"] = store.upsert_chunks(chunks, backup, prune=prune)
    report["total_seconds"] = round(time.perf_counter() - started, 3)
    return report


def main() -> None:
    import argparse
    import json

    load_dotenv(ROOT / ".env", override=False)
    parser = argparse.ArgumentParser(description="Pre-warm SQLite VectorCache or PostgreSQL pgvector HNSW index.")
    parser.add_argument("--backend", choices=("auto", "sqlite", "pgvector"), default="auto")
    parser.add_argument("--pgvector-dsn", default=None)
    args = parser.parse_args()

    from enterprise_agents.knowledge import configured_vector_backend

    backend = configured_vector_backend() if args.backend == "auto" else args.backend
    if backend == "pgvector":
        report = warm_pgvector_corpus(dsn=args.pgvector_dsn)
    else:
        report = warm_scopes()

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
