# ArchiveMind — Local LLM & Prefix Caching Lab (`local-llm-lab`)

Reproducible GPU inference utilities and benchmarks used to evaluate ArchiveMind's local model fallback path, KV Cache speedups, and concurrent vLLM Automatic Prefix Caching (APC) under long system prompts.

---

## Highlights & Measured Results

- **Transformers `use_cache` Ablation** (`kv_cache_benchmark.py`, RTX 4050 6GB, `Qwen2.5-1.5B-Instruct` FP16, 64 output tokens, median of 3 runs):
  - Prompt `128` tokens: `5.25s → 2.33s` (**2.25×**)
  - Prompt `512` tokens: `8.55s → 2.34s` (**3.66×**)
  - Prompt `1024` tokens: `12.95s → 2.58s` (**5.03×**)
- **vLLM Prefix Caching — Single-Request TTFT** (`examples/04_prefix_cache.py`, RTX 4050, 476-token shared prefix):
  - TTFT drops from `0.592s` (cold) to `0.269s` (warm cache hit), **-54.7%**.
- **vLLM Concurrent Prefix Caching** (`prefix_cache_concurrency_benchmark.py`, RTX 3090 24GB, `Qwen3-8B` BF16, 4.6K system prompt, 64/64 requests succeeded — see `results/qwen3_8b_3090_prefix_cache.json`):
  - TTFT P50: `1,273.49 ms` (cold) → `236.82 ms` (warm, **-81.4%**)
  - Aggregate throughput across `1 / 4 / 8 / 16` concurrency: `42.89 → 149.42 → 246.10 → 370.07 tok/s` (**8.63×**) while keeping 16-concurrency TTFT P95 at `597.80 ms`.

---

## Directory Layout

```text
local-llm-lab/
├── setup.sh                                # Linux/WSL2 environment & dependency bootstrap
├── serve.sh                                # Launch local vLLM OpenAI-compatible server
├── client.py                               # Zero-dependency CLI client (chat / stream / tool-call)
├── kv_cache_benchmark.py                   # Transformers use_cache=False vs True latency benchmark
├── prefix_cache_concurrency_benchmark.py   # Multi-concurrency vLLM Prefix Caching benchmark
├── requirements.lock.txt                   # Pinned inference dependencies
├── results/
│   └── qwen3_8b_3090_prefix_cache.json     # Captured RTX 3090 Qwen3-8B benchmark output
└── examples/                               # Minimal standalone scripts (see examples/README.md)
```

---

## Quick Usage

### 1. Start an OpenAI-Compatible Local Server (Linux / WSL2 + NVIDIA GPU)

```bash
bash setup.sh
bash serve.sh
```

The server listens on `http://127.0.0.1:8000/v1` with model alias `agent-lab` and `--enable-prefix-caching`.

### 2. Test with the Standalone Client

```bash
python client.py --prompt "Introduce yourself in one sentence."
python client.py --stream
python client.py --tool-demo
```

### 3. Run Benchmarks

```bash
# Compare Transformers KV Cache on/off (stop vLLM first if sharing a single GPU)
python kv_cache_benchmark.py

# Benchmark concurrent Prefix Caching against a running vLLM endpoint
python prefix_cache_concurrency_benchmark.py \
  --base-url http://127.0.0.1:8000/v1 \
  --model agent-lab \
  --concurrencies 1,4,8,16
```
