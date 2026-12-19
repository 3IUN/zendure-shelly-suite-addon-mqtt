# Zendure MQTT Add-on — Installation (Windows)
#
#   Rechtsklick -> "Mit PowerShell ausführen"  (holt sich Admin-Rechte selbst)
#   oder in Admin-PowerShell:  powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# Was passiert:
#   * Admin-Rechte (UAC) anfordern
#   * Python/Pakete prüfen (paho-mqtt), Mosquitto prüfen/installieren (winget)
#   * Dateien nach C:\zendure\addon-mqtt kopieren
#   * Aufgabe als SYSTEM einrichten (Start bei Boot) + Firewall-Regeln (Ports aus addon_config.json)
#   * Assistent im Browser öffnen: http://127.0.0.1:<ui_port>/
$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Write-Host "Admin-Rechte werden angefordert (UAC) ..."
  $cmd = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
  Start-Process powershell -Verb RunAs -ArgumentList $cmd
  exit
}

$Src    = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = "C:\zendure\addon-mqtt"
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

Write-Host "==> Mosquitto"
$mosq = Get-Command mosquitto -ErrorAction SilentlyContinue
if (-not $mosq) {
  $p = "C:\Program Files\mosquitto\mosquitto.exe"
  if (-not (Test-Path $p)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
      winget install -e --id EclipseFoundation.Mosquitto --accept-package-agreements --accept-source-agreements
    } else {
      Write-Host "Mosquitto fehlt und winget nicht verfügbar: bitte https://mosquitto.org/download/ installieren."
    }
  }
}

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

Write-Host "==> Firewall"
foreach ($port in ($uiPort, $bridgePort | Select-Object -Unique)) {
  New-NetFirewallRule -DisplayName "Zendure MQTT Addon ($port)" -Direction Inbound -LocalPort $port -Protocol TCP -Action Allow -ErrorAction SilentlyContinue | Out-Null
}

Write-Host "==> Aufgabe als SYSTEM (Start bei Boot)"
$pyw = $py
$tr = "cmd /c set `"ADDON_UI_PORT=$uiPort`" && set `"ADDON_BRIDGE_PORT=$bridgePort`" && cd /d `"$Target`" && `"$pyw`" addon.py"
schtasks /create /tn $Task /tr $tr /sc onstart /ru SYSTEM /rl HIGHEST /f | Out-Null
# laufende Aufgabe beenden, damit sie mit dem neuen Code startet (schtasks /run allein tut das nicht)
schtasks /end /tn $Task 2>$null | Out-Null
Start-Sleep -Milliseconds 500
schtasks /run /tn $Task | Out-Null

Start-Sleep -Seconds 2
Write-Host ""
Write-Host "Fertig. Einrichtungsassistent: http://127.0.0.1:$uiPort/"
if ($uiPw) { Write-Host "UI-Login: admin / $uiPw   (auch in $cfgPath -> ui.password)" }
Start-Process "http://127.0.0.1:$uiPort/"
Read-Host "Enter zum Beenden"
