"""Unit & contract tests for pluggable PostgreSQL + pgvector (HNSW) retrieval backend."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re

import numpy as np
import pytest

from enterprise_agents import knowledge
from enterprise_agents.embeddings import normalize
from enterprise_agents.embeddings_remote import EmbeddingUnavailable
from enterprise_agents.pgvector_store import (
    PgVectorPolicyStore,
    configured_hnsw_params,
    format_pgvector,
)


class _FakeResult:
    def __init__(self, rows=None, rowcount=0):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchall(self):
        return list(self._rows)


class _FakePgVectorDB:
    """In-memory PostgreSQL + pgvector contract double verifying DDL, SQL ACL filters, and HNSW settings."""

    def __init__(self, *, support_iterative_scan: bool = True):
        self.support_iterative_scan = support_iterative_scan
        self.executed_sql: list[str] = []
        self.rows: dict[tuple[str, str], dict] = {}
        self.last_ef_search: int | None = None
        self.last_iterative_scan: str | None = None

    @staticmethod
    def _parse_vec(lit: str) -> np.ndarray:
        vals = [float(x) for x in lit.strip("[]").split(",")]
        return np.asarray(vals, dtype=np.float32)

    @contextmanager
    def transaction(self):
        yield self

    @contextmanager
    def cursor(self):
        yield self

    def executemany(self, sql: str, seq):
        self.executed_sql.append(sql)
        for params in seq:
            self._upsert(params)

    def _upsert(self, params):
        (
            embedder_id,
            chunk_id,
            content_sha,
            source_id,
            version,
            title,
            content,
            tier,
            roles,
            domains,
            valid_from,
            valid_to,
            metadata_json,
            vec_lit,
        ) = params
        self.rows[(embedder_id, chunk_id)] = {
            "embedder_id": embedder_id,
            "chunk_id": chunk_id,
            "content_sha": content_sha,
            "source_id": source_id,
            "version": version,
            "title": title,
            "content": content,
            "tier": tier,
            "roles": list(roles),
            "domains": list(domains),
            "valid_from": valid_from,
            "valid_to": valid_to,
            "metadata_json": metadata_json,
            "embedding": self._parse_vec(vec_lit),
        }

    def execute(self, sql: str, params=None):
        norm = " ".join(sql.split())
        self.executed_sql.append(norm)
        if norm.startswith("SET LOCAL hnsw.ef_search"):
            self.last_ef_search = int(norm.split("=")[1].strip())
            return _FakeResult()
        if norm.startswith("SET LOCAL hnsw.iterative_scan"):
            if not self.support_iterative_scan:
                raise RuntimeError('unrecognized configuration parameter "hnsw.iterative_scan"')
            self.last_iterative_scan = norm.split("=")[1].strip()
            return _FakeResult()
        if norm.startswith(("CREATE EXTENSION", "CREATE TABLE", "CREATE INDEX", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            return _FakeResult()
        if norm.startswith("SELECT chunk_id, content_sha FROM"):
            embedder_id, chunk_ids = params
            found = [
                {"chunk_id": cid, "content_sha": rec["content_sha"]}
                for (eid, cid), rec in self.rows.items()
                if eid == embedder_id and cid in set(chunk_ids)
            ]
            return _FakeResult(found)
        if norm.startswith("DELETE FROM"):
            embedder_id, keep_ids = params
            keep = set(keep_ids)
            to_drop = [k for k in self.rows if k[0] == embedder_id and k[1] not in keep]
            for k in to_drop:
                del self.rows[k]
            return _FakeResult(rowcount=len(to_drop))
        if norm.startswith("SELECT 1 FROM"):
            has_tier = "AND tier = ANY(%s)" in norm
            if has_tier:
                embedder_id, role, business, as_of1, as_of2, tiers = params
            else:
                embedder_id, role, business, as_of1, as_of2 = params
                tiers = None
            for (eid, _cid), rec in self.rows.items():
                if eid != embedder_id:
                    continue
                if role not in rec["roles"] or business not in rec["domains"]:
                    continue
                if not (rec["valid_from"] <= as_of1 and (rec["valid_to"] is None or as_of1 < rec["valid_to"])):
                    continue
                if tiers is not None and rec["tier"] not in set(tiers):
                    continue
                return _FakeResult([{"?column?": 1}])
            return _FakeResult([])
        if norm.startswith("SELECT chunk_id, metadata_json, 1.0 - (embedding <=>"):
            has_tier = "AND tier = ANY(%s)" in norm
            if has_tier:
                vec_lit, embedder_id, role, business, as_of1, as_of2, tiers, _vec2, limit = params
            else:
                vec_lit, embedder_id, role, business, as_of1, as_of2, _vec2, limit = params
                tiers = None
            assert as_of1 == as_of2
            qvec = self._parse_vec(vec_lit)
            scored = []
            for (eid, cid), rec in self.rows.items():
                if eid != embedder_id:
                    continue
                if role not in rec["roles"] or business not in rec["domains"]:
                    continue
                if not (rec["valid_from"] <= as_of1 and (rec["valid_to"] is None or as_of1 < rec["valid_to"])):
                    continue
                if tiers is not None and rec["tier"] not in set(tiers):
                    continue
                cosine = float(qvec @ rec["embedding"])
                scored.append((1.0 - cosine, cid, cosine, rec["metadata_json"]))
            scored.sort(key=lambda item: (item[0], item[1]))
            out = [
                {"chunk_id": cid, "metadata_json": meta, "cosine_score": cosine}
                for _, cid, cosine, meta in scored[:limit]
            ]
            return _FakeResult(out)
        raise AssertionError(f"Unexpected SQL in test double: {norm}")


class _FakePool:
    def __init__(self, db: _FakePgVectorDB):
        self.db = db

    def acquire(self):
        return self.db

    def release(self, conn, *, broken: bool = False):
        pass

    def close(self):
        pass


class _DeterministicEmbedder:
    def __init__(self, identity: str, dim: int = 32):
        self.identity = identity
        self.dim = dim
        self.calls: list[str] = []

    def embed(self, text: str, *, query: bool = False) -> np.ndarray:
        self.calls.append(text)
        vec = np.zeros(self.dim, dtype=np.float32)
        if "离职" in text or "解除" in text:
            vec[0] = 1.0
        elif "权限" in text or "调岗" in text:
            vec[1] = 1.0
        else:
            vec[2] = 1.0
        return normalize(vec)

    def embed_many(self, texts: list[str]) -> list[np.ndarray]:
        return [self.embed(t) for t in texts]


def _sample_chunk(cid: str, content: str, **overrides) -> dict:
    base = {
        "id": cid,
        "version": "1",
        "title": cid,
        "content": content,
        "tier": "policy",
        "roles": ["HR"],
        "domains": ["material_review"],
        "valid_from": "2020-01-01",
        "valid_to": None,
        "provenance": {"source_id": cid, "source_version": "1", "source_sha256": cid},
    }
    base.update(overrides)
    return base


def test_pgvector_schema_creates_hnsw_and_acl_indexes():
    db = _FakePgVectorDB()
    store = PgVectorPolicyStore(dimensions=32, hnsw_m=24, ef_construction=96, ef_search=80, pool=_FakePool(db))
    joined = "\n".join(db.executed_sql)
    assert "CREATE EXTENSION IF NOT EXISTS vector" in joined
    assert "PRIMARY KEY (embedder_id, chunk_id)" in joined
    assert "USING hnsw (embedding vector_cosine_ops) WITH (m = 24, ef_construction = 96)" in joined
    assert "USING GIN (roles)" in joined
    assert "USING GIN (domains)" in joined
    assert "embedding vector(32) NOT NULL" in joined
    assert store.ef_search == 80


def test_pgvector_upsert_is_idempotent_and_isolates_embedders():
    db = _FakePgVectorDB()
    store = PgVectorPolicyStore(dimensions=32, pool=_FakePool(db))
    bailian = _DeterministicEmbedder("bailian-v3", dim=32)
    local_bge = _DeterministicEmbedder("local-bge-small", dim=32)
    chunks = [_sample_chunk("C1", "离职档案转递"), _sample_chunk("C2", "调岗权限回收")]

    first = store.upsert_chunks(chunks, bailian)
    assert first == {"total": 2, "embedded": 2, "reused": 0, "pruned": 0}
    second = store.upsert_chunks(chunks, bailian)
    assert second == {"total": 2, "embedded": 0, "reused": 2, "pruned": 0}
    assert len(bailian.calls) == 2

    # Separate embedder partition coexists cleanly without touching bailian rows.
    third = store.upsert_chunks(chunks, local_bge)
    assert third == {"total": 2, "embedded": 2, "reused": 0, "pruned": 0}
    assert len(db.rows) == 4

    # Prune removes obsolete chunk IDs only for the target embedder partition.
    pruned = store.upsert_chunks([chunks[0]], bailian, prune=True)
    assert pruned["pruned"] == 1
    assert ("bailian-v3", "C2") not in db.rows
    assert ("local-bge-small", "C2") in db.rows


def test_pgvector_enforces_acl_dates_tiers_and_iterative_scan():
    db = _FakePgVectorDB(support_iterative_scan=True)
    store = PgVectorPolicyStore(dimensions=32, ef_search=72, iterative_scan="relaxed_order", pool=_FakePool(db))
    embedder = _DeterministicEmbedder("bailian-v3", dim=32)
    chunks = [
        _sample_chunk("OK-LAW", "解除劳动关系后档案转递规定", tier="law"),
        _sample_chunk("EXPIRED", "离职旧规定", valid_to="2024-01-01"),
        _sample_chunk("FUTURE", "离职未来规定", valid_from="2027-01-01"),
        _sample_chunk("ADMIN-ONLY", "离职机密条款", roles=["ADMIN"]),
        _sample_chunk("OTHER-DOM", "离职审计条款", domains=["audit_analysis"]),
    ]
    store.upsert_chunks(chunks, embedder)

    hits = store.search_semantic(
        embedder.embed("员工离职档案怎么转递", query=True),
        embedder_id=embedder.identity,
        business="material_review",
        role="HR",
        as_of="2025-06-01",
        limit=10,
    )
    assert [h["id"] for h in hits] == ["OK-LAW"]
    assert hits[0]["retrieval"]["backend"] == "pgvector_hnsw"
    assert hits[0]["retrieval"]["iterative_scan"] == "relaxed_order"
    assert db.last_ef_search == 72
    assert db.last_iterative_scan == "relaxed_order"
    # Regression guard: ORDER BY must stay pure `embedding <=> %s::vector` so Postgres uses HNSW index.
    select_sql = [s for s in db.executed_sql if "ORDER BY embedding <=>" in s][-1]
    assert "ORDER BY embedding <=> %s::vector LIMIT %s" in select_sql

    # Unauthorized role gets 0 rows.
    assert (
        store.search_semantic(
            embedder.embed("员工离职", query=True),
            embedder_id=embedder.identity,
            business="audit_analysis",
            role="EMPLOYEE",
            as_of="2025-06-01",
            limit=10,
        )
        == []
    )


def test_pgvector_gracefully_handles_pgvector_07_without_iterative_scan():
    db = _FakePgVectorDB(support_iterative_scan=False)
    store = PgVectorPolicyStore(dimensions=32, iterative_scan="relaxed_order", pool=_FakePool(db))
    embedder = _DeterministicEmbedder("bailian-v3", dim=32)
    store.upsert_chunks([_sample_chunk("A1", "离职转递")], embedder)

    hits = store.search_semantic(
        embedder.embed("离职", query=True),
        embedder_id=embedder.identity,
        business="material_review",
        role="HR",
        as_of="2025-06-01",
        limit=5,
    )
    assert [h["id"] for h in hits] == ["A1"]
    assert hits[0]["retrieval"]["iterative_scan"] == "off"
    assert any("ROLLBACK TO SAVEPOINT sp_pgvector_iter" in s for s in db.executed_sql)


def test_retrieve_configured_pgvector_hybrid_and_three_tier_failover(monkeypatch, tmp_path):
    db = _FakePgVectorDB()
    store = PgVectorPolicyStore(dimensions=32, pool=_FakePool(db))
    bailian = _DeterministicEmbedder("bailian-v3", dim=32)
    backup_local = _DeterministicEmbedder("local-bge-small", dim=32)
    chunks = [
        _sample_chunk("POL-1", "劳动关系解除后人事档案转递办理流程。"),
        _sample_chunk("POL-2", "跨部门调岗权限回收与交接规范。"),
    ]
    store.upsert_chunks(chunks, bailian)
    store.upsert_chunks(chunks, backup_local)

    monkeypatch.setenv("ENTERPRISE_POLICY_RETRIEVAL", "hybrid")
    monkeypatch.setenv("ENTERPRISE_POLICY_VECTOR_BACKEND", "pgvector")
    monkeypatch.setenv("ENTERPRISE_POLICY_EMBEDDER", "bailian")
    monkeypatch.setattr(knowledge, "pgvector_store", lambda dsn=None: store)
    monkeypatch.setattr(knowledge, "policy_embedder", lambda: bailian)
    monkeypatch.setattr(knowledge, "local_fallback_embedder", lambda: backup_local)

    # 1. Normal primary Bailian + pgvector HNSW hybrid retrieval
    rows = knowledge.retrieve_configured(
        "员工离职后档案怎么办理",
        business="material_review",
        role="HR",
        as_of="2025-06-01",
        cache_path=str(tmp_path / "unused.sqlite3"),
        limit=2,
    )
    assert rows[0]["id"] == "POL-1"
    assert rows[0]["retrieval"]["backend"] == "pgvector_hnsw"
    assert rows[0]["retrieval"]["method"] == "hybrid_rrf"

    # 2. Tier-1 failover: Bailian outage -> local BGE backup inside pgvector
    class _BrokenBailian:
        identity = "bailian-v3"

        def embed(self, text, *, query=False):
            raise EmbeddingUnavailable("dashscope 503")

    monkeypatch.setattr(knowledge, "policy_embedder", lambda: _BrokenBailian())
    failover_rows = knowledge.retrieve_configured(
        "员工离职后档案怎么办理",
        business="material_review",
        role="HR",
        as_of="2025-06-01",
        cache_path=str(tmp_path / "unused.sqlite3"),
        limit=2,
    )
    assert failover_rows[0]["id"] == "POL-1"
    assert failover_rows[0]["retrieval"]["fallback"] == "local_bge"
    assert failover_rows[0]["retrieval"]["model_id"] == "local-bge-small"

    # 3. Tier-2 failover: both remote & local down -> BM25 fallback
    monkeypatch.setattr(knowledge, "local_fallback_embedder", lambda: None)
    monkeypatch.setattr(knowledge, "load_corpus", lambda path=None: chunks)
    bm25_rows = knowledge.retrieve_configured(
        "调岗权限回收",
        business="material_review",
        role="HR",
        as_of="2025-06-01",
        cache_path=str(tmp_path / "unused.sqlite3"),
        limit=2,
    )
    assert bm25_rows[0]["id"] == "POL-2"
    assert bm25_rows[0]["retrieval"]["fallback"] == "bm25"


def test_pgvector_config_validation_and_format(monkeypatch):
    lit = format_pgvector(np.array([3.0, 4.0], dtype=np.float32))
    assert re.fullmatch(r"\[0\.6,0\.8\]", lit)

    monkeypatch.setenv("ENTERPRISE_POLICY_VECTOR_BACKEND", "unknown")
    with pytest.raises(ValueError, match="invalid policy vector backend"):
        knowledge.configured_vector_backend()

    monkeypatch.setenv("ENTERPRISE_PGVECTOR_ITERATIVE_SCAN", "bogus")
    with pytest.raises(ValueError, match="invalid ENTERPRISE_PGVECTOR_ITERATIVE_SCAN"):
        configured_hnsw_params()
