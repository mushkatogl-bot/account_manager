# Одна команда: пересоздаёт файлы туннеля и запускает его. Вложенных
# кавычек нет — PowerShell не запутается.

$d = Join-Path $env:LOCALAPPDATA "adspower-tunnel"
New-Item -ItemType Directory -Force $d | Out-Null

$tunnel = @'
$ErrorActionPreference = "SilentlyContinue"
$SERVER = "64.188.58.125"
$KEY = Join-Path $env:USERPROFILE ".ssh\timeweb_max"
$DIR = Join-Path $env:LOCALAPPDATA "adspower-tunnel"
$LOG = Join-Path $DIR "tunnel.log"
$LOCK = Join-Path $DIR "tunnel.pid"
$SSH = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"

function L($t) {
    Add-Content -Path $LOG -Value ("[{0}] {1}" -f (Get-Date -Format "dd.MM HH:mm:ss"), $t) -Encoding UTF8
}

if (Test-Path $LOCK) {
    $old = Get-Content $LOCK -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)) {
        L "already running (PID $old)"
        exit
    }
}
Set-Content -Path $LOCK -Value $PID

L "start, PID $PID"
while ($true) {
    L "connecting to $SERVER"
    & $SSH -i $KEY -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=accept-new -R "127.0.0.1:50326:127.0.0.1:50325" -N $SERVER 2>> $LOG
    L "closed (code $LASTEXITCODE), retry in 15s"
    Start-Sleep -Seconds 15
}
'@
[IO.File]::WriteAllText((Join-Path $d "tunnel.ps1"), $tunnel, (New-Object Text.UTF8Encoding($true)))

$vbs = @'
Dim sh
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\adspower-tunnel\tunnel.ps1""", 0, False
'@
[IO.File]::WriteAllText((Join-Path $d "tunnel.vbs"), $vbs, (New-Object Text.UTF8Encoding($false)))

# Старые копии гасим.
Remove-Item (Join-Path $d "tunnel.pid") -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object { $_.CommandLine -like "*adspower-tunnel\tunnel.ps1*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep 2

# Запуск: wscript открывает vbs и сразу выходит.
wscript.exe (Join-Path $d "tunnel.vbs")
Start-Sleep 8

Write-Host ""
Write-Host "=== ЖУРНАЛ ===" -ForegroundColor Cyan
Get-Content (Join-Path $d "tunnel.log") -Tail 6 -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "=== ADSPOWER ЛОКАЛЬНО ===" -ForegroundColor Cyan
try {
    $r = Invoke-WebRequest http://127.0.0.1:50325/status -UseBasicParsing -TimeoutSec 6
    Write-Host $r.Content
} catch {
    Write-Host "AdsPower не отвечает на 50325 — запустите AdsPower" -ForegroundColor Yellow
}
