# ArchiveMind — Agent Service & Workbench (`agent-service-toolkit`)

The Python Agent runtime, ACL-first hybrid retrieval engine, evaluation harness, dual-mode MCP server, and React/TypeScript workbench powering **ArchiveMind**.

> **Upstream Attribution:** This package is built upon [JoshuaC215/agent-service-toolkit](https://github.com/JoshuaC215/agent-service-toolkit) (MIT License; original `LICENSE` retained in this directory). All enterprise runtime layers (`src/enterprise_agents/`, `src/enterprise_eval/`, `src/a2a/`, `src/audit/`, `src/archive_domain/`, `src/core/gateway.py`, `src/archive_mcp_server.py`, and `workbench-ui/`) are ArchiveMind additions.

---

## Key Modules

| Directory / File | Responsibility |
| --- | --- |
| `src/service/` | FastAPI server, SSE streaming endpoints, `/workbench/*` BFF reverse proxy, and clarification session management |
| `src/agents/` | Workflow & Archive LangGraph agents (`workflow_assistant`, `archive_assistant`), 24 async-pooled read-only tools |
| `src/enterprise_agents/` | 4-stage Harness (`collect → retrieve → reason → validate`), SQLite/PostgreSQL ledger (`SKIP LOCKED`), Redis distributed locks, deterministic `summary_trace` context compression, ACL-first hybrid RAG (`knowledge.py`, `embeddings.py`, `reranking.py`, `pgvector_store.py`), isolated PDF parser (`pdf_extract.py`) |
| `src/core/gateway.py` | Multi-provider Model Gateway (concurrency/RPM throttling, jittered retries, circuit breaker, automatic fallback & outage degradation) |
| `src/archive_mcp_server.py` | Dual-mode MCP server: isolated per-session `stdio` and resident `Streamable HTTP` with HMAC-SHA256 short-lived token delegation |
| `src/a2a/` | JSON-RPC 2.0 A2A-style multi-agent coordination subset with SSE `message/stream` updates |
| `src/enterprise_eval/` | Anti-overfitting evaluation harness, deterministic attribution, pluggable LLM diagnosis advisor (`llm_advisor.py`), and hash-chained audit logs |
| `workbench-ui/` | React 19 + TypeScript + Vite 6 browser workbench (builds directly into `src/workbench/`) |
| `scripts/` | Reproducible benchmark suites (`bench_runtime.py`, `bench_mcp_modes.py`, `eval_rag_scaling.py`, `eval_rag_tier_breakdown.py`, `eval_noise_robustness.py`, `eval_react_vs_harness.py`, `warm_policy_cache.py`) |

---

## Local Development

### Prerequisites
- Python `>=3.12,<3.15` and [uv](https://docs.astral.sh/uv/)
- Node.js `>=20` (only required when editing `workbench-ui/`)

### Install & Run

```bash
cp .env.example .env
uv sync

# Build the SQLite teaching archive demo database
PYTHONPATH=src uv run python -m archive_domain.build_demo --output archive_data/archive_demo.db

# Start FastAPI Agent Service (default http://127.0.0.1:8080)
uv run python src/run_service.py
```

### Workbench Frontend (`workbench-ui/`)

Pre-built static assets are served from `src/workbench/`. To develop or rebuild the UI:

```bash
cd workbench-ui
npm ci
npm run dev        # Vite dev server with proxy to :8080
npm run typecheck  # TypeScript check
npm run build      # Outputs production bundle to ../src/workbench/
```

### Running Tests & Benchmarks

```bash
# Full test suite (tests depending on optional private datasets skip cleanly)
uv run pytest

# Core architecture & resilience test subset
uv run pytest \
  tests/core/test_llm.py \
  tests/enterprise/test_enterprise.py \
  tests/enterprise/test_workbench_proxy.py \
  tests/enterprise/test_a2a_runtime.py \
  tests/enterprise/test_mcp_dual_mode.py \
  tests/enterprise/test_ledger_pool_and_queue.py \
  tests/enterprise/test_step4_resilience_and_pdf.py \
  tests/enterprise/test_eval_scalability_and_noise.py \
  tests/enterprise/test_cross_encoder_reranking.py \
  tests/service/test_workflow_query_recovery.py

# Reproducible benchmarks
uv run python scripts/bench_runtime.py
uv run python scripts/bench_mcp_modes.py
uv run python scripts/eval_noise_robustness.py
uv run python scripts/eval_rag_scaling.py
```
