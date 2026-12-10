#!/bin/sh
set -eu
PLUGIN_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="/usr/data/python-hf/bin/python3"
[ -x "$PYTHON" ] || PYTHON="/usr/prog/Python-3.8.2/bin/python3"
# Mode (SoC / tunneled), the SBC address and Moonraker are resolved by the service itself,
# at every use: the service must start even when the SBC is not up yet.
exec "$PYTHON" "$PLUGIN_DIR/app/power_manager.py"
