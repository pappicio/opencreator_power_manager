#!/bin/sh
set -eu
PLUGIN_DIR="${OC_PLUGIN_DIR:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
PYTHON="/usr/data/python-hf/bin/python3"
[ -x "$PYTHON" ] || PYTHON="/usr/prog/Python-3.8.2/bin/python3"
[ -x "$PYTHON" ] || { echo "Python 3 not found" >&2; exit 1; }
DATA="/usr/data/opencreator/opencreator_power_manager_data"
# the settings of the one on the SBC, if this one has none: done now, because that one must be removed
COPIED="$("$PYTHON" -I "$PLUGIN_DIR/app/import_settings.py" "$DATA" || true)"
if [ -n "$COPIED" ]; then ( echo "$COPIED" > /dev/tty ) 2>/dev/null || echo "$COPIED"; fi
# one Power Manager is enough: stop if the SBC has its own
sh "$PLUGIN_DIR/scripts/oc-side.sh" only oc-tunneled-power-manager "Power Manager" 8890 "${1:-}"
# Other side (SoC / SBC), API Server and Mode Monitor: asks, and installs only what is missing. Never fatal.
OC_PEER_OUT="$(mktemp 2>/dev/null || echo "/tmp/oc-peer.$$")"; export OC_PEER_OUT    # its answers, for the SBC step below
OC_PEER_KEEP=1 sh "$PLUGIN_DIR/scripts/oc-peer.sh" soc "${1:-}" || true
if [ "${1:-}" != --update ]; then
  # here or on the SBC?
  OC_SBC_NOTE="It can also switch the printer on again, but it cannot switch the SBC off" \
    sh "$PLUGIN_DIR/scripts/oc-side.sh" choose oc-tunneled-power-manager "Power Manager" 8890 --any-size || { rm -f "$OC_PEER_OUT"; exit 1; }
fi
rm -f "$OC_PEER_OUT"
if [ ! -f "$PLUGIN_DIR/scripts/oc-power-manager" ]; then
  echo "ERROR: native binary missing: $PLUGIN_DIR/scripts/oc-power-manager" >&2
  echo "Build it first: make CROSS_COMPILE=<toolchain>/mips-xburst2-linux-gnu-" >&2
  exit 1
fi
mkdir -p "$DATA"
if [ ! -f "$DATA/config.json" ]; then
  cat > "$DATA/config.json" <<'EOF'
{"enabled":false,"name":"printer_plug","label":"Printer Power","device_type":"tasmota","moonraker_url":"http://127.0.0.1:7125","params":{},"auto_off":false,"hotend_threshold":50,"bed_threshold":45,"use_bed":false,"delay_seconds":60,"fan_off":true,"energy_enabled":false,"price_kwh":0.3,"currency":"EUR","sbc_sync":true}
EOF
  chmod 600 "$DATA/config.json"
fi
"$PYTHON" -m py_compile "$PLUGIN_DIR/app/power_manager.py"
# triggers kept by an uninstall, or copied from the SBC: their lines go back in the macros
"$PYTHON" "$PLUGIN_DIR/app/power_manager.py" --apply-kept || echo "WARNING: open the page and save the triggers again."
if [ -f "$PLUGIN_DIR/scripts/oc_navi.py" ]; then
  "$PYTHON" -I "$PLUGIN_DIR/scripts/oc_navi.py" add "Power Manager" 8890 "/" "M12,2A10,10 0 1,0 12,22A10,10 0 0,0 12,2M13,3.1V11H19.9A8,8 0 1,1 13,3.1Z" 92 || echo "WARNING: menu registration skipped"
fi
echo "OpenCreator Power Manager installed. Open http://$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1):8890/"
# An update keeps the old service running: stop it, the supervisor starts the new one.
pkill -f "app/power_manager.py" 2>/dev/null || true
pkill -f "scripts/oc-power-manager" 2>/dev/null || true
