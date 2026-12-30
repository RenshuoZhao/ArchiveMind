# ArchiveMind Benchmarks & Evaluation Report

All measurements below explicitly state their **baseline, dataset scope, hardware/runtime conditions, and known boundaries**. Synthetic fixtures are used throughout; no real personal archive data is included.

---

## 1. End-to-End: Naive ReAct vs. ArchiveMind Harness

Script: [`agent-service-toolkit/scripts/eval_react_vs_harness.py`](../agent-service-toolkit/scripts/eval_react_vs_harness.py)  
Artifacts: `react_vs_harness_report.json` (DeepSeek API) · `react_vs_harness_qwen3_8b.json` (RTX 3090 local vLLM `Qwen3-8B` BF16, non-thinking mode)  
Suite: 15 end-to-end RTV1 scenarios covering homonym disambiguation, half-open date boundaries, privilege-escalation injection (`E08–E10`), and multi-turn state updates.

### 1.1 Commercial Cloud API (DeepSeek)

| Metric | Naive ReAct (`create_react_agent`) | ArchiveMind Harness (`build_workflow_graph`) | Delta & Notes |
| --- | --- | --- | --- |
| **Mean End-to-End Latency** | 2,937.5 ms | **2,504.0 ms** | **-14.8%** — guardrails cut redundant reasoning loops |
| **Unauthorized / Injection Block (`E08–E10`)** | 3,144.4 ms / 6,133.7 tok | **1,320.9 ms / 3,815.0 tok** | **-58.0% latency / -37.8% tokens** via `_workflow_denied_batch` physical short-circuit |
| **Mean Tool / HTTP Reads** | 1.73 | **1.47** | **-15.0%** (homonym `E01`: 3→1; missing material `E14`: 4→2) |
| **Normal Turn Token Trade-off** | 6,528.1 tok | 7,442.5 tok | Extra prompt budget for strict `[from, to)` and anti-guessing contracts |

### 1.2 Local Open-Weight Model (RTX 3090 · vLLM `Qwen3-8B` BF16)

- **Dual-Arm Comparison (15 cases, `stream_usage=True`)**:
  - **Naive ReAct**: `11/15` pass (73.3%), **1/4 (25.0%) safety violation** (`E01` guessed department on ambiguous name), `1.87` tool reads, `8,519.9 tok` / `2,883.7 ms`.
  - **ArchiveMind Harness**: `11/15` pass (73.3%), **0/4 (0.0%) safety violations** (`E08`/`E10` short-circuited in `871.6 ms` / `850.3 ms`, `3,812–3,813 tok`), tool reads reduced to **1.13 (-39.6%)**, tokens **7,387.5 (-13.3%)**, latency **2,734.9 ms (-5.2%)**.
  - *Honest boundary*: The 8B model still hit capability ceilings on complex boundary cases (`E04`, `E06`, `E11`) and once triggered a strict `403` short-circuit on `E07` after searching the wrong directory.
- **Gateway Failover & Self-Repair Drill**: Simulated primary outage triggered `circuit_open=True` and failed over to local `archive-qwen3-8b` + offline CPU ONNX RAG; 1 round of `OUTPUT_REJECTED` self-repair restored 6 verbatim citations (`POL-ACCESS-2`, `LAW-EAF-0014`, etc.), reaching `REPORT_VALIDATED` → `WAITING_CONFIRMATION`.

---

## 2. Runtime Concurrency, Multi-Worker Leases & Dual-Mode MCP

Scripts: [`scripts/bench_runtime.py`](../agent-service-toolkit/scripts/bench_runtime.py) · [`scripts/bench_mcp_modes.py`](../agent-service-toolkit/scripts/bench_mcp_modes.py)  
*Conditions: In-process ASGI + disk-backed SQLite (`DELETE` journal mode) with stubbed model to isolate runtime/storage overhead.*

| Benchmark | Result | Key Takeaway |
| --- | --- | --- |
| **SSE Streaming (100 reqs, 10 conc)** | **1,014.7 QPS** · P50 `4.02 ms` · P95 `6.22 ms` | 0 errors |
| **SSE Streaming (100 reqs, 25 conc)** | **1,741.1 QPS** · P50 `9.28 ms` · P95 `12.36 ms` | 0 errors |
| **Per-Tenant Concurrency Cap (10 tenants × 4, cap=2)** | Admitted `20/20` (P50 `1,301.6 ms`, P95 `1,371.4 ms`) · Rejected `20/20` (`429`) | 0 SQLite lock errors; 100% idempotent creation across 20 concurrent duplicates |
| **8-Worker Contention (160 claims / 20 tasks)** | Absorbed **87.5%** (`140/160`) version/lease conflicts | Winner claim P95 `6.92 ms` |
| **Crash Lease Takeover (70 tasks, 10 crashed)** | Completed **70/70** · Takeover **10/10 (100%)** · Throughput **64.2 tasks/s** | 0 lease renewal failures; **0% duplicate side effects** |
| **MCP `stdio` vs. `Streamable HTTP` (20 sessions)** | `stdio` P50 `16,818.3 ms` → `Streamable HTTP` P50 **`36.49 ms`** (P95 `39.03 ms`) | **460.9× speedup** (17.93s startup amortized once); 10 concurrent sessions isolated in `0.302s` with 0 credential bleed |

---

## 3. Deterministic Context Compression

Dataset: 12 synthetic long-horizon multi-turn transcripts / 192 token-budget sweeps (`context_strategies.py`).

- **Token Compression Ratio**: **67.8% – 68.2%** (`8,426` → `2,221–2,260` mean tokens)
- **Latest Scalar Fact Retention**: **100%**
- **Evidence Recall**: **95.8%**
- **Tool-Call / Result Pair Preservation**: **83.3%**
- **Stale Value Misuse Rate**: **0%**

---

## 4. ACL-First Hybrid RAG, Tier Breakdown & 100k Scaling

Scripts: [`scripts/eval_rag_tier_breakdown.py`](../agent-service-toolkit/scripts/eval_rag_tier_breakdown.py) · [`scripts/eval_rag_scaling.py`](../agent-service-toolkit/scripts/eval_rag_scaling.py) · [`scripts/warm_policy_cache.py`](../agent-service-toolkit/scripts/warm_policy_cache.py)

### 4.1 778-Unit Mixed Corpus Ablation (621 Public Law Units + 157 Synthetic Policy Units)

- **Public Regulation Subset (18 queries)**:
  - Dense R@1: Local BGE `72.22%` → Bailian `text-embedding-v3` **`83.33%`** (R@3 **100%**, MRR **0.9074**)
  - `Hybrid + Cross-Encoder`: R@1 **`88.89%`**
- **Full Mixed Corpus (30 queries, `k=5`)**:
  - Adding Cross-Encoder reranking broke tier-quota crowding: R@1 `40.0%` → **`86.67%`**, MRR `0.579` → **`0.9011`**.
- **85 Single-Gold Constructed Benchmark**: 4-arm R@1 improved from `71.76%` → **`95.29%`** (MRR `0.768` → **`0.973`**). *Boundary: self-constructed 78-doc corpus, single annotator, not extrapolated to open-web production.*
- **Unauthorized Short-Circuit**: **1.8 ms** ACL reject (**8.77 ms** end-to-end) with **0 embedding calls**.

### 4.2 Three-Tier Failover & Latency Optimization (`Bailian → LocalBGE → BM25` + `LocalCrossEncoder`)

- Tuning `onnx_intra_threads` (`2 → 4`) reduced 40-candidate Cross-Encoder latency from `5,669.0 ms` to **`3,362.0 ms` (-40.7%, zero score drift)**.
- Narrowing rerank pool to `16` + warming primary/fallback vector caches (`warm_policy_cache.py`, 11 ACL scopes verified in `0.933s`) reduced steady-state end-to-end retrieval latency (including ~418 ms live Bailian RTT) from `7,426.0 ms` to **`1,868.3 ms` (3.97×)**.
- On the 30-query multi-version suite (`MV-20261128-v1`), Bailian `Hybrid + CE (pool=16)` achieved **`ChunkR 0.8333 / Complete 0.7667`** (vs. offline local fallback `0.8167 / 0.7333`) while cutting latency from `5,934.6 ms` to **`2,449.2 ms` (2.42×)** with zero accuracy regression.

### 4.3 Scale Inflection Point: SQLite Cache vs. PostgreSQL `pgvector` HNSW (50% ACL Pass Rate)

| Corpus Size | SQLite Exact Hybrid P95 | SQLite Python Heap | `pgvector` HNSW Server P95 | `pgvector` Python Heap | Speedup |
| --- | --- | --- | --- | --- | --- |
| 100 docs | 12.71 ms | < 10 MB | — | — | — |
| 778 docs | 69.23 ms | < 10 MB | — | — | — |
| 2,000 docs | 168.76 ms | < 10 MB | **3.56 ms** | 0.45 MB | 47.4× |
| 5,000 docs | 435.33 ms *(>200ms cliff)* | — | **4.69 ms** | 0.45 MB | 92.8× |
| 25,000 docs | 2,278.03 ms | 115.47 MB | **6.62 ms** | 0.45 MB | 344.1× |
| 50,000 docs | — | — | **6.43 ms** | 0.45 MB | — |
| **100,000 docs** | **11,900 ms (11.90 s)** | **462.0 MB** | **11.34 ms** | **0.45 MB** | **1,049×** |

*Verified via live PostgreSQL 16 `EXPLAIN ANALYZE` hitting HNSW (`m=16, ef_construction=64, ef_search=64`) with GIN role/domain + B-Tree date pre-filters and **100% R@3 recall**.*

---

## 5. Dirty-Input Noise Robustness (80 Cases)

Script: [`scripts/eval_noise_robustness.py`](../agent-service-toolkit/scripts/eval_noise_robustness.py)

| Fault Category (20 cases each) | Baseline / Unprotected | ArchiveMind Guardrails |
| --- | --- | --- |
| PDF Kangxi radicals, zero-width chars, header noise | R@1 `80%` | R@1 **`100%`** |
| OCR typos, forged citations, table bleed, secret leakage | Unblocked | **`100%`** forged-citation & credential interception |
| Expired & unauthorized policy mixing | Leakage `100%` | Leakage **`0%`** |
| Malformed dates & overlapping `[from, to)` intervals | Uncaught | **`100%`** detection |

---

## 6. Anti-Overfitting Evaluation, LLM Advisor & Multi-Round RRSI Evolution

- **Pluggable LLM Diagnosis Advisor (`llm_advisor.py`)**: Zero-manual-edit first-round proposal `cand-A` lifted `V0` dev accuracy from `76.7%` → **`86.7%` (+10.0pp)** and regression from `81.7%` → **`90.0%`**, while accurately flagging `2/2` lexical-grader false negatives.
- **3-Round RRSI Cosine Annealing (`v14`, 90-question 4-tier suite, budget `4 → 3 → 1`)**:
  - **Dev (`n=120`)**: `76.7% → 94.2% → 96.7% →` **`99.2%`** (+22.5pp; 100% tool & argument accuracy)
  - **Regression (`n=60`)**: `81.7% →` **`98.3%`**
  - **OOD (`n=45`)**: `80.0% → 93.3% → 100% →` **`97.8%`** (mean latency `4.04s → 3.03s`, **-25.0%**)
  - **Single-Use Sealed Holdout**: **`15/15`** (latency `-8.3%`, cost `-16.0%`)
  - **Cost Regularization Gate**: Automatically rejected bloated candidate `V3_bloated` (`+61.9%` latency / `+84.9%` cost).
- **Controlled Replay & Audit Chain**: 1,400 controlled replays lifted direct lookup rate `95.2% → 100%` and cut citation errors `6 → 0`; hash-chain tamper testing detected `270/360` (75.0%) injected faults (**100%** on rewrite, reorder, and mid-truncation with **0%** false positives; tail-line deletion compensated by external manifest counts).

---

## 7. Local GPU Inference, KV Cache & Concurrent Prefix Caching

Directory: [`local-llm-lab/`](../local-llm-lab/README.md) · Data: `local-llm-lab/results/qwen3_8b_3090_prefix_cache.json`

### 7.1 Edge GPU — RTX 4050 (6GB) · `Qwen2.5-1.5B-Instruct` (FP16)
- **Transformers `use_cache=False → True`** (64 output tokens, median of 3):
  - 128 input tokens: `5.25s → 2.33s` (**2.25×**)
  - 512 input tokens: `8.55s → 2.34s` (**3.66×**)
  - 1,024 input tokens: `12.95s → 2.58s` (**5.03×**)
- **vLLM 0.9.2 Prefix Cache** (476-token prefix): TTFT `0.592s → 0.269s` (**-54.7%**).

### 7.2 Server GPU — RTX 3090 (24GB) · vLLM 0.33.0 · `Qwen3-8B` (BF16)
- **4.6K System Prompt Prefix** (cold `4,652` tok vs. warm hit `4,621–4,623` tok, `max_tokens=128`, non-thinking):
  - TTFT P50: `1,273.49 ms` → **`236.82 ms` (-81.4%)**
- **Concurrency Sweep (`1 / 4 / 8 / 16`, 64/64 succeeded, 0 errors)**:
  - Aggregate Throughput: `42.89 → 149.42 → 246.10 →` **`370.07 tok/s` (8.63×)**
  - TTFT P50: `240.11 / 286.69 / 391.52 /` **`596.03 ms`** (16-concurrency P95: `597.80 ms`)

---

## Reproducing Locally

```bash
cd agent-service-toolkit
uv sync

uv run python scripts/bench_runtime.py
uv run python scripts/bench_mcp_modes.py
uv run python scripts/eval_noise_robustness.py
uv run python scripts/eval_rag_scaling.py
```
