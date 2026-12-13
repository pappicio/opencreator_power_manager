#!/bin/sh
# OpenCreator Power Manager - loader for the native service (scripts/oc-power-manager).
# Python (app/pm_helper.py) is only started on demand, for device protocols and macro triggers.
set -eu
PLUGIN_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
BIN="$PLUGIN_DIR/scripts/oc-power-manager"
if [ ! -f "$BIN" ]; then
    echo "[Power Manager] Native binary missing: $BIN (build it with 'make')." >&2
    exit 1
fi
[ -x "$BIN" ] || chmod +x "$BIN" 2>/dev/null || true
# Mode (SoC / tunneled), the SBC address and Moonraker are resolved by the service itself,
# at every use: the service must start even when the SBC is not up yet.
exec "$BIN"
