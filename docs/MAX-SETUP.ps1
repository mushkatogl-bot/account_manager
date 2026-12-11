# Установка туннеля AdsPower для Макса.
#
# Запуск: двойной клик по MAX-SETUP.bat (рядом лежит).
# Скрипт:
#   1. создаёт SSH-ключ (если его ещё нет);
#   2. создаёт tunnel.ps1 и tunnel.vbs;
#   3. добавляет туннель в автозагрузку;
#   4. показывает публичный ключ — его нужно отправить владельцу;
#   5. если ключ уже добавлен на сервере — сразу запускает туннель.
#
# Ничего не удаляет. Повторный запуск безопасен.

$ErrorActionPreference = "SilentlyContinue"

$SERVER = "64.188.58.125"
$LOCAL_PORT = 50325          # порт AdsPower на этом компьютере
$REMOTE_PORT = 50326         # порт на сервере (личный, у каждого свой)
$KEY = Join-Path $env:USERPROFILE ".ssh\timeweb_max"
$TUNNEL_DIR = Join-Path $env:LOCALAPPDATA "adspower-tunnel"
$TUNNEL_PS1 = Join-Path $TUNNEL_DIR "tunnel.ps1"
$TUNNEL_VBS = Join-Path $TUNNEL_DIR "tunnel.vbs"
$SSH = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"

Write-Host "=== УСТАНОВКА ТУННЕЛЯ ADSPOWER ===" -ForegroundColor Cyan
Write-Host ""

# ------------------------------------------------------------
# 1. КЛЮЧ
# ------------------------------------------------------------
if (-not (Test-Path $KEY)) {
    Write-Host "Создаю SSH-ключ..." -ForegroundColor Yellow
    $sshKeygen = Join-Path $env:SystemRoot "System32\OpenSSH\ssh-keygen.exe"
    if (-not (Test-Path $sshKeygen)) {
        Write-Host "Нет ssh-keygen. Установите компонент 'Клиент OpenSSH' в Windows." -ForegroundColor Red
        Write-Host "Параметры → Приложения → Дополнительные компоненты → OpenSSH."
        Read-Host "Нажмите Enter, чтобы закрыть"
        exit 1
    }
    New-Item -ItemType Directory -Force -Path (Split-Path $KEY) | Out-Null
    & $sshKeygen -t ed25519 -f $KEY -N '""' -C "max-tunnel"
    Write-Host ""
}

if (-not (Test-Path "$KEY.pub")) {
    Write-Host "Ключ есть, но публичной части нет: $KEY.pub" -ForegroundColor Red
    Read-Host "Нажмите Enter, чтобы закрыть"
    exit 1
}

$pub = (Get-Content "$KEY.pub" -Raw).Trim()
Write-Host "ВАШ ПУБЛИЧНЫЙ КЛЮЧ:" -ForegroundColor Green
Write-Host ""
Write-Host $pub -ForegroundColor White
Write-Host ""
try {
    Set-Clipboard -Value $pub
    Write-Host "Ключ скопирован в буфер обмена — отправьте его владельцу." -ForegroundColor Green
} catch {
    Write-Host "Скопируйте строку выше вручную." -ForegroundColor Yellow
}
Write-Host ""

# ------------------------------------------------------------
# 2. ФАЙЛЫ ТУННЕЛЯ
# ------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $TUNNEL_DIR | Out-Null

$tunnelBody = @'
$ErrorActionPreference = "SilentlyContinue"

$SERVER = "__SERVER__"
$KEY = Join-Path $env:USERPROFILE ".ssh\timeweb_max"
$DIR = Join-Path $env:LOCALAPPDATA "adspower-tunnel"
$LOG = Join-Path $DIR "tunnel.log"
$LOCK = Join-Path $DIR "tunnel.pid"
$SSH = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"

function Log($text) {
    $line = "[{0}] {1}" -f (Get-Date -Format "dd.MM HH:mm:ss"), $text
    Add-Content -Path $LOG -Value $line -Encoding UTF8
}

# Один экземпляр: если предыдущий жив — выходим.
if (Test-Path $LOCK) {
    $old = Get-Content $LOCK -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)) {
        Log "уже запущен (PID $old) — выходим"
        exit
    }
}
Set-Content -Path $LOCK -Value $PID

Log "старт туннеля, PID $PID"

while ($true) {
    Log "подключаюсь к $SERVER"
    & $SSH -i $KEY -o BatchMode=yes -o ConnectTimeout=20 `
        -o ServerAliveInterval=30 -o ServerAliveCountMax=3 `
        -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=accept-new `
        -R "127.0.0.1:__REMOTE__:127.0.0.1:__LOCAL__" -N "$SERVER" 2>> $LOG

    Log "туннель закрылся (код $LASTEXITCODE), перезапуск через 15 сек"
    Start-Sleep -Seconds 15
}
'@

$tunnelBody = $tunnelBody.Replace("__SERVER__", $SERVER)
$tunnelBody = $tunnelBody.Replace("__REMOTE__", "$REMOTE_PORT")
$tunnelBody = $tunnelBody.Replace("__LOCAL__", "$LOCAL_PORT")

$utf8Bom = New-Object System.Text.UTF8Encoding($true)
[System.IO.File]::WriteAllText($TUNNEL_PS1, $tunnelBody, $utf8Bom)
Write-Host "Создан $TUNNEL_PS1" -ForegroundColor Green

$vbsBody = @'
Dim sh, dir
Set sh = CreateObject("WScript.Shell")
dir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\adspower-tunnel"
sh.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & dir & "\tunnel.ps1""", 0, False
'@
[System.IO.File]::WriteAllText($TUNNEL_VBS, $vbsBody, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Создан $TUNNEL_VBS" -ForegroundColor Green

# ------------------------------------------------------------
# 3. АВТОЗАГРУЗКА
# ------------------------------------------------------------
$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "AdsPowerTunnel.lnk"
try {
    $wsh = New-Object -ComObject WScript.Shell
    $lnk = $wsh.CreateShortcut($lnkPath)
    $lnk.TargetPath = Join-Path $env:SystemRoot "System32\wscript.exe"
    $lnk.Arguments = '"' + $TUNNEL_VBS + '"'
    $lnk.WorkingDirectory = $TUNNEL_DIR
    $lnk.Description = "Туннель AdsPower для сайта"
    $lnk.Save()
    Write-Host "Автозагрузка настроена: $lnkPath" -ForegroundColor Green
} catch {
    Write-Host "Не удалось создать ярлык автозагрузки — добавьте вручную." -ForegroundColor Yellow
}

Write-Host ""

# ------------------------------------------------------------
# 4. ПРОВЕРКА КЛЮЧА И ЗАПУСК
# ------------------------------------------------------------
Write-Host "Проверяю вход на сервер..." -ForegroundColor Cyan
$probe = & $SSH -i $KEY -o BatchMode=yes -o ConnectTimeout=15 `
    -o StrictHostKeyChecking=accept-new "$SERVER" "echo SSH_OK" 2>&1

if ($probe -match "SSH_OK") {
    Write-Host "Вход по ключу работает." -ForegroundColor Green

    # Закрываем старые копии туннеля и запускаем свежую.
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
        Where-Object { $_.CommandLine -like "*adspower-tunnel\tunnel.ps1*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Remove-Item (Join-Path $TUNNEL_DIR "tunnel.pid") -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1

    Start-Process -FilePath (Join-Path $env:SystemRoot "System32\wscript.exe") `
        -ArgumentList ('"' + $TUNNEL_VBS + '"') -WindowStyle Hidden
    Start-Sleep -Seconds 6

    $check = Invoke-WebRequest -Uri "http://127.0.0.1:$LOCAL_PORT/status" `
        -TimeoutSec 6 -UseBasicParsing
    if ($check.Content -match '"code"\s*:\s*0') {
        Write-Host "Туннель запущен. AdsPower отвечает локально." -ForegroundColor Green
    }

    Write-Host ""
    Write-Host "Готово. Теперь на сайте откройте аккаунт и нажмите «Создать профиль»." -ForegroundColor Green
} else {
    Write-Host "Вход по ключу ещё НЕ работает." -ForegroundColor Yellow
    Write-Host "Это нормально, если ключ только что создан." -ForegroundColor Yellow
    Write-Host ""
    Write-Host "Что делать:" -ForegroundColor White
    Write-Host "  1. Отправьте владельцу публичный ключ (он уже в буфере обмена)."
    Write-Host "  2. Дождитесь ответа, что ключ добавлен."
    Write-Host "  3. Запустите этот файл (MAX-SETUP.bat) ещё раз — он всё запустит сам."
}

Write-Host ""
Write-Host "Файлы установлены в: $TUNNEL_DIR"
Write-Host "Журнал: $(Join-Path $TUNNEL_DIR 'tunnel.log')"
Write-Host ""
Write-Host "Нажмите Enter, чтобы закрыть окно..." -ForegroundColor Gray
Read-Host | Out-Null
