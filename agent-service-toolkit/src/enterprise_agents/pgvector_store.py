"""Pluggable PostgreSQL + pgvector (HNSW) vector backend for large-scale policy retrieval.

Design invariants:
- Keeps SQLite `VectorCache` + NumPy exact search as the default lightweight backend (< 2k chunks).
- When `ENTERPRISE_POLICY_VECTOR_BACKEND=pgvector` is enabled (>= 5k chunks), stores normalized
  embeddings in PostgreSQL with an HNSW cosine index plus GIN/B-Tree indexes on ACL & effective-date
  columns (`roles`, `domains`, `valid_from`, `valid_to`), enforcing strict SQL pre-filtering BEFORE
  ranking.
- Uses `(embedder_id, chunk_id)` as the composite primary key so primary remote embeddings (e.g.
  Alibaba Bailian `text-embedding-v3`) and local ONNX backup embeddings (`bge-small-zh-v1.5`) stay
  strictly isolated inside the same table without cross-space contamination.
- Enables `pgvector 0.8+` `hnsw.iterative_scan = relaxed_order` inside a savepoint so strict low-
  selectivity ACL filters never suffer HNSW top-k starvation, while degrading cleanly on pgvector 0.7.
- Requires only `psycopg` (v3); vectors are serialized as standard PostgreSQL `vector` text literals
  so no extra Python vector client package is needed.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from datetime import date
from typing import Any

import numpy as np

from enterprise_agents.embeddings import normalize
from enterprise_agents.postgres_store import _ConnectionPool

VALID_ITERATIVE_SCAN_MODES = ("off", "relaxed_order", "strict_order")


def format_pgvector(vector: np.ndarray) -> str:
    """Serialize a 1-D finite normalized float32 vector to PostgreSQL vector text literal."""
    arr = normalize(vector)
    return "[" + ",".join(f"{float(x):.7g}" for x in arr.tolist()) + "]"


def chunk_content_sha(embedder_identity: str, chunk: dict[str, Any]) -> str:
    """Stable content digest bound to embedder identity (matches SQLite VectorCache key contract)."""
    payload = json.dumps(chunk, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((embedder_identity + "\n" + payload).encode("utf-8")).hexdigest()


def configured_pgvector_dsn() -> str:
    dsn = (os.getenv("ENTERPRISE_PGVECTOR_DSN") or os.getenv("ENTERPRISE_LEDGER_DSN") or "").strip()
    if not dsn:
        raise ValueError("pgvector backend selected but ENTERPRISE_PGVECTOR_DSN or ENTERPRISE_LEDGER_DSN is not set")
    return dsn


def configured_pgvector_dim() -> int:
    raw = (os.getenv("ENTERPRISE_PGVECTOR_DIM") or "512").strip()
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("ENTERPRISE_PGVECTOR_DIM must be an integer") from None
    if not 32 <= value <= 4096:
        raise ValueError("ENTERPRISE_PGVECTOR_DIM out of range")
    return value


def configured_hnsw_params() -> dict[str, Any]:
    def _int_env(name: str, default: int, lo: int, hi: int) -> int:
        raw = (os.getenv(name) or str(default)).strip()
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer") from None
        if not lo <= value <= hi:
            raise ValueError(f"{name} out of range")
        return value

    iterative = (os.getenv("ENTERPRISE_PGVECTOR_ITERATIVE_SCAN") or "relaxed_order").strip().lower()
    if iterative not in VALID_ITERATIVE_SCAN_MODES:
        raise ValueError("invalid ENTERPRISE_PGVECTOR_ITERATIVE_SCAN mode")
    return {
        "m": _int_env("ENTERPRISE_PGVECTOR_HNSW_M", 16, 4, 64),
        "ef_construction": _int_env("ENTERPRISE_PGVECTOR_HNSW_EF_CONSTRUCTION", 64, 16, 512),
        "ef_search": _int_env("ENTERPRISE_PGVECTOR_HNSW_EF_SEARCH", 64, 16, 512),
        "iterative_scan": iterative,
    }


class PgVectorPolicyStore:
    """PostgreSQL + pgvector HNSW store with ACL/date pre-filtering and multi-embedder isolation."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        dimensions: int | None = None,
        hnsw_m: int | None = None,
        ef_construction: int | None = None,
        ef_search: int | None = None,
        iterative_scan: str | None = None,
        table: str = "policy_chunk_vectors",
        pool_size: int = 8,
        pool: Any = None,
        init_schema: bool = True,
    ):
        if not table.isidentifier():
            raise ValueError("invalid pgvector table name")
        params = configured_hnsw_params()
        self.dsn = dsn or ("" if pool is not None else configured_pgvector_dsn())
        self.dimensions = int(dimensions if dimensions is not None else configured_pgvector_dim())
        if not 32 <= self.dimensions <= 4096:
            raise ValueError("pgvector dimensions out of range")
        self.hnsw_m = int(hnsw_m if hnsw_m is not None else params["m"])
        self.ef_construction = int(ef_construction if ef_construction is not None else params["ef_construction"])
        self.ef_search = int(ef_search if ef_search is not None else params["ef_search"])
        self.iterative_scan = (iterative_scan if iterative_scan is not None else params["iterative_scan"]).strip().lower()
        if self.iterative_scan not in VALID_ITERATIVE_SCAN_MODES:
            raise ValueError("invalid iterative_scan mode")
        self.table = table
        self._pool = pool if pool is not None else _ConnectionPool(self.dsn, max_size=pool_size)
        self._iterative_scan_supported: bool | None = None
        if init_schema:
            self.ensure_schema()

    @contextmanager
    def db(self):
        conn = self._pool.acquire()
        broken = False
        try:
            with conn.transaction():
                yield conn
        except Exception:
            broken = getattr(conn, "broken", False) or getattr(conn, "closed", False)
            raise
        finally:
            self._pool.release(conn, broken=broken)

    def close(self) -> None:
        close = getattr(self._pool, "close", None)
        if callable(close):
            close()

    def ensure_schema(self) -> None:
        t = self.table
        with self.db() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {t} (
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
                    embedding     vector({self.dimensions}) NOT NULL,
                    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (embedder_id, chunk_id)
                )
                """
            )
            conn.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_{t}_hnsw
                ON {t}
                USING hnsw (embedding vector_cosine_ops)
                WITH (m = {self.hnsw_m}, ef_construction = {self.ef_construction})
                """
            )
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{t}_roles ON {t} USING GIN (roles)")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{t}_domains ON {t} USING GIN (domains)")
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{t}_scope_dates ON {t} (embedder_id, tier, valid_from, valid_to)"
            )

    def _existing_digests(self, conn, embedder_id: str, chunk_ids: list[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        t = self.table
        for start in range(0, len(chunk_ids), 500):
            window = chunk_ids[start : start + 500]
            rows = conn.execute(
                f"SELECT chunk_id, content_sha FROM {t} WHERE embedder_id = %s AND chunk_id = ANY(%s)",
                (embedder_id, window),
            ).fetchall()
            for row in rows:
                found[row["chunk_id"]] = row["content_sha"]
        return found

    def upsert_chunks(
        self,
        chunks: list[dict[str, Any]],
        embedder: Any,
        *,
        precomputed_vectors: list[np.ndarray] | None = None,
        prune: bool = False,
    ) -> dict[str, int]:
        """Idempotently sync chunked documents for `embedder.identity`; embeds only misses/revisions."""
        chunks = list(chunks)
        if not chunks:
            return {"total": 0, "embedded": 0, "reused": 0, "pruned": 0}
        if precomputed_vectors is not None and len(precomputed_vectors) != len(chunks):
            raise ValueError("precomputed_vectors length mismatch")

        embedder_id = embedder.identity
        chunk_ids = [c["id"] for c in chunks]
        digests = [chunk_content_sha(embedder_id, c) for c in chunks]

        with self.db() as conn:
            existing = self._existing_digests(conn, embedder_id, chunk_ids)

        missing_indices = [
            i for i, (cid, sha) in enumerate(zip(chunk_ids, digests)) if existing.get(cid) != sha
        ]
        vectors_by_idx: dict[int, np.ndarray] = {}
        if missing_indices:
            if precomputed_vectors is not None:
                for idx in missing_indices:
                    vec = normalize(np.asarray(precomputed_vectors[idx], dtype=np.float32))
                    if vec.shape != (self.dimensions,):
                        raise ValueError("embedding dimension mismatch")
                    vectors_by_idx[idx] = vec
            else:
                texts = [chunks[idx]["title"] + "\n" + chunks[idx]["content"] for idx in missing_indices]
                batch = getattr(embedder, "embed_many", None)
                computed = batch(texts) if callable(batch) else [embedder.embed(text) for text in texts]
                if len(computed) != len(missing_indices):
                    raise ValueError("embedding provider returned the wrong number of vectors")
                for idx, raw_vec in zip(missing_indices, computed):
                    vec = normalize(np.asarray(raw_vec, dtype=np.float32))
                    if vec.shape != (self.dimensions,):
                        raise ValueError("embedding dimension mismatch")
                    vectors_by_idx[idx] = vec

        t = self.table
        sql = f"""
            INSERT INTO {t} (
                embedder_id, chunk_id, content_sha, source_id, version, title, content,
                tier, roles, domains, valid_from, valid_to, metadata_json, embedding
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::date, %s::date, %s, %s::vector)
            ON CONFLICT (embedder_id, chunk_id) DO UPDATE SET
                content_sha   = EXCLUDED.content_sha,
                source_id     = EXCLUDED.source_id,
                version       = EXCLUDED.version,
                title         = EXCLUDED.title,
                content       = EXCLUDED.content,
                tier          = EXCLUDED.tier,
                roles         = EXCLUDED.roles,
                domains       = EXCLUDED.domains,
                valid_from    = EXCLUDED.valid_from,
                valid_to      = EXCLUDED.valid_to,
                metadata_json = EXCLUDED.metadata_json,
                embedding     = EXCLUDED.embedding,
                updated_at    = NOW()
        """
        pruned = 0
        with self.db() as conn:
            if missing_indices:
                params = []
                for idx in missing_indices:
                    chunk = chunks[idx]
                    provenance = chunk.get("provenance") or {}
                    source_id = provenance.get("source_id") or chunk["id"]
                    params.append(
                        (
                            embedder_id,
                            chunk["id"],
                            digests[idx],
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
                            format_pgvector(vectors_by_idx[idx]),
                        )
                    )
                with conn.cursor() as cur:
                    cur.executemany(sql, params)
            if prune:
                res = conn.execute(
                    f"DELETE FROM {t} WHERE embedder_id = %s AND NOT (chunk_id = ANY(%s))",
                    (embedder_id, chunk_ids),
                )
                pruned = int(getattr(res, "rowcount", 0) or 0)

        return {
            "total": len(chunks),
            "embedded": len(missing_indices),
            "reused": len(chunks) - len(missing_indices),
            "pruned": pruned,
        }

    def has_eligible(
        self,
        *,
        embedder_id: str,
        business: str,
        role: str,
        as_of: str,
        tiers: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        """Fast ACL + date existence pre-check so unauthorized scopes trigger zero embedding calls."""
        if date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError("retrieval date must be YYYY-MM-DD")
        t = self.table
        tier_clause = ""
        params: list[Any] = [embedder_id, role, business, as_of, as_of]
        if tiers is not None:
            tier_clause = " AND tier = ANY(%s)"
            params.append(sorted(set(tiers)))
        sql = f"""
            SELECT 1 FROM {t}
            WHERE embedder_id = %s
              AND %s = ANY(roles)
              AND %s = ANY(domains)
              AND valid_from <= %s::date
              AND (valid_to IS NULL OR %s::date < valid_to)
              {tier_clause}
            LIMIT 1
        """
        with self.db() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return bool(rows)

    def search_semantic(
        self,
        query_vector: np.ndarray,
        *,
        embedder_id: str,
        business: str,
        role: str,
        as_of: str,
        limit: int = 48,
        tiers: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
        ef_search: int | None = None,
        iterative_scan: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run ACL-prefiltered HNSW cosine search in PostgreSQL."""
        if date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError("retrieval date must be YYYY-MM-DD")
        qvec = normalize(query_vector)
        if qvec.shape != (self.dimensions,):
            raise ValueError("embedding dimension mismatch")
        if type(limit) is not int or limit < 1:
            raise ValueError("invalid pgvector candidate limit")

        active_ef = int(ef_search if ef_search is not None else self.ef_search)
        active_iter = (iterative_scan if iterative_scan is not None else self.iterative_scan).strip().lower()
        if active_iter not in VALID_ITERATIVE_SCAN_MODES:
            raise ValueError("invalid iterative_scan mode")

        vec_lit = format_pgvector(qvec)
        t = self.table
        tier_clause = ""
        params: list[Any] = [vec_lit, embedder_id, role, business, as_of, as_of]
        if tiers is not None:
            tier_clause = " AND tier = ANY(%s)"
            params.append(sorted(set(tiers)))
        params.extend([vec_lit, limit])

        # NOTE: ORDER BY must contain ONLY `embedding <=> %s::vector` (no secondary tie-breaker column),
        # otherwise PostgreSQL's planner cannot use the HNSW index and falls back to a full Seq Scan.
        # Deterministic (-score, chunk_id) tie-breaking is applied in Python on the returned top-k rows.
        sql = f"""
            SELECT chunk_id, metadata_json,
                   1.0 - (embedding <=> %s::vector) AS cosine_score
            FROM {t}
            WHERE embedder_id = %s
              AND %s = ANY(roles)
              AND %s = ANY(domains)
              AND valid_from <= %s::date
              AND (valid_to IS NULL OR %s::date < valid_to)
              {tier_clause}
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """

        iterative_applied = "off"
        with self.db() as conn:
            conn.execute(f"SET LOCAL hnsw.ef_search = {active_ef}")
            if active_iter != "off" and self._iterative_scan_supported is not False:
                if self._iterative_scan_supported is True:
                    conn.execute(f"SET LOCAL hnsw.iterative_scan = {active_iter}")
                    iterative_applied = active_iter
                else:
                    try:
                        conn.execute("SAVEPOINT sp_pgvector_iter")
                        conn.execute(f"SET LOCAL hnsw.iterative_scan = {active_iter}")
                        conn.execute("RELEASE SAVEPOINT sp_pgvector_iter")
                        self._iterative_scan_supported = True
                        iterative_applied = active_iter
                    except Exception:
                        conn.execute("ROLLBACK TO SAVEPOINT sp_pgvector_iter")
                        conn.execute("RELEASE SAVEPOINT sp_pgvector_iter")
                        self._iterative_scan_supported = False
            rows = conn.execute(sql, tuple(params)).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            doc = json.loads(row["metadata_json"])
            score = float(row["cosine_score"])
            results.append(
                {
                    **doc,
                    "score": score,
                    "retrieval": {
                        "method": "vector",
                        "backend": "pgvector_hnsw",
                        "model_id": embedder_id,
                        "ef_search": active_ef,
                        "iterative_scan": iterative_applied,
                    },
                }
            )
        results.sort(key=lambda item: (-item["score"], item["id"]))
        return results
