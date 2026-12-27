#!/usr/bin/env python3
"""Zuverlaessigkeits-Tests: Ack (write/reply + Report-Abgleich), Retry-Schutz, messageId-Eindeutigkeit,
Subscribe-Topics, Config ohne Laufzeitfelder, Suite-Download, Report-Schnappschuss."""
import importlib.util, io, json, os, shutil, sys, tempfile, threading, time, types, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("addon_r", os.path.join(HERE, "..", "addon.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.LOG_FILE = os.path.join(tempfile.gettempdir(), "addon_reliability_test.log")

ok = True
def check(name, cond, info=""):
    global ok
    print(("OK   " if cond else "FAIL ") + name + ((" - " + str(info)) if info else ""))
    if not cond:
        ok = False


class FakePub:
    def wait_for_publish(self, t=0): return True

class FakeClient:
    def __init__(self): self.pub = []; self.subs = []
    def publish(self, topic, payload, qos=0, retain=False):
        self.pub.append((topic, json.loads(payload) if payload else None, qos)); return FakePub()
    def subscribe(self, t, q=0): self.subs.append(t)


def fresh(devs):
    m.CONFIG = {"devices": devs, "broker": {"host": "h", "port": 1883}, "zendure": {}}
    m.STATE.clear(); m.PENDING.clear()
    c = FakeClient(); m.MQTT_CLIENT = c; m.MQTT_CONNECTED = True
    return c

def msg(topic, payload):
    return types.SimpleNamespace(topic=topic, payload=json.dumps(payload).encode())

D = lambda **kw: dict({"name": "sf", "prodkey": "p1", "deviceId": "D1", "dryRun": False}, **kw)

# ---- 1. properties/write/reply bestaetigt den Befehl und markiert das Geraet als quittierend ----
d = D(); c = fresh([d])
okp, _ = m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 300}})
mid = d["_ctlMsgId"]
m.on_mqtt_message(None, None, msg("iot/p1/D1/properties/write/reply", {"messageId": str(mid), "success": True}))
check("write/reply bestaetigt (messageId als str)", m.PENDING[mid]["acked"] and d.get("_ackSeen"), m.PENDING.get(mid))

# ---- 2. Report-Abgleich bestaetigt, wenn das Geraet keine write/reply schickt ----
d = D(); c = fresh([d])
m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 300, "acMode": 1}})
mid = d["_ctlMsgId"]
m.on_mqtt_message(None, None, msg("iot/p1/D1/properties/report", {"properties": {"inputLimit": 100}}))
check("Report mit anderem Wert bestaetigt NICHT", not m.PENDING[mid]["acked"])
m.on_mqtt_message(None, None, msg("iot/p1/D1/properties/report", {"properties": {"inputLimit": 300, "acMode": 1}}))
check("Report spiegelt Sollwert -> bestaetigt", m.PENDING[mid]["acked"] and d.get("_ackSeen"), m.PENDING[mid])

# ---- 3. Retry-Schutz ----
def aged(d, tail="properties/write"):
    m._publish_cmd(d, tail, {"properties": {"inputLimit": 50}} if "write" in tail else {"function": "x"})
    mid = d["_ctlMsgId"]
    m.PENDING[mid]["ts"] -= 60; m.PENDING[mid]["puback"] = True
    return mid
d = D(); fresh([d]); mid = aged(d)
check("kein Retry bei Geraet ohne Ack-Nachweis (kein doppelter Flash-Write)", m._ack_collect(time.time()) == [])
d = D(_ackSeen=True); fresh([d]); mid = aged(d)
r = m._ack_collect(time.time())
check("Retry bei quittierendem Geraet ohne Ack", [x[0] for x in r] == [mid], r)
d = D(_ackSeen=True); fresh([d]); old = aged(d)
m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 999}})     # neuer Sollwert
check("kein Retry eines ueberholten Sollwerts", all(x[0] != old for x in m._ack_collect(time.time())))
d = D(_ackSeen=True); fresh([d]); old = aged(d)
m._request_getAll(d)                                                              # getAll darf Retry nicht verhindern
check("getAll-Poll verdraengt den Retry nicht", [x[0] for x in m._ack_collect(time.time())] == [old])

# ---- 4. messageId-Eindeutigkeit unter Threads ----
d = D(); fresh([d]); ids = []; lk = threading.Lock()
def work():
    for _ in range(150):
        dd = D(); m._publish_cmd(dd, "properties/read", {"properties": ["getAll"]})
        with lk: ids.append(dd["_lastMsgId"])
ts = [threading.Thread(target=work) for _ in range(8)]
[t.start() for t in ts]; [t.join() for t in ts]
check("messageIds eindeutig (8 Threads x 150)", len(ids) == len(set(ids)) == 1200, (len(ids), len(set(ids))))

m._ensure_getall_poll = lambda: None; m._ensure_ack_watchdog = lambda: None   # keine Hintergrund-Threads im Test

# ---- 5. Subscribe nur auf Geraete-Topics, ohne Geraete Wildcard ----
c = fresh([D(), D(name="b", prodkey="p2", deviceId="D2")])
m.on_mqtt_connect(c, None, {}, 0)
check("Subscribe je Geraet (iot/ und /)", sorted(c.subs) == sorted(["iot/p1/D1/#", "/p1/D1/#", "iot/p2/D2/#", "/p2/D2/#"]), c.subs)
c = fresh([]); m.on_mqtt_connect(c, None, {}, 0)
check("ohne Geraete Wildcard", c.subs == ["#"], c.subs)

# ---- 6. Laufzeitfelder landen nicht in addon_config.json ----
tmp = tempfile.mkdtemp(); orig = m.CONFIG_FILE; m.CONFIG_FILE = os.path.join(tmp, "addon_config.json")
try:
    fresh([D(_ackSeen=True, _hemsUp=True, _ace_il=300, _lastMsgId=5, label="x")])
    m.save_config()
    saved = json.load(open(m.CONFIG_FILE))["devices"][0]
    check("save_config ohne _-Felder", not any(k.startswith("_") for k in saved) and saved.get("label") == "x", saved)
    json.dump({"devices": [{"name": "a", "_hemsUp": True, "prodkey": "p"}]}, open(m.CONFIG_FILE, "w"))
    m.load_config()
    check("load_config verwirft alte _-Felder", "_hemsUp" not in m.CONFIG["devices"][0], m.CONFIG["devices"][0])
finally:
    m.CONFIG_FILE = orig; shutil.rmtree(tmp, ignore_errors=True)

# ---- 7. Suite-Artefakt: suite.zip darf nicht im Ziel landen ----
class R:
    def __init__(self, b): self.b = b
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self, *a): return self.b
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("zendash_watch_API_ZenSDK/x.py", "#"); z.writestr("Controller/main.js", "//"); z.writestr("suite.json", "{}")
tgt = tempfile.mkdtemp(); o = (m.urlopen, m.latest_release_tag, m.suite_check)
m.urlopen = lambda url, timeout=0: R(buf.getvalue()); m.latest_release_tag = lambda r="": "11.41"
m.suite_check = lambda: {"installed": False}; os.environ["ZENDURE_SUITE_DIR"] = os.path.join(tgt, "zendure")
try:
    okf, info = m.suite_fetch()
    files = set(os.listdir(os.path.join(tgt, "zendure")))
    check("suite_fetch kopiert Suite ohne suite.zip", okf and "suite.zip" not in files and "Controller" in files, (okf, info, files))
finally:
    m.urlopen, m.latest_release_tag, m.suite_check = o; os.environ.pop("ZENDURE_SUITE_DIR", None); shutil.rmtree(tgt, ignore_errors=True)

# ---- 8. Report ist ein Schnappschuss (kein Zugriff auf den Live-State) ----
d = D(); fresh([d])
m.STATE["sf"] = {"sn": "S", "props": {"electricLevel": 50, "acMode": 2, "socLimit": 0}, "packData": [{"sn": "P", "minVol": 3000}], "ts": __import__("time").time()}
got = []
h = m.FacadeHandler.__new__(m.FacadeHandler); h.path = "/sf/properties/report"
h._send = lambda code, obj: got.append((code, obj))
m.FacadeHandler.do_GET(h)
code, obj = got[0]
check("Report 200", code == 200, got)
check("Report-Properties sind eine Kopie", obj["properties"] is not m.STATE["sf"]["props"]
      and obj["packData"][0] is not m.STATE["sf"]["packData"][0])

# ---- 9. Geraete ohne Akku (reine Wechselrichter) duerfen nicht "offline" sein ----
def report(d, props, **st_extra):
    fresh([d])
    st = {"sn": "S", "props": dict(props), "packData": [], "ts": __import__("time").time()}
    st.update(st_extra); m.STATE[d["name"]] = st
    got = []
    h = m.FacadeHandler.__new__(m.FacadeHandler); h.path = "/%s/properties/report" % d["name"]
    h._send = lambda code, obj: got.append((code, obj))
    m.FacadeHandler.do_GET(h)
    return got[0]
inv = {"outputHomePower": 300, "solarInputPower": 350}
code, _ = report(D(), inv, first_ts=time.time())
check("frisches Geraet ohne electricLevel: noch 503 (Erkennung laeuft)", code == 503, code)
code, obj = report(D(), inv, first_ts=time.time() - 200)
check("ohne electricLevel seit >130 s: 200 mit electricLevel 100 / socLimit 1 / acMode 2",
      code == 200 and obj["properties"]["electricLevel"] == 100 and obj["properties"]["socLimit"] == 1
      and obj["properties"]["acMode"] == 2 and obj["properties"]["outputHomePower"] == 300, (code, obj))
code, obj = report(D(battery=False), inv)
check("battery=false in der Config: sofort 200", code == 200 and obj["properties"]["electricLevel"] == 100, (code, obj))
code, obj = report(D(kind="inverter"), inv)
check("kind=inverter: sofort 200", code == 200, code)
code, obj = report(D(), dict(inv, packNum=0))
check("packNum=0 im Report: sofort 200", code == 200, code)
code, _ = report(D(battery=True), inv, first_ts=time.time() - 999)
check("battery=true erzwingt strengen Check (503)", code == 503, code)
code, _ = report(D(), {"electricLevel": 40, "acMode": 2}, first_ts=time.time() - 999, level_seen=True)
check("Akku-Geraet mit electricLevel aber ohne socLimit bleibt streng (503)", code == 503, code)
code, obj = report(D(), {"electricLevel": 40, "acMode": 1, "socLimit": 0}, first_ts=time.time() - 999, level_seen=True)
check("Akku-Geraet unveraendert: echte Werte, nichts ueberschrieben", code == 200 and obj["properties"]["electricLevel"] == 40
      and obj["properties"]["socLimit"] == 0 and obj["properties"]["acMode"] == 1, (code, obj))

print("\nERGEBNIS:", "OK" if ok else "FAIL")
sys.exit(0 if ok else 1)
