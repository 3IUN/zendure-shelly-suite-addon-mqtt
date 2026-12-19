#!/usr/bin/env bash
# Smoke-Test fuer den Assistenten (wizard.html):
#   1) JS-Syntax pruefen
#   2) wenn chromium da: Seite headless laden, pruefen dass das Script laeuft
#      (nur Schritt 1 sichtbar, "pruefe ..." weggeschrieben)
set -euo pipefail
cd "$(dirname "$0")/.."

python3 - > /tmp/wizard_js_check.js <<'PY'
import re
s = open("wizard.html", encoding="utf-8").read()
m = re.search(r"<script>(.*)</script>", s, re.S)
print(m.group(1))
PY
node --check /tmp/wizard_js_check.js
echo "OK  JS-Syntax"

CH="$(command -v chromium || command -v chromium-browser || true)"
if [ -z "$CH" ]; then
  echo "SKIP DOM-Check (kein chromium gefunden)"; exit 0
fi

TMP="$(mktemp -d)"
cp addon.py wizard.html "$TMP/"
echo '{"setup_done": false, "ui": {"auth": false}}' > "$TMP/addon_config.json"
(cd "$TMP" || exit 1
 ADDON_UI_PORT=18793 ADDON_BRIDGE_PORT=18093 nohup python3 addon.py >"$TMP/addon.log" 2>&1 &
 echo $! > "$TMP/pid")
sleep 2
DOM="$("$CH" --headless=new --disable-gpu --no-sandbox --virtual-time-budget=4000 --dump-dom "http://127.0.0.1:18793/" 2>/dev/null || true)"
kill "$(cat "$TMP/pid" 2>/dev/null)" 2>/dev/null || true
rm -rf "$TMP"

echo "$DOM" | grep -q 'class="card step" id="step1"' || { echo "FAIL: step1 nicht sichtbar"; exit 1; }
echo "$DOM" | grep -q 'class="card step hidden" id="step2"' || { echo "FAIL: step2 sichtbar -> JS laeuft nicht"; exit 1; }
if echo "$DOM" | grep -q 'id="suiteState" class="msg">prüfe'; then
  echo "FAIL: suiteState blieb bei 'pruefe ...' (JS lief nicht)"; exit 1
fi
echo "$DOM" | grep -q 'Add-on v' || { echo "FAIL: Version wird im Assistenten nicht angezeigt"; exit 1; }
echo "OK  Wizard-DOM (JS laeuft, Steps geschaltet, Check geschrieben, Version angezeigt)"
