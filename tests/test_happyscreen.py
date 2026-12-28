"""The page of the touchscreen: the choice, the agent and the devices.   python3 tests/test_happyscreen.py BINARY

BINARY: a build for this PC (make CROSS_COMPILE= CFLAGS="-Os -pthread" STATIC=0)."""
import json, os, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
bad, PAGE = [], "opencreator_power_manager"
plug = {"on": True, "calls": []}
printer = {"print": "standby", "hot": 25.0}
screen = {"agent": None, "ask": [], "answers": [], "links": 0}


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "   %s" % (detail,)))
    if not ok: bad.append(name)


def wait(test, seconds=20):
    end = time.time() + seconds
    while time.time() < end and not test(): time.sleep(0.05)
    return test()


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def out(self, body, code=200):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def body(self): return self.rfile.read(int(self.headers["Content-Length"])).decode()


class Device(Fake):
    def do_GET(self):
        if self.path in ("/on", "/off"): plug["calls"].append(self.path); plug["on"] = self.path == "/on"
        self.out({"output": plug["on"]})


class Moon(Fake):
    def frame(self):
        head = self.rfile.read(2); size = head[1] & 0x7F
        size = int.from_bytes(self.rfile.read(2), "big") if size == 126 else size
        mask = self.rfile.read(4)
        return json.loads(bytes(b ^ mask[k & 3] for k, b in enumerate(self.rfile.read(size))))
    def tell(self, message):
        raw = json.dumps(message).encode()
        self.wfile.write(b"\x81" + (bytes([len(raw)]) if len(raw) < 126 else b"\x7e" + len(raw).to_bytes(2, "big")) + raw); self.wfile.flush()
    def do_GET(self):
        if self.path == "/websocket":
            self.send_response(101); self.end_headers(); self.close_connection = True
            screen["agent"] = self.frame()["params"]; screen["links"] += 1; me = screen["links"]
            self.tell({"jsonrpc": "2.0", "result": {"connection_id": 1}, "id": 1})
            while screen["links"] == me:
                if screen["ask"]:
                    self.tell(dict(screen["ask"].pop(0), jsonrpc="2.0", id=77)); screen["answers"].append(self.frame())
                time.sleep(0.02)
            return None
        if self.path.startswith("/printer/objects/list"): return self.out({"result": {"objects": ["extruder", "heater_bed", "print_stats"]}})
        if self.path.startswith("/printer/objects/query"):
            return self.out({"result": {"status": {"print_stats": {"state": printer["print"]}, "extruder": {"temperature": printer["hot"], "target": 0},
                                                   "heater_bed": {"temperature": 25, "target": 0}}}})
        self.out({"result": {"klippy_state": "ready", "state": "ready", "gcode_store": []}})


def serve(kind):
    s = ThreadingHTTPServer(("127.0.0.1", 0), kind); threading.Thread(target=s.serve_forever, daemon=True).start(); return s.server_port


device, moon = serve(Device), serve(Moon)
root = tempfile.mkdtemp()
data, choice, pages, command = root + "/data", root + "/bridge/data/oc-power-manager-screen", root + "/pages", root + "/bridge/cmd/oc-happyscreen"
os.makedirs(data); os.makedirs(os.path.dirname(choice)); os.makedirs(os.path.dirname(command))
with open(command, "w") as f: f.write('#!/bin/sh\necho "$*" >> %s\necho "page $2"\n' % pages)
os.chmod(command, 0o755)


def asked():
    try:
        with open(pages) as f: return f.read().split("\n")[:-1]
    except OSError: return []


def ticked():
    try:
        with open(choice) as f: return json.load(f)
    except OSError: return None


def tick(value):
    with open(choice + ".tmp", "w") as f: json.dump(value, f)
    os.replace(choice + ".tmp", choice)


base = "http://127.0.0.1:%d" % device
urls = {"on_url": base + "/on", "off_url": base + "/off", "status_url": base + "/state"}
with open(data + "/config.json", "w") as f:
    json.dump({"devices": [{"id": "plug", "name": "plug", "label": "Printer plug", "enabled": True, "device_type": "http", "params": urls},
                           {"id": "pc", "name": "pc", "label": "PC", "device_type": "wol", "params": {"mac": "00:11:22:33:44:55", "broadcast": "127.0.0.1"}},
                           {"id": "dead", "name": "dead", "label": "Dead", "device_type": "http", "params": {"status_url": "http://127.0.0.1:1/"}}]}, f)
service = subprocess.Popen([os.path.abspath(sys.argv[1])], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=dict(
    os.environ, OC_PM_DATA=data, OC_PM_PORT="18892", OC_ROOT=root, OC_PLUGIN_ROOT=ROOT, OC_PM_PYTHON=sys.executable, OC_PM_LOG=root + "/log",
    PYTHONDONTWRITEBYTECODE="1", OC_MOONRAKER_URL="http://127.0.0.1:%d" % moon))


def call(path, body=None):
    r = urllib.request.Request("http://127.0.0.1:18892" + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=20) as x: return x.status, json.load(x)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
    except OSError: return 0, {}


def touch(method, **params):
    count = len(screen["answers"]); screen["ask"].append({"method": method, "params": params})
    wait(lambda: len(screen["answers"]) > count); return screen["answers"][-1]


def seen(ident): return next(d for d in touch("state")["result"]["devices"] if d["id"] == ident)


try:
    check("starts", wait(lambda: call("/api/screen")[0] == 200, 20))
    check("off until it is wanted", call("/api/screen")[1] == {"rev": 0, "on": False, "items": [], "note": ""} and not asked()
          and ticked() is None and screen["agent"] is None, screen)
    got = call("/api/screen", {"on": True})[1]
    check("switched on: every device, the page is put there", got["on"] and got["items"] == ["plug", "pc", "dead"]
          and wait(lambda: asked() == ["--own install " + PAGE] and ticked()["on"]), (got, asked()))
    check("signed up to Moonraker", wait(lambda: screen["agent"]) and screen["agent"]["client_name"] == "oc_power_manager")
    check("buttons", touch("buttons")["result"]["items"] == [{"id": "plug", "text": "Printer plug", "only": ""}, {"id": "pc", "text": "PC", "only": "on"},
                                                               {"id": "dead", "text": "Dead", "only": ""}])
    check("states", wait(lambda: seen("plug")["state"] == "on") and seen("dead")["state"] == "unknown", touch("state"))
    touch("switch", id="plug", on=False)
    check("off", wait(lambda: plug["calls"] == ["/off"]) and wait(lambda: seen("plug")["state"] == "off" and not seen("plug")["busy"]), plug)
    touch("switch", id="plug", on=True)
    check("on", wait(lambda: plug["calls"] == ["/off", "/on"]) and wait(lambda: seen("plug")["state"] == "on"), plug)
    printer["print"] = "printing"
    touch("switch", id="plug", on=False)
    check("never off during a print, and it says why", wait(lambda: "printing" in seen("plug")["said"]) and plug["calls"] == ["/off", "/on"], touch("state"))
    printer.update(print="standby", hot=180.0); wait(lambda: not seen("plug")["busy"])
    touch("switch", id="plug", on=False)
    check("nor with a hot nozzle", wait(lambda: "hotend" in seen("plug")["said"]) and plug["calls"] == ["/off", "/on"], touch("state"))
    check("wrong requests", all("error" in touch(m, **a) for m, a in (("switch", {"id": "zz", "on": True}), ("switch", {"id": "plug"}), ("config", {}),
                                                                    ("switch", {"id": "pc", "on": False}))))
    call("/api/screen", {"items": ["pc"]})
    check("not ticked, not switched", "error" in touch("switch", id="plug", on=True) and [d["id"] for d in touch("state")["result"]["devices"]] == ["pc"])
    check("wrong choices", [call("/api/screen", b)[0] for b in ({}, {"items": ["zz"]}, {"items": ["pc", "pc"]}, {"items": "x"}, {"on": 1}, {"items": [3]})] == [400] * 6)
    rev = call("/api/screen")[1]["rev"]
    tick({"rev": rev + 5, "on": True, "items": ["plug"]})
    check("the other plugin changed them: seen at once", wait(lambda: touch("state")["result"]["buttons"].startswith("%d." % (rev + 5))))
    label = touch("state")["result"]["buttons"]
    devices = call("/api/config")[1]["devices"]; devices[0]["label"] = "Plug 2"; call("/api/config", {"devices": devices})
    check("another name", touch("state")["result"]["buttons"] != label and touch("buttons")["result"]["items"][0]["text"] == "Plug 2")
    call("/api/screen", {"on": False})
    links = screen["links"]
    check("switched off: page away, choice kept", wait(lambda: asked()[-1] == "--own remove " + PAGE) and call("/api/screen")[1]["items"] == ["plug"], asked())
    screen["links"] += 1; time.sleep(6)
    check("and no agent any more", screen["links"] == links + 1)
finally:
    service.kill(); log = service.communicate()[0]
check("no errors in the log", "Traceback" not in log and "runtime error" not in log and "Sanitizer" not in log, log[-1500:])
print("ALL OK" if not bad else "FAILED: " + ", ".join(bad)); sys.exit(bool(bad))
