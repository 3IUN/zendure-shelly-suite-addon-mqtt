#!/usr/bin/env python3
"""MQTT-Netzwerk-Thread-Test: bildet das Verhalten von paho (loop_start) nach, ohne Broker.

Hintergrund (Analyse Joerg/surfer1264, Discussion Zendure-Stuff #209, geprueft am Code):
  * In paho laufen die Callbacks (on_message/on_connect) im EINEN Netzwerk-Thread. Genau dieser Thread
    verarbeitet auch das PUBACK. Wer im Callback publish(qos=1).wait_for_publish() aufruft, blockiert den
    Empfang und wartet die vollen Sekunden ab (kein Fehler, is_published() bleibt False).
  * Ein PUBACK-Zeitablauf wurde trotzdem als Erfolg gewertet.
  * Zaehler 'tries' startete bei 0 -> zwei statt einer Wiederholung.
  * Der autoModel-Reset zaehlte als juengster Steuerbefehl und verdraengte die Wiederholung eines noch
    unquittierten Lade-/Entladebefehls; er griff auch in das eigene Geraeteprogramm (autoModel 8) ein.
  * Leistungsbefehle meldeten sofort 200, ohne die Geraetequittung abzuwarten; 'success: 0' galt als Bestaetigung.

Aufruf:  python3 tests/mqtt_loop_test.py
"""
import importlib.util, json, os, queue, sys, tempfile, threading, time, types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("addon_loop", os.path.join(HERE, "..", "addon.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.LOG_FILE = os.path.join(tempfile.gettempdir(), "addon_loop_test.log")
# Hintergrund-Threads des Add-ons im Test nicht starten
m._ensure_getall_poll = lambda: None
m._ensure_ack_watchdog = lambda: None
# kurze Wartezeiten (wenn der Add-on sie konfigurierbar hat)
if hasattr(m, "PUBLISH_WAIT_S"):
    m.PUBLISH_WAIT_S = 0.4
if hasattr(m, "ACK_WAIT_S"):
    m.ACK_WAIT_S = 0.4

OK = True


def check(name, cond, info=""):
    global OK
    print(("OK   " if cond else "FAIL ") + name + ((" - " + str(info)) if info else ""))
    if not cond:
        OK = False


# --------------------------------------------------------------------------- #
#  paho-aehnlicher Client: EIN Netzwerk-Thread fuer Callbacks UND PUBACK
# --------------------------------------------------------------------------- #
class Info:
    """wie paho.MQTTMessageInfo: wait_for_publish() kehrt bei Zeitablauf OHNE Fehler zurueck."""
    def __init__(self, mid):
        self.mid = mid
        self._ev = threading.Event()

    def wait_for_publish(self, timeout=None):
        self._ev.wait(timeout)

    def is_published(self):
        return self._ev.is_set()


class PahoLikeClient:
    def __init__(self, drop_puback=False, device=None):
        self.q = queue.Queue()
        self.sent = []                 # (topic, body, zeit)
        self._mid = 0
        self.drop_puback = drop_puback
        self.device = device           # fn(topic, body) -> [(topic, payload, delay_s)] (simuliertes Geraet)
        self.on_message = None
        self.on_connect = None
        self.on_publish = None
        self.subs = []
        self.t = threading.Thread(target=self._run, daemon=True, name="fake-paho-loop")
        self.t.start()

    def subscribe(self, topic, qos=0):
        self.subs.append(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        self._mid += 1
        info = Info(self._mid)
        body = json.loads(payload) if payload else None
        self.sent.append((topic, body, time.time()))
        if not self.drop_puback:
            self.q.put(("puback", info))          # wird erst NACH dem laufenden Callback verarbeitet
        if self.device:
            for t, p, delay in (self.device(topic, body) or []):
                threading.Timer(delay, lambda t=t, p=p: self.deliver(t, p)).start()
        return info

    def deliver(self, topic, payload):
        self.q.put(("msg", types.SimpleNamespace(topic=topic, payload=json.dumps(payload).encode())))

    def late_puback(self, info):
        self.q.put(("puback", info))

    def run_in_loop(self, fn):
        """fn im Netzwerk-Thread ausfuehren, Dauer messen (Sekunden)."""
        box = {}
        done = threading.Event()
        self.q.put(("call", fn, box, done))
        done.wait(30)
        return box.get("dt", 999.0)

    def marker_delay(self, since):
        """Wie lange nach 'since' kommt der Netzwerk-Thread wieder zum naechsten Eintrag?"""
        box = {}
        ev = threading.Event()
        self.q.put(("call", lambda: None, box, ev))
        ev.wait(30)
        return time.time() - since

    def _run(self):
        while True:
            item = self.q.get()
            kind = item[0]
            if kind == "puback":
                info = item[1]
                info._ev.set()
                if self.on_publish:
                    self.on_publish(self, None, info.mid, 0, None)
            elif kind == "msg":
                if self.on_message:
                    self.on_message(self, None, item[1])
            elif kind == "call":
                t0 = time.time()
                try:
                    item[1]()
                finally:
                    item[2]["dt"] = time.time() - t0
                    item[3].set()


HYPER = lambda name="hy", did="HY1", **kw: dict({"name": name, "prodkey": "gda3tb", "deviceId": did, "dryRun": False}, **kw)


def fresh(devs, **kw):
    m.CONFIG = {"devices": devs, "broker": {"host": "h", "port": 1883}, "zendure": {}}
    m.STATE.clear()
    m.PENDING.clear()
    c = PahoLikeClient(**kw)
    c.on_message = m.on_mqtt_message
    c.on_connect = m.on_mqtt_connect
    if hasattr(m, "on_mqtt_publish"):
        c.on_publish = m.on_mqtt_publish
    m.MQTT_CLIENT = c
    m.MQTT_CONNECTED = True
    return c


def report(prod, dev, props):
    return "iot/%s/%s/properties/report" % (prod, dev), {"properties": props}


def writes(c, key):
    return [b for (t, b, _) in c.sent if t.endswith("properties/write") and key in (b.get("properties") or {})]


# =========================================================================== #
# 1. autoModel-Reset im on_message-Callback darf den Empfang nicht anhalten
# =========================================================================== #
d = HYPER(); c = fresh([d])
t0 = time.time()
c.deliver(*report("gda3tb", "HY1", {"autoModel": 9, "electricLevel": 50}))     # 9 = fremde Automatik
delay = c.marker_delay(t0)
check("1a Callback mit autoModel-Reset haelt den Netzwerk-Thread nicht an (< 1 s)", delay < 1.0, "%.2f s" % delay)
check("1b autoModel-Reset wird trotzdem gesendet", len(writes(c, "autoModel")) == 1, c.sent[-1:] if c.sent else "nichts gesendet")
time.sleep(0.3)
pend = [p for p in m.PENDING.values() if "properties/write" in p["topic"]]
check("1c PUBACK des Resets kommt ueber on_publish an (puback=True)", pend and all(p["puback"] for p in pend), pend)

# =========================================================================== #
# 2. Verbindungsaufbau (on_connect) mit mehreren Geraeten
# =========================================================================== #
devs = [HYPER("hy1", "HY1"), HYPER("hy2", "HY2"), HYPER("hy3", "HY3")]
c = fresh(devs)
dt = c.run_in_loop(lambda: m.on_mqtt_connect(c, None, {}, 0))
n_getall = len([1 for (t, b, _) in c.sent if t.endswith("properties/read")])
check("2a on_connect mit 3 Hypern blockiert den Netzwerk-Thread nicht (< 1 s)", dt < 1.0, "%.2f s" % dt)
check("2b alle 3 getAll-Anfragen gesendet", n_getall == 3, n_getall)

# =========================================================================== #
# 3. PUBACK-Zeitablauf ist KEIN Erfolg; spaetes PUBACK wird nachgetragen
# =========================================================================== #
d = HYPER(); c = fresh([d], drop_puback=True)
res = {}
th = threading.Thread(target=lambda: res.update(r=m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 100}})))
th.start(); th.join(15)
ok_, info_ = res.get("r", (None, None))
mid = d.get("_ctlMsgId")
check("3a ohne PUBACK meldet _publish_cmd einen Fehler", ok_ is False, (ok_, info_))
check("3b puback bleibt False", mid in m.PENDING and not m.PENDING[mid]["puback"], m.PENDING.get(mid))

d = HYPER(); c = fresh([d])
ok_, info_ = m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 100}})
mid = d["_ctlMsgId"]
check("3c normales PUBACK: Erfolg und puback=True", ok_ is True and m.PENDING[mid]["puback"], (ok_, info_))

# =========================================================================== #
# 4. Genau EINE Wiederholung (Original + 1)
# =========================================================================== #
d = HYPER(_ackSeen=True); c = fresh([d])
m._publish_cmd(d, "properties/write", {"properties": {"inputLimit": 100}})
mid = d["_ctlMsgId"]
time.sleep(0.2)
sends = 0
now = time.time()
for i in range(1, 6):
    sends += len(m._ack_collect(now + i * 20))
check("4 ohne Geraete-Ack genau eine Wiederholung", sends == 1, "Wiederholungen: %d" % sends)

# =========================================================================== #
# 5. Der autoModel-Reset verdraengt die Wiederholung eines unquittierten Befehls nicht
# =========================================================================== #
d = HYPER(_ackSeen=True); c = fresh([d])
m.mqtt_send_power(d, -300)                       # Laden 300 W
power_id = d["_ctlMsgId"]
time.sleep(0.2)
c.deliver(*report("gda3tb", "HY1", {"autoModel": 9, "electricLevel": 50}))
c.marker_delay(time.time()); time.sleep(0.2)
check("5a autoModel-Reset ueberschreibt _ctlMsgId nicht", d["_ctlMsgId"] == power_id, "%s -> %s" % (power_id, d["_ctlMsgId"]))
resend = [x[0] for x in m._ack_collect(time.time() + 30)]
check("5b unquittierter Ladebefehl wird weiter wiederholt", power_id in resend, resend)

# =========================================================================== #
# 6. Eigenes Geraeteprogramm (autoModel 8) wird nicht zurueckgesetzt, fremdes (9) schon
# =========================================================================== #
d = HYPER(); c = fresh([d])
m.mqtt_send_power(d, -300)
c.deliver(*report("gda3tb", "HY1", {"autoModel": 8, "electricLevel": 50}))
c.marker_delay(time.time()); time.sleep(0.2)
check("6a eigener Ladebefehl (autoModel 8): kein Reset", len(writes(c, "autoModel")) == 0, writes(c, "autoModel"))
d["_autoModelAt"] = 0
c.deliver(*report("gda3tb", "HY1", {"autoModel": 9, "electricLevel": 50}))
c.marker_delay(time.time()); time.sleep(0.2)
check("6b fremde Automatik (autoModel 9) wird auch waehrend eigenem Programm zurueckgesetzt", len(writes(c, "autoModel")) == 1, writes(c, "autoModel"))
d["_autoModelAt"] = 0
m.mqtt_send_power(d, 0)                            # Stopp -> eigenes Programm ist aus
c.deliver(*report("gda3tb", "HY1", {"autoModel": 8, "electricLevel": 50}))
c.marker_delay(time.time()); time.sleep(0.2)
check("6c nach dem Stopp: meldet der Hyper noch autoModel 8, wird zurueckgesetzt", len(writes(c, "autoModel")) == 2, writes(c, "autoModel"))

# =========================================================================== #
# 7. Geraetequittung bei Leistungsbefehlen und success-Feld
# =========================================================================== #
def device_reply(success):
    def dev(topic, body):
        if topic.endswith("function/invoke") or topic.endswith("properties/write"):
            return [("iot/gda3tb/HY1/function/invoke/reply", {"messageId": body["messageId"], "success": success, "output": "success"}, 0.05)]
        return []
    return dev

POW = {"acMode": 2, "outputLimit": 300, "inputLimit": 0}

d = HYPER(_ackSeen=True); c = fresh([d], device=device_reply(1))
t0 = time.time(); ok_, info_ = m.mqtt_publish_write(d, dict(POW)); dt = time.time() - t0
check("7a Leistungsbefehl wartet auf die Quittung (success 1) -> bestaetigt", ok_ and "best" in str(info_).lower(), (ok_, info_))

d = HYPER(_ackSeen=True); c = fresh([d], device=device_reply(0))
ok_, info_ = m.mqtt_publish_write(d, dict(POW))
check("7b success 0 = abgelehnt (Fehler statt 200)", ok_ is False and "abgelehnt" in str(info_).lower(), (ok_, info_))
pend = m.PENDING.get(d["_ctlMsgId"], {})
check("7c abgelehnter Befehl wird nicht wiederholt", d["_ctlMsgId"] not in [x[0] for x in m._ack_collect(time.time() + 30)], pend)

d = HYPER(_ackSeen=True); c = fresh([d], device=lambda t, b: [])
t0 = time.time(); ok_, info_ = m.mqtt_publish_write(d, dict(POW)); dt = time.time() - t0
check("7d Geraet quittiert sonst, diesmal nicht: weiter 200 mit Hinweis (kein 504 ohne Mitschnitt)", ok_ is True and "kein ger" in str(info_).lower(), (ok_, info_))

d = HYPER(); c = fresh([d], device=lambda t, b: [])
t0 = time.time(); ok_, info_ = m.mqtt_publish_write(d, dict(POW)); dt = time.time() - t0
check("7e Geraet hat noch nie quittiert: keine Wartezeit, wie bisher", ok_ is True and dt < 0.3, "%.2f s" % dt)

print("\nERGEBNIS: " + ("OK" if OK else "FEHLER"))
sys.exit(0 if OK else 1)
