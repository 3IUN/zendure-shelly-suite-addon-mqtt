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


class FakeMqtt:
    def __init__(self):
        self.publishes = []
        self._seq = 0

    def publish(self, topic, payload):
        self._seq += 1
        self.publishes.append(PubRec(topic, payload))
        return self  # Mock: Erfolg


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
    m.state_for(name)["props"]["packData"] = [{"sn": "P1", "minVol": 3000}]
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

# --- 7) Fehlerfall: unvollstaendiger Report -> 200 + complete:false (nie 503, sonst gilt das
#        Geraet bei Surfers Controller als offline -> Regression #6/#9) ---
class _FH(m.FacadeHandler):
    def __init__(self): pass
m.STATE.clear()
m.STATE["s"] = {"sn": "S", "props": {"electricLevel": 40}, "ts": 1.0}   # nur soc
m.CONFIG["devices"] = [device("s", "nVyeqM")]
_out = []
h = _FH(); h.path = "/s/properties/report"; h._send = lambda c, o: _out.append((c, o))
try:
    m.FacadeHandler.do_GET(h)
    check("Unvollstaendiger Report -> 200 (nie 503), complete:false",
          _out and _out[0][0] == 200 and _out[0][1].get("complete") is False and _out[0][1].get("missing") == ["acMode", "socLimit"],
          _out[0][1] if _out else None)
finally:
    m.STATE.clear()

# --- 8) vollstaendiger Report -> 200 + complete:true ---
seed_state("s", electricLevel=40, acMode=2, socLimit=0, outputHomePower=500, gridInputPower=0)
_out2 = []
h2 = _FH(); h2.path = "/s/properties/report"; h2._send = lambda c, o: _out2.append((c, o))
try:
    m.FacadeHandler.do_GET(h2)
    check("Vollstaendiger Report -> 200 + complete:true",
          _out2 and _out2[0][0] == 200 and _out2[0][1].get("complete") is True,
          _out2[0][1] if _out2 else None)
finally:
    m.STATE.clear()

# --- 9) packData wird durchgereicht ---
reset([device("s", "nVyeqM")])
msg = types.SimpleNamespace(topic="/nVyeqM/D/properties/report",
                            payload=json.dumps({"packData": [{"sn": "P1", "minVol": 3100}]}).encode())
m.on_mqtt_message(None, None, msg)
check("packData eigene Meldung -> durchgereicht", "packData" in m.state_for("s")["props"])

print("\n== Ergebnis: %d ok, %d fail ==" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)