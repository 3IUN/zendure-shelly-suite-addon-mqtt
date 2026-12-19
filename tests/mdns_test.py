#!/usr/bin/env python3
"""Mini-mDNS-Test: mockt eine _mqtt._tcp-Antwort und prueft mdns_discover()."""
import importlib.util, socket, struct, threading, time, os

ADDON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "addon.py")
spec = importlib.util.spec_from_file_location("addon_t", ADDON)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


def enc(name):
    out = b""
    for p in name.strip(".").split("."):
        if p:
            b = p.encode(); out += bytes([len(b)]) + b
    return out + b"\x00"


def rr(name, rtype, rdata):
    return enc(name) + struct.pack("!HHIH", rtype, 0x8001, 120, len(rdata)) + rdata


INST = "Mock Broker._mqtt._tcp.local"
HOST = "mockbroker.local"
pkt = struct.pack("!HHHHHH", 0, 0x8400, 0, 3, 0, 0) \
    + rr("_mqtt._tcp.local", 12, enc(INST)) \
    + rr(INST, 33, struct.pack("!HHH", 0, 0, 1883) + enc(HOST)) \
    + rr(HOST, 1, socket.inet_aton("192.0.2.5"))


def responder(stop):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try: s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except Exception: pass
    s.bind(("", 5353))
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton("224.0.0.251") + socket.inet_aton("0.0.0.0"))
    except Exception as e:
        print("join warn:", e)
    s.settimeout(0.3)
    while not stop[0]:
        try:
            data, addr = s.recvfrom(4096)
        except socket.timeout:
            continue
        except Exception:
            break
        if b"_mqtt" in data.lower() or b"_mosquitto" in data.lower():
            # Antwort unicast an den Fragesteller (QU)
            try: s.sendto(pkt, addr)
            except Exception as e: print("send err", e); break
    s.close()


stop = [False]
th = threading.Thread(target=responder, args=(stop,), daemon=True); th.start()
time.sleep(0.3)
found = m.mdns_discover(1.6)
stop[0] = True
print("found:", found)
ok = any(f["host"] == "192.0.2.5" and f["port"] == 1883 and f["service"] == "mqtt" for f in found)
print("OK mdns_test" if ok else "FAIL mdns_test")
raise SystemExit(0 if ok else 1)
