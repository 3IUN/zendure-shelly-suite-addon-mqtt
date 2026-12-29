#!/usr/bin/env python3
"""Unit-Tests: Uebersetzung (V2-Befehle), Teil-Writes, dryRun-autoModel, broker_conf, Ports, Limits."""
import importlib.util, io, json, os, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("addon_u", os.path.join(HERE, "..", "addon.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

ok = True
def check(name, cond, info=""):
    global ok
    print(("OK   " if cond else "FAIL ") + name + ((" — " + str(info)) if info else ""))
    if not cond: ok = False

m.CONFIG = {"devices": [], "bridge_port": 8090, "broker": {}, "zendure": {}}
m.STATE.clear()

# ---------- _power_watts ----------
d = {"name": "h", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D"}
m.STATE["h"] = {"sn": "S", "props": {}, "ts": 0}
check("watts acMode2/output", m._power_watts(d, {"acMode": 2, "outputLimit": 250}) == 250)
check("watts acMode1/input", m._power_watts(d, {"acMode": 1, "inputLimit": 300}) == -300)
check("watts nur outputLimit", m._power_watts(d, {"outputLimit": 120}) == 120)
check("watts nur inputLimit", m._power_watts(d, {"inputLimit": 80}) == -80)

# ---------- Uebersetzung: capture helper ----------
sent = []
m._publish_cmd = lambda dd, tail, cmd: (sent.append((tail, cmd)), (True, "t"))[1]
def cmd(dd, watts):
    sent.clear(); m.mqtt_send_power(dd, watts); return sent[-1] if sent else (None, None)

# Hyper (V2: deviceAutomation)
h = {"name": "h", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D", "sn": "S"}
t, c = cmd(h, -500)
a = c["arguments"][0]
check("hyper charge program 1", a["autoModelProgram"] == 1 and a["autoModelValue"]["chargingPower"] == 500 and a["autoModel"] == 8, a)
t, c = cmd(h, 300)
a = c["arguments"][0]
check("hyper discharge program 2", a["autoModelProgram"] == 2 and a["autoModelValue"]["outPower"] == 300 and a["autoModel"] == 8, a)
t, c = cmd(h, 0)
a = c["arguments"][0]
check("hyper off autoModel 0", a["autoModel"] == 0 and a["autoModelProgram"] == 0, a)

# Hyper legacy hemsEP (hyper_proto)
h2 = dict(h, hyper_proto="hemsep")
t, c = cmd(h2, -500)
check("hyper hemsEP chargeMode", c.get("function") == "hemsEP" and c["arguments"].get("chargeMode") == 3, c)

# AIO 2400: kein AC-Laden
aio = {"name": "a", "dryRun": False, "prodkey": "ywf7hv", "deviceId": "A"}
t, c = cmd(aio, -500)
a = c["arguments"][0]
check("aio keine AC-Ladung -> off", a["autoModel"] == 0, a)
t, c = cmd(aio, 400)
a = c["arguments"][0]
check("aio entladen program 2", a["autoModelProgram"] == 2 and a["autoModelValue"]["outPower"] == 400, a)

# ACE 1500: paired vs standalone
ace = {"name": "z", "dryRun": False, "prodkey": "8bm93h", "deviceId": "Z"}
m.STATE["z"] = {"sn": "SZ", "props": {"bindSn": "HUBBER"}, "ts": 0}
t, c = cmd(ace, -300)
check("ace paired -> deviceAutomation", c.get("function") == "deviceAutomation" and c["arguments"][0]["autoModelValue"]["chargingPower"] == 300, c)
m.STATE["z"] = {"sn": "SZ", "props": {"bindSn": "-1"}, "ts": 0}
t, c = cmd(ace, -320)   # standalone: 320 -> 300 (50er-Schritte)
check("ace standalone -> inputLimit 300", c.get("properties", {}).get("inputLimit") == 300 or sent[0][1].get("properties", {}).get("inputLimit") == 300, sent)
ace["_ace_t"] = float(ace.get("_ace_t", 0)) - 40   # 30-s-Throttle abgelaufen
t, c = cmd(ace, 500)
check("ace standalone entladen -> inputLimit 0", any(s[1].get("properties", {}).get("inputLimit") == 0 for s in sent), sent)

# ACE 30-s throttle queues the latest target instead of reporting a dropped
# command as applied. Fire the timer deterministically without waiting.
class FakeTimer:
    def __init__(self, delay, fn, args=()):
        self.delay, self.fn, self.args = delay, fn, args
        self.cancelled = False
    def start(self):
        timers.append(self)
    def cancel(self):
        self.cancelled = True
    def fire(self):
        if not self.cancelled:
            self.fn(*self.args)

timers = []
real_timer, real_time = m.threading.Timer, m.time.time
fake_now = [1000]
try:
    m.threading.Timer = FakeTimer
    m.time.time = lambda: fake_now[0]
    ace["_ace_il"], ace["_ace_t"] = 100, 990
    m.CONFIG["devices"] = [ace]
    sent.clear()
    result = m.mqtt_send_power(ace, -320)
    m.mqtt_send_power(ace, -470)
    check("ace throttle is not reported as applied", result == (False, "queued until ACE write interval expires")
          and len(timers) == 1)
    fake_now[0] = 1020
    timers[0].fire()
    check("ace throttle sends newest queued target", ace.get("_ace_il") == 450 and
          any(x[1].get("properties", {}).get("inputLimit") == 450 for x in sent), sent)

    class FakeRequest:
        def __init__(self):
            self.path = "/z/properties/write"
            raw = b'{"properties":{"inputLimit":500}}'
            self.headers = {"Content-Length": str(len(raw))}
            self.rfile = io.BytesIO(raw)
            self.wfile = io.BytesIO()
            self.status = None
        def send_response(self, code):
            self.status = code
        def send_header(self, *_):
            pass
        def end_headers(self):
            pass

    request = FakeRequest()
    request._send = lambda code, _: setattr(request, "status", code)
    m.CONFIG["devices"] = [dict(ace, name="z")]
    orig_write = m.mqtt_publish_write
    m.mqtt_publish_write = lambda *_: (False, "queued until ACE write interval expires")
    try:
        m.FacadeHandler.do_POST(request)
    finally:
        m.mqtt_publish_write = orig_write
    check("ACE rate limit -> 200 + success:false (nie 429/5xx)", request.status == 200, request.status)

    # Echter Write-Fehler -> 502 (wird nicht mehr als 200 verschluckt, Surfer #8)
    class FakeFailReq:
        path = "z/properties/write"
        headers = {"Content-Length": "28"}
        rfile = io.BytesIO(b'{"properties":{"acMode":1}}')
        status = None
        def send_response(self, code):
            self.status = code
        def send_header(self, *_):
            pass
        def end_headers(self):
            pass
    req_fail = FakeFailReq()
    req_fail._send = lambda code, _: setattr(req_fail, "status", code)
    m.CONFIG["devices"] = [dict(ace, name="z", dryRun=False)]
    orig_write2 = m.mqtt_publish_write
    m.mqtt_publish_write = lambda *_: (False, "MQTT nicht verbunden")
    try:
        m.FacadeHandler.do_POST(req_fail)
        check("Write-Fehler -> 502 (nicht mehr 200)", req_fail.status == 502, req_fail.status)
    finally:
        m.mqtt_publish_write = orig_write2

    class FakeUIRequest:
        path = "api/finish"
        headers = {"Content-Length": "2"}
        rfile = io.BytesIO(b"{}")
        status = None
        def _authed(self):
            return True
        def _json(self, code, _):
            self.status = code

    m.CONFIG["devices"] = []
    ui_request = FakeUIRequest()
    m.UIHandler.do_POST(ui_request)
    check("finish rejects empty device configuration", ui_request.status == 400, ui_request.status)
finally:
    m._ace_cancel_pending()
    m.threading.Timer, m.time.time = real_timer, real_time

# Hub: Zahl
hub = {"name": "b", "dryRun": False, "prodkey": "a8yh63", "deviceId": "B"}
t, c = cmd(hub, 600)
a = c["arguments"][0]
check("hub autoModelValue Zahl", a["autoModelValue"] == 600 and a["autoModelProgram"] == 2, a)
t, c = cmd(hub, -300)
check("hub laden ohne ACE -> off", c["arguments"][0]["autoModel"] == 0, c)

# SolarFlow Standard: props durchreichen (smartMode!)
sf = {"name": "s", "dryRun": False, "prodkey": "nVyeqM", "deviceId": "S"}
sent.clear()
m.mqtt_publish_write(sf, {"acMode": 1, "outputLimit": 0, "inputLimit": 0, "smartMode": 1})
p = sent[-1][1]["properties"]
check("solarflow passthrough smartMode/acMode1", p.get("smartMode") == 1 and p.get("acMode") == 1, p)

# ---------- hemsState erst nach Erfolg (hemsep) ----------
calls = []
m._publish_cmd = lambda dd, tail, cmd_, **kw: (calls.append((tail, cmd_)), (False, "x"))[1]
d2 = {"name": "h2", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D", "hyper_proto": "hemsep"}
m.mqtt_send_power(d2, 100)
check("hemsUp bleibt False bei Fehler", not d2.get("_hemsUp"))
m._publish_cmd = lambda dd, tail, cmd_, **kw: (calls.append((tail, cmd_)), (True, "t"))[1]
d3 = {"name": "h3", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D", "hyper_proto": "hemsep"}
m.mqtt_send_power(d3, 100)
check("hemsUp True nach Erfolg", bool(d3.get("_hemsUp")))

# ---------- dryRun: autoModel-Reset wird nicht gesendet ----------
sent2 = []
m._publish_cmd = lambda dd, tail, cmd_, **kw: (sent2.append((tail, cmd_)), (True, "t"))[1]
m.CONFIG["devices"] = [{"name": "h", "dryRun": True, "prodkey": "gDa3tb", "deviceId": "D"}]
msg = types.SimpleNamespace(topic="/gDa3tb/D/properties/report",
                            payload=json.dumps({"sn": "S", "properties": {"autoModel": 8}}).encode())
m.on_mqtt_message(None, None, msg)
check("dryRun: kein autoModel-Reset gesendet", len(sent2) == 0, sent2)
d4 = m.CONFIG["devices"][0]; d4["dryRun"] = False; d4.pop("_autoModelAt", None)
m.on_mqtt_message(None, None, msg)
check("scharf: autoModel-Reset gesendet", any("autoModel" in str(c) for _, c in sent2), sent2)

# ---------- aktiver getAll-Poll: properties/read mit getAll (wie zendure_ha) ----------
ga = []
orig_pub_cmd = m._publish_cmd
m._publish_cmd = lambda dd, tail, cmd_, **kw: (ga.append((tail, cmd_)), (True, "t"))[1]
dg = {"name": "hg", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D"}
try:
    m._request_getAll(dg)
    check("getAll -> properties/read", len(ga) == 1 and ga[0][0] == "properties/read", ga)
    check("getAll Payload hat properties-getAll", ga and ga[0][1].get("properties") == ["getAll"], ga[0][1] if ga else None)
finally:
    m._publish_cmd = orig_pub_cmd

# ---------- broker_setup ohne Geraete ----------
m.CONFIG["devices"] = []
m.CONFIG["broker"] = {"host": "", "port": 0, "user": "u", "password": "p", "configured": False}
m.run_cmd = lambda cmd, timeout=0, cwd=None: (0, "ok")
m.priv_cmd = lambda args: list(args)
m.mqtt_start = lambda: None
okb, msg = m.broker_setup(1883)
conf = open(os.path.join(tempfile.gettempdir(), "zendure-addon.conf")).read()
check("broker_setup ohne Geraete ok", okb, msg)
check("conf ohne password_file", "password_file" not in conf)

# ---------- controller_entries: RUNTIME-Port + Modell-Limits ----------
m.CONFIG["devices"] = [{"name": "x", "label": "X", "prodkey": "nVyeqM"},
                       {"name": "y", "label": "Y", "prodkey": "gDa3tb"},
                       {"name": "z", "label": "Z", "prodkey": "unbekannt"}]
m.RUNTIME["bridge_port"] = 9999
ent = m.controller_entries()
by = {e["ip"].split("/")[-1]: e for e in ent}
check("controller_entries RUNTIME-Port", ent[0]["ip"] == "127.0.0.1:9999/x", ent[0]["ip"])
check("limits SF800Pro2 800/1000", (by["x"]["maxOutput"], by["x"]["maxInputPower"]) == (800, 1000), by["x"])
check("limits Hyper 1200/1200", (by["y"]["maxOutput"], by["y"]["maxInputPower"]) == (1200, 1200), by["y"])
check("limits unbekannt 1200/1200", (by["z"]["maxOutput"], by["z"]["maxInputPower"]) == (1200, 1200), by["z"])
m.RUNTIME["bridge_port"] = 8090

# ---------- load_config toleriert BOM ----------
tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
tmp.write(b'\xef\xbb\xbf{"ui": {"password": "xx"}, "setup_done": true}')
tmp.close()
orig_cf = m.CONFIG_FILE
m.CONFIG_FILE = tmp.name
try: m.load_config()
except Exception as e: pass
check("load_config mit BOM", m.CONFIG.get("ui", {}).get("password") == "xx" and m.CONFIG.get("setup_done") is True, m.CONFIG.get("ui"))
m.CONFIG_FILE = orig_cf
os.unlink(tmp.name)

# ---------- save_config protects secrets on Unix ----------
if not m.IS_WIN:
    tmpdir = tempfile.mkdtemp()
    orig_cf = m.CONFIG_FILE
    m.CONFIG_FILE = os.path.join(tmpdir, "addon_config.json")
    try:
        m.save_config()
        import stat
        check("save_config mode 0600", stat.S_IMODE(os.stat(m.CONFIG_FILE).st_mode) == 0o600)
    finally:
        m.CONFIG_FILE = orig_cf
        os.unlink(os.path.join(tmpdir, "addon_config.json"))
        os.rmdir(tmpdir)

# ---------- update_addon: holt Release-Tag-ZIP (nie main), ersetzt Dateien, behaelt config ----------
import zipfile, shutil, time
_upd_tmp = tempfile.mkdtemp(prefix="addon-upd-test-")
_orig_app, _orig_run, _orig_url, _orig_tag = m.APP_DIR, m.run_cmd, m.urlopen, m.latest_release_tag
_upd_calls = []
_upd_urls = []
class _FakeResp:
    def __init__(self, b): self.b = b
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self, *a): return self.b
def _fake_grab(url, timeout=0):
    _upd_urls.append(url)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        pf = "zendure-shelly-suite-addon-mqtt-0.2.0-alpha.6/"   # GitHub entfernt das fuehrende v
        z.writestr(pf + "addon.py", "# new")
        z.writestr(pf + "wizard.html", "<new>")
        z.writestr(pf + "README.md", "readme")
        z.writestr(pf + "addon_config.json", '{"ui":{"pass":"x"}}')
    return _FakeResp(buf.getvalue())
m.APP_DIR = _upd_tmp
m.latest_release_tag = lambda repo="": ("v0.2.0-alpha.6" if "3IUN" in str(repo) else "11.41")
m.urlopen = _fake_grab
m.run_cmd = lambda cmd, timeout=0, cwd=None: (_upd_calls.append(cmd), (0, "ok"))[1]
try:
    okupd, msg = m.update_addon()
    files = sorted(os.listdir(_upd_tmp))
    check("update_addon ok", okupd, msg)
    check("update ersetzt addon.py/wizard.html", "addon.py" in files and "wizard.html" in files, files)
    check("update behaelt keine Repo-Config", "addon_config.json" not in files, files)
    check("update startet Dienst neu", any("restart" in repr(c) for c in _upd_calls), _upd_calls)
    check("update holt Release-Tag (nie refs/heads/main)",
          any("refs/tags/" in u and "refs/heads/" not in u for u in _upd_urls), _upd_urls)
finally:
    m.APP_DIR = _orig_app
    m.run_cmd = _orig_run
    m.urlopen = _orig_url
    m.latest_release_tag = _orig_tag
    shutil.rmtree(_upd_tmp, ignore_errors=True)

# ---------- update_addon: Neustart (systemd-Selbstbeendigung, Rueckgabewert von systemctl pruefen) ----------
def _run_update_variant(invocation_id, rc):
    tmp = tempfile.mkdtemp(prefix="addon-upd-test2-")
    saved = (m.APP_DIR, m.run_cmd, m.urlopen, m.latest_release_tag, m.os._exit, os.environ.get("INVOCATION_ID"))
    exits = []
    try:
        m.APP_DIR = tmp
        m.latest_release_tag = lambda repo="": "v0.2.0-alpha.6"
        m.urlopen = _fake_grab
        m.run_cmd = lambda cmd, timeout=0, cwd=None: (_upd_calls.append(cmd), (rc, "x"))[1]
        m.os._exit = lambda code=0: exits.append(code)
        if invocation_id is None:
            os.environ.pop("INVOCATION_ID", None)
        else:
            os.environ["INVOCATION_ID"] = invocation_id
        _upd_calls.clear()
        ok2, msg2 = m.update_addon()
        time.sleep(2.6)
        return ok2, msg2, list(_upd_calls), exits
    finally:
        m.APP_DIR, m.run_cmd, m.urlopen, m.latest_release_tag, m.os._exit = saved[:5]
        if saved[5] is None:
            os.environ.pop("INVOCATION_ID", None)
        else:
            os.environ["INVOCATION_ID"] = saved[5]
        shutil.rmtree(tmp, ignore_errors=True)

ok2, msg2, calls2, exits2 = _run_update_variant("abc123", 1)
check("update unter systemd: Prozess beendet sich selbst (kein systemctl)", ok2 and exits2 == [0] and not calls2 and "startet in wenigen Sekunden neu" in msg2, (msg2, calls2, exits2))
ok2, msg2, calls2, exits2 = _run_update_variant(None, 0)
check("update ohne systemd: systemctl ok -> 'neu gestartet'", ok2 and exits2 == [] and "neu gestartet" in msg2 and any("restart" in repr(c) for c in calls2), (msg2, calls2))
ok2, msg2, calls2, exits2 = _run_update_variant(None, 1)
check("update ohne systemd: systemctl scheitert -> ehrliche Meldung 'bitte neu starten'", ok2 and "Bitte das Add-on neu starten" in msg2 and "neu gestartet" not in msg2, msg2)

# ---------- latest_release_tag: stable-latest leer, Fallback auf Prerelease-Liste ----------
_orig_url_lr = m.urlopen
_lr_resp = iter([
    _FakeResp(b'{}'),  # /releases/latest -> kein stable release (nur prereleases)
    _FakeResp(b'[{"draft":false,"tag_name":"v0.2.0-alpha.6"},{"draft":false,"tag_name":"v0.2.0-alpha.5"}]'),
])
m.urlopen = lambda url, timeout=0: next(_lr_resp)
try:
    tag = m.latest_release_tag("3IUN/zendure-shelly-suite-addon-mqtt")
    check("latest_release_tag Fallback auf Prerelease-Liste", tag == "v0.2.0-alpha.6", tag)
finally:
    m.urlopen = _orig_url_lr

# ---------- latest_release_tag: GitHub-Liste ist String-sortiert (alpha.10 hinter alpha.5) -> nach Datum waehlen ----------
_lr2 = iter([
    _FakeResp(b'{}'),
    _FakeResp(json.dumps([
        {"draft": False, "tag_name": "v0.2.0-alpha.9", "published_at": "2026-12-26T21:45:21Z"},
        {"draft": False, "tag_name": "v0.2.0-alpha.5", "published_at": "2026-12-26T09:11:09Z"},
        {"draft": False, "tag_name": "v0.2.0-alpha.10", "published_at": "2026-12-26T22:24:32Z"},
        {"draft": True,  "tag_name": "v0.2.0-alpha.99", "published_at": "2026-12-27T00:00:00Z"},
    ]).encode()),
])
m.urlopen = lambda url, timeout=0: next(_lr2)
try:
    check("latest_release_tag waehlt neuestes nach Datum (alpha.10 > alpha.9, Draft ignoriert)",
          m.latest_release_tag("3IUN/x") == "v0.2.0-alpha.10")
finally:
    m.urlopen = _orig_url_lr

# ---------- iot/-Praefix im eingehenden Topic wird normalisiert (zendure-ha kompatibel) ----------
_orig_devs2 = m.CONFIG.get("devices", [])
m.CONFIG["devices"] = [{"name": "h", "prodkey": "gDa3tb", "deviceId": "D"}]
m.STATE.clear()
_iot_msg = types.SimpleNamespace(topic="iot/gDa3tb/D/properties/read/reply",
    payload=json.dumps({"properties": {"acMode": 2, "socLimit": 0}, "sn": "SN1"}).encode())
try:
    m.on_mqtt_message(None, None, _iot_msg)
    st = m.state_for("h")
    check("iot/-Topic: read/reply verarbeitet", st["props"].get("acMode") == 2
          and st["props"].get("socLimit") == 0 and st["sn"] == "SN1", (st["props"], st["sn"]))
    _iot_msg2 = types.SimpleNamespace(topic="iot/gDa3tb/D/properties/report",
        payload=json.dumps({"properties": {"acMode": 1}}).encode())
    m.on_mqtt_message(None, None, _iot_msg2)
    check("iot/-Topic: report verarbeitet", m.state_for("h")["props"].get("acMode") == 1, m.state_for("h")["props"])
finally:
    m.CONFIG["devices"] = _orig_devs2
    m.STATE.clear()

# ---------- packData: eigene Ebene (nicht in props), partielle Updates werden gemerged ----------
_orig_devs = m.CONFIG.get("devices", [])
m.CONFIG["devices"] = [{"name": "h", "prodkey": "gDa3tb", "deviceId": "D", "dryRun": True}]
m.STATE.clear()
_pd_msg = types.SimpleNamespace(topic="/gDa3tb/D/properties/report",
    payload=json.dumps({"packData": [{"sn": "P1", "minVol": 2900, "maxVol": 3400}]}).encode())
try:
    m.on_mqtt_message(None, None, _pd_msg)
    st = m.state_for("h")
    check("packData auf eigener Ebene (nicht in props)", "packData" not in st["props"]
          and isinstance(st.get("packData"), list) and len(st["packData"]) == 1, (st["props"].keys(), st.get("packData")))
    # partielle Meldung für P1 (nur minVol): merge, maxVol von P1 bleibt erhalten
    _pd2 = types.SimpleNamespace(topic="/gDa3tb/D/properties/report",
        payload=json.dumps({"packData": [{"sn": "P1", "minVol": 2950}]}).encode())
    m.on_mqtt_message(None, None, _pd2)
    p1 = next(p for p in st["packData"] if p.get("sn") == "P1")
    check("packData partielle Meldung wird gemerged", p1.get("minVol") == 2950 and p1.get("maxVol") == 3400, p1)
    # zweites Pack kommt hinzu, erstes bleibt
    _pd3 = types.SimpleNamespace(topic="/gDa3tb/D/properties/report",
        payload=json.dumps({"packData": [{"sn": "P2", "minVol": 3000}]}).encode())
    m.on_mqtt_message(None, None, _pd3)
    check("packData mehrere Packs", sorted(p.get("sn") for p in st["packData"]) == ["P1", "P2"], st["packData"])
finally:
    m.CONFIG["devices"] = _orig_devs

# ---------- Immer 200: unvollstaendiger Report bleibt erreichbar (complete:false) ----------
# Regression-Fix #6/#9: HTTP 503 liesse das Geraet bei Surfers Controller als offline
# erscheinen, obwohl der Broker die Daten liefert. → immer 200 + complete/missing-Flag
class _H(m.FacadeHandler):
    def __init__(self):
        pass  # zum Test ohne echten Socket
m.STATE.clear()
m.STATE["h"] = {"sn": "S", "props": {"electricLevel": 50}, "ts": __import__("time").time()}  # nur soc -> unvollstaendig
m.CONFIG["devices"] = [{"name": "h", "prodkey": "gDa3tb", "deviceId": "D"}]
_rcalls = []
h2 = _H()
h2.path = "/h/properties/report"
h2._send = lambda code, obj: _rcalls.append((code, obj))
try:
    m.FacadeHandler.do_GET(h2)
    check("Report unvollstaendig -> 503", _rcalls and _rcalls[0][0] == 503, _rcalls)
    check("Report nennt fehlende Pflichtfelder", _rcalls and "missing" in _rcalls[0][1]
          and _rcalls[0][1]["missing"] == ["acMode", "socLimit"], _rcalls[0][1] if _rcalls else None)
finally:
    m.STATE.clear()
    m.CONFIG["devices"] = []

# ---------- Diagnose / Bug-Bericht / Build-Info ----------
m.CONFIG = {"devices": [{"name": "Susi", "product": "Hyper 2000", "dryRun": False, "sn": "EE1BHNDWN350012", "kind": "hyper"}],
            "bridge_port": 8090, "ui": {"user": "admin", "password": "GeheimPW123"},
            "broker": {"host": "192.168.3.35", "port": 1883, "user": "u", "password": "BrokerPW999"},
            "zendure": {"apptoken": "TOKENabcdef123456"}}
m.STATE.clear()
m.STATE["Susi"] = {"sn": "EE1BHNDWN350012", "props": {"electricLevel": 85, "acMode": 2}, "ts": __import__("time").time() - 7}
m.LOGS[:] = ["10:00:00 MQTT verbunden", "10:00:01 UI-Login: admin / GeheimPW123", "10:00:02 Susi: Report 503 unvollstaendig",
             "10:00:03 alles ok", "10:00:04 Gerät EE1BHNDWN350012 antwortet"]
_orig_rl = m._read_log_lines
m._read_log_lines = lambda max_lines=3000: list(m.LOGS)
diag = m.build_diagnostics("issues", 0, 300)
check("Diagnose: Version steht drin", m.APP_VERSION in diag)
check("Diagnose: Passwoerter/Token geschwaerzt", "GeheimPW123" not in diag and "BrokerPW999" not in diag and "TOKENabcdef123456" not in diag)
check("Diagnose: SN gekuerzt", "EE1BHNDWN350012" not in diag and "***0012" in diag)
check("Diagnose: Geraetezeile mit Art/Report-Alter", "**Susi**" in diag and "Art `hyper`" in diag and "Report-Alter" in diag and "socLimit=None" in diag)
check("Diagnose: nur Auffaelliges enthaelt 503-Zeile, nicht 'alles ok'", "Report 503 unvollstaendig" in diag and "alles ok" not in diag)
alll = m.log_excerpt("all", 0, 300)
check("Log-Ausschnitt 'all' liefert alle Zeilen", len(alll) == 5)
m._read_log_lines = _orig_rl
bi_warn = m.branch_warning({"branch": "fix/report-503-502", "commit": "4e660ce"})
check("Branch-Warnung bei != main", "main" in bi_warn and "fix/report-503-502" in bi_warn and "git checkout main" in bi_warn)
check("Keine Warnung auf main / unbekannt", m.branch_warning({"branch": "main"}) == "" and m.branch_warning({"branch": ""}) == "")
# build_info.json nur bei passender Version
_tmp = tempfile.mkdtemp(); _old = m.BUILD_INFO_FILE; _old_dir = m.APP_DIR
m.APP_DIR = _tmp; m.BUILD_INFO_FILE = os.path.join(_tmp, "build_info.json")
json.dump({"version": m.APP_VERSION, "branch": "main", "commit": "abc1234", "date": "2026-12-28"}, open(m.BUILD_INFO_FILE, "w"))
check("build_info aus build_info.json", m.build_info().get("commit") == "abc1234")
json.dump({"version": "0.0.1", "branch": "main", "commit": "old"}, open(m.BUILD_INFO_FILE, "w"))
check("build_info ignoriert veraltete Datei (andere Version)", m.build_info().get("source") == "unbekannt")
m.APP_DIR = _old_dir; m.BUILD_INFO_FILE = _old
m.STATE.clear(); m.CONFIG["devices"] = []

print("\nERGEBNIS:", "OK" if ok else "FAIL")
sys.exit(0 if ok else 1)
