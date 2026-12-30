# ArchiveMind Architecture Deep Dive

> **Core Principle:** *"Models handle understanding, orchestration, and synthesis; facts, authorization, and transactional consistency stay on the server."*

---

## 1. System Overview

![ArchiveMind System Architecture](./assets/architecture.svg)

ArchiveMind splits enterprise dynamic-archive workflows into four clearly bounded layers:

1. **Presentation Layer (`agent-service-toolkit/workbench-ui/`)**
   - Built with **React 19, TypeScript 5.8, and Vite 6**, outputting static assets into `agent-service-toolkit/src/workbench/` so the Python service serves `/workbench` with zero Node runtime dependency in production.
   - Communicates via same-origin cookies + CSRF tokens through the Python BFF reverse proxy (`/workbench/business/*`), rendering SSE token streams alongside live redacted tool traces.
2. **Agent Service & Harness (`agent-service-toolkit/src/`)**
   - **FastAPI + LangGraph** runtime hosting 24 async-pooled read-only business tools, dual-mode MCP servers (`stdio` / `Streamable HTTP`), a resilient multi-provider **Model Gateway**, ACL-first hybrid retrieval, deterministic context compression, and a JSON-RPC 2.0 A2A coordination subset.
3. **Business System of Record (`personnel-workflow/`)**
   - **Spring Boot 3.5 + Spring Security 6 + MySQL 8.3** managing 20 normalized tables, bitemporal fact versioning, deadlock-free row-locked transfer approvals, per-request re-authorization, and fail-closed access/write auditing.
4. **Runtime Infrastructure (`docker-compose.yml`)**
   - **PostgreSQL 16 (`pgvector/pgvector:pg16`)** for multi-worker `SKIP LOCKED` task/A2A ledgers and optional HNSW vector indexing; **Redis 7** for distributed sessions, `NX/PX` + Lua CAS locks, and shared circuit breakers; **Jaeger** for OpenTelemetry distributed tracing.

---

## 2. Core Engineering Subsystems

### 2.1 Four-Stage Agent Harness & Persistent Runtime (`src/enterprise_agents/`)

Rather than letting an unconstrained ReAct loop freely call tools and mutate state, enterprise tasks run through a structured 4-stage LangGraph pipeline:

```text
collect  ──▶  retrieve  ──▶  reason  ──▶  validate
  │              │             │             │
  │              │             │             └─ Verbatim quote check, secret/injection guard,
  │              │             │                up to 2 repair rounds → WAITING_CONFIRMATION
  │              │             └─ Structured synthesis via Model Gateway (fallback-aware)
  │              └─ ACL-first hybrid policy retrieval (role / domain / effective date)
  └─ Read-only employee, history, revision & evidence collection (short-circuits on 403)
```

- **Short-Circuit Security Guardrails**: When the Java backend rejects a tool read with `403` (`_workflow_denied_batch`), the graph bypasses secondary LLM reasoning immediately—preventing prompt-injection fishing and cutting denied-request latency by **58.0%**.
- **Pluggable Ledger & Locking**:
  - Single-node: SQLite in `DELETE` journal mode (eliminating WAL contention observed under concurrent claims).
  - Multi-instance: PostgreSQL `PostgresLedger` with connection pooling, `FOR UPDATE SKIP LOCKED` queue claiming, lease heartbeats, and crash takeover; Redis `NX/PX` atomic locks with Lua CAS release.
- **Isolated PDF Extraction (`pdf_extract.py`)**: Runs in a dedicated subprocess with layout-aware Markdown table reconstruction, scanned-PDF detection, and pluggable OCR fallback.
- **Human-in-the-Loop Confirmation**: High-impact mutations stop at `WAITING_CONFIRMATION`. Only an authenticated human operator explicitly confirming in the workbench triggers the Java transactional write.

---

### 2.2 Bitemporal Fact Modeling & Transactional Consistency (`personnel-workflow/`)

- **Half-Open Intervals**: Employment assignments use `[valid_from, valid_to)` semantics (`valid_from` inclusive, `valid_to` exclusive) to eliminate boundary ambiguity.
- **Bitemporal Versioning (`employment_fact_version`)**: Tracks both business validity periods and system assertion timelines. Post-execution corrections (`applied_change_correction`), reopenings (`change_review_reopen`), and evidence withdrawals (`change_evidence_withdrawal`) close prior open versions and append new rows rather than overwriting historical truth.
- **Deadlock-Free Locking**: Transfer approval acquires row locks in fixed canonical order (`transfer_request → employee → employment_record`), updating 5 tables (8 writes) and persisting `write_audit` in the same ACID transaction.
- **Instant Revocation via `auth_version`**: Every protected read and write re-verifies account status, role, `reviewer_scope`, and `auth_version`. Disabling an account, resetting a password, or revoking scope invalidates authorization on the next request. If `access_audit` or `write_audit` fails to persist, the backend fails closed (`503`) and rolls back.

---

### 2.3 Deterministic Context Compression (`context_strategies.py`)

Free-form LLM summarization risks hallucinating stale transfer states or dropping tool-call pairings. ArchiveMind's `summary_trace` strategy uses deterministic rules:

- **Action Digest + Path-Keyed Latest Scalar Fact Table**: Tracks every state field path and records overwrites explicitly so stale values are never mistaken for current state.
- **Strict Tool-Call / Tool-Result Pairing**: Never orphans a tool response from its invocation.
- **Opt-In Lexical / Hybrid Evidence Recovery**: Supports deterministic BM25 and gated hybrid trace retrieval with automatic fallback to preserve critical evidence under tight token budgets.

---

### 2.4 ACL-First Hybrid RAG & Pluggable `pgvector` HNSW (`knowledge.py`, `embeddings.py`, `reranking.py`, `pgvector_store.py`)

1. **Authorization Before Chunking & Embedding**: Documents are filtered by caller role, business domain, and effective date *before* dynamic chunking or embedding calls. Unauthorized queries short-circuit in **1.8 ms** with **0 embedding calls**.
2. **Three-Tier Embedding Fallback**: `Bailian text-embedding-v3 (512d)` → local quantized CPU ONNX `bge-small-zh-v1.5` → pure `BM25` (plus one-flag offline `local` mode).
3. **Optimized Fusion & Reranking**:
   - Pre-indexed BM25 reduces complexity from $O(|Q| \cdot N^2)$ to $O(|Q| \cdot N)$ (**20×** faster at 2,000 docs).
   - Combines Chinese bigram BM25 + dense cosine similarity via RRF, followed by local CPU ONNX Cross-Encoder (`pool=16`, `onnx_intra_threads=4`) / MMR reranking and bounded Agentic RAG loops (max 4 rounds).
4. **Seamless Scale-Out (`pgvector_store.py`)**:
   - Default SQLite content-hash vector cache stays under 70 ms P95 up to ~778 docs and crosses 200 ms around 2k–5k docs.
   - Switching `ENTERPRISE_POLICY_VECTOR_BACKEND=pgvector` activates PostgreSQL 16 HNSW (`m=16, ef_construction=64, ef_search=64`) with GIN (`roles`/`domains`) + B-Tree date pre-filters and `(embedder_id, chunk_id)` partitioning—keeping **100,000 documents at 11.34 ms P95** and **0.45 MB** Python heap.

---

### 2.5 Model Gateway, Dual-Mode MCP & A2A (`gateway.py`, `archive_mcp_server.py`, `src/a2a/`)

- **Model Gateway**: Unified streaming wrapper with concurrency/RPM limits, jittered retries on transient errors, consecutive-failure circuit breaker, automatic secondary provider failover (e.g., cloud DeepSeek → local RTX 3090 vLLM `Qwen3-8B`), and evidence-only degradation when all models are down.
- **Dual-Mode MCP**:
  - `stdio`: Per-session child process for strict process isolation.
  - `Streamable HTTP` (`:8082`): Resident server using HMAC-SHA256 short-lived delegated tokens, eliminating cold-import overhead (**16.8s → 36.5 ms**, **460.9×** faster) with zero cross-session credential leakage.
- **A2A Coordination Subset**: Hand-written JSON-RPC 2.0 protocol with `message/stream` SSE updates backed by SQLite or PostgreSQL `SKIP LOCKED` persistence, plus full OpenTelemetry trace export to Jaeger (`:16686`).

---

### 2.6 Anti-Overfitting Evaluation & RRSI Evolution (`src/enterprise_eval/`)

- **8-Gate Question Admission** + 3-gram deduplication (`< 0.27`) + single-use Holdout consumption ledger.
- **Deterministic Attribution + Pluggable LLM Advisor (`llm_advisor.py`)**: Blind root-cause diagnosis generates multi-candidate prompt/tool-description proposals gated by deterministic Python evidence verification, anti-overfitting literal checks, and immutable-surface guards.
- **Tamper-Evident Audit Chain**: Sidecar SHA-256 hash chain detects rewrites, reordering, and mid-log truncation with 0% false positives.
