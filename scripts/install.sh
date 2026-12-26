#!/bin/sh
set -eu
PLUGIN_DIR="${OC_PLUGIN_DIR:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
PYTHON="/usr/data/python-hf/bin/python3"
[ -x "$PYTHON" ] || PYTHON="/usr/prog/Python-3.8.2/bin/python3"
[ -x "$PYTHON" ] || { echo "Python 3 not found" >&2; exit 1; }
# Other side (SoC / SBC), mDNS, API Server and Mode Monitor: asks, and installs only what is missing. Never fatal.
sh "$PLUGIN_DIR/scripts/oc-peer.sh" soc "${1:-}" || true
if [ ! -f "$PLUGIN_DIR/scripts/oc-power-manager" ]; then
  echo "ERROR: native binary missing: $PLUGIN_DIR/scripts/oc-power-manager" >&2
  echo "Build it first: make CROSS_COMPILE=<toolchain>/mips-xburst2-linux-gnu-" >&2
  exit 1
fi
chmod +x "$PLUGIN_DIR/scripts/oc-power-manager" 2>/dev/null || true
DATA="/usr/data/opencreator/opencreator_power_manager_data"
mkdir -p "$DATA"
if [ ! -f "$DATA/config.json" ]; then
  cat > "$DATA/config.json" <<'EOF'
{"enabled":false,"name":"printer_plug","label":"Printer Power","device_type":"tasmota","moonraker_url":"http://127.0.0.1:7125","params":{},"auto_off":false,"hotend_threshold":50,"bed_threshold":45,"use_bed":false,"delay_seconds":60,"fan_off":true,"energy_enabled":false,"price_kwh":0.3,"currency":"EUR","sbc_sync":true}
EOF
  chmod 600 "$DATA/config.json"
fi
"$PYTHON" -m py_compile "$PLUGIN_DIR/app/power_manager.py"
if [ -f "$PLUGIN_DIR/scripts/oc_navi.py" ]; then
  "$PYTHON" -I "$PLUGIN_DIR/scripts/oc_navi.py" add "Power Manager" 8890 "/" "M12,2A10,10 0 1,0 12,22A10,10 0 0,0 12,2M13,3.1V11H19.9A8,8 0 1,1 13,3.1Z" 92 || echo "WARNING: menu registration skipped"
fi
echo "OpenCreator Power Manager installed. Open http://opencreatorsoc.local:8890/"
# An update keeps the old service running: stop it, the supervisor starts the new one.
pkill -f "app/power_manager.py" 2>/dev/null || true
pkill -f "scripts/oc-power-manager" 2>/dev/null || true
