<div align="center">

<img src="./docs/assets/banner.jpg" alt="ArchiveMind — Trustworthy Enterprise Agent & Bitemporal Archive Platform" width="100%" />

<br />

<h3>
  <em>"Models handle understanding, orchestration, and synthesis;<br/>facts, authorization, and transactional consistency stay on the server."</em>
</h3>

<p>
  <a href="https://github.com/RenshuoZhao/ArchiveMind/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/RenshuoZhao/ArchiveMind/ci.yml?branch=main&style=flat-square&label=CI" alt="CI Status" /></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-38BDF8.svg?style=flat-square" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Java-21%20%7C%20Spring%20Boot%203.5-34D399.svg?style=flat-square" alt="Java 21 & Spring Boot 3.5" />
  <img src="https://img.shields.io/badge/Python-3.12%20%7C%20FastAPI%20%2B%20LangGraph-818CF8.svg?style=flat-square" alt="Python 3.12, FastAPI & LangGraph" />
  <img src="https://img.shields.io/badge/Frontend-React%2019%20%7C%20TypeScript%20%7C%20Vite-60A5FA.svg?style=flat-square" alt="React 19, TypeScript & Vite" />
  <img src="https://img.shields.io/badge/Storage-MySQL%208.3%20%7C%20PostgreSQL%2016%20pgvector%20%7C%20Redis%207-F59E0B.svg?style=flat-square" alt="MySQL, PostgreSQL pgvector, Redis" />
  <img src="https://img.shields.io/badge/Docker-Compose%20Ready-2496ED.svg?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose Ready" />
</p>

<p>
  <strong>English</strong> &nbsp;·&nbsp;
  <a href="./README_ZH.md">简体中文</a> &nbsp;|&nbsp;
  <a href="#quick-start">Quick Start</a> &nbsp;·&nbsp;
  <a href="./docs/architecture.md">Architecture</a> &nbsp;·&nbsp;
  <a href="./docs/benchmarks.md">Benchmarks</a> &nbsp;·&nbsp;
  <a href="./DEMO_GUIDE.md">90s Demo Guide</a>
</p>

</div>

---

**ArchiveMind** is a full-stack enterprise Agent platform built for **dynamic personnel archives, transfer approvals, and policy compliance reviews**. Unlike generic chatbots that trust LLM prompts with access control or stale RAG chunks, ArchiveMind enforces **bitemporal versioned truth**, **per-request zero-trust re-authorization**, **deterministic context compression**, and **human-in-the-loop transactional writes**.

> **Synthetic Data Notice:** All schemas, employees, policies, and evaluation fixtures in this repository are 100% synthetic/public-regulation test data. No real personal data or credentials are included.

---

## Why ArchiveMind?

| Enterprise Challenge | Naive Chatbot / Generic RAG Failure | ArchiveMind Engineering Guarantee |
| --- | --- | --- |
| **Dynamic Historical Truth** | Multi-transfer employees & retroactive corrections cause interval overlaps and stale RAG answers | **Bitemporal Fact Versioning** (`[valid_from, valid_to)`) + deterministic `summary_trace` compression with overwrite tracking |
| **Strict Access Compliance** | Prompt injection coaxes agents into leaking out-of-scope records or guessing ambiguous names | **Per-Request Re-Authorization** (`auth_version` instant revocation) + **physical graph short-circuit** on `403` |
| **Auditable & High-Stakes Writes** | Unverified LLM summaries fabricate citations and cannot be trusted to mutate HR records | **Read-Only Evidence Gathering + Verbatim Citation Validation + `WAITING_CONFIRMATION`** before row-locked ACID commits |

---

## Key Capabilities

- **4-Stage Persistent Agent Harness (`src/enterprise_agents/`)** — Structured LangGraph pipeline (`collect → retrieve → reason → validate`) with 2-round anti-injection self-repair, isolated subprocess PDF extraction (Markdown tables + OCR fallback), SQLite (`DELETE` mode) / PostgreSQL (`FOR UPDATE SKIP LOCKED` + lease heartbeat) task ledgers, and Redis `NX/PX` + Lua CAS locks.
- **Zero-Trust Bitemporal Java Backend (`personnel-workflow/`)** — Spring Boot 3.5 + Spring Security 6 + MySQL 8.3 (20 tables, 14 migrations). Fixed row-lock ordering (`transfer → employee → employment_record`) commits 5 tables / 8 writes + `write_audit` atomically; audit failures fail closed (`503`).
- **ACL-First Hybrid RAG & `pgvector` HNSW Scale-Out** — Filters documents by role, domain, and effective date *before* chunking/embedding (unauthorized queries short-circuit in **1.8 ms** with **0** embedding calls). Three-tier embedding failover (`Bailian → CPU ONNX BGE → BM25`), Cross-Encoder reranking, and pluggable PostgreSQL `pgvector` HNSW scaling to **100k docs at 11.34 ms P95**.
- **Resilient Model Gateway, Dual-Mode MCP & A2A** — Unified streaming gateway with concurrency/RPM limits, jittered retries, circuit breaker, automatic fallback (e.g., cloud API → local vLLM), and evidence-only degradation. 24 async-pooled tools + dual-mode MCP (`stdio` / `Streamable HTTP` with HMAC delegation, **460.9× faster**) + JSON-RPC 2.0 A2A SSE + Jaeger OTel tracing.
- **Deterministic Context Compression (`summary_trace`)** — Rule-driven action digest, path-level latest scalar fact table, strict tool-pair preservation, and opt-in BM25/Hybrid trace recovery—cutting tokens by **68%** with **0% stale-value misuse**.
- **React 19 Streaming Workbench & Anti-Overfit Eval Suite** — TypeScript + Vite workbench with live SSE tokens, redacted tool traces, homonym disambiguation, and audit tables; paired with an 8-gate anti-overfitting harness, pluggable `llm_advisor`, RRSI cosine-annealing evolution, and SHA-256 hash-chained audit logs.

---

## System Architecture

<div align="center">
  <img src="./docs/assets/architecture.svg" alt="ArchiveMind System Architecture" width="100%" />
</div>

> Read the detailed breakdown of bitemporal tables, graph guardrails, distributed locking, and retrieval pipelines in [**docs/architecture.md**](./docs/architecture.md).

---

## Benchmarks at a Glance

Every figure below is tied to reproducible scripts and explicitly bounded datasets. Full methodology, ablations, and hardware specs are in [**docs/benchmarks.md**](./docs/benchmarks.md).

| Dimension | Baseline | ArchiveMind | Impact & Scope |
| --- | --- | --- | --- |
| **Unauthorized / Injection Short-Circuit** | 3,144 ms / 6,134 tok *(Naive ReAct)* | **1,321 ms / 3,815 tok** | **-58.0% latency · -37.8% tokens** *(DeepSeek RTV1 `E08–E10`)* |
| **Local `Qwen3-8B` Safety & Tool Efficiency** | 25.0% safety violation · 1.87 reads | **0.0% violation · 1.13 reads** | **-39.6% tool calls · -13.3% tokens** *(RTX 3090 vLLM, 15 cases)* |
| **Dual-Mode MCP Latency** | 16,818 ms P50 *(`stdio` cold spawn)* | **36.49 ms P50** *(`Streamable HTTP`)* | **460.9× speedup** · 0 cross-session bleed *(20 sessions)* |
| **RAG Scale at 100,000 Docs (50% ACL)** | 11.90 s P95 / 462 MB *(SQLite scan)* | **11.34 ms P95 / 0.45 MB** *(`pgvector` HNSW)* | **1,049× speedup** · 100% R@3 *(live PG16 `EXPLAIN ANALYZE`)* |
| **Deterministic Context Compression** | 8,426 mean tokens | **2,221–2,260 tokens** | **68% compression · 100% latest-fact retention · 0% stale misuse** |
| **Runtime Concurrency & Crash Takeover** | — | **1,741 QPS** *(25 conc SSE)* · **10/10** takeover | **64.2 tasks/s** · **0% duplicate side effects** *(8 workers)* |
| **Dirty-Input Noise Robustness (80 cases)** | 100% expired-policy leak / 80% R@1 | **0% leak · 100% R@1 · 100% interception** | PDF radicals, OCR forgery, secret leaks, malformed intervals |
| **vLLM 4.6K Prefix Cache (RTX 3090)** | 1,273.5 ms cold TTFT | **236.8 ms warm TTFT** · **370.1 tok/s** | **-81.4% TTFT · 8.63× throughput** *(1→16 conc, 64/64 ok)* |

---

## Quick Start

### Option 1: One-Command Full Stack with Docker Compose (Recommended)

```bash
# 1. Configure environment (set USE_FAKE_MODEL=true to try the full stack without an API key)
cp .env.example .env

# 2. Start MySQL 8.3, Redis 7, PostgreSQL 16 (pgvector), Jaeger, Java backend, and Agent service
docker compose up --build -d

# 3. Interactively create the first administrator (no default passwords are hard-coded)
docker compose exec java-backend java -cp app.jar \
  -Dloader.main=cn.example.personnel.security.BootstrapAdmin \
  org.springframework.boot.loader.launch.PropertiesLauncher
```

- **React Workbench**: `http://127.0.0.1:8080/workbench`
- **Jaeger Tracing UI**: `http://127.0.0.1:16686`
- **Optional Resident MCP HTTP Server**: `docker compose --profile mcp up -d mcp-http` (`:8082/mcp`)

> Follow [**DEMO_GUIDE.md**](./DEMO_GUIDE.md) for a guided 90-second walkthrough of SSE traces, homonym disambiguation, and human confirmation.

### Option 2: Run Tests & Reproducible Benchmarks Locally

```bash
# 1. Java business backend tests (JDK 21 + Maven >= 3.9)
cd personnel-workflow && mvn test

# 2. Python Agent runtime & resilience tests (Python >= 3.12 + uv)
cd ../agent-service-toolkit && uv sync
uv run pytest

# 3. Frontend React/TypeScript typecheck & build (Node >= 20)
cd workbench-ui && npm ci && npm run typecheck && npm run build

# 4. Reproduce runtime, MCP, noise-robustness, and RAG scaling benchmarks
cd ..
uv run python scripts/bench_runtime.py
uv run python scripts/bench_mcp_modes.py
uv run python scripts/eval_noise_robustness.py
uv run python scripts/eval_rag_scaling.py
```

---

## Project Structure

```text
ArchiveMind/
├── personnel-workflow/           # Spring Boot 3.5 + Spring Security 6 + MySQL 8.3 backend (20 tables, 14 migrations)
├── agent-service-toolkit/        # FastAPI + LangGraph Agent runtime, ACL RAG, Model Gateway, MCP, A2A & Eval Harness
│   ├── src/agents/               # Workflow & Archive agents + 24 async-pooled tools
│   ├── src/enterprise_agents/    # 4-stage Harness, SQLite/PG ledgers, summary_trace, hybrid RAG & pgvector HNSW
│   ├── src/enterprise_eval/      # Anti-overfit harness, deterministic attribution & pluggable llm_advisor
│   ├── src/a2a/                  # JSON-RPC 2.0 A2A coordination subset with SSE streaming
│   ├── workbench-ui/             # React 19 + TypeScript + Vite 6 browser workbench (builds into src/workbench/)
│   └── scripts/                  # Reproducible benchmark & evaluation scripts
├── local-llm-lab/                # Local GPU vLLM / Transformers KV Cache & Prefix Caching lab
├── docs/                         # Architecture deep dive, full benchmark report & visual assets
├── docker-compose.yml            # Full-stack orchestration (MySQL, Postgres+pgvector, Redis, Jaeger, Java, Python, MCP)
├── DEMO_GUIDE.md                 # Bilingual 90-second interactive walkthrough
└── .github/workflows/ci.yml      # Automated CI across Java, Python, and TypeScript builds
```

Module guides: [personnel-workflow/README.md](./personnel-workflow/README.md) · [agent-service-toolkit/README.md](./agent-service-toolkit/README.md) · [local-llm-lab/README.md](./local-llm-lab/README.md)

---

## Contributing, Security & License

- **Contributing**: See [CONTRIBUTING.md](./CONTRIBUTING.md) for local setup, testing expectations, and PR guidelines.
- **Security**: See [SECURITY.md](./SECURITY.md) for our zero-trust architectural boundaries and vulnerability disclosure process.
- **License**: Released under the [MIT License](./LICENSE).
- **Upstream Attribution**: `agent-service-toolkit/` is adapted from [JoshuaC215/agent-service-toolkit](https://github.com/JoshuaC215/agent-service-toolkit) (MIT License), retaining its original [`LICENSE`](./agent-service-toolkit/LICENSE) and copyright notice. All business backend services (`personnel-workflow/`), enterprise agent runtime, ACL-first hybrid retrieval, evaluation harness, React workbench, local LLM lab, and Docker orchestration are original ArchiveMind work.
