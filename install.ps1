# Zendure MQTT Add-on — Installation (Windows)
#
#   Rechtsklick -> "Mit PowerShell ausführen"  (holt sich Admin-Rechte selbst)
#   oder in Admin-PowerShell:  powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# Was passiert:
#   * Admin-Rechte (UAC) anfordern
#   * Python + paho-mqtt sicherstellen; Mosquitto (lokaler Broker) nur auf Wunsch
#     im Assistenten (winget) – install.ps1 installiert es nicht automatisch
#   * Dateien in den Benutzerordner kopieren: %LOCALAPPDATA%\ZendureMqttAddon
#     (nicht C:\zendure – das gehoert nicht in den Windows-Installationspfad)
#   * optional: Autostart-Aufgabe als SYSTEM + Firewall-Regeln (default AN, per
#     Schalter -NoTask / -NoFirewall abschaltbar – der Nutzer soll selbst waehlen)
#   * Assistent im Browser oeffnen: http://127.0.0.1:<ui_port>/
#
# Beispiel ohne Automatisierung (nur Dateien + Konfigurator starten):
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoTask -NoFirewall
$ErrorActionPreference = "Stop"

param(
  [switch]$NoTask,
  [switch]$NoFirewall,
  [string]$SuiteDir = ""
)

# Suite-Pfad als Umgebungsvariable fuer den Assistenten setzen (z.B. --SuiteDir "C:\meine-suite")
if ($SuiteDir) {
  Write-Host "Suite-Dir gesetzt: $SuiteDir"
}

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Write-Host "Admin-Rechte werden angefordert (UAC) ..."
  $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
  if ($NoTask) { $argList += " -NoTask" }
  if ($NoFirewall) { $argList += " -NoFirewall" }
  if ($SuiteDir) { $argList += " -SuiteDir `"$SuiteDir`"" }
  Start-Process powershell -Verb RunAs -ArgumentList $argList
  exit
}

$Src    = Split-Path -Parent $MyInvocation.MyCommand.Path
# Installationsort im Benutzerprofil statt unter C:\ (konsistent zur Surfer-Suite)
$Target = Join-Path $env:LOCALAPPDATA "ZendureMqttAddon"
$Task   = "ZendureMqttAddon"

function Find-Python {
  foreach ($c in @("python", "py")) {
    $cmd = Get-Command $c -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
  }
  return $null
}

$py = Find-Python
if (-not $py) {
  Write-Host "Python 3 nicht gefunden. Bitte von https://www.python.org/downloads/ installieren (Add to PATH)."
  Read-Host "Enter zum Beenden"
  exit 1
}

Write-Host "==> paho-mqtt"
& $py -m pip install --upgrade paho-mqtt | Out-Null

# Mosquitto (lokaler Broker) wird absichtlich nicht automatisch installiert:
# der Assistent bietet die Installation bei Bedarf an (System-Check -> Mosquitto).

Write-Host "==> Dateien nach $Target"
New-Item -ItemType Directory -Force -Path $Target | Out-Null
foreach ($f in @("addon.py", "wizard.html", "README.md", "LICENSE")) {
  $src = Join-Path $Src $f
  if (Test-Path $src) { Copy-Item $src (Join-Path $Target $f) -Force }
}

Write-Host "==> UI-Login (Basic Auth)"
$cfgPath = Join-Path $Target "addon_config.json"
$uiPw = ""
if (-not (Test-Path $cfgPath)) {
  $chars = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
  $uiPw = -join (1..12 | ForEach-Object { $chars[(Get-Random -Maximum $chars.Length)] })
  $json = @{ ui = @{ user = "admin"; password = $uiPw; auth = $true } } | ConvertTo-Json
  # ohne BOM schreiben (PowerShell 5 "Set-Content -Encoding UTF8" schreibt ein BOM, das Python stoert)
  [IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
} else {
  try { $uiPw = (Get-Content $cfgPath -Raw | ConvertFrom-Json).ui.password } catch { $uiPw = "" }
}

# Ports aus der Config (falls gesetzt), sonst Standard
$uiPort = 8790; $bridgePort = 8090
try {
  $cfgObj = Get-Content $cfgPath -Raw | ConvertFrom-Json
  if ($cfgObj.ui_port) { $uiPort = [int]$cfgObj.ui_port }
  if ($cfgObj.bridge_port) { $bridgePort = [int]$cfgObj.bridge_port }
} catch { }

# Firewall-Regeln idempotent anlegen (nur wenn sie noch fehlen) oder ganz ueberspringen
if (-not $NoFirewall) {
  Write-Host "==> Firewall (idempotent)"
  $existing = @(Get-NetFirewallRule -DisplayName "Zendure MQTT Addon*" -ErrorAction SilentlyContinue)
  $existingNames = @($existing | ForEach-Object { $_.DisplayName })
  foreach ($port in ($uiPort, $bridgePort | Select-Object -Unique)) {
    $name = "Zendure MQTT Addon ($port)"
    if ($existingNames -contains $name) {
      Write-Host "  (Regel existiert bereits: $name)"
    } else {
      New-NetFirewallRule -DisplayName $name -Direction Inbound -LocalPort $port -Protocol TCP -Action Allow -ErrorAction SilentlyContinue | Out-Null
      Write-Host "  angelegt: $name"
    }
  }
} else {
  Write-Host "==> Firewall uebersprungen (-NoFirewall)"
}

if (-not $NoTask) {
  Write-Host "==> Aufgabe als SYSTEM (Start bei Boot)"
  $pyw = $py
  $envBlock = ""
  if ($SuiteDir) { $envBlock += "set `"ZENDURE_SUITE_DIR=$SuiteDir`" && " }
  $tr = "cmd /c set `"ADDON_UI_PORT=$uiPort`" && set `"ADDON_BRIDGE_PORT=$bridgePort`" && $envBlock" +
        "cd /d `"$Target`" && `"$pyw`" addon.py"
  schtasks /create /tn $Task /tr $tr /sc onstart /ru SYSTEM /rl HIGHEST /f | Out-Null
  # laufende Aufgabe beenden, damit sie mit dem neuen Code startet (schtasks /run allein tut das nicht)
  schtasks /end /tn $Task 2>$null | Out-Null
  Start-Sleep -Milliseconds 500
  schtasks /run /tn $Task | Out-Null
} else {
  Write-Host "==> Autostart-Aufgabe uebersprungen (-NoTask)"
  Write-Host "    Start manuell: powershell -WindowStyle Hidden -Command `"cd '$Target'; python addon.py`""
}

Start-Sleep -Seconds 2
Write-Host ""
Write-Host "Fertig. Einrichtungsassistent: http://127.0.0.1:$uiPort/"
if ($uiPw) { Write-Host "UI-Login: admin / $uiPw   (auch in $cfgPath -> ui.password)" }
Start-Process "http://127.0.0.1:$uiPort/"
Read-Host "Enter zum Beenden"