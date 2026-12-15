#!/usr/bin/env bash
# Install the MoeKoe smart-recommend plugin into MoeKoeMusic's extensions directory.
# Usage: scripts/install.sh
# Override the target directory with MOEKOE_EXTENSIONS_DIR if needed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/plugin"
EXT_DIR="${MOEKOE_EXTENSIONS_DIR:-$HOME/.config/moekoemusic/extensions}"
DEST="$EXT_DIR/moekoe-smart-recommend"

if [[ ! -f "$SRC/manifest.json" ]]; then
  echo "manifest.json not found under $SRC" >&2
  exit 1
fi

mkdir -p "$EXT_DIR"
TMP="$DEST.tmp.$$"
rm -rf "$TMP"
cp -a "$SRC" "$TMP"
find "$TMP" -type d -name '__pycache__' -prune -exec rm -rf {} +
chmod +x "$TMP/nativehost/host.py" "$TMP/nativehost/run-host.sh"
rm -rf "$DEST"
mv "$TMP" "$DEST"

echo "Installed: $DEST"
echo "Next: restart MoeKoeMusic (recommended), authorize native host 'engine' in 设置 -> 插件, then run:"
echo "  uv run --with websocket-client python3 scripts/m0_smoke.py"
echo "  uv run --with websocket-client python3 scripts/m1_smoke.py"
echo "(or pass --reload to m0_smoke.py for hot reload; if the bridge page loses preload, restart the app)"
