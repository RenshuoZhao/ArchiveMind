#!/usr/bin/env bash
set -euo pipefail
LAB_ROOT="${LAB_ROOT:-/opt/agent-lab}"
export HF_HOME="$LAB_ROOT/cache/huggingface"
MODEL_DIR="${MODEL_DIR:-$LAB_ROOT/models/Qwen2.5-1.5B-Instruct-ModelScope}"
if [[ ! -f "$MODEL_DIR/model.safetensors" && -f "$LAB_ROOT/models/Qwen2.5-1.5B-Instruct/model.safetensors" ]]; then
  MODEL_DIR="$LAB_ROOT/models/Qwen2.5-1.5B-Instruct"
fi
if [[ ! -f "$MODEL_DIR/config.json" || ! -s "$MODEL_DIR/model.safetensors" || ! -x "$LAB_ROOT/venv/bin/vllm" ]]; then
  echo 'Environment or model missing. Finish setup.sh first.' >&2
  exit 1
fi

exec "$LAB_ROOT/venv/bin/vllm" serve "$MODEL_DIR" \
  --served-model-name agent-lab \
  --host 127.0.0.1 --port 8000 \
  --dtype half \
  --max-model-len 2048 \
  --max-num-seqs 1 \
  --max-num-batched-tokens 512 \
  --enable-chunked-prefill \
  --gpu-memory-utilization 0.92 \
  --swap-space 0 \
  --enforce-eager \
  --compilation-config '{"level":0}' \
  --enable-prefix-caching \
  --enable-auto-tool-choice \
  --tool-call-parser hermes
