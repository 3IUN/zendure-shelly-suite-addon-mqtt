#!/usr/bin/env bash
# Zendure MQTT Add-on — Installation (Linux / Raspberry Pi)
#
#   ./install.sh        (holt sich am Anfang sudo, falls nötig)
#
# Was passiert:
#   * notwendige Pakete (python3, git, curl, paho-mqtt) installieren
#   * Mosquitto (lokaler Broker) wird NICHT automatisch installiert/gestartet -
#     das passiert nur auf Wunsch im Einrichtungsassistenten
#   * Helper + enge sudoers-Regel anlegen (für die Buttons im Assistenten)
#   * Add-on nach <Suite-Ordner>/addon-mqtt kopieren (Standard: ~/zendure/addon-mqtt)
#   * systemd-Unit einrichten und starten (Web: Port 8790, Bridge: Port 8090)
#   * URL des Einrichtungsassistenten ausgeben
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  exec sudo -E "$0" "$@"
fi

USER_REAL="${SUDO_USER:-$USER}"
USER_HOME="$(getent passwd "$USER_REAL" | cut -d: -f6)"
SUITE_DIR="${ZENDURE_SUITE_DIR:-$USER_HOME/zendure}"
TARGET="$SUITE_DIR/addon-mqtt"
SRC="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python3)"
UNIT="/etc/systemd/system/zendure-addon-mqtt.service"
HELPER="/usr/local/sbin/zendure-addon-helper"

echo "==> Pakete"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq || true
apt-get install -y python3 git curl >/dev/null
apt-get install -y python3-paho-mqtt >/dev/null 2>&1 || python3 -m pip install --break-system-packages paho-mqtt >/dev/null 2>&1 || true

echo "==> Helper + sudoers"
install -m 0755 "$SRC/zendure-addon-helper" "$HELPER"
cat > /etc/sudoers.d/zendure-addon-mqtt <<EOF
# Zendure MQTT Add-on: eng begrenzter Helper (Install-Buttons im Assistenten)
$USER_REAL ALL=(root) NOPASSWD: $HELPER
EOF
chmod 0440 /etc/sudoers.d/zendure-addon-mqtt

# Stand des Quell-Klons feststellen (Branch/Commit); Warnung, wenn nicht 'main'
GIT_BRANCH=""; GIT_COMMIT=""; GIT_DATE=""
if [ -e "$SRC/.git" ] && command -v git >/dev/null 2>&1; then
  GIT_BRANCH="$(git -c safe.directory='*' -C "$SRC" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  GIT_COMMIT="$(git -c safe.directory='*' -C "$SRC" rev-parse --short HEAD 2>/dev/null || true)"
  GIT_DATE="$(git -c safe.directory='*' -C "$SRC" log -1 --format=%cs 2>/dev/null || true)"
  if [ -n "$GIT_BRANCH" ] && [ "$GIT_BRANCH" != "main" ]; then
    echo
    echo "!!! WARNUNG: Der Klon steht auf dem Branch '$GIT_BRANCH', nicht auf 'main'."
    echo "!!! Neue Versionen erscheinen nur auf 'main'. Empfohlen:"
    echo "!!!   git checkout main && git pull && ./install.sh"
    echo
  fi
fi

echo "==> Add-on nach $TARGET kopieren"
install -d -o "$USER_REAL" "$TARGET"
for f in addon.py wizard.html README.md LICENSE .gitignore; do
  [ -f "$SRC/$f" ] && install -m 0644 -o "$USER_REAL" "$SRC/$f" "$TARGET/$f"
done

# Build-Info fuer die Anzeige im Add-on (der Installationsordner hat kein .git)
APP_VER="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "$SRC/addon.py" | head -1)"
python3 - "$TARGET/build_info.json" "$APP_VER" "$GIT_BRANCH" "$GIT_COMMIT" "$GIT_DATE" <<'BIEOF'
import json, sys
p, ver, br, co, dt = sys.argv[1:6]
json.dump({"version": ver, "source": "install.sh", "branch": br, "commit": co, "date": dt}, open(p, "w"))
BIEOF
chown "$USER_REAL" "$TARGET/build_info.json"

# UI-Login (Basic Auth) einmalig anlegen, falls noch keine Config da ist
if [ ! -f "$TARGET/addon_config.json" ]; then
  PW="$(python3 -c 'import secrets;print(secrets.token_urlsafe(9))')"
  python3 - "$TARGET/addon_config.json" "$PW" <<'PYEOF'
import json, sys
p, pw = sys.argv[1], sys.argv[2]
json.dump({"ui": {"user": "admin", "password": pw, "auth": True}}, open(p, "w"))
PYEOF
  chown "$USER_REAL" "$TARGET/addon_config.json"
fi
chown "$USER_REAL" "$TARGET/addon_config.json"
chmod 0600 "$TARGET/addon_config.json"
UI_PW="$(python3 - "$TARGET/addon_config.json" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8-sig") as f:
        print(json.load(f).get("ui", {}).get("password", ""))
except Exception:
    print("")
PYEOF
)"
read -r UI_PORT BRIDGE_PORT <<<"$(python3 - "$TARGET/addon_config.json" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8-sig") as f:
        cfg = json.load(f)
    ui, bridge = int(cfg.get("ui_port", 8790)), int(cfg.get("bridge_port", 8090))
    if not 1 <= ui <= 65535: ui = 8790
    if not 1 <= bridge <= 65535: bridge = 8090
except Exception:
    ui, bridge = 8790, 8090
print(ui, bridge)
PYEOF
)"

echo "==> systemd-Unit"
cat > "$UNIT" <<EOF
[Unit]
Description=Zendure MQTT Add-on (Bridge + Einrichtungsassistent)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_REAL
WorkingDirectory=$TARGET
ExecStart=$PY -u $TARGET/addon.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable zendure-addon-mqtt >/dev/null 2>&1 || true
# Wichtig: enable --now startet einen bereits laufenden Dienst NICHT neu. Nach dem
# Kopieren neuer Dateien muss der alte Prozess aber ersetzt werden (sonst laeuft
# alter Code weiter und neue API-Endpunkte antworten 404).
systemctl restart zendure-addon-mqtt

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Fertig. Dienst laeuft mit dem neuen Stand (neu gestartet)."
echo "Einrichtungsassistent: http://${IP:-<PI-IP>}:${UI_PORT}/"
echo "(Bridge-Port: ${BRIDGE_PORT})"
if [ -n "$UI_PW" ]; then
  echo "UI-Login: admin / $UI_PW   (auch in $TARGET/addon_config.json -> ui.password)"
fi
