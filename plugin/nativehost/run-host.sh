#!/usr/bin/env bash
# Launcher for the MoeKoe smart-recommend nativeHost.
# Uses the dedicated Python venv created by scripts/setup_host_env.sh; falls back
# to system python3 so M0/M1 RPCs still work if the embedding venv is missing.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${MOEKOE_SMART_RECOMMEND_DATA_DIR:-$HOME/.local/share/moekoe-smart-recommend}"
VENV="${MOEKOE_SMART_RECOMMEND_VENV:-$DATA_DIR/venv}"
export PYTHONUNBUFFERED=1

if [[ -x "$VENV/bin/python" ]]; then
  exec "$VENV/bin/python" "$DIR/host.py" "$@"
fi
exec python3 "$DIR/host.py" "$@"
