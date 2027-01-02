# Zendure MQTT Add-on – Zendure lokal per MQTT steuern (Hyper 2000, ohne Cloud)

<p align="center"><img src="docs/addon-bridge.svg" alt="Add-on: Hyper per MQTT über Mosquitto und Bridge zum Controller" width="720"></p>

Bringt **MQTT-Geräte** (Zendure **Hyper 2000** u. a. mit lokalem MQTT) in die
[Surfer-Suite](https://github.com/surfer1264/Zendure-Stuff): Die Bridge macht aus
jedem MQTT-Gerät ein normales „Zendure"-Gerät, das der Controller per HTTP
ansprechen kann — damit funktionieren Dashboard, Zeitplan, Watchdog, Auswertung.

Hintergrund, Befehle je Gerät und Fehlersuche stehen im [Wiki](https://github.com/3IUN/zendure-shelly-suite-addon-mqtt/wiki).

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

`install.sh` richtet ein: Pakete (python3, curl, paho-mqtt), Helper +
enge sudoers-Regel, Kopie nach `~/zendure/addon-mqtt`, systemd-Unit
`zendure-addon-mqtt.service` (Start bei Boot), Web 8790 / Bridge 8090.

**Mosquitto** (lokaler Broker) wird von `install.sh`/`install.ps1` **nicht**
installiert oder gestartet – das passiert nur, wenn du es im Assistenten unter
„Lokal einrichten“ wählst (System-Check → Button für fehlendes Mosquitto).

**Update:** `git pull && ./install.sh` – das Script kopiert die neuen Dateien und
**startet den Dienst neu** (`systemctl restart`), damit auch der laufende Prozess
den neuen Code benutzt.

### Windows

```powershell
# Rechtsklick auf install.ps1 -> "Mit PowerShell ausführen" (UAC kommt automatisch)
```
oder in Admin-PowerShell:
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` fordert Admin-Rechte an, installiert `paho-mqtt`, kopiert die Dateien
nach `C:\zendure\addon-mqtt`, legt die Aufgabe
`ZendureMqttAddon` (SYSTEM, Start bei Boot) und Firewall-Regeln (8790/8090) an
und öffnet den Assistenten.

> Windows ist noch nicht so ausgiebig getestet wie Linux — Rückmeldung willkommen.

---

## Einrichtungsassistent (Erststart)

1. **Surfer-Suite** — ist sie da? Wenn nicht: Button „Surfer-Suite holen"
   (klont `surfer1264/Zendure-Stuff` und kopiert `shelly_script/` nach `~/zendure`).
   Läuft die Suite auf einem anderen Rechner im Netz, kann der Schritt übersprungen
   werden („Weiter") — die Bridge allein braucht keine lokale Suite.
2. **System-Check** — Python, paho-mqtt, Mosquitto, git, Suite. paho-mqtt wird
   benötigt; Mosquitto nur bei lokaler Broker-Einrichtung. Fehlendes installiert
   der Assistent per Button (Linux: über den sudo-Helper).
3. **Cloud** — Zendure-Token („apptoken", base64, wie in der HA-Integration)
   eingeben → Geräteliste kommt aus dem Konto; mindestens ein Gerät auswählen,
   Name/Label vergeben und übernehmen (dryRun standardmäßig an).
4. **Broker** — zwei Wege:
   - **Lokal einrichten** (Mosquitto auf diesem Rechner): Listener 1883 + **TLS 8883**
     (self-signed Zertifikat `/etc/mosquitto/certs/zendure-addon.crt`; brauchen neuere
     Hyper-Geräte AC ≥ 2.1.17 / Master ≥ 2.1.47), Zugang je Gerät automatisch:
     **User = Device-ID**, **Passwort = `md5(Device-ID)` groß, Zeichen 9–24**.
   - **Externen Broker nutzen** (z. B. HA-Mosquitto): Host/Port/User/Pass eingeben und
     „Externen Broker verwenden" — es wird nichts eingerichtet, nur verbunden.
     Das Gerät funkt dort schon (z. B. aus Zendure-HA-Local-MQTT), die Bridge hört nur mit.
   - **Broker suchen (mDNS)**: sucht `_mqtt._tcp` / `_mosquitto._tcp` (Broker, die sich per mDNS
     announcen) und `_home-assistant._tcp` (Hinweis: HA-Mosquitto läuft meist auf demselben Host).
     Treffer anklicken → Host/Port werden übernommen.
     **Hinweis:** Home-Assistant-Add-ons (Mosquitto) oder HA in einer Proxmox-VM
     announcen meist kein mDNS — dann Host/Port **manuell** eintragen: IP der
     HA-Instanz, Port 1883, User/Pass eines HA-Benutzers (MQTT-Integration).
5. **Fertig** — der Assistent zeigt, wenn MQTT noch nicht verbunden ist, und
   fragt vor der Aktivierung nach. Add-on aktivieren, `http://…:8787`
   (Surfer-Multiconfigurator) starten, dort durchlaufen.

Später ist `http://<host>:8790/` der **Konfigurator**: Geräte-Status,
dryRun-Schalter (einzeln oder alle), Log.

## Hilfe & Bug melden

Unten im Einrichtungsassistenten steht der Bereich **Hilfe & Bug melden**:

1. Kurz beschreiben, was passiert ist (und was du erwartet hast), Log-Umfang wählen.
2. Auf einen der Knöpfe klicken – der Bericht wird dabei automatisch erstellt: **Auf GitHub melden** (Bericht als .txt speichern, kopieren und das Bug-Formular mit vorausgefüllten Feldern öffnen), **Bericht als .txt speichern**, **Bericht kopieren** oder **Nur Log herunterladen**.
3. Der Bericht enthält Version, Git-Branch/Commit, System, Geräte mit Report-Status (fehlende Werte) und einen Log-Ausschnitt. Passwörter und Tokens sind geschwärzt, Seriennummern auf die letzten 4 Zeichen gekürzt. Bitte vor dem Posten kurz durchsehen. Im GitHub-Formular steht eine gekürzte Vorschau; sie wird mit dem vollen Bericht ersetzt (Strg+A, Strg+V) oder die .txt-Datei wird in das Feld gezogen.

Der Bericht ist auch direkt abrufbar: `http://<host>:8790/api/diagnostics` (Parameter `mode=issues|all`, `minutes=N`, `n=Zeilen`, `section=log`, `download=1`).

Die Fußzeile des Assistenten zeigt Version, Branch und Commit (z. B. `v0.3.0-alpha.2 · main@abc1234`). Steht der Klon nicht auf `main`, erscheint eine Warnung – `install.sh` warnt ebenfalls. Neue Versionen erscheinen nur auf `main`:

```
git checkout main && git pull && ./install.sh
```

## Gerät im Controller eintragen

Die Bridge-Geräte müssen im Controller mit **Host, Port und Namen** eingetragen
werden — nicht mit einer reinen IP:

```
ip: "127.0.0.1:8090/<name>"        (bzw. <IP-des-Add-on-Rechners>:8090/<name>)
```

`<name>` ist der Gerätename aus dem Add-on (der Assistent zeigt ihn in Schritt 5
als „IP im Controller“ an). Der Controller baut daraus
`http://<ip>/properties/report` → `http://<IP>:8090/<name>/properties/report`;
die Bridge antwortet wie ein zenSDK-Gerät. **dryRun bleibt an**, bis du es im
Add-on-Konfigurator abschaltest.

Die Adresse lässt sich direkt über das IPv4-Feld des Surfer-Multiconfigurators
(Web oder HA-App) eintragen — das Feld akzeptiert jetzt auch `host:port/name`
(z. B. `192.168.178.192:8090/hyper`), nicht nur eine reine IPv4-Adresse.
(Seit Surfer-Release **11.35**, Configurator 3.4.7.)

**Wie eintragen?**

- **Node-Controller** (`zendure-controller-pi` / `zendure-controller`, `cfg/ctrl.js`):
  im Add-on auf **„→ Controller aktualisieren“** klicken — das Add-on schreibt die
  Bridge-Geräte selbst mit `ip: "<host>:8090/<name>"` in `cfg/ctrl.js` und startet
  den Dienst neu. Alternativ den Eintrag manuell in `cfg/ctrl.js` ergänzen.
- **Shelly-Controller über den Multi-Configurator (Web oder HA-App)**: die
  Bridge-Geräte direkt mit `host:port/name` (z. B. `192.168.178.192:8090/hyper`)
  ins Geräte-Feld eintragen und den Controller normal installieren — ein erneutes
  Nachändern des `ip` im Controller-Script ist nicht mehr nötig.

## Befehle je Gerätetyp (Übersetzung)

Das Add-on nimmt zenSDK-Writes vom Controller an (`acMode`, `outputLimit`, `inputLimit`, ggf. `smartMode`)
und übersetzt sie in den passenden MQTT-Befehl — Befehlsformen wie im aktuellen
Zendure-HA (V2: `devices/hyper2000.py`, `aio2400.py`, `ace1500.py`, `hub2000.py`):

- **Hyper 2000** (`gDa3tb` / `B3Dxda` / `ja72u0`): `function/invoke` → `deviceAutomation`
  - Laden: `autoModelProgram 1`, `chargingType 1`, `chargingPower` (+), `price 2`, `prices [1×24]`, `autoModel 8`
  - Entladen: `autoModelProgram 2`, `outPower`, `autoModel 8`
  - Aus: `autoModelProgram 0`, `autoModel 0`, alles 0
  - `"hyper_proto": "hemsep"` im Geräte-Eintrag → altes Verfahren (Zendure-HA v1): `hemsState 1` + `function/invoke hemsEP` (`outputPower` / `chargePower`, `mode 9`)
- **AIO 2400** (`ywf7hv`): Entladen `deviceAutomation` (Programm 2, `outPower`); **kein AC-Laden** → negativer Sollwert = Standby (Programm 0)
- **ACE 1500** (`8bm93h`):
  - gebunden (`bindSn` im Report ≠ `-1`): `deviceAutomation` (chargingPower/outPower)
  - **standalone**: `autoModel 0` + direkter `properties/write {"inputLimit": …}` (50-W-Schritte, max. 1 Write/30 s — schont Flash); Entladen nicht unterstützt
- **Hub 1200 / 2000** (`73bkTV` / `a8yh63`): Entladen `deviceAutomation` mit Zahl (`autoModelValue`), Laden nur über ein gebundenes ACE (sonst Standby)
- **Standard / SolarFlow** (sonst): `properties/write` — die Props der Suite werden durchgereicht (inkl. `smartMode` und `acMode: 1` für Standby)

Alle Befehle tragen `messageId`, `timestamp`, `deviceId`. Typ über `prodkey`/`product`
(überschreibbar mit `"kind": "hyper|aio|ace|hub|solarflow"`).
Hyper: `autoModel != 0` im Report → automatisch `autoModel: 0` (bei dryRun nur geloggt). Ausnahme: Läuft das eigene
Geräteprogramm (Laden/Entladen per `deviceAutomation`, `autoModel 8`), wird es nicht zurückgesetzt; eine fremde
Automatik (z. B. 9) schon.
Befehlsablauf: Das Gerät quittiert Befehle mit `function/invoke/reply` bzw. `properties/write/reply`. Der Add-on wartet
bis zu 2 s darauf (nur bei Geräten, die schon einmal quittiert haben). Meldet das Gerät `success: 0`, antwortet der
Add-on mit 502 und wiederholt den Befehl nicht. Fehlt die Quittung, bleibt es bei 200 mit Hinweis, und der Befehl wird
einmal wiederholt. Ohne PUBACK des Brokers (5 s) gilt der Befehl als nicht gesendet (502).
Die vom Add-on an den Controller übergebenen Limits (`maxOutput`/`maxInputPower`) kommen aus der
Modell-Tabelle (z. B. SF800Pro2 800/1000, Hyper 1200/1200, Hub 1200/0).

### Geräte ohne Akku (reine Wechselrichter)

Geräte ohne Akku melden kein `electricLevel`/`socLimit`, Surfers Controller verlangt beides aber. Die Bridge
ergänzt dann im Report `electricLevel: 100`, `socLimit: 1` (voll → es wird nie geladen) und `acMode: 2`,
damit das Gerät erreichbar bleibt und einspeisen kann. Erkannt wird das

- automatisch, wenn ein Gerät länger als ca. 2 Minuten nie ein `electricLevel` gemeldet hat, oder `packNum: 0` meldet,
- oder explizit je Gerät in `addon_config.json`: `"battery": false` (bzw. `"kind": "inverter"`); `"battery": true` erzwingt die strenge Prüfung.

### Veraltete Werte

Die Bridge merkt sich die zuletzt gemeldeten Werte. Meldet ein Gerät aber länger als `stale_after_s` Sekunden nichts mehr
(auch nicht auf die `getAll`-Abfrage, die alle 60 s gesendet wird), antwortet `properties/report` mit
`503 {"error":"report veraltet","age":…,"max":…}` statt die alten Werte weiter mit 200 auszuliefern. Der Controller sieht
das Gerät dann als nicht erreichbar, bis es wieder meldet. Standard: `300` (Sekunden), `0` schaltet die Prüfung ab;
Einstellung als Eintrag `"stale_after_s"` auf oberster Ebene in `addon_config.json`. Der Zustand steht auch in `/api/status`
(`stale`) und im Log.

### Seriennummer

Meldet ein Gerät keine Seriennummer (`sn`) in seinen MQTT-Nachrichten (z. B. manche Hyper-Firmware), nimmt die Bridge für den Report
ersatzweise `sn` aus `addon_config.json`, dann `snNumber`/`sn` aus dem Report-Inhalt und zuletzt die `deviceId` aus dem Topic.
Surfers Controller braucht nur eine stabile, nicht leere Kennung; ohne sie antwortete `properties/report` zuvor dauerhaft mit 503.

### Update und Neustart

Der Update-Knopf im Assistenten ersetzt die Dateien im installierten Ordner (nicht im Git-Klon). Läuft das Add-on als systemd-Dienst,
beendet es sich danach selbst und systemd startet es mit dem neuen Code neu (`Restart=always`). Ohne systemd versucht es `systemctl restart`
und sagt ehrlich, wenn das nicht geht: dann bitte von Hand neu starten. Ältere Versionen (bis alpha.14) meldeten den Neustart fälschlich als
erfolgreich, obwohl er ohne Root-Rechte scheiterte; bei ihnen nach dem Update einmal `./install.sh` ausführen oder den Dienst neu starten.

### AIO 2400

Der AIO 2400 (`solarFlowAIO`) meldet `acMode` und `socLimit` nicht als Property. Für Geräte der Art `aio` setzt die Bridge deshalb `acMode` auf 2 (der AIO kann nur entladen) und leitet `socLimit` aus `electricLevel`, `minSoc` und `socSet` ab (0 normal, 1 voll, 2 leer). Vom Gerät gemeldete Werte werden nie überschrieben. Fehlt `electricLevel`, antwortet `properties/report` weiter mit 503.

### Hyper: acMode aus der Leistung

Der Hyper wird über `deviceAutomation`/`hemsEP` gesteuert und meldet `acMode` beim Entladen weiter als 1. Surfers Controller nimmt je nach `acMode` nur einen der beiden Leistungswerte und rechnet sonst mit 0 W Ist-Leistung (Folge: Sollwert nur etwa halb so hoch wie nötig). Für Geräte der Art `hyper` setzt die Bridge `acMode` im Report deshalb aus der gemeldeten Leistung: `gridInputPower` größer 0 ergibt 1, sonst `outputHomePower` größer 0 ergibt 2. Bei 0/0 oder ohne Leistungswerte bleibt der gemeldete Wert. Andere Geräteklassen sind unverändert.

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
  Cloud-API allein reicht nicht). Aktuelle Tools:
  [reinhard-brandstaedter/solarflow-bt-manager](https://github.com/reinhard-brandstaedter/solarflow-bt-manager) (empfohlen, aktiv),
  [Zendure/Zendure-HA](https://github.com/Zendure/Zendure-HA) (macht die Umstellung im Config-Flow selbst),
  [nograx/zendure-cloud-disconnector](https://github.com/nograx/zendure-cloud-disconnector),
  Android: [manganate006/zendure-cloud-disconnect](https://github.com/manganate006/zendure-cloud-disconnect).
  Das ältere [frankherchet/hyper2000-mqtt](https://github.com/frankherchet/hyper2000-mqtt) (2023) ist überholt.
- **Hyper 2000 am lokalen Broker:** Berichte über MQTT-Hänger/Deadlocks (MASTER 2.1.47);
  Community-Fix: [pulsarz/hyper2000-mqtt-fix](https://github.com/pulsarz/hyper2000-mqtt-fix) (BLE-OTA).
- Danach ist die Zendure-App/Cloud für das Gerät **offline** (Firmware-Updates
  nur nach Rückstellung) — **außer** eine Integration wie Zendure-HA leitet die lokalen
  MQTT-Daten an die Cloud weiter (Cloud-Relay, `isHA`-Flag); dann bleibt die App versorgt.
  Dieses Add-on macht **kein** Cloud-Relay.
- Der Hyper ignoriert `properties/write`, solange `autoModel != 0` (8/9) oder das
  Gerät in einem Cluster ist. Für die Steuerung über `hemsEP` hebt das Add-on
  `hemsState` auf 1 (wie Zendure-HA) und setzt `autoModel` bei Bedarf auf 0.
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

## Zugriffsschutz (UI/API)

Das Add-on läuft im LAN auf Port 8790 (UI+API) und 8090 (zenSDK-Fassade). **UI und API sind
durch HTTP-Basic-Auth geschützt** (`ui.user`/`ui.password` in `addon_config.json`, Standard-User `admin`).
Das Passwort wird bei der Installation erzeugt und ausgegeben (`install.sh`/`install.ps1`), es steht
in `addon_config.json` unter `ui.password`; beim ersten Start ohne Passwort wird eines erzeugt und ins Log geschrieben.
Unter Linux wird die Datei mit Modus `0600` gespeichert, da sie auch Cloud- und Broker-Zugangsdaten enthält.
Abschalten (nur in vertrauenswürdigem Netz): `"ui": {"auth": false}`.
Die Bridge (Port 8090) hat bewusst keine Auth — sie ist für den Controller gedacht.
Basic Auth läuft über **HTTP (unverschlüsselt)** — das Add-on ist fürs Heim-LAN gedacht, nicht ans Internet
exponieren (kein Port-Forwarding auf 8790/8090).

## Tests

```bash
./tests/wizard_check.sh     # JS-Syntax + Headless-Chromium: Assistent laedt, Steps schalten, Check schreibt
python3 tests/mdns_test.py  # mDNS-Suche mit Mock-Responder (_mqtt._tcp)
python3 tests/unit_test.py   # Logik-Tests (Teil-Writes, hemsState, dryRun-autoModel, broker_conf, Ports)
python3 tests/mqtt_loop_test.py   # MQTT-Netzwerk-Thread wie paho: keine Blockade in Callbacks, PUBACK, Wiederholung, Quittung, success
```
(Headless-Teil wird uebersprungen, wenn kein chromium installiert ist.)

## API (für Neugierige)

`GET /api/bootstrap`, `GET /api/checks`, `GET /api/log`, `GET /api/status`,
`POST /api/suite/fetch`, `POST /api/system/install`, `POST /api/cloud/fetch`,
`POST /api/devices`, `POST /api/broker/setup`, `POST /api/dryrun`,
`POST /api/configurator/start`, `POST /api/finish`.

## Lizenz

MIT
