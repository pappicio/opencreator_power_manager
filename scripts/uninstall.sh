#!/bin/sh
set -eu
PLUGIN_DIR="${OC_PLUGIN_DIR:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
PYTHON="/usr/data/python-hf/bin/python3"
[ -x "$PYTHON" ] || PYTHON="/usr/prog/Python-3.8.2/bin/python3"
DATA="/usr/data/opencreator/opencreator_power_manager_data"
if [ -f "$DATA/config.json" ]; then
  # Lists the power device names it manages, removes them (SoC + SBC include/config),
  # restarts Moonraker when idle and checks the devices are really gone.
  "$PYTHON" "$PLUGIN_DIR/app/power_manager.py" --remove-config || echo "WARNING: power device cleanup failed."
fi
if [ -f "$PLUGIN_DIR/scripts/oc_navi.py" ]; then
  "$PYTHON" -I "$PLUGIN_DIR/scripts/oc_navi.py" remove "Power Manager" 8890 "/" || true
fi
HS=/usr/data/opencreator/bridge/cmd/oc-happyscreen
[ ! -x "$HS" ] || "$HS" --own remove opencreator_power_manager || true
# Settings and energy history are kept in $DATA (delete that folder by hand to remove them).
echo "OpenCreator Power Manager uninstalled."
