#!/usr/bin/env bash
# Set up the M2 embedding environment for the nativeHost:
#   - Python 3.12 venv via uv at ~/.local/share/moekoe-smart-recommend/venv
#   - numpy + onnxruntime-gpu (+ CUDA 13 pip libs on Linux for CUDAExecutionProvider)
#   - CLAP audio ONNX model (Xenova/clap-htsat-unfused, 117 MB) in ~/.local/share/moekoe-smart-recommend/models/clap-htsat-unfused
# Usage: scripts/setup_host_env.sh [--cpu]   (--cpu skips the optional CUDA pip libs)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${MOEKOE_SMART_RECOMMEND_DATA_DIR:-$HOME/.local/share/moekoe-smart-recommend}"
VENV="${MOEKOE_SMART_RECOMMEND_VENV:-$DATA_DIR/venv}"
MODEL_DIR="${MOEKOE_SMART_RECOMMEND_MODEL_DIR:-$DATA_DIR/models/clap-htsat-unfused}"
MODEL_SHA="a1c2b43c44f71e0fa841a4b86700886c199bf87699ea45632c4d831bc6c88957"
MODEL_URL="https://huggingface.co/Xenova/clap-htsat-unfused/resolve/main/onnx/audio_model.onnx"

CPU_ONLY=0
for arg in "$@"; do
  [[ "$arg" == "--cpu" ]] && CPU_ONLY=1
done

if [[ ! -x "$VENV/bin/python" ]]; then
  echo "==> Creating Python 3.12 venv at $VENV"
  uv venv --python 3.12 "$VENV"
fi

echo "==> Installing Python dependencies (numpy + onnxruntime-gpu)"
uv pip install --python "$VENV/bin/python" -r "$ROOT/plugin/nativehost/requirements.txt"

if [[ "$CPU_ONLY" == "0" && "$(uname -s)" == "Linux" ]]; then
  echo "==> Installing CUDA 13 libraries for CUDAExecutionProvider (optional; CPU fallback works without them)"
  if ! uv pip install --python "$VENV/bin/python" \
      nvidia-cublas nvidia-cudnn-cu13 nvidia-cuda-runtime nvidia-cufft nvidia-curand; then
    echo "WARN: CUDA libraries failed to install; host will fall back to CPUExecutionProvider" >&2
  fi
fi

mkdir -p "$MODEL_DIR"
MODEL="$MODEL_DIR/audio_model.onnx"
if [[ ! -f "$MODEL" || "$(sha256sum "$MODEL" | cut -d' ' -f1)" != "$MODEL_SHA" ]]; then
  echo "==> Downloading CLAP audio ONNX model (~117 MB)"
  curl -L --fail --retry 3 -o "$MODEL.part" "$MODEL_URL"
  mv "$MODEL.part" "$MODEL"
fi
if [[ "$(sha256sum "$MODEL" | cut -d' ' -f1)" != "$MODEL_SHA" ]]; then
  echo "ERROR: model sha256 mismatch at $MODEL" >&2
  exit 1
fi

"$VENV/bin/python" - <<'PY'
import sys, numpy, onnxruntime
print("==> host env ready:", sys.version.split()[0], "numpy", numpy.__version__, "onnxruntime", onnxruntime.__version__)
PY
echo "Done. Model: $MODEL"
echo "Verify with: uv run --with websocket-client python3 scripts/m2_smoke.py"
