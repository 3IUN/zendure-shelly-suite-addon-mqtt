# Zendure MQTT Add-on

Bringt **MQTT-Geräte** (Zendure **Hyper 2000** u. a. mit lokalem MQTT) in die
[Surfer-Suite](https://github.com/surfer1264/Zendure-Stuff): Die Bridge macht aus
jedem MQTT-Gerät ein normales „Zendure"-Gerät, das der Controller per HTTP
ansprechen kann — damit funktionieren Dashboard, Zeitplan, Watchdog, Auswertung.

Enthalten:

- **Einrichtungsassistent (Web-UI, Port 8790)** — öffnet sich beim ersten Start
  und führt durch Installation, Cloud-Abfrage, Geräte und Mosquitto.
- **zenSDK-HTTP-Fassade (Port 8090)** je Gerät:
  - `GET  http://<host>:8090/<name>/properties/report`
  - `POST http://<host>:8090/<name>/properties/write`
- **MQTT-Bridge** (paho-mqtt) zum lokalen Mosquitto.
- **dryRun-Schalter** je Gerät (Standard **an**) — Schreibbefehle werden nur
  geloggt, nicht an das Gerät geschickt.

> Grundlage: Surfer-Suite von [surfer1264/Zendure-Stuff](https://github.com/surfer1264/Zendure-Stuff) (MIT).
> Cloud-Abfrage über die `/api/ha/deviceList`-API wie in
> [Zendure/Zendure-HA](https://github.com/Zendure/Zendure-HA).

---

## Installation

### Linux / Raspberry Pi

```bash
git clone https://github.com/3IUN/zendure-shelly-suite-addon-mqtt.git
cd zendure-shelly-suite-addon-mqtt
./install.sh            # holt sich am Anfang sudo
```

Danach: **`http://<PI-IP>:8790/`** öffnen → Assistent.

`install.sh` richtet ein: Pakete (python3, paho-mqtt, mosquitto), Helper +
enge sudoers-Regel, Kopie nach `~/zendure/addon-mqtt`, systemd-Unit
`zendure-addon-mqtt.service` (Start bei Boot), Web 8790 / Bridge 8090.

### Windows

```powershell
# Rechtsklick auf install.ps1 -> "Mit PowerShell ausführen" (UAC kommt automatisch)
```
oder in Admin-PowerShell:
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` fordert Admin-Rechte an, installiert `paho-mqtt` und (via winget)
Mosquitto, kopiert die Dateien nach `C:\zendure\addon-mqtt`, legt die Aufgabe
`ZendureMqttAddon` (SYSTEM, Start bei Boot) und Firewall-Regeln (8790/8090) an
und öffnet den Assistenten.

> Windows ist noch nicht so ausgiebig getestet wie Linux — Rückmeldung willkommen.

---

## Einrichtungsassistent (Erststart)

1. **Surfer-Suite** — ist sie da? Wenn nicht: Button „Surfer-Suite holen"
   (klont `surfer1264/Zendure-Stuff` und kopiert `shelly_script/` nach `~/zendure`).
2. **System-Check** — Python, paho-mqtt, Mosquitto, git, Suite. Fehlendes
   installiert der Assistent per Button (Linux: über den sudo-Helper).
3. **Cloud** — Zendure-Token („apptoken", base64, wie in der HA-Integration)
   eingeben → Geräteliste kommt aus dem Konto; Geräte auswählen, Name/Label
   vergeben (dryRun standardmäßig an).
4. **Mosquitto** — Port (1883) und Einrichten: Listener + Passwortdatei,
   **plus TLS-Listener 8883** (self-signed Zertifikat unter
   `/etc/mosquitto/certs/zendure-addon.crt`). Den TLS-Listener brauchen neuere
   Hyper-Geräte (AC ≥ 2.1.17 / Master ≥ 2.1.47), die lokal nur noch TLS 8883 sprechen.
   Zugang je Gerät wird automatisch erzeugt:
   **User = Device-ID**, **Passwort = `md5(Device-ID)` groß, Zeichen 9–24**.
5. **Fertig** — Add-on aktivieren, `http://…:8787` (Surfer-Multiconfigurator)
   starten, dort durchlaufen.

Später ist `http://<host>:8790/` der **Konfigurator**: Geräte-Status,
dryRun-Schalter (einzeln oder alle), Log.

## Gerät im Controller eintragen

Im Controller (Surfer-Configurator bzw. `cfg/ctrl.js` der Node-Variante) als
Gerät eintragen:

```
ip: "127.0.0.1:8090/<name>"        (bzw. <PI-IP>:8090/<name>)
```

Der Controller holt `…/<name>/properties/report` und schreibt
`…/<name>/properties/write` — die Bridge antwortet wie ein zenSDK-Gerät.
**dryRun bleibt an**, bis du es im Add-on-Konfigurator abschaltest.

## MQTT-Topics

```
Gerät  -> Broker:  /<prodkey>/<deviceId>/properties/report
                   /<prodkey>/<deviceId>/properties/read/reply
Bridge -> Gerät:   iot/<prodkey>/<deviceId>/properties/write
```

Beispiele: `prodkey` = `gDa3tb` (Hyper 2000, neu) oder `ja72U0ha` (alt).

## Voraussetzungen am Gerät (einmalig, nicht Teil dieses Add-ons)

- Der Hyper muss auf den **lokalen Broker umgestellt** werden — das geht nur
  per **Bluetooth LE** (Broker-Adresse und Zugang werden per BLE geschrieben;
  Cloud-API allein reicht nicht). Tools/Beispiele:
  [frankherchet/hyper2000-mqtt](https://github.com/frankherchet/hyper2000-mqtt),
  [Zendure/Zendure-HA](https://github.com/Zendure/Zendure-HA).
- Danach ist die Zendure-App/Cloud für das Gerät **offline** (Firmware-Updates
  nur nach Rückstellung).
- Der Hyper ignoriert `properties/write`, solange `autoModel != 0` (8/9),
  `hemsState = 1` oder das Gerät in einem Cluster ist.
- **Hyper-Firmware AC ≥ 2.1.17 / Master ≥ 2.1.47**: lokaler Broker nur noch über
  **TLS Port 8883** → der Assistent richtet den TLS-Listener mit ein
  (Zertifikat `/etc/mosquitto/certs/zendure-addon.crt`, Windows: im Mosquitto-Ordner).
  Ältere Firmware spricht weiter 1883 (beide Listener sind offen).

## Dateien

| Datei | Zweck |
|---|---|
| `addon.py` | Bridge + Web-UI (Wizard + Konfigurator) |
| `wizard.html` | Einrichtungsassistent / Konfigurator (eine Seite) |
| `install.sh`, `install.ps1` | Installation Linux / Windows |
| `zendure-addon-helper` | Root-Helper für die Install-Buttons (Linux) |
| `addon_config.json` | entsteht beim Assistenten — **nicht ins Git** |

## API (für Neugierige)

`GET /api/bootstrap`, `GET /api/checks`, `GET /api/log`, `GET /api/status`,
`POST /api/suite/fetch`, `POST /api/system/install`, `POST /api/cloud/fetch`,
`POST /api/devices`, `POST /api/broker/setup`, `POST /api/dryrun`,
`POST /api/configurator/start`, `POST /api/finish`.

## Lizenz

MIT
