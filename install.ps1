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
# IMPORTANT: param() muss die erste Anweisung sein - erst danach $ErrorActionPreference.
# (Stand davor stand $ErrorActionPreference darueber -> Skript starb beim Laden.)
param(
  [switch]$NoTask,
  [switch]$NoFirewall,
  [string]$SuiteDir = ""
)

$ErrorActionPreference = "Stop"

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
  # py -3 bevorzugen (python in WindowsApps ist oft nur der Store-Platzhalter,
  # den SYSTEM nicht starten kann) und WindowsApps ausschliesen.
  $x = Get-Command py -ErrorAction SilentlyContinue
  if ($x -and $x.Source -notlike "*WindowsApps*") {
    try {
      $out = & $x.Source -3 -c "import sys; print(sys.executable)" 2>$null
      if ($LASTEXITCODE -eq 0 -and $out) { return $out.Trim() }
    } catch { }
  }
  foreach ($c in @("python", "py")) {
    $cmd = Get-Command $c -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { return $cmd.Source }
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
& $py -m pip install --upgrade paho-mqtt
if ($LASTEXITCODE -ne 0) {
  Write-Host "  Warnung: paho-mqtt konnte nicht installiert werden (Code $LASTEXITCODE). Bitte pruefen."
}

# Mosquitto (lokaler Broker) wird absichtlich nicht automatisch installiert:
# der Assistent bietet die Installation bei Bedarf an (System-Check -> Mosquitto).

Write-Host "==> Dateien nach $Target"
New-Item -ItemType Directory -Force -Path $Target | Out-Null
foreach ($f in @("addon.py", "wizard.html", "README.md", "LICENSE")) {
  $src = Join-Path $Src $f
  if (Test-Path $src) { Copy-Item $src (Join-Path $Target $f) -Force }
}

# Stand des Quell-Klons (Branch/Commit) feststellen, bei Nicht-main warnen, fuer die Anzeige im Add-on speichern
$gitBranch = ""; $gitCommit = ""; $gitDate = ""
if ((Test-Path (Join-Path $Src ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
  try {
    $gitBranch = (& git -c safe.directory=* -C $Src rev-parse --abbrev-ref HEAD 2>$null | Out-String).Trim()
    $gitCommit = (& git -c safe.directory=* -C $Src rev-parse --short HEAD 2>$null | Out-String).Trim()
    $gitDate   = (& git -c safe.directory=* -C $Src log -1 --format=%cs 2>$null | Out-String).Trim()
  } catch { }
  if ($gitBranch -and $gitBranch -ne "main") {
    Write-Host ""
    Write-Host "!!! WARNUNG: Der Klon steht auf dem Branch '$gitBranch', nicht auf 'main'." -ForegroundColor Yellow
    Write-Host "!!! Neue Versionen erscheinen nur auf 'main'. Empfohlen:" -ForegroundColor Yellow
    Write-Host "!!!   git checkout main; git pull; .\install.ps1" -ForegroundColor Yellow
    Write-Host ""
  }
}
$appVer = ""
$verLine = Select-String -Path (Join-Path $Src "addon.py") -Pattern '^APP_VERSION = "(.*)"' | Select-Object -First 1
if ($verLine) { $appVer = $verLine.Matches[0].Groups[1].Value }
$bi = @{ version = $appVer; source = "install.ps1"; branch = $gitBranch; commit = $gitCommit; date = $gitDate } | ConvertTo-Json -Compress
# UTF-8 ohne BOM (Python json.load verträgt kein BOM)
[System.IO.File]::WriteAllText((Join-Path $Target "build_info.json"), $bi, (New-Object System.Text.UTF8Encoding($false)))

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
      # nur Private-Profil (Home/LAN) - nicht Public
      New-NetFirewallRule -DisplayName $name -Direction Inbound -LocalPort $port -Protocol TCP -Action Allow -Profile Private -ErrorAction SilentlyContinue | Out-Null
      Write-Host "  angelegt: $name (nur Private-Profil)"
    }
  }
} else {
  Write-Host "==> Firewall uebersprungen (-NoFirewall)"
}

if (-not $NoTask) {
  Write-Host "==> Aufgabe als SYSTEM (Start bei Boot)"
  $pyw = $py
  # Umgebungsvariablen fuer den Prozess (Ports, optional Suite-Dir)
  $taskEnv = @{
    "ADDON_UI_PORT" = [string]$uiPort
    "ADDON_BRIDGE_PORT" = [string]$bridgePort
    "PYTHONUNBUFFERED" = "1"
  }
  if ($SuiteDir) { $taskEnv["ZENDURE_SUITE_DIR"] = $SuiteDir }
  $action = New-ScheduledTaskAction -Execute $pyw -Argument "addon.py" -WorkingDirectory $Target
  $trigger = New-ScheduledTaskTrigger -AtStartup
  $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
  $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
  # Idempotent anlegen (vorhandene entfernen wie Register-ScheduledTask -Force)
  Register-ScheduledTask -TaskName $Task -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description "Zendure MQTT Add-on" -Force | Out-Null
  Write-Host "  Aufgabe registriert: $Task"
  if ($LASTEXITCODE -ne 0) { Write-Host "  Warnung: Register-ScheduledTask meldete Fehlercode $LASTEXITCODE" }
  # laufende Instanz beenden, damit sie mit neuem Code startet
  Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
  Start-Sleep -Milliseconds 500
  Start-ScheduledTask -TaskName $Task
} else {
  Write-Host "==> Autostart-Aufgabe uebersprungen (-NoTask)"
  Write-Host "    Start manuell: powershell -WindowStyle Hidden -Command `"cd '$Target'; python addon.py`""
}

if (-not $NoTask) {
  Start-Sleep -Seconds 2
}
Write-Host ""
Write-Host "Fertig. Einrichtungsassistent: http://127.0.0.1:$uiPort/"
if ($uiPw) { Write-Host "UI-Login: admin / $uiPw   (auch in $cfgPath -> ui.password)" }
if ($NoTask) {
  Write-Host "Tipp: Autostart uebersprungen (-NoTask). Starte den Dienst manuell:"
  Write-Host "  powershell -WindowStyle Hidden -Command \"cd '$Target'; python addon.py\""
  Write-Host "Danach oeffne: http://127.0.0.1:$uiPort/"
} else {
  $retries = 0
  while ($retries -lt 10) {
    try { $r = Invoke-WebRequest -Uri "http://127.0.0.1:$uiPort/" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop; break } catch { $retries++ ; Start-Sleep -Milliseconds 500 }
  }
  if ($retries -ge 10) { Write-Host "Dienst antwortet (noch) nicht – oeffne spaeter: http://127.0.0.1:$uiPort/" }
  else { Start-Process "http://127.0.0.1:$uiPort/" }
}
Read-Host "Enter zum Beenden"