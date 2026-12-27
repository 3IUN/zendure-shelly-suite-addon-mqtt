#!/usr/bin/env python3
"""Zendure MQTT Add-on — Fahrplan-Test (simuliert, ohne echte Hardware)

Faehrt die Bridge-Uebersetzungslogik nach festem Plan durch: alle Geraetetypen
(Hyper deviceAutomation + hemsep, AIO 2400, ACE paired/standalone, Hub 1200/2000,
SolarFlow/Standard) inkl. Laden/Entladen/Standby, sowie Fehlersituationen
(MQTT nicht verbunden, unvollstaendiger Report -> 503).

Nutzt einen Fake-MQTT-Client, der alle Publishes aufzeichnet -> kein Broker,
keine Geraete, kein Risiko. Schreibt ein Ergebniss-Protokoll ins Terminal
und (optional) in eine Logdatei.

Aufruf:
  python3 tests/addon_harness.py [--log tests/addon_harness.log]
"""
import importlib.util, io, json, os, sys, time, types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("addon_u", os.path.join(HERE, "..", "addon.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

PASS = 0
FAIL = 0
LOG_LINES = []


def check(name, cond, info=""):
    global PASS, FAIL
    ok = bool(cond)
    line = ("OK   " if ok else "FAIL ") + name + (("  --  " + str(info)) if info else "")
    print(line)
    LOG_LINES.append(line)
    if ok:
        PASS += 1
    else:
        FAIL += 1


# --------------------------------------------------------------------------- #
#  Fake-MQTT-Client
# --------------------------------------------------------------------------- #
class PubRec:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


class _PubResult:
    def __init__(self, fake):
        self.fake = fake
    def wait_for_publish(self, timeout=5.0):
        return None  # simulierte PUBACK sofort


class FakeMqtt:
    def __init__(self):
        self.publishes = []
        self._seq = 0

    def publish(self, topic, payload, qos=0):
        self._seq += 1
        self.publishes.append(PubRec(topic, payload))
        # Pending-Registrierung nachziehen, damit Ack-Wait/Re-Send im Test funktionieren
        try:
            body = json.loads(payload)
            mid = body.get("messageId")
            if mid:
                import addon as _m2
                _m2._pending_puback(mid)
        except Exception:
            pass
        return _PubResult(self)  # Mock: Erfolg


def device(name, prodkey, deviceId="D", **kw):
    d = {"name": name, "prodkey": prodkey, "deviceId": deviceId, "dryRun": False}
    d.update(kw)
    return d


def reset(devices=None, connected=True):
    m.CONFIG["devices"] = devices if devices is not None else []
    m.STATE.clear()
    m.CONFIG["broker"] = {"host": "", "port": 0, "user": "", "password": ""}
    m.CONFIG["zendure"] = {"apptoken": "", "userid": 38555}
    fake = FakeMqtt()
    m.MQTT_CLIENT = fake
    m.MQTT_CONNECTED = connected
    m.MSG_SEQ[0] = 0
    return fake


def last_pub(fake):
    if not fake.publishes:
        return None, None
    rec = fake.publishes[-1]
    return rec.topic, json.loads(rec.payload)


def last_args(fake):
    """Letzter invoke/deviceAutomation-Argumente-Block (letzter publish mit 'arguments')."""
    for rec in reversed(fake.publishes):
        p = json.loads(rec.payload)
        if "properties" in rec.topic or p.get("arguments") is not None:
            return rec.topic, p
    return None, None


# --------------------------------------------------------------------------- #
#  Vorbedingung: Hyper autoModel-Reset braucht state
# --------------------------------------------------------------------------- #
def seed_state(name, **props):
    m.state_for(name)["props"].update(props)
    m.state_for(name)["packData"] = [{"sn": "P1", "minVol": 3000}]
    m.state_for(name)["sn"] = "SER-%s" % name


# --------------------------------------------------------------------------- #
#  Fahrplan
# --------------------------------------------------------------------------- #
print("== Zendure MQTT Add-on: Fahrplan-Test (simuliert, keine HW) ==\n")

# --- 1) Hyper deviceAutomation V2 ---
reset([device("h", "gDa3tb")])
ok, topic = m.mqtt_send_power(m.CONFIG["devices"][0], 100)
check("Hyper deviceAutomation: Entladen 100 W", ok and "/function/invoke" in topic, topic)
inv = [r for r in m.MQTT_CLIENT.publishes if "function/invoke" in r.topic]
check("Hyper deviceAutomation: invoke gesendet", len(inv) == 1, len(inv))
if inv:
    body = json.loads(inv[-1].payload)
    check("Hyper Entladen: autoModel 8 + outPower", body.get("arguments", [{}])[0].get("autoModel") == 8
          and body.get("arguments", [{}])[0].get("autoModelValue", {}).get("outPower") == 100,
          json.dumps(body)[:200])

reset([device("h", "gDa3tb")])
m.mqtt_send_power(m.CONFIG["devices"][0], -250)
inv = [r for r in m.MQTT_CLIENT.publishes if "function/invoke" in r.topic]
body = json.loads(inv[-1].payload) if inv else {}
av = body.get("arguments", [{}])[0].get("autoModelValue", {})
check("Hyper Laden: autoModel 8 + chargingPower 250", av.get("chargingPower") == 250, json.dumps(av))

# --- 2) Hyper hemsep (alt) ---
reset([device("h2", "gDa3tb", hyper_proto="hemsep")])
d = m.CONFIG["devices"][0]
seed_state(d["name"], socSet=1000, minSoc=450)
m.mqtt_send_power(d, 100)
check("Hyper hemsep: hemsState+hemsEP gesendet",
      any("hemsState" in (r.payload or "") for r in m.MQTT_CLIENT.publishes)
      and any("hemsEP" in (r.payload or "") for r in m.MQTT_CLIENT.publishes),
      [r.payload for r in m.MQTT_CLIENT.publishes][-3:])

# --- 3) AIO 2400: kein AC-Laden -> Standby ---
reset([device("a", "ywf7hv")])
ok, _ = m.mqtt_send_power(m.CONFIG["devices"][0], -250)
inv = [r for r in m.MQTT_CLIENT.publishes if "function/invoke" in r.topic]
av = (json.loads(inv[-1].payload).get("arguments", [{}])[0].get("autoModelValue", {}) if inv else {})
check("AIO: AC-Laden nicht unterstuetzt (autoModelValue alles 0/outPower 0)",
      (not inv) or av.get("outPower", 0) == 0, json.dumps(av))

# --- 4) ACE paired (via Hub) ---
reset([device("c", "8bm93h")])
seed_state("c", bindSn="B1")  # Report meldet gebundenen Hub -> paired
m.mqtt_send_power(m.CONFIG["devices"][0], -300)
inv = [r for r in m.MQTT_CLIENT.publishes if "function/invoke" in r.topic]
av = (json.loads(inv[-1].payload).get("arguments", [{}])[0].get("autoModelValue", {}) if inv else {})
check("ACE paired: Laden -> chargingPower 300", av.get("chargingPower") == 300, json.dumps(av))

# --- 5) Standard / SolarFlow MQTT (properties/write acMode) ---
reset([device("s", "nVyeqM")])
m.mqtt_send_power(m.CONFIG["devices"][0], 500)
pw = [r for r in m.MQTT_CLIENT.publishes if "properties/write" in r.topic]
props = json.loads(pw[-1].payload).get("properties", {}) if pw else {}
check("SolarFlow: Entladen 500 W -> acMode 2 outputLimit 500", props.get("acMode") == 2 and props.get("outputLimit") == 500,
      json.dumps(props))

reset([device("s", "nVyeqM")])
m.mqtt_send_power(m.CONFIG["devices"][0], -300)
pw = [r for r in m.MQTT_CLIENT.publishes if "properties/write" in r.topic]
props = json.loads(pw[-1].payload).get("properties", {}) if pw else {}
check("SolarFlow: Laden 300 W -> acMode 1 inputLimit 300", props.get("acMode") == 1 and props.get("inputLimit") == 300,
      json.dumps(props))

# --- 6) Fehlerfall: MQTT nicht verbunden -> schreiben scheitert ---
reset([device("s", "nVyeqM")], connected=False)
ok, info = m.mqtt_send_power(m.CONFIG["devices"][0], 100)
check("MQTT getrennt: Write schlaegt fehl", ok is False, info)

# --- 7) Fehlerfall: unvollstaendiger Report -> 503 (strenger Check; der getAll-Poll sorgt
#        dafuer, dass die Kernfelder zwingend ankommen, daher kein Dauer-Offline) ---
class _FH(m.FacadeHandler):
    def __init__(self): pass
m.STATE.clear()
m.STATE["s"] = {"sn": "S", "props": {"electricLevel": 40}, "ts": __import__("time").time()}   # nur soc, frisch
m.CONFIG["devices"] = [device("s", "nVyeqM")]
_out = []
h = _FH(); h.path = "/s/properties/report"; h._send = lambda c, o: _out.append((c, o))
try:
    m.FacadeHandler.do_GET(h)
    check("Unvollstaendiger Report -> 503 + missing",
          _out and _out[0][0] == 503 and _out[0][1].get("missing") == ["acMode", "socLimit"],
          _out[0][1] if _out else None)
finally:
    m.STATE.clear()

# --- 8) vollstaendiger Report -> 200 ---
seed_state("s", electricLevel=40, acMode=2, socLimit=0, outputHomePower=500, gridInputPower=0)
_out2 = []
h2 = _FH(); h2.path = "/s/properties/report"; h2._send = lambda c, o: _out2.append((c, o))
try:
    m.FacadeHandler.do_GET(h2)
    check("Vollstaendiger Report -> 200", _out2 and _out2[0][0] == 200, _out2[0][1] if _out2 else None)
finally:
    m.STATE.clear()

# --- 9) packData wird durchgereicht (eigene Ebene, nicht in props) ---
reset([device("s", "nVyeqM")])
msg = types.SimpleNamespace(topic="/nVyeqM/D/properties/report",
                            payload=json.dumps({"packData": [{"sn": "P1", "minVol": 3100}]}).encode())
m.on_mqtt_message(None, None, msg)
stp = m.state_for("s")
check("packData eigene Meldung -> eigene Ebene", "packData" not in stp["props"]
      and isinstance(stp.get("packData"), list) and len(stp["packData"]) == 1, stp.get("packData"))

# --- 10) veraltete Werte -> 503 (Surfer #8), Erholung -> 200 ---
import time as _t
def report_for(name):
    o = []
    hh = _FH(); hh.path = "/%s/properties/report" % name; hh._send = lambda c, ob: o.append((c, ob))
    m.FacadeHandler.do_GET(hh)
    return o[0] if o else (None, None)
reset([device("s", "nVyeqM")])
m.CONFIG.pop("stale_after_s", None)
seed_state("s", electricLevel=40, acMode=2, socLimit=0, outputHomePower=500, gridInputPower=0)
m.state_for("s")["ts"] = _t.time() - 60
c, _ = report_for("s")
check("Stale: Meldung vor 60 s -> 200", c == 200, c)
m.state_for("s")["ts"] = _t.time() - 400
c, ob = report_for("s")
check("Stale: Meldung vor 400 s -> 503 'report veraltet'", c == 503 and ob.get("error") == "report veraltet" and ob.get("age", 0) >= 399, (c, ob))
m.state_for("s")["ts"] = _t.time() - 1
c, _ = report_for("s")
check("Stale: Geraet meldet wieder -> 200", c == 200, c)
m.CONFIG["stale_after_s"] = 0
m.state_for("s")["ts"] = _t.time() - 5000
c, _ = report_for("s")
check("Stale: stale_after_s=0 schaltet die Pruefung ab -> 200", c == 200, c)
m.CONFIG["stale_after_s"] = 120
m.state_for("s")["ts"] = _t.time() - 150
c, ob = report_for("s")
check("Stale: konfigurierbar (120 s) -> 503", c == 503 and ob.get("max") == 120, (c, ob))
m.CONFIG.pop("stale_after_s", None)
m.STATE.clear()
# batterieloser Wechselrichter: gleiche Regel, aber frische Meldungen duerfen ihn nie offline machen
reset([dict(device("w", "nVyeqM"), battery=False)])
m.state_for("w")["props"].update({"outputHomePower": 100, "gridInputPower": 0}); m.state_for("w")["sn"] = "SER-w"; m.state_for("w")["ts"] = _t.time() - 20
c, _ = report_for("w")
check("Stale: batterieloses Geraet, Meldung vor 20 s -> 200 (nicht offline)", c == 200, c)
m.STATE.clear()

# --- 11) Seriennummer-Fallback (Hyper meldet sn nie selbst) ---
reset([dict(device("hy", "gDa3tb"), kind="hyper")])
m.state_for("hy")["props"].update({"electricLevel": 50, "acMode": 1, "socLimit": 0}); m.state_for("hy")["ts"] = _t.time()
c, ob = report_for("hy")
check("SN fehlt im Report, Konfig ohne sn: Fallback deviceId -> 200", c == 200 and ob.get("sn") == "D", (c, ob))
m.CONFIG["devices"][0]["sn"] = "HYPERSN123"
c, ob = report_for("hy")
check("SN aus der Konfiguration -> 200 mit dieser SN", c == 200 and ob.get("sn") == "HYPERSN123", (c, ob))
m.state_for("hy")["sn"] = "VOMGERAET"
c, ob = report_for("hy")
check("Vom Geraet gemeldete SN hat Vorrang", c == 200 and ob.get("sn") == "VOMGERAET", (c, ob))
m.STATE.clear()

# --- 12) AIO 2400: acMode/socLimit fehlen im Geraet -> Bridge ergaenzt (Hamsterberg #9) ---
reset([dict(device("aio", "yWF7hV", "T0f700fN"), kind="aio")])
m.state_for("aio")["props"].update({"electricLevel": 77, "minSoc": 500, "socSet": 1000}); m.state_for("aio")["sn"] = "RO4"; m.state_for("aio")["ts"] = _t.time()
c, ob = report_for("aio")
check("AIO ohne acMode/socLimit: 200, acMode 2, socLimit 0", c == 200 and ob["properties"].get("acMode") == 2 and ob["properties"].get("socLimit") == 0, (c, ob))
m.state_for("aio")["props"]["electricLevel"] = 50
c, ob = report_for("aio"); check("AIO: Ladestand = minSoc -> socLimit 2 (leer)", c == 200 and ob["properties"]["socLimit"] == 2, (c, ob))
m.state_for("aio")["props"]["electricLevel"] = 100
c, ob = report_for("aio"); check("AIO: Ladestand = socSet -> socLimit 1 (voll)", c == 200 and ob["properties"]["socLimit"] == 1, (c, ob))
m.state_for("aio")["props"].pop("electricLevel")
c, ob = report_for("aio"); check("AIO ohne electricLevel bleibt 503 (kein Raten)", c == 503 and "electricLevel" in ob.get("missing", []), (c, ob))
m.state_for("aio")["props"].update({"electricLevel": 60, "acMode": 1, "socLimit": 1})
c, ob = report_for("aio"); check("AIO: gemeldete Werte werden nicht ueberschrieben", c == 200 and ob["properties"]["acMode"] == 1 and ob["properties"]["socLimit"] == 1, (c, ob))
reset([dict(device("sf", "yWF7hV", "X1"), kind="solarflow")])
m.state_for("sf")["props"].update({"electricLevel": 60}); m.state_for("sf")["sn"] = "S"; m.state_for("sf")["ts"] = _t.time()
c, ob = report_for("sf"); check("Andere Geraeteart (SolarFlow) ohne acMode bleibt 503", c == 503, (c, ob))
m.STATE.clear()

# --- 13) Hyper: acMode aus der Leistung ableiten (Surfer-Vorschlag, Thomas #6); nur beim Hyper ---
def kind_report(kind, **props):
    reset([dict(device("k", "pk", "D"), kind=kind)])
    base = {"electricLevel": 60, "acMode": 1, "socLimit": 0}
    base.update(props)
    m.state_for("k")["props"].update(base); m.state_for("k")["sn"] = "S"; m.state_for("k")["ts"] = _t.time()
    return report_for("k")
c, ob = kind_report("hyper", outputHomePower=254, gridInputPower=0)
check("Hyper entlaedt mit gemeldetem acMode 1 -> Report acMode 2", c == 200 and ob["properties"]["acMode"] == 2, (c, ob))
c, ob = kind_report("hyper", acMode=2, outputHomePower=0, gridInputPower=300)
check("Hyper laedt mit gemeldetem acMode 2 -> Report acMode 1", c == 200 and ob["properties"]["acMode"] == 1, (c, ob))
c, ob = kind_report("hyper", acMode=2, outputHomePower=0, gridInputPower=0)
check("Hyper 0/0: gemeldeter acMode bleibt", c == 200 and ob["properties"]["acMode"] == 2, (c, ob))
c, ob = kind_report("hyper", acMode=2)
check("Hyper ohne Leistungswerte: gemeldeter acMode bleibt", c == 200 and ob["properties"]["acMode"] == 2, (c, ob))
c, ob = kind_report("hyper", outputHomePower="254", gridInputPower=None)
check("Hyper: Leistung als Text/None wird verkraftet", c == 200 and ob["properties"]["acMode"] == 2, (c, ob))
for kd in ("solarflow", "hub", "ace"):
    c, ob = kind_report(kd, outputHomePower=254, gridInputPower=0)
    check("%s: acMode bleibt unveraendert (nur Hyper wird abgeleitet)" % kd, c == 200 and ob["properties"]["acMode"] == 1, (c, ob))
c, ob = kind_report("aio", outputHomePower=254, gridInputPower=0)
check("aio: acMode bleibt (eigener Fallback, keine Ableitung)", c == 200 and ob["properties"]["acMode"] == 1, (c, ob))
m.STATE.clear()

print("\n== Ergebnis: %d ok, %d fail ==" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)