#!/usr/bin/env python3
"""usage: import_settings.py DATA_DIR     Copies devices, triggers and energy history of the Power Manager of the other
machine (printer or SBC), while it still runs, if there are none here. The same file is in both versions.
Passwords and tokens never leave the machine they are on: they must be typed again, and the devices are listed."""
import json
import os
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MASK = "********"


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def mine(data):
    """Is there anything set by the user? The first installation writes one empty, disabled device."""
    c = read(os.path.join(data, "config.json"))
    devices = c.get("devices") if isinstance(c.get("devices"), list) else ([c] if c else [])
    return any(d.get("enabled") or d.get("params") for d in devices if isinstance(d, dict))


def main():
    data = sys.argv[1]
    if mine(data):
        return
    ip = subprocess.run([sys.executable, "-I", os.path.join(HERE, "..", "scripts", "oc_other.py"), "find"],
                        stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
    if not ip:
        return
    base = "http://%s:%s/api/" % (ip, os.environ.get("OC_PM_OTHER_PORT") or 8890)

    def ask(path):
        with urllib.request.urlopen(base + path, timeout=15) as r:
            return json.load(r)
    try:
        config, triggers, status = ask("config"), ask("triggers")["triggers"], ask("status")
        devices, again = config["devices"], []
        if not any(d.get("enabled") or d.get("params") for d in devices):
            return
        for d in devices:
            d.pop("hotend_objects", None)
            hidden = [k for k, v in (d.get("params") or {}).items() if v == MASK]
            for k in hidden:
                d["params"][k] = ""
            if hidden:
                again.append("%s (%s)" % (d.get("label") or d["id"], ", ".join(hidden)))
        os.makedirs(data, exist_ok=True)
        # todo: the service writes the lines in the macros of both machines when it starts
        write(os.path.join(data, "triggers.json"), {"triggers": triggers, "pending_restart": [], "todo": ["Printer", "SBC"]})
        if status.get("energy"):
            write(os.path.join(data, "state.json"), status["energy"])
        write(os.path.join(data, "config.json"), {"devices": devices})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    print("Settings of the other Power Manager copied here (%d devices, %d triggers)." % (len(devices), len(triggers)))
    if again:
        print("Passwords and tokens are not copied. Type them again in the page for: " + "; ".join(again))


main()
