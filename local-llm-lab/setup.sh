#!/usr/bin/env bash
set -euo pipefail

LAB_ROOT="${LAB_ROOT:-/opt/agent-lab}"
VENV="$LAB_ROOT/venv"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

if [[ "$(uname -s)" != Linux ]]; then
  echo 'Run this script inside Ubuntu / WSL2.' >&2
  exit 1
fi
if [[ "$(id -u)" != 0 ]]; then
  echo 'Initial setup requires root. Use: sudo bash setup.sh' >&2
  exit 1
fi

nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
export DEBIAN_FRONTEND=noninteractive
missing=()
for package in python3-venv ca-certificates build-essential python3-dev aria2; do
  status="$(dpkg-query -W -f='${db:Status-Abbrev}' "$package" 2>/dev/null || true)"
  [[ "$status" == ii* ]] || missing+=("$package")
done
if (( ${#missing[@]} )); then
  apt-get update
  apt-get install -y "${missing[@]}"
fi
mkdir -p "$LAB_ROOT/cache/uv" "$LAB_ROOT/cache/huggingface" "$LAB_ROOT/models" "$LAB_ROOT/results"
export UV_CACHE_DIR="$LAB_ROOT/cache/uv"
export HF_HOME="$LAB_ROOT/cache/huggingface"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
if [[ ! -x "$VENV/bin/uv" ]]; then
  "$VENV/bin/python" -m pip install --upgrade pip uv
fi
if [[ ! -x "$LAB_ROOT/download-venv/bin/python" ]]; then
  "$VENV/bin/uv" venv --python /usr/bin/python3 "$LAB_ROOT/download-venv"
fi
"$VENV/bin/uv" pip install --python "$LAB_ROOT/download-venv/bin/python" \
  'huggingface-hub==0.33.4' 'modelscope-hub==0.4.6'
bash "$SCRIPT_DIR/jobs.sh" start-model
bash "$SCRIPT_DIR/jobs.sh" start-deps
echo 'Background setup started. Check progress with jobs.sh status.'
