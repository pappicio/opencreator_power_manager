import json, os, subprocess, sys, tempfile, threading, time, unittest, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MACRO_CFG = "[gcode_macro Pippo]\ngcode:\n    G28\n    M117 hi\n\n[gcode_macro Other]\ngcode:\n    G1 X1\n"
state = {"print": "standby", "hot": 25.0, "calls": [], "files": {"printer.cfg": MACRO_CFG}, "store": [], "restarts": 0}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, obj):
        raw = json.dumps(obj).encode(); self.send_response(200)
        self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        state["calls"].append(("GET", self.path))
        def text(t):
            raw = t.encode(); self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
        if self.path.startswith("/rest/items/"): return text("ON")
        if self.path.startswith("/getPlainValue/"): return text("true")
        if self.path.startswith("/set/"): return self.reply({"id": "x"})
        if self.path.startswith("/json.htm") and "getdevices" in self.path: return self.reply({"status": "OK", "result": [{"Status": "On"}]})
        if self.path.startswith("/json.htm"): return self.reply({"status": "OK"})
        if self.path.startswith("/server/info"): return self.reply({"result": {"klippy_state": "ready"}})
        if self.path.startswith("/printer/info"): return self.reply({"result": {"state": "ready"}})
        if self.path.startswith("/server/gcode_store"): return self.reply({"result": {"gcode_store": state["store"]}})
        if self.path.startswith("/server/files/list"):
            return self.reply({"result": [{"path": k, "size": len(v)} for k, v in state["files"].items()]})
        if self.path.startswith("/server/files/config/"):
            name = self.path[len("/server/files/config/"):]
            if name not in state["files"]:
                self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
            raw = state["files"][name].encode(); self.send_response(200)
            self.send_header("Content-Length", str(len(raw))); self.end_headers(); return self.wfile.write(raw)
        if self.path.startswith("/printer/objects/list"):
            return self.reply({"result": {"objects": ["extruder", "heater_bed", "print_stats", "gcode_macro PRINTER_ON", "gcode_macro PRINTER_OFF", "gcode_macro _HIDDEN", "output_pin printer_relay"]}})
        if self.path.startswith("/printer/objects/query"):
            return self.reply({"result": {"status": {"print_stats": {"state": state["print"]},
                "extruder": {"temperature": state["hot"], "target": 0}, "heater_bed": {"temperature": 25, "target": 0}}}})
        if self.path.startswith("/cm?cmnd=Power"):
            return self.reply({"POWER": "ON"})
        if self.path.startswith("/json/info"):
            return self.reply({"name": "Test WLED", "mac": "AA:BB:CC:DD:EE:FF", "leds": {"count": 65}})
        if self.path.startswith("/json/state"):
            return self.reply({"on": False})
        if self.path.startswith("/api/states/"):
            return self.reply({"state": "on"})
        if self.path.startswith("/api/KEY/lights/1"):
            return self.reply({"state": {"on": True}})
        if self.path.startswith("/JSON?"):
            return self.reply({"Devices": [{"value": 255}]})
        if self.path.startswith("/dev/sps/io/"):
            raw = b'<LL value="1" Code="200"/>'; self.send_response(200)
            self.send_header("Content-Length", str(len(raw))); self.end_headers(); return self.wfile.write(raw)
        if self.path.startswith("/machine/device_power/devices"):
            return self.reply({"result": {"devices": [{"device": "gpio_relay", "type": "gpio"}]}})
        if self.path.startswith("/machine/device_power/device"):
            return self.reply({"result": {"gpio_relay": "on"}})
        self.reply({})
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        if self.path.startswith("/zeroconf/info"): return self.reply({"error": 0, "data": {"switch": "off"}})
        if self.path.startswith("/zeroconf/switch"): state["calls"].append(("POST", self.path, body.decode())); return self.reply({"error": 0})
        if self.path.startswith("/rest/items/"): state["calls"].append(("POST", self.path, body.decode())); return self.reply({})
        if self.path.startswith("/printer/restart"):
            state["restarts"] += 1; return self.reply({"result": "ok"})
        if self.path.startswith("/server/files/upload"):
            import re as _re
            m = _re.search(rb'filename="([^"]+)"\r\nContent-Type: [^\r]*\r\n\r\n(.*)\r\n--', body, _re.S)
            pm = _re.search(rb'name="path"\r\n\r\n([^\r]*)', body)
            folder = pm.group(1).decode() if pm else ""
            state["files"][(folder + "/" if folder else "") + m.group(1).decode()] = m.group(2).decode()
            return self.reply({"result": "ok"})
        state["calls"].append(("POST", self.path, body.decode(), self.headers.get("Authorization")))
        self.reply({"on": True})
    do_PUT = do_POST


import socket, struct

class Broker(threading.Thread):
    """Just enough MQTT 3.1.1: CONNACK, PUBLISH capture, SUBSCRIBE with one retained message."""
    def __init__(self):
        super().__init__(daemon=True); self.s = socket.socket(); self.s.bind(("127.0.0.1", 0)); self.s.listen(5)
        self.port = self.s.getsockname()[1]; self.published = []; self.retained = b"ON"
    def run(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()
    def read(self, c):
        first = c.recv(1)
        if not first: return None, None
        n = 0; mult = 1
        while True:
            b = c.recv(1)[0]; n += (b & 127) * mult; mult *= 128
            if not b & 128: break
        body = b""
        while len(body) < n: body += c.recv(n - len(body))
        return first[0], body
    def serve(self, c):
        try:
            while True:
                first, body = self.read(c)
                if first is None: return
                kind = first >> 4
                if kind == 1: c.sendall(b"\x20\x02\x00\x00")
                elif kind == 3:
                    tl = struct.unpack(">H", body[:2])[0]; self.published.append((body[2:2 + tl].decode(), body[2 + tl:].decode()))
                elif kind == 8:
                    pid = body[:2]; tl = struct.unpack(">H", body[2:4])[0]; topic = body[4:4 + tl]
                    c.sendall(b"\x90\x03" + pid + b"\x00")
                    pl = struct.pack(">H", len(topic)) + topic + self.retained
                    c.sendall(bytes([0x31, len(pl)]) + pl)
                elif kind == 14: return
        except Exception: pass
        finally: c.close()

class Kasa(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True); self.s = socket.socket(); self.s.bind(("127.0.0.1", 0)); self.s.listen(5)
        self.port = self.s.getsockname()[1]; self.relay = 1; self.got = []
    @staticmethod
    def enc(text):
        key = 171; out = bytearray()
        for ch in text.encode(): key ^= ch; out.append(key)
        return bytes(out)
    @staticmethod
    def dec(data):
        key = 171; out = bytearray()
        for ch in data: out.append(key ^ ch); key = ch
        return out.decode()
    def run(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: return
            n = struct.unpack(">I", c.recv(4))[0]; data = b""
            while len(data) < n: data += c.recv(n - len(data))
            msg = json.loads(self.dec(data)); self.got.append(msg)
            if "set_relay_state" in msg["system"]:
                self.relay = msg["system"]["set_relay_state"]["state"]; reply = {"system": {"set_relay_state": {"err_code": 0}}}
            else: reply = {"system": {"get_sysinfo": {"relay_state": self.relay}}}
            out = self.enc(json.dumps(reply)); c.sendall(struct.pack(">I", len(out)) + out); c.close()


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        cls.fp = cls.fake.server_address[1]
        cls.broker = Broker(); cls.broker.start(); cls.kasa = Kasa(); cls.kasa.start()
        cls.tmp = tempfile.mkdtemp()
        cls.port = 18890
        env = dict(os.environ, OC_PM_DATA=cls.tmp + "/data", OC_PM_PORT=str(cls.port), OC_CONFIG_DIR=cls.tmp + "/cfg",
                   OC_TUNNELED_SCRIPT=cls.tmp + "/none.sh", OC_ROOT=cls.tmp,
                   OC_MOONRAKER_URL="http://127.0.0.1:%d" % cls.fp)
        os.makedirs(cls.tmp + "/cfg")
        cls.env = env
        cls.proc = subprocess.Popen([sys.executable, "-I", ROOT + "/app/power_manager.py"], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(50):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/api/config" % cls.port, timeout=1); break
            except Exception: time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate(); cls.proc.wait(5); cls.fake.shutdown()

    def call(self, path, body=None, ctype="application/json", raw=None, origin=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        h = {"Content-Type": ctype} if data is not None else {}
        if origin: h["Origin"] = origin
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=8) as x: return x.status, json.loads(x.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def device(self, **kw):
        d = {"id": "plug", "name": "plug", "enabled": True, "device_type": "tasmota", "protect_off": True,
             "params": {"address": "http://127.0.0.1:%d" % self.fp, "on_url": "http://127.0.0.1:%d/cm?cmnd=Power%%20On" % self.fp,
                        "off_url": "http://127.0.0.1:%d/cm?cmnd=Power%%20Off" % self.fp,
                        "status_url": "http://127.0.0.1:%d/cm?cmnd=Power" % self.fp, "password": "s3cret"}}
        d.update(kw); return d

    def test_01_save_masks_secrets_and_does_not_touch_moonraker(self):
        self.assertEqual(self.call("/api/config", {"devices": [self.device()]})[0], 200)
        _, c = self.call("/api/config")
        self.assertEqual(c["devices"][0]["params"]["password"], "********")
        self.call("/api/config", c)                       # masked value comes back: stored secret kept
        raw = json.load(open(self.tmp + "/data/config.json"))
        self.assertEqual(raw["devices"][0]["params"]["password"], "s3cret")
        self.assertFalse(os.path.exists(self.tmp + "/cfg/moonraker.conf"))
        self.assertEqual(os.listdir(self.tmp + "/cfg"), [])

    def test_02_off_blocked_while_printing_even_with_inline_override(self):
        self.call("/api/config", {"devices": [self.device()]})
        state["print"], state["hot"] = "printing", 200.0
        n = len(state["calls"])
        code, r = self.call("/api/action", {"device_id": "plug", "action": "off", "device": self.device(protect_off=False)})
        self.assertEqual(code, 400); self.assertIn("blocked", r["error"])
        self.assertFalse(any("Power%20Off" in str(c) for c in state["calls"][n:]))

    def test_03_off_allowed_when_idle_and_cool_with_tasmota_auth(self):
        state["print"], state["hot"] = "complete", 30.0
        n = len(state["calls"])
        code, r = self.call("/api/action", {"device_id": "plug", "action": "off"})
        self.assertEqual(code, 200, r)
        sent = [c for c in state["calls"][n:] if "Power%20Off" in str(c)]
        self.assertTrue(sent and "password=s3cret" in sent[0][1])

    def test_04_hot_hotend_blocks_off(self):
        state["print"], state["hot"] = "complete", 120.0
        self.assertEqual(self.call("/api/action", {"device_id": "plug", "action": "off"})[0], 400)

    def test_05_csrf_and_cross_origin_refused(self):
        self.assertEqual(self.call("/api/action", raw=b'{"device_id":"plug","action":"on"}', ctype="text/plain")[0], 403)
        self.assertEqual(self.call("/api/action", {"device_id": "plug", "action": "on"}, origin="http://evil.example")[0], 403)

    def test_06_public_url_refused(self):
        d = self.device(); d["params"]["on_url"] = "http://8.8.8.8/cm?cmnd=Power%20On"
        code, r = self.call("/api/config", {"devices": [d]})
        self.assertEqual(code, 400); self.assertIn("LAN", r["error"])
        code, r = self.call("/api/test", {"device": dict(self.device(), params={"status_url": "http://1.1.1.1/x"})})
        self.assertEqual(code, 400)

    def test_07_wled_body_bytes_fixed(self):
        d = {"id": "led", "name": "led", "enabled": True, "device_type": "wled", "params": {"address": "http://127.0.0.1:%d" % self.fp}}
        self.call("/api/config", {"devices": [self.device(), d]})
        n = len(state["calls"])
        code, r = self.call("/api/action", {"device_id": "led", "action": "on"})
        self.assertEqual(code, 200, r)
        self.assertIn('"on": true', [c for c in state["calls"][n:] if c[0] == "POST"][0][2])

    def test_08_home_assistant_direct(self):
        ha = {"id": "ha", "name": "ha", "enabled": True, "device_type": "homeassistant",
              "params": {"address": "127.0.0.1", "port": self.fp, "device": "printer", "domain": "switch", "token": "tok"}}
        self.call("/api/config", {"devices": [self.device(), ha]})
        code, r = self.call("/api/test", {"device_id": "ha"})
        self.assertEqual((code, r["state"]), (200, "on"))
        state["print"], state["hot"] = "complete", 30.0
        n = len(state["calls"])
        self.assertEqual(self.call("/api/action", {"device_id": "ha", "action": "off"})[0], 200)
        post = [c for c in state["calls"][n:] if c[0] == "POST"][0]
        self.assertIn("turn_off", post[1]); self.assertEqual(post[3], "Bearer tok"); self.assertIn("switch.printer", post[2])

    def test_09_unsupported_protocol_clear_error(self):
        d = self.device(id="x", name="x", device_type="gpio")
        self.call("/api/config", {"devices": [self.device(), d]})
        code, r = self.call("/api/test", {"device_id": "x"})
        self.assertEqual(code, 400); self.assertIn("not supported", r["error"])

    def extra(self, typ, **params):
        return {"id": typ, "name": typ, "enabled": True, "device_type": typ, "params": params}

    def test_12_mqtt(self):
        d = self.extra("mqtt", broker="127.0.0.1", port=self.broker.port, command_topic="cmnd/plug/POWER", state_topic="stat/plug/POWER")
        self.call("/api/config", {"devices": [self.device(), d]})
        self.assertEqual(self.call("/api/test", {"device_id": "mqtt"})[1]["state"], "on")
        state["print"], state["hot"] = "complete", 30.0
        self.assertEqual(self.call("/api/action", {"device_id": "mqtt", "action": "off"})[0], 200)
        time.sleep(0.3); self.assertIn(("cmnd/plug/POWER", "OFF"), self.broker.published)
        self.broker.retained = b'{"state":"OFF"}'
        self.assertEqual(self.call("/api/test", {"device_id": "mqtt"})[1]["state"], "off")

    def test_13_kasa(self):
        d = self.extra("tplink_smartplug", address="127.0.0.1", port=self.kasa.port)
        self.call("/api/config", {"devices": [self.device(), d]})
        state["print"], state["hot"] = "complete", 30.0
        self.assertEqual(self.call("/api/test", {"device_id": "tplink_smartplug"})[1]["state"], "on")
        self.assertEqual(self.call("/api/action", {"device_id": "tplink_smartplug", "action": "off"})[0], 200)
        self.assertEqual(self.kasa.relay, 0)
        self.assertEqual(self.call("/api/test", {"device_id": "tplink_smartplug"})[1]["state"], "off")

    def test_14_hue_homeseer_loxone(self):
        base = "127.0.0.1:%d" % self.fp
        ds = [self.extra("hue", address=base, api_key="KEY", device_id="1"),
              self.extra("homeseer", address=base, device="55"),
              self.extra("loxonev1", address=base, user="u", password="p", output_id="relay1")]
        self.call("/api/config", {"devices": [self.device()] + ds})
        for typ in ("hue", "homeseer", "loxonev1"):
            code, r = self.call("/api/test", {"device_id": typ}); self.assertEqual((code, r.get("state")), (200, "on"), (typ, r))
        state["print"], state["hot"] = "complete", 30.0
        n = len(state["calls"])
        for typ in ("hue", "homeseer", "loxonev1"):
            self.assertEqual(self.call("/api/action", {"device_id": typ, "action": "off"})[0], 200, typ)
        sent = str(state["calls"][n:])
        self.assertIn('"on": false', sent); self.assertIn("label=Off", sent); self.assertIn("/dev/sps/io/relay1/Off", sent)

    def test_15_klipper_and_existing_moonraker_device_through_api(self):
        ds = [self.extra("klipper_device", object_name="output_pin printer_relay"),
              self.extra("moonraker_device", device_name="gpio_relay")]
        self.call("/api/config", {"devices": [self.device()] + ds})
        state["print"], state["hot"] = "complete", 30.0
        n = len(state["calls"])
        self.assertEqual(self.call("/api/action", {"device_id": "klipper_device", "action": "off"})[0], 200)
        self.assertEqual(self.call("/api/action", {"device_id": "moonraker_device", "action": "off"})[0], 200)
        sent = str(state["calls"][n:])
        self.assertIn("SET_PIN PIN=printer_relay VALUE=0", sent); self.assertIn("action=off", sent)
        self.assertEqual(self.call("/api/test", {"device_id": "moonraker_device"})[1]["state"], "on")
        self.assertEqual(self.call("/api/discover", {"device": ds[1]})[1]["devices"][0]["params"]["device_name"], "gpio_relay")
        bad = self.extra("klipper_device", object_name="output_pin x\nM112")
        self.assertEqual(self.call("/api/test", {"device": bad})[0], 400)

    def test_17_macros_listed_and_run_from_klipper(self):
        code, r = self.call("/api/macros")
        self.assertEqual((code, r["macros"]), (200, ["PRINTER_OFF", "PRINTER_ON"]))
        d = self.extra("klipper_macro", on_macro="PRINTER_ON", off_macro="PRINTER_OFF")
        self.call("/api/config", {"devices": [self.device(), d]})
        state["print"], state["hot"] = "complete", 30.0
        n = len(state["calls"])
        self.assertEqual(self.call("/api/action", {"device_id": "klipper_macro", "action": "off"})[0], 200)
        self.assertIn('"script": "PRINTER_OFF"', str(state["calls"][n:]))
        self.assertEqual(self.call("/api/test", {"device_id": "klipper_macro"})[1]["state"], "unknown")
        # only macros Klipper really has can be run: no arbitrary G-code
        bad = self.extra("klipper_macro", on_macro="M112", off_macro="PRINTER_OFF\nM112")
        self.call("/api/config", {"devices": [self.device(), bad]})
        n = len(state["calls"])
        self.assertEqual(self.call("/api/action", {"device_id": "klipper_macro", "action": "on"})[0], 400)
        self.assertFalse(any("M112" in str(c) for c in state["calls"][n:] if c[0] == "POST"))
        self.assertEqual(self.call("/api/discover", {"device": self.extra("klipper_device")})[1]["devices"][0]["params"]["object_name"], "output_pin printer_relay")

    def test_21_wled_discovery(self):
        d = self.extra("wled", address="127.0.0.1:%d" % self.fp)
        code, result = self.call("/api/discover", {"device": d})
        self.assertEqual(code, 200, result)
        self.assertEqual(result["protocol"], "wled")
        self.assertEqual(len(result["devices"]), 1)
        self.assertIn("Test WLED", result["devices"][0]["label"])
        self.assertEqual(result["devices"][0]["params"]["status_url"], "http://127.0.0.1:%d/json/state" % self.fp)

    def test_16_nothing_written_to_moonraker_config(self):
        files = set(os.listdir(self.tmp + "/cfg"))          # only what test_10 created itself
        self.assertLessEqual(files, {"moonraker.conf", "moonraker.conf.ocpm.bak"})
        self.assertNotIn("[power", open(self.tmp + "/cfg/moonraker.conf").read())

    def test_10_remove_config_only_cleans_legacy_block(self):
        conf = self.tmp + "/cfg/moonraker.conf"
        open(conf, "w").write("[server]\nport: 7125\n\n# OPENCREATOR_POWER_MANAGER_BEGIN\n[power x]\ntype: gpio\n# OPENCREATOR_POWER_MANAGER_END\n[other]\n")
        out = subprocess.run([sys.executable, "-I", ROOT + "/app/power_manager.py", "--remove-config"], env=self.env,
                             stdout=subprocess.PIPE, universal_newlines=True, timeout=20).stdout
        self.assertIn("does not add anything to Moonraker", out)
        text = open(conf).read()
        self.assertNotIn("[power x]", text); self.assertIn("[server]", text); self.assertIn("[other]", text)
        subprocess.run([sys.executable, "-I", ROOT + "/app/power_manager.py", "--remove-config"], env=self.env, stdout=subprocess.PIPE, timeout=20)
        self.assertEqual(open(conf).read(), text)         # idempotent

    def test_11_auto_off_after_print_and_cooldown(self):
        d = self.device(automation_mode="off_after_print", print_finished_action="off", print_finished_delay_seconds=0,
                        print_finished_hotend_threshold=50, hotend_threshold=50)
        self.call("/api/config", {"devices": [d]})
        state["print"], state["hot"] = "printing", 200.0
        time.sleep(6)
        state["print"], state["hot"] = "complete", 200.0           # still hot: no OFF
        n = len(state["calls"]); time.sleep(6)
        self.assertFalse(any("Power%20Off" in str(c) for c in state["calls"][n:]))
        state["hot"] = 40.0                                         # cooled: OFF
        for _ in range(8):
            time.sleep(2)
            if any("Power%20Off" in str(c) for c in state["calls"][n:]): break
        self.assertTrue(any("Power%20Off" in str(c) for c in state["calls"][n:]))

    def test_18_macro_trigger_inserts_and_removes_marker(self):
        d = self.device(); self.call("/api/config", {"devices": [d]})
        st, r = self.call("/api/triggers", {"triggers": [{"id": "tm1", "kind": "macro", "macro": "pippo", "position": "start",
                                                         "device_id": "plug", "action": "on", "enabled": True}]})
        self.assertEqual(st, 200)
        for _ in range(30):
            if "OCPM:plug:ON" in state["files"]["printer.cfg"]: break
            time.sleep(0.5)
        cfgtxt = state["files"]["printer.cfg"]
        self.assertIn('gcode:\n    {action_respond_info("OCPM:plug:ON")}\n    G28', cfgtxt)
        self.assertEqual(cfgtxt.count("OCPM:"), 1)                      # only Pippo, not Other
        self.assertIn("printer.cfg.ocpm.bak", state["files"])
        self.assertGreaterEqual(state["restarts"], 1)
        n = len(state["calls"])                                         # macro "called": console shows the tag
        state["store"] = [{"message": "// OCPM:plug:ON", "time": 1.5, "type": "response"}]
        time.sleep(1); state["store"].append({"message": "// OCPM:plug:ON", "time": 9.0, "type": "response"})
        for _ in range(10):
            time.sleep(1)
            if any("Power%20On" in str(c) for c in state["calls"][n:]): break
        self.assertTrue(any("Power%20On" in str(c) for c in state["calls"][n:]))
        st, r = self.call("/api/delete", {"device_id": "plug"})                # deleting the device cleans the macro
        for _ in range(30):
            if "OCPM:" not in state["files"]["printer.cfg"]: break
            time.sleep(0.5)
        self.assertEqual(state["files"]["printer.cfg"], MACRO_CFG)
        self.assertEqual(self.call("/api/triggers")[1]["triggers"], [])

    def test_19_trigger_validation(self):
        d = self.device(); self.call("/api/config", {"devices": [d]})
        for bad in ({"kind": "macro", "macro": "bad name; rm", "device_id": "plug"},
                    {"kind": "macro", "macro": "Pippo", "device_id": "nope"},
                    {"kind": "event", "event": "boom", "device_id": "plug"}):
            self.assertEqual(self.call("/api/triggers", {"triggers": [bad]})[0], 400)
        self.assertEqual(self.call("/api/triggers", raw=b"{}", ctype="text/plain")[0], 403)

    def test_20_new_protocols(self):
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); udp.bind(("127.0.0.1", 0)); udp.settimeout(5)
        base = "127.0.0.1:%d" % self.fp
        devs = [self.device(),
                self.extra("zigbee2mqtt", broker="127.0.0.1", port=self.broker.port, friendly_name="plug1"),
                self.extra("openhab", address=base, item="Plug_1"),
                self.extra("domoticz", address=base, idx="12"),
                self.extra("iobroker", address=base, object_id="sonoff.0.plug.POWER"),
                self.extra("sonoff_diy", address="127.0.0.1", port=self.fp),
                self.extra("wol", mac="AA:BB:CC:DD:EE:FF", broadcast="127.0.0.1", port=udp.getsockname()[1]),
                self.extra("shutdown_host", target="address", address="127.0.0.1")]
        self.call("/api/config", {"devices": devs})
        state["print"], state["hot"] = "complete", 30.0
        self.broker.retained = b'{"state":"ON"}'
        self.assertEqual(self.call("/api/test", {"device_id": "zigbee2mqtt"})[1]["state"], "on")
        self.assertEqual(self.call("/api/action", {"device_id": "zigbee2mqtt", "action": "off"})[0], 200)
        time.sleep(0.3); self.assertIn(("zigbee2mqtt/plug1/set", '{"state": "OFF"}'), self.broker.published)
        for t in ("openhab", "domoticz", "iobroker"):
            self.assertEqual(self.call("/api/test", {"device_id": t})[1]["state"], "on", t)
            self.assertEqual(self.call("/api/action", {"device_id": t, "action": "off"})[0], 200, t)
        self.assertTrue(any(c[0] == "POST" and c[1] == "/rest/items/Plug_1" and c[2] == "OFF" for c in state["calls"]))
        self.assertEqual(self.call("/api/test", {"device_id": "sonoff_diy"})[1]["state"], "off")
        self.assertEqual(self.call("/api/action", {"device_id": "sonoff_diy", "action": "on"})[0], 200)
        self.assertTrue(any(len(c) > 2 and c[1] == "/zeroconf/switch" and '"switch": "on"' in c[2] for c in state["calls"]))
        self.assertEqual(self.call("/api/action", {"device_id": "wol", "action": "on"})[0], 200)
        pkt = udp.recvfrom(200)[0]; self.assertEqual(pkt, b"\xff" * 6 + bytes.fromhex("AABBCCDDEEFF") * 16)
        self.assertEqual(self.call("/api/action", {"device_id": "wol", "action": "off"})[0], 400)
        self.assertEqual(self.call("/api/action", {"device_id": "shutdown_host", "action": "off"})[0], 400)   # never this printer
        self.assertEqual(self.call("/api/action", {"device_id": "shutdown_host", "action": "on"})[0], 400)


if __name__ == "__main__":
    unittest.main(verbosity=1)
