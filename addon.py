#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zendure MQTT Add-on für die Surfer-Suite.

Bestandteile
------------
* Web-UI  (Standard-Port 8790): Einrichtungsassistent beim Erststart,
  danach Konfigurator (Geräte, dryRun-Schalter, Broker).
* zenSDK-HTTP-Fassade (Standard-Port 8090): macht aus jedem MQTT-Gerät ein
  normales "Zendure"-Gerät, das der Controller per HTTP ansprechen kann:
      GET  http://<host>:8090/<name>/properties/report
      POST http://<host>:8090/<name>/properties/write
* MQTT-Bridge (paho-mqtt) zum lokalen Mosquitto.
  Topics (wie bei Zendure):  /<prodkey>/<deviceId>/properties/report
                             iot/<prodkey>/<deviceId>/properties/write

Konfiguration: addon_config.json neben diesem Script (nicht ins Repo!).
"""
import base64
import hashlib
import hmac
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import struct
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "addon_config.json")
WIZARD_FILE = os.path.join(APP_DIR, "wizard.html")
IS_WIN = platform.system().lower().startswith("win")
APP_VERSION = "0.3.0-alpha.2"

DEFAULT_CONFIG = {
    "setup_done": False,
    "ui_port": 8790,
    "bridge_port": 8090,
    "ui": {"user": "admin", "password": "", "auth": True},
    "zendure": {"apptoken": "", "userid": 38555},
    "broker": {"host": "127.0.0.1", "port": 1883, "user": "", "password": "", "configured": False},
    "devices": [],
}

CONFIG = {}
LOGS = []
LOG_MAX = 600
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "addon.log")
LOG_FILE_MAX = 1024 * 1024  # 1 MB, danach Rotation addon.log -> addon.log.1
STATE = {}            # name -> {"sn": str, "props": dict, "packData": list, "ts": float}
STATS = {"writes": 0, "dryrun_writes": 0, "reports": 0}

try:
    import paho.mqtt.client as mqtt
except Exception:  # paho-mqtt fehlt -> Wizard installiert es
    mqtt = None

LOCK = threading.Lock()
STATE_LOCK = threading.RLock()   # schuetzt STATE gegen parallelen Zugriff MQTT-Thread <-> HTTP-Threads
RUNTIME = {"ui_port": 8790, "bridge_port": 8090}
SF_HAKEY = "C*dafwArEOXK"
USER_ID = 38555     # Standard-userId (wie im alten Zendure-HA; vom Cloud-Broker gesehen)


def user_id():
    """userId fuer register/time-sync-Antworten: aus Config (Wizard), sonst Standard."""
    v = (CONFIG.get("zendure") or {}).get("userid", USER_ID)
    try:
        return int(v)
    except (TypeError, ValueError):
        return USER_ID


# --------------------------------------------------------------------------- #
#  Log / Config
# --------------------------------------------------------------------------- #
def log(msg):
    line = time.strftime("%H:%M:%S ") + str(msg)
    LOGS.append(line)
    if len(LOGS) > LOG_MAX:
        del LOGS[: len(LOGS) - LOG_MAX]
    try:
        print(line, flush=True)
    except Exception:
        pass
    # Feste Logdatei fuer spaetere Auswertung (mit Rotation)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_FILE_MAX:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  Build-Info (Branch/Commit) + Diagnosebericht fuer Bug-Meldungen
# --------------------------------------------------------------------------- #
START_TS = time.time()
BUILD_INFO_FILE = os.path.join(APP_DIR, "build_info.json")
GITHUB_REPO = "3IUN/zendure-shelly-suite-addon-mqtt"
MAIN_BRANCH = "main"

def _git_out(args, cwd):
    try:
        r = subprocess.run(["git", "-c", "safe.directory=*"] + args, cwd=cwd, capture_output=True,
                           text=True, timeout=4)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""

def build_info():
    """Woher stammt der laufende Stand? {source, branch, commit, date, dirty, version}.
    1) .git neben addon.py (Betrieb direkt im Klon)  2) build_info.json (von install.sh geschrieben, nur wenn
    die Version passt)  3) unbekannt (z. B. Release-Zip)."""
    if os.path.exists(os.path.join(APP_DIR, ".git")):
        br = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], APP_DIR)
        if br:
            return {"source": "git", "branch": br, "commit": _git_out(["rev-parse", "--short", "HEAD"], APP_DIR),
                    "date": _git_out(["log", "-1", "--format=%cs"], APP_DIR),
                    "dirty": bool(_git_out(["status", "--porcelain", "--untracked-files=no"], APP_DIR))}
    try:
        with open(BUILD_INFO_FILE, "r", encoding="utf-8-sig") as f:
            j = json.load(f)
        if j.get("version") == APP_VERSION:
            j["source"] = j.get("source", "install.sh")
            return j
    except Exception:
        pass
    return {"source": "unbekannt", "branch": "", "commit": "", "date": ""}

def branch_warning(info=None):
    info = info or build_info()
    br = info.get("branch") or ""
    if br and br != MAIN_BRANCH:
        return ("Dieser Stand stammt vom Git-Branch '%s', nicht von '%s'. Neue Versionen erscheinen nur auf '%s': "
                "im Klon-Ordner 'git checkout %s && git pull && ./install.sh' ausfuehren."
                % (br, MAIN_BRANCH, MAIN_BRANCH, MAIN_BRANCH))
    return ""

def _secret_values():
    vals = set()
    def walk(o, key=""):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, str(k).lower())
        elif isinstance(o, str):
            if o and len(o) >= 4 and any(t in key for t in ("pass", "token", "secret", "apptoken", "key")):
                vals.add(o)
    walk(CONFIG)
    return vals

def redact(text):
    """Passwoerter/Tokens aus der Config und Seriennummern (bis auf die letzten 4 Zeichen) schwaerzen,
    Home-Verzeichnis kuerzen."""
    t = str(text)
    for v in sorted(_secret_values(), key=len, reverse=True):
        t = t.replace(v, "***")
    for d in CONFIG.get("devices", []):
        sn = d.get("sn") or ""
        if len(sn) > 6:
            t = t.replace(sn, "***" + sn[-4:])
    for st in list(STATE.values()):
        sn = st.get("sn") or ""
        if isinstance(sn, str) and len(sn) > 6:
            t = t.replace(sn, "***" + sn[-4:])
    try:
        home = os.path.expanduser("~")
        if len(home) > 3:
            t = t.replace(home, "~")
    except Exception:
        pass
    return t

_LOG_INTERESTING = re.compile(r"fehler|error|warn|traceback|exception|503|502|veraltet|timeout|getrennt|disconnect|"
                              r"unvollst|verweiger|refused|abgelehnt|fehlgeschlagen|nicht erreichbar|neu gestartet|startet",
                              re.I)

def _read_log_lines(max_lines=3000):
    """Letzte Logzeilen: bevorzugt aus der Logdatei (laenger), sonst aus dem Speicher."""
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip("\n") for ln in f.readlines()[-max_lines:]]
        if lines:
            return lines
    except Exception:
        pass
    return list(LOGS)

def log_excerpt(mode="issues", minutes=0, n=300):
    """Log-Ausschnitt: mode 'issues' (nur Auffaelliges), 'all' (letzte n Zeilen); minutes>0 begrenzt auf die letzten Minuten."""
    lines = _read_log_lines()
    if minutes and minutes > 0:
        now = time.time()
        keep = []
        for ln in lines:
            m = re.match(r"(?:(\d{4})-(\d\d)-(\d\d) )?(\d\d):(\d\d):(\d\d)", ln)
            if not m:
                keep.append(ln)
                continue
            if m.group(1):
                try:
                    ts = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                      int(m.group(4)), int(m.group(5)), int(m.group(6)), 0, 0, -1))
                except Exception:
                    keep.append(ln)
                    continue
                if now - ts <= minutes * 60:
                    keep.append(ln)
            else:
                sod = int(m.group(4)) * 3600 + int(m.group(5)) * 60 + int(m.group(6))
                lt = time.localtime(now)
                cur = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
                if (cur - sod) % 86400 <= minutes * 60:
                    keep.append(ln)
        lines = keep
    if mode == "issues":
        # Auffaelliges mit je 1 Zeile Kontext davor
        idx = set()
        for i, ln in enumerate(lines):
            if _LOG_INTERESTING.search(ln):
                idx.update((i - 1, i))
        lines = [lines[i] for i in sorted(idx) if 0 <= i < len(lines)]
    return lines[-max(10, min(int(n or 300), 3000)):]

def build_diagnostics(mode="issues", minutes=0, n=300, with_log=True):
    info = build_info()
    out = []
    out.append("### Diagnose Zendure MQTT Add-on")
    out.append("")
    out.append("- Version: `%s`" % APP_VERSION)
    src = info.get("source", "?")
    if info.get("branch"):
        out.append("- Stand: Branch `%s`, Commit `%s` (%s)%s, Quelle: %s" % (
            info.get("branch"), info.get("commit") or "?", info.get("date") or "?",
            ", lokal geaendert" if info.get("dirty") else "", src))
    else:
        out.append("- Stand: Branch/Commit unbekannt (Quelle: %s)" % src)
    w = branch_warning(info)
    if w:
        out.append("- **WARNUNG:** " + w)
    out.append("- Installiert in: `%s`" % redact(APP_DIR))
    up = int(time.time() - START_TS)
    out.append("- Dienst laeuft seit: %s (%dd %02dh %02dm)" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(START_TS)), up // 86400, up % 86400 // 3600, up % 3600 // 60))
    try:
        from importlib.metadata import version as _pkgver
        pv = _pkgver("paho-mqtt") if mqtt else "nicht installiert"
    except Exception:
        pv = "?"
    out.append("- System: %s %s, Python %s, paho-mqtt %s" % (platform.system(), platform.release(),
                                                          platform.python_version(), pv))
    out.append("- Ports: Bridge %s, UI %s; MQTT verbunden: %s" % (
        RUNTIME.get("bridge_port"), RUNTIME.get("ui_port"), "ja" if MQTT_CONNECTED else "nein"))
    br = CONFIG.get("broker") or {}
    out.append("- Broker: `%s:%s`, Benutzer gesetzt: %s" % (br.get("host", "?"), br.get("port", "?"),
                                                           "ja" if br.get("user") else "nein"))
    out.append("- stale_after_s: %s, Zaehler: %s" % (CONFIG.get("stale_after_s", STALE_AFTER_DEFAULT), json.dumps(STATS)))
    out.append("")
    out.append("#### Geraete")
    devs = CONFIG.get("devices", [])
    if not devs:
        out.append("(keine konfiguriert)")
    for d in devs:
        name = d.get("name", "?")
        st = state_for(name)
        props = dict(st.get("props") or {})
        age = round(time.time() - st["ts"]) if st.get("ts") else None
        miss = [k for k in ("electricLevel", "acMode", "socLimit") if props.get(k) is None]
        out.append("- **%s**: Art `%s`, Produkt `%s`, dryRun %s, SN %s, Report-Alter %s, Werte: electricLevel=%s acMode=%s socLimit=%s%s" % (
            name, device_kind(d), d.get("product", "?"), "an" if d.get("dryRun", True) else "aus",
            ("***" + st["sn"][-4:]) if st.get("sn") else "FEHLT",
            ("%d s" % age) if age is not None else "noch keiner",
            props.get("electricLevel"), props.get("acMode"), props.get("socLimit"),
            ("; fehlt roh: " + ", ".join(miss)) if miss else ""))
    if with_log:
        lines = log_excerpt(mode, minutes, n)
        out.append("")
        label = "nur Auffaelliges" if mode == "issues" else "letzte Zeilen"
        if minutes:
            label += ", letzte %d min" % minutes
        out.append("#### Log (%s, %d Zeilen)" % (label, len(lines)))
        out.append("```")
        out.extend(lines or ["(keine passenden Zeilen)"])
        out.append("```")
    return redact("\n".join(out)) + "\n"


def load_config():
    global CONFIG
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:   # utf-8-sig: toleriert Windows-BOM
            data = json.load(f)
        for k in ("setup_done", "ui_port", "bridge_port"):
            if k in data:
                cfg[k] = data[k]
        for k in ("zendure", "broker", "ui"):
            if isinstance(data.get(k), dict):
                cfg[k].update(data[k])
        if isinstance(data.get("devices"), list):
            cfg["devices"] = [{k: v for k, v in d.items() if not str(k).startswith("_")}
                              for d in data["devices"] if isinstance(d, dict)]
    except (OSError, ValueError):
        pass
    CONFIG = cfg


def _persistable(cfg):
    """Config ohne Laufzeit-Felder ('_lastMsgId', '_hemsUp', '_ace_il' ...) - die duerfen
    nicht in addon_config.json landen (sonst gelten sie nach einem Neustart faelschlich weiter)."""
    out = dict(cfg)
    out["devices"] = [{k: v for k, v in d.items() if not str(k).startswith("_")}
                      for d in cfg.get("devices", []) if isinstance(d, dict)]
    return out


def save_config():
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_persistable(CONFIG), f, indent=1, ensure_ascii=False)
    if not IS_WIN:
        os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_FILE)


def find_device(name):
    for d in CONFIG.get("devices", []):
        if d.get("name") == name:
            return d
    return None


def effective_sn(d, st_sn, props=None):
    """Seriennummer fuer den Report: vom Geraet gemeldet, sonst aus der Konfiguration, sonst aus dem Report-Inhalt,
    zuletzt die deviceId aus dem Topic. Manche Geraete/Firmware (z. B. Hyper) melden `sn` nie selbst; Surfers Controller
    braucht nur eine stabile, nicht leere Kennung (er schickt sie beim Schreiben zurueck, die Bridge ordnet nach Geraetename zu)."""
    if st_sn:
        return str(st_sn)
    for v in ((d or {}).get("sn"), (props or {}).get("snNumber"), (props or {}).get("sn"), (d or {}).get("deviceId")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def derive_hyper_acmode(props):
    """Hyper: wird ueber deviceAutomation/hemsEP gesteuert, nicht ueber acMode, und meldet beim Entladen weiter acMode 1.
    Surfers Controller nimmt je nach acMode nur EINEN der beiden Leistungswerte und rechnet sonst mit 0 W Ist-Leistung
    (Thomas #6: Soll nur halb so hoch wie noetig). Daher acMode aus der gemeldeten Leistung ableiten (Vorschlag Surfer):
    Netzbezug > 0 -> 1, Abgabe > 0 -> 2. Bei 0/0 oder ohne Leistungswerte bleibt der gemeldete Wert."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    out, inp = num(props.get("outputHomePower")), num(props.get("gridInputPower"))
    if out is None and inp is None:
        return props
    out, inp = out or 0.0, inp or 0.0
    if inp > 0:
        props["acMode"] = 1
    elif out > 0:
        props["acMode"] = 2
    return props


def fill_aio_fields(props):
    """AIO 2400 (solarFlowAIO): meldet acMode/socLimit nie als Property (Hamsterberg #9). Der AIO kann nur entladen
    (Zendure-HA: kein AC-Laden), also gilt acMode 2. socLimit wird aus Ladestand, minSoc und socSet abgeleitet (0 normal,
    1 voll, 2 leer), aber nur wenn electricLevel vorliegt. Gemeldete Werte werden nie ueberschrieben."""
    if props.get("acMode") is None:
        props["acMode"] = 2
    if props.get("socLimit") is None and props.get("electricLevel") is not None:
        try:
            soc = float(props["electricLevel"])
            lo = float(props["minSoc"]) / 10.0 if props.get("minSoc") is not None else None
            hi = float(props["socSet"]) / 10.0 if props.get("socSet") is not None else 100.0
            props["socLimit"] = 2 if (lo is not None and soc <= lo) else 1 if soc >= hi else 0
        except (TypeError, ValueError):
            pass
    return props


def device_by_topic(prod, dev):
    for d in CONFIG.get("devices", []):
        if d.get("prodkey") == prod and d.get("deviceId") == dev:
            return d
    return None


BATTERYLESS_AFTER = 130.0   # s ohne electricLevel (>= 2 getAll-Zyklen) bis "kein Akku" angenommen wird


def is_batteryless(d, st):
    """Geraet ohne Akku (reiner Wechselrichter)? Solche Geraete melden kein electricLevel/socLimit
    und duerfen deshalb nicht am strengen Report-Check scheitern (-> sonst dauerhaft 'offline').
    Prioritaet: Config 'battery' (true/false) > kind inverter/wr > packNum == 0 > automatisch:
    nach BATTERYLESS_AFTER s Meldungen ohne je ein electricLevel."""
    b = d.get("battery")
    if b is True:
        return False
    if b is False or str(d.get("kind") or "").strip().lower() in ("inverter", "wr"):
        return True
    props = st.get("props") or {}
    try:
        if props.get("packNum") is not None and int(props.get("packNum")) == 0:
            return True
    except (TypeError, ValueError):
        pass
    if st.get("level_seen") or props.get("electricLevel") is not None:
        return False
    ft = st.get("first_ts")
    return bool(ft) and (time.time() - ft) >= BATTERYLESS_AFTER


def state_for(name):
    return STATE.setdefault(name, {"sn": "", "props": {}, "packData": [], "ts": 0.0})


# --------------------------------------------------------------------------- #
#  Cloud (wie Zendure-HA: apptoken = base64(api_url + "." + appKey))
# --------------------------------------------------------------------------- #
def cloud_device_list(apptoken):
    raw = base64.b64decode(apptoken).decode("utf-8")
    api_url, app_key = raw.rsplit(".", 1)
    ts = int(time.time())
    nonce = str(random.randint(10000, 99999))
    sign_params = {"appKey": app_key, "timestamp": ts, "nonce": nonce}
    body_str = "".join("%s%s" % (k, v) for k, v in sorted(sign_params.items()))
    sign = hashlib.sha1((SF_HAKEY + body_str + SF_HAKEY).encode()).hexdigest().upper()
    headers = {
        "Content-Type": "application/json",
        "timestamp": str(ts),
        "nonce": nonce,
        "clientid": "zenHa",
        "sign": sign,
    }
    req = Request(
        api_url.rstrip("/") + "/api/ha/deviceList",
        data=json.dumps({"appKey": app_key}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 200 or not data.get("success"):
        raise RuntimeError("Cloud: %s" % (data.get("msg") or data.get("code")))
    result = data.get("data") or {}
    return result.get("deviceList") or [], result.get("mqtt") or {}, result.get("userId")


# --------------------------------------------------------------------------- #
#  MQTT
# --------------------------------------------------------------------------- #
MQTT_CLIENT = None
MQTT_CONNECTED = False


def _rc_value(rc):
    v = getattr(rc, "value", rc)
    try:
        return int(v)
    except Exception:
        return -1


def _subscribe_topics():
    """Nur die Topics der konfigurierten Geraete abonnieren (iot/<prod>/<dev>/# und
    /<prod>/<dev>/#) - wie zendure_ha, statt den kompletten Broker ('#') mitzulesen.
    Ohne Geraete bleibt es beim Wildcard (Einrichtung/Diagnose)."""
    topics = []
    for d in CONFIG.get("devices", []):
        prod, dev = d.get("prodkey"), d.get("deviceId")
        if prod and dev:
            topics += ["iot/%s/%s/#" % (prod, dev), "/%s/%s/#" % (prod, dev)]
    return topics or ["#"]


# paho ruft on_message/on_connect im EINEN Netzwerk-Thread auf; derselbe Thread verarbeitet auch das PUBACK.
# In diesen Callbacks darf deshalb nie auf das PUBACK gewartet werden (blockiert den Empfang für die ganze
# Wartezeit, ohne Fehler). Das PUBACK kommt dort über on_publish.
_CB = threading.local()


def _mqtt_callback(fn):
    """Markiert den Aufruf als MQTT-Callback (Netzwerk-Thread): _publish_cmd wartet dort nicht auf das PUBACK."""
    def wrapper(*a, **kw):
        prev = getattr(_CB, "active", False)
        _CB.active = True
        try:
            return fn(*a, **kw)
        finally:
            _CB.active = prev
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


@_mqtt_callback
def on_mqtt_connect(client, userdata, flags, rc, *args):
    global MQTT_CONNECTED
    if _rc_value(rc) == 0:
        MQTT_CONNECTED = True
        log("MQTT verbunden: %s:%s" % (CONFIG["broker"]["host"], CONFIG["broker"]["port"]))
        try:
            for t in _subscribe_topics():
                client.subscribe(t, 0)
        except Exception as e:
            log("MQTT subscribe: %s" % e)
        _ensure_getall_poll()
        _ensure_ack_watchdog()
        # Beim Connect sofort den vollen Report anfordern (nicht erst nach 60 s)
        for dd in CONFIG.get("devices", []):
            try:
                _request_getAll(dd)
            except Exception:
                pass
    else:
        log("MQTT connect fehlgeschlagen (rc=%s)" % (rc,))


def on_mqtt_disconnect(client, userdata, *args):
    global MQTT_CONNECTED
    MQTT_CONNECTED = False
    code = 0
    for a in args:
        if isinstance(a, int) or hasattr(a, "value"):
            code = _rc_value(a)
    if code != 0:
        log("MQTT getrennt (rc=%s) - Reconnect laeuft" % code)


def _publish_raw(d, tail, obj):
    """Roh-JSON ohne Envelope auf iot/<prod>/<dev>/<tail> (z. B. register/replay, time-sync/reply)."""
    with LOCK:
        c = MQTT_CLIENT
        connected = MQTT_CONNECTED
    if c is None or not connected:
        return False
    topic = "iot/%s/%s/%s" % (d.get("prodkey", ""), d.get("deviceId", ""), tail)
    try:
        c.publish(topic, json.dumps(obj))
    except Exception as e:
        log("publish %s: %s" % (topic, e))
        return False
    return True


def _find_bound_ace(hub):
    """ACE, das per bindSn am Hub haengt (fuer das Laden ueber den Hub)."""
    hsn = hub.get("sn") or state_for(hub["name"]).get("sn", "")
    if not hsn:
        return None
    for x in CONFIG.get("devices", []):
        if x is hub or device_kind(x) != "ace":
            continue
        if str(state_for(x["name"]).get("props", {}).get("bindSn", "")) == str(hsn):
            return x
    return None


@_mqtt_callback
def on_mqtt_message(client, userdata, msg):
    try:
        topic = msg.topic
        # Optionales 'iot/'-Praefix und fuehrende '/' entfernen. Zendure sendet/antwortet
        # auf beidem: 'iot/<prod>/<dev>/<sub>' und '/<prod>/<dev>/<sub>' (zendure_ha
        # subscribed kommentarlos beides). Ohne diese Normalisierung wuerde ein
        # 'iot/'-Topic als prod='iot', dev='<prod>' fehlgeparst und die getAll-Antwort
        # (properties/read/reply) verworfen -> Report bleibt leer -> 503 -> Geraet offline.
        seg = topic
        while seg.startswith("/"):
            seg = seg[1:]
        if seg.startswith("iot/"):
            seg = seg[4:]
        parts = seg.split("/", 3)
        if len(parts) < 3:
            return
        prod, dev = parts[0], parts[1]
        sub = parts[2] if len(parts) == 3 else parts[2] + "/" + parts[3]
        if sub not in ("properties/report", "properties/read/reply", "properties/energy",
                       "register", "time-sync", "function/invoke/reply", "properties/write/reply"):
            return
        d = device_by_topic(prod, dev)
        if not d:
            return
        payload = json.loads(msg.payload.decode("utf-8", "replace"))
        if not isinstance(payload, dict):
            return

        # ---- Protokoll-Antworten (Geraet fragt, Host antwortet) ----
        if sub == "register":
            tok = (payload.get("params") or {}).get("token")
            _publish_raw(d, "register/replay", {
                "token": tok, "result": 0,
                "params": {"result": 0, "token": tok, "userId": user_id()}})
            log("%s: register beantwortet (token %s)" % (d["name"], tok))
            return
        if sub == "time-sync":
            z = time.strftime("%z") or "+0000"
            _publish_raw(d, "time-sync/reply", {
                "zoneOffset": z[:3] + ":" + z[3:], "timestamp": int(time.time()),
                "userId": user_id(), "messageId": payload.get("messageId", "none")})
            return
        if sub in ("function/invoke/reply", "properties/write/reply"):
            mid = _mid(payload.get("messageId"))
            if _reply_rejected(payload):
                _pending_reject(mid, sub)
                d["_ackSeen"] = True     # das Geraet antwortet (auch mit Ablehnung)
                log("%s: Befehl ABGELEHNT (success %s, messageId %s)" % (d["name"], payload.get("success"), mid))
                return
            if _pending_ack(mid, sub) or (mid is not None and mid == d.get("_lastMsgId")):
                d["_lastAck"] = time.time()
                d["_ackSeen"] = True     # Geraet quittiert -> Wartezeit/Retry sind sinnvoll
                log("%s: Befehl bestaetigt (messageId %s)" % (d["name"], mid))
            return
        if sub == "properties/energy":
            pe = payload.get("properties") or {}
            m = {}
            if "chargePower" in pe:
                m["gridInputPower"] = pe["chargePower"]
            if "outputPower" in pe:
                m["outputHomePower"] = pe["outputPower"]
            if m:
                with STATE_LOCK:
                    st = state_for(d["name"])
                    st["props"].update(m)
                    st["ts"] = time.time()
            return

        props = payload.get("properties")
        with STATE_LOCK:
            st = state_for(d["name"])
            if isinstance(props, dict):
                st["props"].update(props)
            # packData (Zellspannung/Temperatur je Pack) separat übernehmen – egal ob in
            # `properties` oder als eigene Meldung (nur packData) → Watchdog-Zellschutz.
            # partielle Updates werden je pack-sn gemerged (nur betroffene Einträge
            # aktualisieren), damit minVol/maxTemp anderer Packs erhalten bleiben.
            pd = None
            if isinstance(props, dict) and isinstance(props.get("packData"), list):
                pd = props["packData"]
                # packData gehört nicht in properties – eigenes Feld auf gleicher Ebene
                st["props"].pop("packData", None)
            elif isinstance(payload.get("packData"), list):
                pd = payload["packData"]
            if pd is not None:
                merged = st.get("packData") if isinstance(st.get("packData"), list) else []
                by_sn = {p.get("sn"): p for p in merged if isinstance(p, dict) and p.get("sn")}
                for p in pd:
                    if not isinstance(p, dict) or not p.get("sn"):
                        continue
                    sn = p["sn"]
                    if sn in by_sn:
                        by_sn[sn].update(p)
                    else:
                        by_sn[sn] = dict(p)
                st["packData"] = list(by_sn.values())
            if payload.get("sn"):
                st["sn"] = payload["sn"]
            st["ts"] = time.time()
            st.setdefault("first_ts", st["ts"])
            if st["props"].get("electricLevel") is not None:
                st["level_seen"] = True
            STATS["reports"] += 1
        if isinstance(props, dict):
            _pending_echo(d, props)
        # Hyper: autoModel != 0 (Geraeteautomatik/Meter) ueberstimmt die Grenzen -> auf 0 setzen
        own_program = (d.get("_daActive") and d.get("hyper_proto") != "hemsep" and props.get("autoModel") == 8) \
            if isinstance(props, dict) else False
        # Eigenes Geraeteprogramm (deviceAutomation, autoModel 8) laeuft: nicht zuruecksetzen, sonst greift der
        # Add-on in seinen eigenen Lade-/Entladebefehl ein. Fremde Automatik (z. B. 9) wird weiter zurueckgesetzt.
        if device_kind(d) == "hyper" and isinstance(props, dict) and props.get("autoModel", 0) and not own_program:
            now = time.time()
            if now - float(d.get("_autoModelAt", 0)) > 60:
                d["_autoModelAt"] = now
                if d.get("dryRun", True):
                    log("[DRYRUN] %s: autoModel waere 0 (war %s) - nicht gesendet" % (d["name"], props.get("autoModel")))
                else:
                    _publish_cmd(d, "properties/write", {"properties": {"autoModel": 0}}, ctl=False)
                    log("Hyper %s: autoModel war %s -> auf 0 gesetzt" % (d["name"], props.get("autoModel")))
    except Exception as e:
        log("MQTT message Fehler: %s" % e)


def mqtt_stop():
    global MQTT_CLIENT, MQTT_CONNECTED
    with LOCK:
        c = MQTT_CLIENT
        MQTT_CLIENT = None
        MQTT_CONNECTED = False
    if c is not None:
        try:
            c.loop_stop()
            c.disconnect()
        except Exception:
            pass


def mqtt_start():
    global MQTT_CLIENT
    mqtt_stop()
    if mqtt is None:
        log("paho-mqtt fehlt - MQTT-Client nicht gestartet")
        return
    b = CONFIG["broker"]
    if not b.get("host"):
        return
    try:
        try:
            api_ver = getattr(mqtt, "CallbackAPIVersion", None)
            if api_ver is not None:
                c = mqtt.Client(api_ver.VERSION2, client_id="zendure-addon-%04x" % random.getrandbits(16))
            else:
                c = mqtt.Client(client_id="zendure-addon-%04x" % random.getrandbits(16))
        except TypeError:
            c = mqtt.Client()
        if b.get("user"):
            c.username_pw_set(b["user"], b.get("password") or None)
        c.on_connect = on_mqtt_connect
        c.on_message = on_mqtt_message
        c.on_publish = on_mqtt_publish
        c.on_disconnect = on_mqtt_disconnect
        c.connect_async(b["host"], int(b["port"]), keepalive=30)
        c.loop_start()
        with LOCK:
            MQTT_CLIENT = c
        log("MQTT-Client gestartet -> %s:%s" % (b["host"], b["port"]))
    except Exception as e:
        log("MQTT-Start Fehler: %s" % e)


# ---- Befehle je Geraetetyp (wie Zendure-HA: Hyper = hemsEP, AIO/Ace = deviceAutomation, Hub, Standard) ----
# prodkey (lower) -> Typ; laesst sich je Geraet mit "kind" in addon_config.json ueberschreiben
PROD_KIND = {
    "gda3tb": "hyper", "b3dxda": "hyper", "ja72u0": "hyper",
    "73bktv": "hub", "a8yh63": "hub",
    "ywf7hv": "aio",
    "8bm93h": "ace",
}
MSG_SEQ = [0]
MSG_LOCK = threading.Lock()
ACE_LOCK = threading.Lock()
ACE_PENDING = {}
ACE_WRITE_INTERVAL = 30

# ---- QoS-1/Ack-Tracking: verlorene Steuer-Befehle erkennen und 1x wiederholen (Surfer #8) ----
# PENDING[msgId] = {"d": name, "deviceId": str, "topic": str, "cmd": dict, "ts": float,
#                    "puback": bool, "acked": bool, "tries": int, "log": str}
PENDING = {}
PENDING_LOCK = threading.Lock()
PENDING_RETRY_SEC = 8.0   # ohne Geräte-Ack nach dieser Zeit: 1x Re-Send
PENDING_MAX_TRIES = 2     # Sendungen insgesamt: Original + 1 Wiederholung (tries zaehlt die Sendungen, Start 1)
PENDING_MAX_AGE = 120.0   # aufräumen
PUBLISH_WAIT_S = 5.0      # max. Wartezeit auf das PUBACK des Brokers (nur AUSSERHALB der MQTT-Callbacks)
ACK_WAIT_S = 2.0          # max. Wartezeit auf die Geräte-Quittung (nur wenn das Gerät schon einmal quittiert hat)


def _pending_register(d, topic, command, msgid, mqtt_mid=None):
    with PENDING_LOCK:
        PENDING[msgid] = {"d": d.get("name"), "deviceId": str(d.get("deviceId")),
                          "topic": topic, "cmd": command, "ts": time.time(),
                          "puback": False, "acked": False, "rejected": False, "tries": 1, "mqtt_mid": mqtt_mid, "ack_by": ""}


def _mid(v):
    """messageId vereinheitlichen (Geraete echoen mal int, mal str)."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _pending_ack(messageId, by):
    """Markiert den offenen Befehl als bestaetigt. True, wenn er bekannt war."""
    with PENDING_LOCK:
        p = PENDING.get(messageId)
        if p:
            p["acked"] = True
            p["ack_by"] = by
            return True
    return False


def _pending_echo(d, props):
    """Report-Abgleich (Sollwert <-> gemeldeter Ist-Wert): spiegelt ein Report alle Werte eines
    offenen properties/write wider, gilt der Befehl als angekommen - auch bei Firmware, die
    keine write/reply schickt."""
    with PENDING_LOCK:
        for p in PENDING.values():
            if p["acked"] or p["d"] != d.get("name") or not p["topic"].endswith("properties/write"):
                continue
            want = (p["cmd"].get("properties") or {})
            if want and all(not isinstance(v, (list, dict)) and props.get(k) == v for k, v in want.items()):
                p["acked"] = True
                p["ack_by"] = "report"
                d["_ackSeen"] = True


def _pending_reject(messageId, by):
    """Geraet hat den Befehl mit success 0 abgelehnt: gilt als beantwortet (kein Re-Send), aber nicht als Erfolg."""
    with PENDING_LOCK:
        p = PENDING.get(messageId)
        if p:
            p["acked"] = True
            p["rejected"] = True
            p["ack_by"] = by
            return True
    return False


def _reply_rejected(payload):
    """True, wenn die Quittung ausdruecklich success 0/false meldet (fehlendes Feld = nicht abgelehnt)."""
    v = payload.get("success")
    if v is None:
        return False
    return v in (0, False, "0", "false", "False", "FALSE")


def on_mqtt_publish(client, userdata, mid, *args):
    """paho on_publish (PUBACK vom Broker): Befehl als beim Broker angekommen markieren.
    Gilt fuer Sendungen aus MQTT-Callbacks, bei denen nicht gewartet werden darf."""
    with PENDING_LOCK:
        for p in PENDING.values():
            if p.get("mqtt_mid") == mid and not p["puback"]:
                p["puback"] = True


def _is_published(res):
    fn = getattr(res, "is_published", None)
    return True if fn is None else bool(fn())


def _pending_puback(messageId):
    with PENDING_LOCK:
        p = PENDING.get(messageId)
        if p:
            p["puback"] = True


def _pending_settle(messageId):
    with PENDING_LOCK:
        PENDING.pop(messageId, None)


def device_kind(d):
    k = str(d.get("kind") or "").strip().lower()
    if k:
        return k
    pk = str(d.get("prodkey") or "").strip().lower()
    if pk in PROD_KIND:
        return PROD_KIND[pk]
    p = str(d.get("product") or "").lower()
    for name in ("hyper", "hub", "aio", "ace"):
        if name in p:
            return name
    return "solarflow"


def _publish_cmd(d, topic_tail, command, ctl=True):
    """JSON-Befehl mit Zendure-Envelope (messageId/timestamp/deviceId) auf iot/<prod>/<dev>/<tail>.
    ctl=False: Hilfsbefehl (z. B. autoModel-Reset), zaehlt nicht als juengster Steuerbefehl und verdraengt
    daher keine Wiederholung eines noch unquittierten Lade-/Entladebefehls.
    Aus MQTT-Callbacks wird nie auf das PUBACK gewartet (siehe _CB); sonst wartet der Aufruf die volle Zeit,
    weil der Netzwerk-Thread das PUBACK erst nach dem Callback lesen kann. Ausserhalb gilt: ohne PUBACK = Fehler."""
    with LOCK:
        c = MQTT_CLIENT
        connected = MQTT_CONNECTED
    if c is None or not connected:
        return False, "MQTT nicht verbunden"
    with MSG_LOCK:
        MSG_SEQ[0] += 1
        mid = MSG_SEQ[0]
    command["messageId"] = mid
    command["timestamp"] = int(time.time())
    command["deviceId"] = d.get("deviceId", "")
    d["_lastMsgId"] = mid
    if ctl and topic_tail != "properties/read":
        d["_ctlMsgId"] = mid      # juengster Steuerbefehl (getAll und Hilfsbefehle zaehlen nicht)
    topic = "iot/%s/%s/%s" % (d.get("prodkey", ""), d.get("deviceId", ""), topic_tail)
    try:
        # QoS 1: Broker bestaetigt per PUBACK -> Verluste werden erkannt (Surfer #8).
        res = c.publish(topic, json.dumps(command), qos=1)
        _pending_register(d, topic, command, command["messageId"], getattr(res, "mid", None))
        if getattr(_CB, "active", False):
            # Netzwerk-Thread: nicht warten. PUBACK kommt ueber on_publish; war es schon da, jetzt nachtragen.
            if _is_published(res):
                _pending_puback(command["messageId"])
            return True, topic
        try:
            res.wait_for_publish(PUBLISH_WAIT_S)
        except Exception:
            pass
        if not _is_published(res):
            # paho wirft bei Zeitablauf keinen Fehler: ohne diese Pruefung galt "kein PUBACK" als Erfolg.
            return False, "MQTT-Publish vom Broker nicht bestätigt (Zeitüberschreitung)"
        _pending_puback(command["messageId"])
    except Exception as e:
        return False, str(e)
    return True, topic


def _request_getAll(d):
    """Vollen Report aktiv anfordern (wie zendure_ha: properties/read mit getAll).
    Manche Geräte/Firmware (z.B. Hyper 3.1.3) pushen acMode/socLimit/sn sonst nie -
    die Bridge waere sonst auf den passiven Report angewiesen und der Controller
    sieht unvollstaendige Daten (Regression #6/#9)."""
    return _publish_cmd(d, "properties/read", {"properties": ["getAll"]})


_GETALL_INTERVAL = 60.0

# Veraltete Werte: Meldet ein Geraet laenger als stale_after_s nichts mehr (auch nicht auf den getAll-Poll alle 60 s),
# antwortet der Report mit 503 statt die zuletzt gemerkten Werte ewig mit 200 auszuliefern - sonst merkt der Controller
# den Ausfall nicht (Surfer #8). 0 = aus. Standard 300 s = mehrere unbeantwortete getAll-Abfragen.
STALE_AFTER_DEFAULT = 300.0
_STALE_SEEN = {}     # name -> True, solange 503 wegen veraltet ausgeliefert wird (nur fuer Log-Meldung beim Wechsel)

def _stale_limit():
    try:
        v = float(CONFIG.get("stale_after_s", STALE_AFTER_DEFAULT))
    except (TypeError, ValueError):
        v = STALE_AFTER_DEFAULT
    return v if v > 0 else 0.0

def is_stale(ts, now=None):
    """True, wenn der letzte Report aelter als das Limit ist (ts 0/None = noch nie gemeldet -> nicht 'veraltet')."""
    lim = _stale_limit()
    if not lim or not ts:
        return False
    return ((now if now is not None else time.time()) - ts) > lim


def _getall_poll():
    """Periodisch properties/read (getAll) fuer alle gerouteten Geraete senden.
    wie zendure_ha alle 60 s; assertet, dass die Kernfelder irgendwann ankommen."""
    while True:
        with LOCK:
            c = MQTT_CLIENT
            connected = MQTT_CONNECTED
        if c is not None and connected:
            for dd in CONFIG.get("devices", []):
                try:
                    _request_getAll(dd)
                except Exception:
                    pass
        time.sleep(_GETALL_INTERVAL)


_poll_thread = None


def _ensure_getall_poll():
    global _poll_thread
    if _poll_thread is not None and _poll_thread.is_alive():
        return
    _poll_thread = threading.Thread(target=_getall_poll, daemon=True, name="getall-poll")
    _poll_thread.start()


def _ack_collect(now):
    """Offene Steuer-Befehle bestimmen, die wiederholt werden sollen (testbar, ohne Thread)."""
    to_resend = []
    with PENDING_LOCK:
        stale = []
        for m, p in list(PENDING.items()):
            if not (p["puback"] and not p["acked"] and now - p["ts"] > PENDING_RETRY_SEC
                    and p["tries"] < PENDING_MAX_TRIES
                    and any(t in p["topic"] for t in ("properties/write", "function/invoke"))):
                continue
            dd = find_device(p["d"])
            # Nur wiederholen, wenn (a) das Geraet nachweislich Befehle quittiert (sonst waere
            # jeder Write ein doppelter Flash-Write) und (b) der Befehl nicht durch einen
            # neueren Sollwert ueberholt wurde (sonst wuerde ein alter Wert den neuen ueberschreiben).
            if dd is None or not dd.get("_ackSeen") or dd.get("_ctlMsgId") != m:
                continue
            stale.append(m)
        for m in stale:
            p = PENDING[m]
            p["tries"] += 1
            p["ts"] = now
            to_resend.append((m, dict(p)))
        # aufräumen abgelaufener Einträge
        expired = [m for m, p in list(PENDING.items()) if now - p["ts"] > PENDING_MAX_AGE]
        for m in expired:
            PENDING.pop(m, None)
    return to_resend


def _ack_watchdog():
    """QoS-1-Wächter: offene Steuer-Befehle ohne Geräte-Ack nach Timeout 1x wiederholen.
    PUBACK (Broker) allein gilt nicht als Erfolg - erst wenn das Gerät antwortet. Nur
    Steuer-Topics (properties/write, function/invoke), nicht getAll-Read."""
    while True:
        to_resend = _ack_collect(time.time())
        # Re-Send außerhalb des Locks
        for m, p in to_resend:
            with LOCK:
                c = MQTT_CLIENT
                connected = MQTT_CONNECTED
            if c is None or not connected:
                continue
            try:
                c.publish(p["topic"], json.dumps(p["cmd"]), qos=1)
                log("%s: Befehl ohne Bestätigung 1x wiederholt (messageId %s)" % (p["d"], m))
            except Exception as e:
                log("%s: Re-Send fehlgeschlagen: %s" % (p["d"], e))
        time.sleep(2.0)


_ack_thread = None


def _ensure_ack_watchdog():
    global _ack_thread
    if _ack_thread is not None and _ack_thread.is_alive():
        return
    _ack_thread = threading.Thread(target=_ack_watchdog, daemon=True, name="ack-watchdog")
    _ack_thread.start()


def _limits_props(watts):
    """zenSDK-Grenzen (wie Zendure-HA _limits): acMode 1 laedt (inputLimit), 2 entlaedt (outputLimit)."""
    if watts == 0:
        return {"acMode": 2, "outputLimit": 0, "inputLimit": 0}
    if watts < 0:
        return {"acMode": 1, "outputLimit": 0, "inputLimit": -watts}
    return {"acMode": 2, "outputLimit": watts, "inputLimit": 0}


def _auto_off(d):
    """deviceAutomation 'aus' (autoModel 0) - Standby/Power-off (wie Zendure-HA V2 power_off)."""
    d["_daActive"] = False
    return _publish_cmd(d, "function/invoke", {
        "function": "deviceAutomation", "deviceKey": d.get("deviceId", ""),
        "arguments": [{"autoModelProgram": 0,
                       "autoModelValue": {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": 0},
                       "msgType": 1, "autoModel": 0}]})


def _ace_is_paired(d):
    """ACE 1500: an einen Hub gebunden? (bindSn aus dem Report, nicht leer/'-1')"""
    st = state_for(d["name"]).get("props", {})
    b = str(st.get("bindSn", "") or "").strip()
    return bool(b) and b != "-1"


def _da(d, program, value, auto_model):
    d["_daActive"] = bool(program)     # eigenes Geraeteprogramm laeuft (Laden/Entladen) bzw. ist aus
    return _publish_cmd(d, "function/invoke", {
        "function": "deviceAutomation", "deviceKey": d.get("deviceId", ""),
        "arguments": [{"autoModelProgram": program, "autoModelValue": value,
                       "msgType": 1, "autoModel": auto_model}]})


def _ace_key(d):
    return (str(d.get("prodkey", "")), str(d.get("deviceId", "")))


def _ace_send_limit(d, target):
    _auto_off(d)
    ok, info = _publish_cmd(d, "properties/write", {"properties": {"inputLimit": target}})
    if ok:
        d["_ace_il"], d["_ace_t"] = target, time.time()
    return ok, info


def _ace_queue_limit(d, target, delay):
    key = _ace_key(d)
    with ACE_LOCK:
        pending = ACE_PENDING.get(key)
        if pending:
            pending["target"] = target
            return
        timer = threading.Timer(max(0.1, delay), _ace_flush_limit, args=(key,))
        timer.daemon = True
        ACE_PENDING[key] = {"device": d, "target": target, "timer": timer}
        timer.start()


def _ace_clear_pending(key):
    with ACE_LOCK:
        pending = ACE_PENDING.pop(key, None)
    if pending:
        pending["timer"].cancel()


def _ace_flush_limit(key):
    with ACE_LOCK:
        pending = ACE_PENDING.pop(key, None)
    if not pending:
        return
    d, target = pending["device"], pending["target"]
    if find_device(d.get("name")) is not d or d.get("dryRun", True):
        log("ACE %s: wartender inputLimit-Write verworfen (Geraet entfernt oder dryRun)" % d.get("name", ""))
        return
    if d.get("_ace_il") == target:
        return
    remaining = ACE_WRITE_INTERVAL - (time.time() - float(d.get("_ace_t", 0)))
    if d.get("_ace_il") is not None and remaining > 0:
        _ace_queue_limit(d, target, remaining)
        return
    ok, info = _ace_send_limit(d, target)
    if not ok:
        log("ACE %s: wartender inputLimit-Write fehlgeschlagen (%s), neuer Versuch in 5 s" %
            (d.get("name", ""), info))
        _ace_queue_limit(d, target, 5)


def _ace_cancel_pending():
    with ACE_LOCK:
        pending = list(ACE_PENDING.values())
        ACE_PENDING.clear()
    for item in pending:
        item["timer"].cancel()


def mqtt_send_power(d, watts):
    """Setzpunkt (W, + entladen / - laden) in den geraetespezifischen MQTT-Befehl uebersetzen.
    Befehlsformen wie im aktuellen Zendure-HA (V2: devices/hyper2000.py, aio2400.py,
    ace1500.py, hub2000.py). Hyper: standardmaessig deviceAutomation; mit
    "hyper_proto": "hemsep" laesst sich das alte hemsEP-Verfahren (Zendure-HA v1) nutzen."""
    kind = device_kind(d)

    if kind == "hyper" and d.get("hyper_proto") != "hemsep":
        if watts < 0:
            return _da(d, 1, {"chargingType": 1, "price": 2, "chargingPower": -watts,
                              "prices": [1] * 24, "outPower": 0, "freq": 0}, 8)
        if watts > 0:
            return _da(d, 2, {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": watts}, 8)
        return _auto_off(d)

    if kind == "hyper":   # altes Verfahren (Zendure-HA v1): hemsEP hinter hemsState 1
        if not d.get("_hemsUp"):
            ok, _ = _publish_cmd(d, "properties/write", {"properties": {"hemsState": 1}})
            if ok:
                d["_hemsUp"] = True
                st = state_for(d["name"]).get("props", {})
                lim = {}
                if st.get("socSet") is not None:
                    lim["socSet"] = st["socSet"]
                if st.get("minSoc") is not None:
                    lim["minSoc"] = st["minSoc"]
                if lim:
                    _publish_cmd(d, "properties/write", {"properties": lim})
                log("Hyper %s: hemsState=1 gesetzt" % d["name"])
            else:
                log("Hyper %s: hemsState konnte nicht gesendet werden - Retry beim naechsten Write" % d["name"])
        if watts < 0:
            args = {"outputPower": 0, "chargePower": -watts, "freq": 0, "mode": 9, "chargeMode": 3}
        else:
            args = {"outputPower": watts, "chargePower": 0, "freq": 0, "mode": 9}
        return _publish_cmd(d, "function/invoke", {"function": "hemsEP", "arguments": args})

    if kind == "aio":
        # AIO 2400: kein AC-Laden (Zendure-HA: charge -> 0)
        if watts < 0:
            log("AIO %s: AC-Laden nicht unterstuetzt -> Standby" % d["name"])
            return _auto_off(d)
        if watts == 0:
            return _auto_off(d)
        return _da(d, 2, {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": watts}, 8)

    if kind == "ace":
        if _ace_is_paired(d):
            # paired (Hub steuert): deviceAutomation mit chargingPower/outPower
            if watts < 0:
                return _da(d, 2, {"chargingType": 1, "chargingPower": -watts, "freq": 0, "outPower": 0}, 8)
            if watts > 0:
                return _da(d, 2, {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": watts}, 8)
            return _auto_off(d)
        # standalone: autoModel 0 + direkter inputLimit-Write (50-W-Schritte, 30 s Throttle; schont Flash)
        target = int(-watts) if watts < 0 else 0     # Entladen wird nicht unterstuetzt
        target = (target // 50) * 50
        now = time.time()
        key = _ace_key(d)
        if d.get("_ace_il") == target:
            _ace_clear_pending(key)
            return True, "unveraendert"
        remaining = ACE_WRITE_INTERVAL - (now - float(d.get("_ace_t", 0)))
        if d.get("_ace_il") is not None and remaining > 0:
            _ace_queue_limit(d, target, remaining)
            log("ACE %s: inputLimit %s W vorgemerkt (naechster Write in %.1f s)" %
                (d["name"], target, remaining))
            return False, "queued until ACE write interval expires"
        return _ace_send_limit(d, target)

    if kind == "hub":
        if watts < 0:
            ace = _find_bound_ace(d)
            if ace is not None:
                return mqtt_send_power(ace, watts)
            return _auto_off(d)                 # Hub kann nicht AC-laden
        if watts == 0:
            return _auto_off(d)
        return _da(d, 2, watts, 8)              # Zahl (kein Objekt) wie V2 hub2000.py

    if kind == "legacy":
        if watts == 0:
            return _auto_off(d)
        val = {"chargingType": 1 if watts < 0 else 0, "chargingPower": max(0, -watts),
               "freq": 0, "outPower": max(0, watts)}
        return _da(d, 2, val, 8)

    # Standard (SolarFlow 800/2400 u. a. ueber MQTT): properties/write wie zenSDK
    return _publish_cmd(d, "properties/write", {"properties": _limits_props(watts)})


def _power_watts(d, props):
    """Aus (evtl. unvollstaendigen) acMode/outputLimit/inputLimit den Setzpunkt in W ableiten.
    + = entladen (Export), - = laden. Fehlende Felder kommen aus dem letzten Report."""
    st = state_for(d["name"]).get("props", {})

    def iv(v, default=0):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    have_ac = "acMode" in props
    have_out = "outputLimit" in props
    have_in = "inputLimit" in props
    if have_ac:
        ac = iv(props.get("acMode"), 1)
        if ac == 2:
            return iv(props.get("outputLimit", st.get("outputLimit", 0)))
        return -iv(props.get("inputLimit", st.get("inputLimit", 0)))
    if have_out and not have_in:
        return iv(props.get("outputLimit"))
    if have_in and not have_out:
        return -iv(props.get("inputLimit"))
    # beide ohne acMode: Vorzeichen entscheidet (wie _limits)
    out = iv(props.get("outputLimit"))
    inp = iv(props.get("inputLimit"))
    return out if out else -inp


def _wait_device_ack(d, msgid, ok_info=None):
    """Auf die Geräte-Quittung zu msgid warten (höchstens ACK_WAIT_S, und nur wenn das Gerät nachweislich
    Befehle quittiert). Returns (ok, info). Eine Ablehnung (success 0) ist ein Fehler (-> HTTP 502)."""
    deadline = time.time() + (ACK_WAIT_S if d.get("_ackSeen") else 0.0)
    while True:
        with PENDING_LOCK:
            p = PENDING.get(msgid)
            acked = bool(p and p["acked"])
            rejected = bool(p and p.get("rejected"))
        if rejected:
            return False, "vom Gerät abgelehnt (success 0, messageId %s)" % msgid
        if acked:
            return True, "Befehl bestätigt (messageId %s)" % msgid
        if time.time() >= deadline:
            break
        time.sleep(0.05)
    with PENDING_LOCK:
        p = PENDING.get(msgid)
        puback = bool(p and p["puback"])
    if puback:
        return True, "gesendet, kein Geräte-Ack (Wiederholung läuft)"
    return False, "MQTT-Publish bestätigt, aber kein Geräte-Ack"


def _publish_write_wait_ack(d, tail_cmd):
    """Steuer-Write senden und kurz den Geräte-Ack abwarten. Returns (ok, info).
    QoS 1 garantiert nur Broker-PUBACK; erst der Geräte-Ack (messageId) gilt als
    Zustellung. Fehlt er (Timeout), melden wir das - Re-Send läuft im Wächter (Surfer #8)."""
    ok, info = _publish_cmd(d, tail_cmd[0], tail_cmd[1])
    if not ok:
        return False, info
    # Nur warten, wenn das Geraet Befehle nachweislich quittiert; sonst blockiert jeder Write
    # den HTTP-Aufruf des Controllers fuer nichts (Timeout-Risiko in Surfers Suite).
    return _wait_device_ack(d, tail_cmd[1].get("messageId"))


def mqtt_publish_write(d, props):
    """zenSDK-Write ({acMode/outputLimit/inputLimit/...}) -> geraetespezifischer MQTT-Befehl."""
    if any(k in props for k in ("acMode", "outputLimit", "inputLimit")):
        if device_kind(d) == "solarflow":
            # Standard/SolarFlow: Props moeglichst unveraendert durchreichen (inkl. smartMode,
            # acMode 1 fuer Standby) - die Suite sendet den fertigen zenSDK-Befehl.
            p = {}
            for k in ("acMode", "outputLimit", "inputLimit", "smartMode"):
                if k in props:
                    p[k] = props[k]
            if "acMode" not in p:
                w = _power_watts(d, props)
                p["acMode"] = 2 if w > 0 else 1
                p["outputLimit"] = max(0, w)
                p["inputLimit"] = max(0, -w)
            return _publish_write_wait_ack(d, ("properties/write", {"properties": p}))
        w = _power_watts(d, props)
        before = d.get("_ctlMsgId")
        ok, info = mqtt_send_power(d, w)
        # Laden/Entladen/Stopp: Quittung des letzten Steuerbefehls abwarten (nur bei Geraeten, die quittieren).
        # Ohne Quittung bleibt es bei 200 mit Hinweis; eine Ablehnung (success 0) wird als Fehler gemeldet.
        if ok and d.get("_ackSeen") and d.get("_ctlMsgId") not in (None, before):
            return _wait_device_ack(d, d["_ctlMsgId"])
        return ok, info
    # sonstige Eigenschaften (minSoc, socSet, gridReverse, gridOffMode ...) 1:1 als properties/write
    res = _publish_write_wait_ack(d, ("properties/write", {"properties": props}))
    # Hyper: HEMS hat eigene SoC-Kopien -> 2 s nach minSoc/socSet-Write fetchHems nachschieben
    if device_kind(d) == "hyper" and any(k in props for k in ("minSoc", "socSet")):
        threading.Timer(2.0, lambda dd=d: _publish_cmd(dd, "function/invoke",
                                                          {"function": "fetchHems", "arguments": {}}, ctl=False)).start()
    return res


# --------------------------------------------------------------------------- #
#  zenSDK-HTTP-Fassade (Port 8090)
# --------------------------------------------------------------------------- #
class FacadeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, obj):
        # Kompakt ohne Leerzeichen (surfers Controller rechnet exakte Zeichenpositionen
        # per String-Suche; `json.dumps`-Standard mit `": "` bricht dessen Parser).
        b = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0].strip("/")
        parts = path.split("/")
        if path == "" or path == "list":
            devs = [{"name": d["name"], "label": d.get("label", ""), "dryRun": bool(d.get("dryRun", True))}
                    for d in CONFIG.get("devices", [])]
            return self._send(200, {"devices": devs})
        name = parts[0]
        d = find_device(name)
        if not d:
            return self._send(404, {"error": "unknown device", "name": name})
        if len(parts) == 3 and parts[1] == "properties" and parts[2] == "report":
            with STATE_LOCK:      # Schnappschuss: MQTT-Thread aendert den State parallel
                _s = state_for(name)
                st = {"sn": _s["sn"], "props": dict(_s["props"]), "ts": _s.get("ts"),
                      "first_ts": _s.get("first_ts"), "level_seen": _s.get("level_seen"),
                      "packData": ([dict(x) for x in _s["packData"] if isinstance(x, dict)]
                                   if isinstance(_s.get("packData"), list) else None)}
            p = st["props"]
            st["sn"] = effective_sn(d, st["sn"], p)
            # Strenger Report-Check: Erst 200, wenn Seriennummer und die Kernpflichtwerte
            # (electricLevel/acMode/socLimit) einmal angekommen sind. Das ist die Schnittstelle,
            # die Surfers Controller erwartet - er baut aus unvollstaendigen Werten sonst falsche
            # Ist-Daten und kann Lade/Entlade-Richtung nicht zuordnen.
            # Damit das Gerät trotzdem nicht dauerhaft unsichtbar bleibt, holt die Bridge den
            # vollen Report aktiv per `properties/read` mit getAll (beim Connect + alle 60 s) -
            # die Kernfelder kommen also zwingend an (wie zendure_ha). outputHomePower/gridInputPower
            # sind bewusst NICHT Pflicht: sie kommen nur aus properties/energy und koennen bei
            # manchen Geraeten/Firmware (z.B. Hyper 3.1.3) dauerhaft fehlen.
            required = ("electricLevel", "acMode", "socLimit")
            if p and is_batteryless(d, st):
                # Geraet ohne Akku: Surfers Controller erwartet trotzdem electricLevel/socLimit/acMode.
                # 100 % + socLimit 1 (voll) = nie laden, Entladen/Einspeisung bleibt moeglich.
                for k, v in (("electricLevel", 100), ("socLimit", 1), ("acMode", 2)):
                    if p.get(k) is None:
                        p[k] = v
                required = ()
            if p and device_kind(d) == "aio":
                fill_aio_fields(p)
            elif p and device_kind(d) == "hyper":
                derive_hyper_acmode(p)
            if p and is_stale(st.get("ts")):
                age = int(time.time() - st["ts"])
                if not _STALE_SEEN.get(name):
                    _STALE_SEEN[name] = True
                    log("%s: seit %d s keine Meldung (Limit %d s) -> Report 503 (veraltet)" % (name, age, int(_stale_limit())))
                return self._send(503, {"error": "report veraltet", "age": age, "max": int(_stale_limit())})
            if _STALE_SEEN.pop(name, None):
                log("%s: meldet wieder -> Report wieder 200" % name)
            if not st["sn"] or not p or any(p.get(k) is None for k in required):
                missing = [k for k in required if p.get(k) is None]
                if not p:
                    return self._send(503, {"error": "no report yet"})
                return self._send(503, {"error": "report unvollstaendig", "missing": missing, "sn": bool(st["sn"])})
            # packData auf gleicher Ebene wie properties liefern (wie das echte Gerät) –
            # nicht in properties verschachtelt, sonst erkennt zendash/der Controller es nicht
            # und der Watchdog-Zellschutz bleibt blind (Surfer #8).
            resp = {"sn": st["sn"], "properties": p}
            if st.get("packData") is not None:
                resp["packData"] = st["packData"]
            return self._send(200, resp)
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0].strip("/")
        parts = path.split("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = {}
        if len(parts) == 3 and parts[1] == "properties" and parts[2] == "write":
            d = find_device(parts[0])
            if not d:
                return self._send(404, {"error": "unknown device"})
            props = body.get("properties") if isinstance(body, dict) else None
            if not isinstance(props, dict):
                return self._send(400, {"error": "properties fehlen"})
            if d.get("dryRun", True):
                STATS["dryrun_writes"] += 1
                log("[DRYRUN] %s write %s" % (d["name"], json.dumps(props, ensure_ascii=False)))
                return self._send(200, {"success": True, "dryRun": True})
            ok, info = mqtt_publish_write(d, props)
            STATS["writes"] += 1 if ok else 0
            log("WRITE %s %s -> %s" % (d["name"], json.dumps(props, ensure_ascii=False), info))
            # Write-Fehler als 502 melden, damit ein fehlgeschlagener Befehl sichtbar wird
            # und nicht still verloren geht (Surfer #8: Erreichbarkeit haengt am Report-GET,
            # ein Schreib-502 stuft das Geraet NICHT als offline ein - die fruehere Sorge
            # war unbegruendet). Erfolg/queued wird als 200 mit info gemeldet.
            # Write-Ergebnis: 200 bei Erfolg bzw. „queued until“ (ACE-Rate-Limit, nur Verzoegerung),
            # 502 bei echtem Fehler (Befehl nicht zustellbar) - damit keine Fehler still verloren
            # gehen (Surfer #8: Erreichbarkeit haengt am Report-GET, ein Schreib-502 stuft das
            # Geraet NICHT als offline ein).
            if not ok and not info.startswith("queued until"):
                return self._send(502, {"success": False, "error": info})
            return self._send(200, {"success": ok, "info": info})
        return self._send(404, {"error": "not found"})


# --------------------------------------------------------------------------- #
#  System / Suite
# --------------------------------------------------------------------------- #
def suite_dir():
    cands = [os.environ.get("ZENDURE_SUITE_DIR"),
             os.path.join(os.path.expanduser("~"), "zendure"),
             "/opt/zendure"]
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "zendash_watch_API_ZenSDK")):
            return c
    return None


def suite_check():
    d = suite_dir()
    if not d:
        return {"installed": False, "dir": ""}
    ver = ""
    try:
        with open(os.path.join(d, "install.json"), "r", encoding="utf-8") as f:
            ver = json.load(f).get("version", "")
    except Exception:
        pass
    return {"installed": True, "dir": d, "version": ver}


def run_cmd(cmd, timeout=600, cwd=None):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                           cwd=cwd, text=True, errors="replace")
        return p.returncode, (p.stdout or "").strip()
    except FileNotFoundError:
        return 127, "Befehl nicht gefunden: %s" % (cmd[0] if isinstance(cmd, (list, tuple)) else cmd)
    except Exception as e:
        return 1, str(e)


HELPER = "/usr/local/sbin/zendure-addon-helper"


def priv_cmd(args):
    """Befehl mit root-Rechten: direkt (root), ueber sudo-Helper (Linux) oder ohne."""
    if IS_WIN:
        return list(args)
    if os.geteuid() == 0:
        return list(args)
    if os.path.exists(HELPER):
        return ["sudo", "-n", HELPER] + list(args)
    return None


def sys_checks():
    items = []
    items.append({"id": "python", "name": "Python 3", "ok": sys.version_info >= (3, 8),
                  "detail": platform.python_version()})
    items.append({"id": "paho", "name": "paho-mqtt", "ok": mqtt is not None,
                  "detail": "installiert" if mqtt is not None else "fehlt"})
    mq = shutil.which("mosquitto")
    if IS_WIN and not mq:
        for p in (r"C:\Program Files\mosquitto\mosquitto.exe", r"C:\Program Files (x86)\mosquitto\mosquitto.exe"):
            if os.path.exists(p):
                mq = p
                break
    items.append({"id": "mosquitto", "name": "Mosquitto (Broker)", "ok": bool(mq), "detail": mq or "fehlt"})
    running = False
    if IS_WIN:
        rc, out = run_cmd(["sc", "query", "mosquitto"], timeout=10)
        running = "RUNNING" in (out or "").upper()
    else:
        rc, out = run_cmd(["systemctl", "is-active", "mosquitto"], timeout=10)
        running = out.strip() == "active"
    items.append({"id": "mosquitto_running", "name": "Mosquitto läuft", "ok": running,
                  "detail": "aktiv" if running else "nicht aktiv"})
    items.append({"id": "git", "name": "git", "ok": bool(shutil.which("git")), "detail": shutil.which("git") or "fehlt"})
    s = suite_check()
    items.append({"id": "suite", "name": "Surfer-Suite", "ok": s["installed"],
                  "detail": (s["dir"] + " (v" + str(s.get("version", "?")) + ")") if s["installed"] else "fehlt"})
    return items


def latest_release_tag(repo, api="https://api.github.com/repos/%s/releases/latest"):
    """Neuestes veroeffentlichtes Release-Tag (ueber die GitHub-API).
    main ist nicht zwingend getestet - wir holen grundsaetzlich nur aus Releases
    (wie Surfer es fordert), nie von main.
    /releases/latest liefert NUR das neueste *stabile* Release; da dieses Projekt
    (bislang) als alpha/prerelease laeuft, falen wir auf die volle Liste zurueck
    und nehmen das neueste nicht-Draft-Release (auch prerelease)."""
    def _get(url):
        req = Request(url, headers={"Accept": "application/vnd.github+json",
                                    "User-Agent": "zendure-addon"})
        with urlopen(req, timeout=20) as r:
            return json.load(r)
    try:
        data = _get(api % repo)
        if data.get("tag_name"):
            return data["tag_name"]
    except Exception as e:
        log("latest_release_tag(%s) latest: %s" % (repo, e))
    try:
        data = _get("https://api.github.com/repos/%s/releases?per_page=100" % repo)
        if isinstance(data, list):
            # GitHub sortiert die Liste NICHT nach Datum (alpha.10 stand hinter alpha.5) ->
            # das neueste Release explizit nach Veroeffentlichungsdatum waehlen.
            cands = [r for r in data if not r.get("draft") and r.get("tag_name")]
            if cands:
                return max(cands, key=lambda r: r.get("published_at") or r.get("created_at") or "")["tag_name"]
    except Exception as e:
        log("latest_release_tag(%s) list: %s" % (repo, e))
    return None


def suite_fetch():
    """Surfer-Suite aus dem neuesten Release holen (zendure_suite.zip Artefakt -> ~/zendure)."""
    if suite_check()["installed"]:
        return True, "Suite ist schon da: " + suite_dir()
    tag = latest_release_tag("surfer1264/Zendure-Stuff")
    if not tag:
        return False, "Konnte neuestes Release-Tag nicht ermitteln (Fehler/OFFLINE)"
    target = os.environ.get("ZENDURE_SUITE_DIR") or os.path.join(os.path.expanduser("~"), "zendure")
    # Ziel: das Release-Artefakt zendure_suite.zip (700 kB, nur der getestete Stand).
    # Das komplette Zendure-Stuff-Repo (oder main) wird bewusst NICHT geholt.
    urls = [
        "https://github.com/surfer1264/Zendure-Stuff/releases/download/%s/zendure_suite.zip" % tag,
        "https://codeload.github.com/surfer1264/Zendure-Stuff/zip/refs/tags/%s" % tag,
    ]
    tmp = tempfile.mkdtemp(prefix="zendure-suite-")
    try:
        import zipfile
        last_err = None
        src = None
        for u in urls:
            try:
                z = os.path.join(tmp, "suite.zip")
                with urlopen(u, timeout=120) as r, open(z, "wb") as f:
                    f.write(r.read())
                ex = os.path.join(tmp, "ex")          # eigener Ordner: suite.zip landet nicht im Ziel
                shutil.rmtree(ex, ignore_errors=True)
                os.makedirs(ex)
                with zipfile.ZipFile(z) as zf:
                    zf.extractall(ex)
                # Artefakt zendure_suite.zip: Inhalte liegen auf der Root-Ebene direkt
                # (Controller/, Script_poller/, zendash_watch_API_ZenSDK/, stat/, suite.json)
                # – dort gibt es KEIN `shelly_script`. Source-ZIP-Fallback: Unterordner
                # `shelly_script`. Erkennung ueber den Marker `zendash_watch_API_ZenSDK`
                # (gleiches Kriterium wie suite_dir/suite_check).
                root_has_marker = os.path.isdir(os.path.join(ex, "zendash_watch_API_ZenSDK"))
                if root_has_marker:
                    src = ex
                    break
                for root, dirs, files in os.walk(ex):
                    if os.path.basename(root) in ("zendash_watch_API_ZenSDK", "shelly_script"):
                        # bei shelly_script nimmt man den Ordner selbst, sonst den Elternordner
                        find_root = os.path.dirname(root)
                        sub = "shelly_script" if os.path.basename(root) == "shelly_script" else ""
                        if os.path.isdir(os.path.join(find_root, "zendash_watch_API_ZenSDK")):
                            src = find_root
                        else:
                            src = root
                        break
                if src:
                    break
            except Exception as e:
                last_err = e
        if not src:
            return False, "Suite-ZIP aus Release %s konnte nicht entpackt werden: %s" % (tag, last_err)
        shutil.copytree(src, target, dirs_exist_ok=True)
        log("Surfer-Suite (Release %s) nach %s kopiert" % (tag, target))
        return True, "Surfer-Suite (v%s) geholt: %s" % (tag, target)
    except Exception as e:
        return False, "Fehler: %s" % e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def suite_install_system():
    """Systemabhaengigkeiten der Suite (Python-Pakete)."""
    if IS_WIN:
        return True, "(Windows) Python-Pakete prueft der Configurator beim Start"
    return sys_install(["paho", "suite"])


def sys_install(ids):
    """Fehlende Systempakete installieren (braucht Rechte)."""
    outs = []
    if IS_WIN:
        # Windows: winget fuer Mosquitto, pip fuer paho
        if "paho" in ids:
            rc, out = run_cmd([sys.executable, "-m", "pip", "install", "--user", "paho-mqtt"], timeout=300)
            outs.append(out[-800:])
        if "mosquitto" in ids or "mosquitto_running" in ids:
            rc, out = run_cmd(["winget", "install", "-e", "--id", "EclipseFoundation.Mosquitto",
                               "--accept-package-agreements", "--accept-source-agreements"], timeout=600)
            outs.append(out[-800:])
        return True, "\n".join(outs)
    if "paho" in ids:
        cmd = priv_cmd(["install-paho"])
        if cmd is None:
            return False, "keine root-Rechte (install.sh mit sudo starten)"
        rc, out = run_cmd(cmd, timeout=300)
        outs.append(out[-800:])
    if "mosquitto" in ids or "mosquitto_running" in ids:
        cmd = priv_cmd(["install-mosquitto"])
        if cmd is None:
            return False, "keine root-Rechte (install.sh mit sudo starten)"
        rc, out = run_cmd(cmd, timeout=600)
        outs.append(out[-800:])
    if "suite" in ids:
        # pip-Pakete der Suite (grob): nur Hinweis
        outs.append("(Suite-Python-Pakete: siehe Surfer-Installer)")
    return True, "\n".join(o for o in outs if o)


# --------------------------------------------------------------------------- #
#  Updater (Release-bezogen): neuestes Release-Tag dieses Add-ons holen und einspielen
# --------------------------------------------------------------------------- #
def update_addon():
    """Holt das neueste Release-Tag dieses Add-ons von GitHub (codeload-ZIP) und
    ersetzt die Programmdateien im APP_DIR. addon_config.json bleibt erhalten.
    Linux: startet den systemd-Dienst danach neu.
    Es wird bewusst NUR aus einem veroeffentlichten Release geholt, nie von main
    (main ist nicht zwingend getestet - wie auch Surfer es fordert)."""
    tmp = tempfile.mkdtemp(prefix="zendure-addon-update-")
    try:
        tag = latest_release_tag("3IUN/zendure-shelly-suite-addon-mqtt")
        if not tag:
            return False, "Kein Release-Tag gefunden (Fehler/OFFLINE)"
        import zipfile
        z = os.path.join(tmp, "app.zip")
        zip_url = "https://codeload.github.com/3IUN/zendure-shelly-suite-addon-mqtt/zip/refs/tags/%s" % tag
        with urlopen(zip_url, timeout=120) as r, open(z, "wb") as f:
            f.write(r.read())
        with zipfile.ZipFile(z) as zf:
            zf.extractall(tmp)
        src = None
        # GitHub entfernt im Archiv-Ordnernamen ein fuehrendes "v" (Tag v0.2.0 -> repo-0.2.0)
        tops = ("zendure-shelly-suite-addon-mqtt-%s" % tag,
                "zendure-shelly-suite-addon-mqtt-%s" % tag.lstrip("vV"),
                "zendure-shelly-suite-addon-mqtt-main")
        for root, dirs, files in os.walk(tmp):
            if os.path.basename(root) in tops:
                src = root
                break
        if not src:   # Fallback: einziger Top-Level-Ordner im ZIP mit addon.py
            for e in os.listdir(tmp):
                if os.path.isfile(os.path.join(tmp, e, "addon.py")):
                    src = os.path.join(tmp, e)
                    break
        if not src:
            return False, "Repo-Ordner nicht im ZIP gefunden"
        log("Update: Release %s wird eingespielt" % tag)

        keep = {"addon_config.json"}
        replaced = []
        for f in os.listdir(src):
            full = os.path.join(src, f)
            if f in keep or not os.path.isfile(full):
                continue
            shutil.copy2(full, os.path.join(APP_DIR, f))
            replaced.append(f)
        log("Update: %d Datei(en) ersetzt (%s)" % (len(replaced), ", ".join(replaced)))

        if not IS_WIN and not platform.system().lower().startswith("darwin"):
            # Der Dienst laeuft als normaler Benutzer: `systemctl restart` scheitert dort ohne Root (der Rueckgabewert
            # wurde frueher ignoriert, die Meldung "neu gestartet" war dann falsch und der alte Code lief weiter).
            # Unter systemd (Restart=always) beendet sich der Prozess deshalb selbst, systemd startet ihn mit dem neuen Code.
            if os.environ.get("INVOCATION_ID"):
                t = threading.Timer(2.0, lambda: os._exit(0))
                t.daemon = True
                t.start()
                log("Update: Prozess beendet sich in 2 s, systemd startet ihn mit dem neuen Code neu")
                return True, "Aktualisiert (%d Datei(en)). Das Add-on startet in wenigen Sekunden neu." % len(replaced)
            rc, out = run_cmd(["systemctl", "restart", "zendure-addon-mqtt"], timeout=60)
            if rc == 0:
                return True, "Aktualisiert (%d Datei(en)) und Dienst neu gestartet." % len(replaced)
            return True, "Aktualisiert (%d Datei(en)). Bitte das Add-on neu starten (automatischer Neustart nicht moeglich)." % len(replaced)
        return True, "Aktualisiert (%d Datei(en)). Bitte den Dienst neu starten." % len(replaced)
    except Exception as e:
        log("Update fehlgeschlagen: %s" % e)
        return False, "Update fehlgeschlagen: %s" % e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
#  mDNS-Suche: MQTT-Broker (_mqtt._tcp) und Home Assistant (_home-assistant._tcp)
# --------------------------------------------------------------------------- #
def _mdns_enc_name(name):
    out = b""
    for part in name.strip(".").split("."):
        if part:
            b = part.encode("utf-8")
            out += bytes([len(b)]) + b
    return out + b"\x00"


def _mdns_read_name(data, off):
    labels = []
    jumped = False
    end = off
    loops = 0
    while off < len(data):
        l = data[off]
        if l == 0:
            off += 1
            if not jumped:
                end = off
            break
        if (l & 0xC0) == 0xC0:
            if off + 1 >= len(data):
                break
            ptr = ((l & 0x3F) << 8) | data[off + 1]
            if not jumped:
                end = off + 2
            jumped = True
            off = ptr
            loops += 1
            if loops > 20:
                break
            continue
        labels.append(data[off + 1:off + 1 + l].decode("utf-8", "replace"))
        off += l + 1
    return ".".join(labels), end


def _mdns_parse(data, res):
    if len(data) < 12:
        return
    _, _, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
    off = 12
    for _ in range(qd):
        _, off = _mdns_read_name(data, off)
        off += 4
    for _ in range(an + ns + ar):
        name, off = _mdns_read_name(data, off)
        if off + 10 > len(data):
            break
        rtype, rclass, ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rd = off
        if rtype == 12 and rdlen:
            target, _ = _mdns_read_name(data, rd)
            res["ptr"].append((name.lower(), target))
        elif rtype == 33 and rdlen >= 6:
            port = struct.unpack("!H", data[rd + 4:rd + 6])[0]
            target, _ = _mdns_read_name(data, rd + 6)
            res["srv"].append((name.lower(), target, port))
        elif rtype == 1 and rdlen == 4:
            ip = ".".join(str(b) for b in data[rd:rd + 4])
            res["a"].append((name.lower(), ip))
        elif rtype == 28 and rdlen == 16:
            # AAAA ignorieren (wir wollen IPv4)
            pass
        off += rdlen


def mdns_discover(timeout=2.5):
    """mDNS-Browse (Multicast 224.0.0.251:5353, QU-Flag -> unicast replies)."""
    found = []
    try:
        import socket as _s
    except Exception:
        return found
    res = {"ptr": [], "srv": [], "a": []}
    services = ["_mqtt._tcp.local", "_mosquitto._tcp.local", "_home-assistant._tcp.local"]
    try:
        sock = _s.socket(_s.AF_INET, _s.SOCK_DGRAM, _s.IPPROTO_UDP)
        sock.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
        sock.setsockopt(_s.IPPROTO_IP, _s.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.3)
        for svc in services:
            tid = random.randint(1, 0xFFFF)
            pkt = struct.pack("!HHHHHH", tid, 0, 1, 0, 0, 0) + _mdns_enc_name(svc) + struct.pack("!HH", 12, 0x8001)
            try:
                sock.sendto(pkt, ("224.0.0.251", 5353))
            except Exception:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(9000)
            except _s.timeout:
                continue
            except Exception:
                break
            try:
                _mdns_parse(data, res)
            except Exception:
                pass
        sock.close()
    except Exception as e:
        log("mDNS: %s" % e)
        return found

    ips = {}
    for n, ip in res["a"]:
        ips.setdefault(n.rstrip("."), ip)
    seen = set()
    for name, target, port in res["srv"]:
        host = ips.get(target.lower().rstrip(".")) or target.rstrip(".")
        key = (host, port)
        if key in seen:
            continue
        seen.add(key)
        svc = "mqtt" if ("mqtt" in name or "mosquitto" in name) else "homeassistant"
        # Home Assistant selbst lauscht auf 8123; der Mosquitto dort laeuft auf 1883 -> Port fuer den Broker setzen
        bport = 1883 if svc == "homeassistant" else port
        found.append({"name": name.split(".")[0], "host": host, "port": bport, "service": svc})
    # Home Assistant ohne _mqtt-Eintrag: als Hinweis (Broker meist auf demselben Host: 1883)
    if not found:
        for name, target, port in res["srv"]:
            pass
    return found


# --------------------------------------------------------------------------- #
#  Uebergabe an den Node-Controller (cfg/mqtt_devices.json)
# --------------------------------------------------------------------------- #
def find_controller_dir():
    cands = [os.environ.get("ZENDURE_CONTROLLER_DIR"),
             os.path.join(os.path.expanduser("~"), "zendure-controller-pi"),
             os.path.join(os.path.expanduser("~"), "zendure-controller")]
    for c in cands:
        if c and os.path.isfile(os.path.join(c, "main.js")) and os.path.isdir(os.path.join(c, "cfg")):
            return c
    return None


# maxOutput / maxInputPower je prodkey (aus Zendure-HA PRODUCTS; pwr_max / |pwr_min|)
PROD_LIMITS = {
    "bc8b7f": (2400, 2400), "5fg27j": (2400, 2400), "2qe7c9": (2400, 2400),
    "65174u": (1600, 1600), "64174u": (1600, 1600),
    "a4ss5p": (800, 1000), "b1nhmc": (800, 1000), "n8sky9": (800, 1000),
    "r3mn8u": (800, 1000), "nvyeqm": (800, 1000), "8n77v3": (800, 800),
    "gvvy0c": (3600, 3600), "1hjus4": (3600, 3600), "k50hwq": (3600, 3600),
    "g0wyvd": (3000, 3000), "x778j3": (3600, 3600), "xmj71c": (3600, 3600), "1v6tyt": (3600, 3600),
    "gda3tb": (1200, 1200), "b3dxda": (1200, 1200), "ja72u0": (1200, 1200),
    "73bktv": (1200, 0), "a8yh63": (1200, 0), "ywf7hv": (1200, 0), "8bm93h": (800, 900),
}


def _dev_limits(d):
    k = str(d.get("prodkey") or "").strip().lower()
    return PROD_LIMITS.get(k, (1200, 1200))


def controller_entries():
    bp = int(RUNTIME.get("bridge_port") or CONFIG.get("bridge_port") or 8090)
    devs = []
    for d in CONFIG.get("devices", []):
        mo, mi = _dev_limits(d)
        devs.append({
            "ip": "127.0.0.1:%d/%s" % (bp, d["name"]),
            "label": d.get("label") or d.get("name"),
            "minSoc": 10, "maxSoc": 100,
            "dischargeAllowed": True, "reverse": True,
            "maxInputPower": mi, "maxOutput": mo,
            "inputLimit": 0, "dryRun": False, "watch": True,
        })
    return devs


def controller_sync(restart=True):
    cd = find_controller_dir()
    if not cd:
        return {"ok": False, "error": "kein Node-Controller gefunden (z. B. ~/zendure-controller-pi)"}
    p = os.path.join(cd, "cfg", "mqtt_devices.json")
    try:
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(controller_entries(), f, indent=1)
        os.replace(p + ".tmp", p)
    except OSError as e:
        return {"ok": False, "error": "schreiben: %s" % e, "dir": cd}
    try:
        with open(os.path.join(cd, "main.js"), "r", encoding="utf-8", errors="replace") as f:
            has_merge = "mqtt_devices" in f.read()
    except OSError:
        has_merge = False
    msg = "geschrieben: %s (%d Geraete)" % (p, len(controller_entries()))
    if not has_merge:
        msg += " - WARNUNG: main.js kennt mqtt_devices.json noch nicht (Controller-Update noetig)"
    if restart:
        if IS_WIN:
            msg += " - Dienst bitte neu starten"
        else:
            rc, out = run_cmd(["sudo", "-n", HELPER, "restart-controller"], timeout=60)
            if rc == 0:
                msg += " - Controller neu gestartet"
            else:
                msg += " - Controller bitte neu starten"
    log("Controller: " + msg)
    res = {"ok": True, "dir": cd, "message": msg, "has_merge": has_merge}
    if not has_merge:
        res["warning"] = "main.js kennt mqtt_devices.json noch nicht"
    return res


# --------------------------------------------------------------------------- #
#  Broker einrichten (Mosquitto)
# --------------------------------------------------------------------------- #
def device_password(device_id):
    return hashlib.md5(device_id.encode("utf-8")).hexdigest().upper()[8:24]


def broker_setup(port=1883):
    """Mosquitto-Konfig + Passwoerter schreiben und Dienst neu starten."""
    devices = [d for d in CONFIG.get("devices", []) if d.get("deviceId")]
    pw_lines = []
    for d in devices:
        pw_lines.append([str(d["deviceId"]), device_password(str(d["deviceId"]))])
    LINUX_CERT_DIR = "/etc/mosquitto/certs"
    LINUX_CERT = LINUX_CERT_DIR + "/zendure-addon.crt"
    LINUX_KEY = LINUX_CERT_DIR + "/zendure-addon.key"
    def _conf_text(passwd_path, port_, ca, crt_, key_):
        pw = ("password_file %s\n" % passwd_path) if passwd_path else ""
        return ("# zendure-addon-mqtt (automatisch erzeugt)\n"
                "allow_anonymous true\n" + pw +
                "\n"
                "listener %d 0.0.0.0\n"
                "\n"
                "# Hyper 2000 (AC >= 2.1.17 / Master >= 2.1.47) spricht lokal nur noch TLS 8883\n"
                "listener 8883 0.0.0.0\n"
                "cafile %s\n"
                "certfile %s\n"
                "keyfile %s\n") % (port_, ca, crt_, key_)
    if IS_WIN:
        base = r"C:\Program Files\mosquitto"
        if not os.path.isdir(base):
            base = r"C:\Program Files (x86)\mosquitto"
        passwd = os.path.join(base, "zendure-addon.passwd")
        conf = os.path.join(base, "zendure-addon.conf")
        inc = os.path.join(base, "mosquitto.conf")
        crt = os.path.join(base, "zendure-addon.crt")
        key = os.path.join(base, "zendure-addon.key")
        if not (os.path.isfile(crt) and os.path.isfile(key)):
            run_cmd(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                     "-keyout", key, "-out", crt, "-subj", "/CN=zendure-addon",
                     "-addext", "subjectAltName=DNS:zendure-addon,DNS:localhost,IP:127.0.0.1"], timeout=60)
        with open(conf, "w", encoding="utf-8") as f:
            f.write(_conf_text(passwd if pw_lines else "", port, crt, crt, key))
        try:
            with open(inc, "r", encoding="utf-8", errors="replace") as f:
                main = f.read()
        except OSError:
            main = ""
        if "zendure-addon.conf" not in main:
            with open(inc, "a", encoding="utf-8") as f:
                f.write("\ninclude_dir " + base + "\ninclude zendure-addon.conf\n")
        mpw = os.path.join(base, "mosquitto_passwd.exe")
        for i, (u, p) in enumerate(pw_lines):
            args = [mpw, "-b"] + (["-c"] if i == 0 else []) + [passwd, u, p]
            rc, out = run_cmd(args, timeout=30)
        rc, out = run_cmd(["powershell", "-NoProfile", "-Command", "Restart-Service mosquitto"], timeout=60)
        CONFIG["broker"]["configured"] = True
        CONFIG["broker"]["port"] = int(port)
        CONFIG["broker"]["host"] = "127.0.0.1"
        CONFIG["broker"]["user"] = ""
        CONFIG["broker"]["password"] = ""
        save_config()
        mqtt_start()
        return True, (out or "Mosquitto neu gestartet")[-800:]
    # Linux
    passwd = os.path.join(tempfile.gettempdir(), "zendure-addon.passwd")
    try:
        os.unlink(passwd)
    except OSError:
        pass
    for i, (u, p) in enumerate(pw_lines):
        args = ["mosquitto_passwd", "-b"] + (["-c"] if i == 0 else []) + [passwd, u, p]
        rc, out = run_cmd(args, timeout=30)
        if rc != 0:
            # mosquitto_passwd fehlt -> mit Python erzeugen (Format user:hash, sha512-crypt)
            log("mosquitto_passwd nicht verfuegbar: %s" % out)
    conf = os.path.join(tempfile.gettempdir(), "zendure-addon.conf")
    with open(conf, "w", encoding="utf-8") as f:
        f.write(_conf_text("/etc/mosquitto/zendure-addon.passwd" if pw_lines else "", port, LINUX_CERT, LINUX_CERT, LINUX_KEY))
    cmd = priv_cmd(["broker-apply", conf, passwd])
    if cmd is None:
        return False, "keine root-Rechte (install.sh mit sudo starten)"
    rc, out = run_cmd(cmd, timeout=120)
    if rc != 0:
        return False, (out or "broker-apply fehlgeschlagen")[-800:]
    CONFIG["broker"]["configured"] = True
    CONFIG["broker"]["port"] = int(port)
    CONFIG["broker"]["host"] = "127.0.0.1"
    CONFIG["broker"]["user"] = ""
    CONFIG["broker"]["password"] = ""
    save_config()
    mqtt_start()
    return True, (out or "Mosquitto konfiguriert")[-800:]


# --------------------------------------------------------------------------- #
#  Web-UI (Port 8790)
# --------------------------------------------------------------------------- #
class UIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _authed(self):
        """Basic Auth (ui.user / ui.password); ui.auth=false schaltet sie ab."""
        ui = CONFIG.get("ui") or {}
        if ui.get("auth") is False:
            return True
        pw = ui.get("password") or ""
        if not pw:
            return True
        h = self.headers.get("Authorization") or ""
        if h.startswith("Basic "):
            try:
                u, p = base64.b64decode(h[6:]).decode("utf-8", "replace").split(":", 1)
            except Exception:
                return False
            return (hmac.compare_digest(u.encode("utf-8"), (ui.get("user") or "admin").encode("utf-8"))
                    and hmac.compare_digest(p.encode("utf-8"), pw.encode("utf-8")))
        return False

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Zendure Add-on"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "13")
        self.end_headers()
        self.wfile.write(b"Auth required")

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _text(self, code, text, filename=None):
        b = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _html(self, text):
        b = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._authed():
            return self._deny()
        path = self.path.split("?", 1)[0].strip("/")
        if path == "" or path == "wizard":
            try:
                with open(WIZARD_FILE, "r", encoding="utf-8") as f:
                    return self._html(f.read())
            except OSError:
                return self._html("<h1>wizard.html fehlt</h1>")
        if path == "api/bootstrap":
            cfg = json.loads(json.dumps(CONFIG))
            tok = cfg["zendure"].get("apptoken", "")
            cfg["zendure"] = {"apptoken_set": bool(tok)}
            return self._json(200, {"setup_done": CONFIG.get("setup_done", False), "config": cfg,
                                    "version": APP_VERSION,
                                    "build": build_info(), "branch_warning": branch_warning(),
                                    "repo": GITHUB_REPO,
                                    "chef": os.path.expanduser("~")})
        if path == "api/checks":
            return self._json(200, {"checks": sys_checks(), "suite": suite_check(),
                                    "platform": platform.system()})
        if path == "api/log":
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            n = 0
            m = re.search(r"since=(\d+)", q)
            if m:
                n = int(m.group(1))
            return self._json(200, {"lines": LOGS[n:], "next": len(LOGS)})
        if path == "api/diagnostics":
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            def qi(name, default):
                m = re.search(name + r"=(\d+)", q)
                return int(m.group(1)) if m else default
            mode = "all" if "mode=all" in q else "issues"
            minutes = qi("minutes", 0)
            n = qi("n", 300)
            only_log = "section=log" in q
            if only_log:
                lines = log_excerpt(mode, minutes, n)
                body = redact("\n".join(lines) + "\n")
            else:
                body = build_diagnostics(mode, minutes, n)
            ext = "txt" if only_log else "md"
            fn = "zendure-addon-%s-%s.%s" % ("log" if only_log else "diagnose", time.strftime("%Y%m%d-%H%M%S"), ext)
            return self._text(200, body, fn if "download=1" in q else None)
        if path == "api/status":
            devs = []
            for d in CONFIG.get("devices", []):
                st = state_for(d["name"])
                devs.append({"name": d["name"], "label": d.get("label", ""),
                             "dryRun": bool(d.get("dryRun", True)),
                             "kind": device_kind(d),
                             "hyper_proto": d.get("hyper_proto"),
                             "report_age": (round(time.time() - st["ts"]) if st["ts"] else None),
                             "stale": is_stale(st["ts"]),
                             "soc": st["props"].get("electricLevel"),
                             "ts": st["ts"]})
            return self._json(200, {"devices": devs, "mqtt": MQTT_CONNECTED, "stats": STATS,
                                    "bridge_port": RUNTIME.get("bridge_port"),
                                    "ui_port": RUNTIME.get("ui_port")})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._deny()
        path = self.path.split("?", 1)[0].strip("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {}
        try:
            if path == "api/suite/fetch":
                ok, msg = suite_fetch()
                return self._json(200, {"ok": ok, "message": msg})
            if path == "api/update":
                ok, msg = update_addon()
                # Nach erfolgreichem Update wird der Dienst neu gestartet -> die Antwort
                # kann unterbrochen werden; wir senden sie dennoch zuerst.
                return self._json(200, {"ok": ok, "message": msg})
            if path == "api/system/install":
                ids = body.get("ids") or []
                ok, msg = sys_install(ids)
                return self._json(200, {"ok": ok, "message": msg})
            if path == "api/cloud/fetch":
                tok = (body.get("apptoken") or "").strip()
                if not tok:
                    return self._json(400, {"ok": False, "error": "Token fehlt"})
                devs, mq, cloud_uid = cloud_device_list(tok)
                CONFIG["zendure"]["apptoken"] = tok
                if body.get("userid") not in (None, ""):
                    try:
                        CONFIG["zendure"]["userid"] = int(body.get("userid"))
                    except (TypeError, ValueError):
                        pass
                elif cloud_uid not in (None, ""):
                    CONFIG["zendure"]["userid"] = cloud_uid
                save_config()
                out = []
                for dv in devs:
                    out.append({
                        "sn": dv.get("snNumber", ""),
                        "product": dv.get("product", ""),
                        "deviceId": dv.get("deviceKey", "") or dv.get("deviceId", ""),
                        "prodkey": dv.get("productKey", ""),
                        "ip": dv.get("ip", ""),
                    })
                return self._json(200, {"ok": True, "devices": out,
                                        "mqtt": {"url": mq.get("url", ""), "user": mq.get("username", "")}})
            if path == "api/devices":
                devs = body.get("devices")
                if not isinstance(devs, list):
                    return self._json(400, {"ok": False, "error": "devices fehlt"})
                clean = []
                for d in devs:
                    clean.append({
                        "name": d.get("name") or d.get("deviceId", "dev"),
                        "label": d.get("label", ""),
                        "sn": d.get("sn", ""),
                        "product": d.get("product", ""),
                        "deviceId": d.get("deviceId", ""),
                        "prodkey": d.get("prodkey", ""),
                        "dryRun": bool(d.get("dryRun", True)),
                        # Hyper: Zugangsprotokoll waehlbar (v2=deviceAutomation Standard,
                        # v1=hemsep fuer Firmware, die den neueren Weg nicht annimmt)
                        "hyper_proto": d.get("hyper_proto") or None,
                    })
                _ace_cancel_pending()
                CONFIG["devices"] = clean
                save_config()
                if CONFIG.get("setup_done"):
                    controller_sync()
                return self._json(200, {"ok": True, "count": len(clean)})
            if path == "api/broker/setup":
                ok, msg = broker_setup(int(body.get("port", 1883)))
                return self._json(200, {"ok": ok, "message": msg, "connected": bool(MQTT_CONNECTED)})
            if path == "api/broker/discover":
                found = mdns_discover(2.5)
                return self._json(200, {"ok": True, "found": found})
            if path == "api/broker/connect":
                b = CONFIG.setdefault("broker", {})
                b["host"] = str(body.get("host") or "").strip() or "127.0.0.1"
                try:
                    b["port"] = int(body.get("port") or 1883)
                except (TypeError, ValueError):
                    b["port"] = 1883
                b["user"] = str(body.get("user") or "").strip()
                b["password"] = body.get("password") or ""
                b["configured"] = True
                save_config()
                mqtt_start()
                ok = False
                for _ in range(30):
                    time.sleep(0.1)
                    if MQTT_CONNECTED:
                        ok = True
                        break
                return self._json(200, {"ok": True, "connected": ok})
            if path == "api/finish":
                if not CONFIG.get("devices"):
                    return self._json(400, {"ok": False, "error": "Keine Geraete gespeichert"})
                CONFIG["setup_done"] = True
                save_config()
                mqtt_start()
                cs = controller_sync()
                return self._json(200, {"ok": True, "controller": cs})
            if path == "api/controller/sync":
                return self._json(200, controller_sync())
            if path == "api/dryrun":
                name = body.get("name")
                if name:
                    d = find_device(name)
                    if d:
                        d["dryRun"] = bool(body.get("dryRun", True))
                else:
                    val = bool(body.get("dryRun", True))
                    for d in CONFIG.get("devices", []):
                        d["dryRun"] = val
                save_config()
                return self._json(200, {"ok": True})
            if path == "api/device/hyper_proto":
                name = (body.get("name") or "").strip()
                mode = (body.get("proto") or "").strip().lower()
                d = find_device(name) if name else None
                if d is None:
                    return self._json(400, {"ok": False, "error": "Gerät nicht gefunden"})
                if device_kind(d) != "hyper":
                    return self._json(400, {"ok": False, "error": "Zugangs-Protokoll nur für Hyper"})
                # v2 -> deviceAutomation (Standard); v1 -> hemsep (alt)
                if mode in ("v1", "hemsep"):
                    d["hyper_proto"] = "hemsep"
                elif mode in ("v2", "auto", ""):
                    d.pop("hyper_proto", None)
                else:
                    return self._json(400, {"ok": False, "error": "proto muss v1 oder v2 sein"})
                save_config()
                return self._json(200, {"ok": True, "hyper_proto": d.get("hyper_proto")})
            if path == "api/setup/reopen":
                # Assistent wird clientseitig wieder eingeblendet (mehrfach wiederholbar); hier nur OK.
                return self._json(200, {"ok": True})
            if path == "api/configurator/start":
                sd = suite_dir()
                if not sd:
                    return self._json(200, {"ok": False, "error": "Suite nicht gefunden"})
                helper = os.path.join(sd, "Multiconfigurator", "local_helper", "zendure_local_helper.py")
                if not os.path.isfile(helper):
                    return self._json(200, {"ok": False, "error": "zendure_local_helper.py fehlt"})
                try:
                    subprocess.Popen([sys.executable, helper], cwd=os.path.dirname(helper),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception as e:
                    return self._json(200, {"ok": False, "error": str(e)})
                return self._json(200, {"ok": True, "url": "http://127.0.0.1:8787/"})
        except Exception as e:
            log("API %s Fehler: %s" % (path, e))
            return self._json(500, {"ok": False, "error": str(e)})
        return self._json(404, {"error": "not found"})


# --------------------------------------------------------------------------- #
#  main
# --------------------------------------------------------------------------- #
def serve(port, handler):
    srv = ThreadingHTTPServer(("0.0.0.0", int(port)), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    load_config()
    # Ports aus Config/Env
    ui_port = int(os.environ.get("ADDON_UI_PORT") or CONFIG.get("ui_port") or 8790)
    br_port = int(os.environ.get("ADDON_BRIDGE_PORT") or CONFIG.get("bridge_port") or 8090)
    RUNTIME["ui_port"], RUNTIME["bridge_port"] = ui_port, br_port
    ui = CONFIG.setdefault("ui", {})
    if ui.get("auth") is not False and not ui.get("password"):
        import secrets
        ui["password"] = secrets.token_urlsafe(9)
        save_config()
        log("UI-Login: %s / %s   (bitte merken - steht auch in addon_config.json)" % (ui.get("user") or "admin", ui["password"]))
    _bi = build_info()
    log("Zendure MQTT Add-on %s startet (UI %d, Bridge %d)%s" % (
        APP_VERSION, ui_port, br_port,
        (", Branch %s @ %s" % (_bi.get("branch"), _bi.get("commit"))) if _bi.get("branch") else ""))
    if branch_warning(_bi):
        log("WARNUNG: " + branch_warning(_bi))
    serve(br_port, FacadeHandler)
    if mqtt is not None and CONFIG.get("devices"):
        mqtt_start()
    else:
        log("MQTT noch nicht gestartet (keine Geraete / paho fehlt)")
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", ui_port), UIHandler)
        srv.daemon_threads = True
        print("Einrichtung: http://<host>:%d/  (Bridge: Port %d)" % (ui_port, br_port), flush=True)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
