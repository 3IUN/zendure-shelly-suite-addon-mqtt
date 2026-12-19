#!/usr/bin/env python3
"""Unit-Tests fuer die Addon-Logik (Translation, Teil-Writes, hemsState, broker_conf, Ports, Auth)."""
import importlib.util, json, os, sys, tempfile, types, time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("addon_u", os.path.join(HERE, "..", "addon.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

ok = True
def check(name, cond, info=""):
    global ok
    print(("OK   " if cond else "FAIL ") + name + ((" — " + str(info)) if info else ""))
    if not cond: ok = False

# --- Teil-Writes / _power_watts ---
m.CONFIG = {"devices": [], "bridge_port": 8090}
d = {"name": "h", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D"}
m.STATE.clear(); m.STATE["h"] = {"sn": "S", "props": {}, "ts": 0}
check("watts acMode2/output", m._power_watts(d, {"acMode": 2, "outputLimit": 250}) == 250)
check("watts acMode1/input", m._power_watts(d, {"acMode": 1, "inputLimit": 300}) == -300)
check("watts nur outputLimit", m._power_watts(d, {"outputLimit": 120}) == 120)
check("watts nur inputLimit", m._power_watts(d, {"inputLimit": 80}) == -80)
check("watts acMode2 0/0", m._power_watts(d, {"acMode": 2, "outputLimit": 0, "inputLimit": 0}) == 0)

# --- hemsState erst nach Erfolg ---
m.LOCK = __import__("threading").Lock(); m.MQTT_CLIENT = None; m.MQTT_CONNECTED = False
calls = []
orig_pub = m._publish_cmd
m._publish_cmd = lambda dd, tail, cmd: (calls.append((tail, cmd)), (False, "x"))[1]
d2 = {"name": "h", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D"}
m.mqtt_send_power(d2, 100)
check("hemsUp bleibt False bei Fehler", not d2.get("_hemsUp"), d2.get("_hemsUp"))
m._publish_cmd = lambda dd, tail, cmd: (calls.append((tail, cmd)), (True, "t"))[1]
d3 = {"name": "h", "dryRun": False, "prodkey": "gDa3tb", "deviceId": "D"}
m.mqtt_send_power(d3, 100)
check("hemsUp True nach Erfolg", bool(d3.get("_hemsUp")))
m._publish_cmd = orig_pub

# --- dryRun: autoModel-Reset wird nicht gesendet ---
sent = []
m._publish_cmd = lambda dd, tail, cmd: (sent.append((tail, cmd)), (True, "t"))[1]
m.CONFIG["devices"] = [{"name": "h", "dryRun": True, "prodkey": "gDa3tb", "deviceId": "D"}]
msg = types.SimpleNamespace(topic="/gDa3tb/D/properties/report",
                            payload=json.dumps({"sn": "S", "properties": {"autoModel": 8}}).encode())
m.on_mqtt_message(None, None, msg)
check("dryRun: kein autoModel-Reset gesendet", len(sent) == 0, sent)
d4 = m.CONFIG["devices"][0]; d4["dryRun"] = False; d4.pop("_autoModelAt", None)
m.on_mqtt_message(None, None, msg)
check("scharf: autoModel-Reset gesendet", any("autoModel" in str(c) for _, c in sent), sent)
m._publish_cmd = orig_pub

# --- broker_setup ohne Geraete: keine password_file-Zeile ---
m.CONFIG["devices"] = []
m.CONFIG["broker"] = {"host": "", "port": 0, "user": "u", "password": "p", "configured": False}
m.run_cmd = lambda cmd, timeout=0, cwd=None: (0, "ok")
m.priv_cmd = lambda args: list(args)
m.mqtt_start = lambda: None
saved = {}
def fake_pub_cmd(dd, tail, cmd): return (True, tail)
m._publish_cmd = fake_pub_cmd
okb, msg = m.broker_setup(1883)
conf = open(os.path.join(tempfile.gettempdir(), "zendure-addon.conf")).read()
check("broker_setup ohne Geraete ok", okb, msg)
check("conf ohne password_file", "password_file" not in conf, conf.strip().splitlines()[:4])

# --- controller_entries nutzt RUNTIME bridge port ---
m.CONFIG["devices"] = [{"name": "x", "label": "X"}]
m.RUNTIME["bridge_port"] = 9999
ent = m.controller_entries()
check("controller_entries RUNTIME-Port", ent[0]["ip"] == "127.0.0.1:9999/x", ent[0]["ip"])
m.RUNTIME["bridge_port"] = 8090

print("\nERGEBNIS:", "OK" if ok else "FAIL")
sys.exit(0 if ok else 1)
