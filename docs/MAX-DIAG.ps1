# Диагностика подключения AdsPower к сайту account-manager.com.ru
#
# Запуск: двойной клик по MAX-DIAG.bat (рядом лежит).
# Скрипт ничего не меняет — только проверяет и собирает отчёт.
# В конце отчёт автоматически копируется в буфер обмена.

$ErrorActionPreference = "SilentlyContinue"

$SERVER = "64.188.58.125"
$LOCAL_PORT = 50325          # порт AdsPower на этом компьютере
$REMOTE_PORT = 50326         # порт на сервере (личный, у каждого свой)
$KEY = Join-Path $env:USERPROFILE ".ssh\timeweb_max"
$TUNNEL_DIR = Join-Path $env:LOCALAPPDATA "adspower-tunnel"
$LOG = Join-Path $TUNNEL_DIR "tunnel.log"

$lines = New-Object System.Collections.Generic.List[string]

function Add([string]$text) { $lines.Add($text) }
function Head([string]$text) { Add ""; Add "=== $text ===" }
function Ok([string]$text)   { Add "[OK]   $text" }
function Bad([string]$text)  { Add "[FAIL] $text" }
function Info([string]$text) { Add "[i]    $text" }

Add "ДИАГНОСТИКА ADS — $(Get-Date -Format 'dd.MM.yyyy HH:mm')"
Add "Компьютер: $env:COMPUTERNAME | Пользователь: $env:USERNAME"
Add "Windows: $((Get-CimInstance Win32_OperatingSystem).Caption)"

# ------------------------------------------------------------
Head "1. ADSPOWER"
# ------------------------------------------------------------
$adsProcess = Get-Process | Where-Object {
    $_.ProcessName -match "AdsPower|SunBrowser"
} | Select-Object -First 1

if ($adsProcess) {
    Ok "AdsPower запущен (процесс $($adsProcess.ProcessName))"
} else {
    Bad "AdsPower НЕ запущен — откройте приложение и войдите"
}

try {
    $status = Invoke-WebRequest -Uri "http://127.0.0.1:$LOCAL_PORT/status" `
        -TimeoutSec 8 -UseBasicParsing
    if ($status.Content -match '"code"\s*:\s*0') {
        Ok "API AdsPower отвечает на 127.0.0.1:$LOCAL_PORT"
    } else {
        Bad "API ответил неожиданно: $($status.Content)"
    }
} catch {
    Bad "API AdsPower не отвечает на 127.0.0.1:$LOCAL_PORT — включите Local API в настройках"
}

# ------------------------------------------------------------
Head "2. SSH-КЛЮЧ"
# ------------------------------------------------------------
if (Test-Path $KEY) {
    Ok "Ключ найден: $KEY"
} else {
    Bad "Ключа нет: $KEY — создайте командой ssh-keygen (шаг 2 инструкции)"
}

if (Test-Path "$KEY.pub") {
    $pub = (Get-Content "$KEY.pub" -Raw).Trim()
    Info "Публичный ключ целиком:"
    Add "       $pub"
    Info "Эту строку нужно отправить владельцу (если ещё не отправляли)"
    try { Set-Clipboard -Value $pub } catch { }
} else {
    Bad "Нет публичного ключа $KEY.pub"
}

# ------------------------------------------------------------
Head "3. СВЯЗЬ С СЕРВЕРОМ"
# ------------------------------------------------------------
$tcp = Test-NetConnection -ComputerName $SERVER -Port 22 -InformationLevel Quiet -WarningAction SilentlyContinue
if ($tcp) {
    Ok "Сервер ${SERVER}:22 доступен"
} else {
    Bad "Сервер ${SERVER}:22 недоступен — проверьте интернет/файрвол"
}

$ssh = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
if (Test-Path $ssh) {
    Ok "Клиент OpenSSH есть"
} else {
    Bad "Нет ssh.exe — установите компонент 'Клиент OpenSSH' в Windows"
}

if (Test-Path $KEY) {
    $probe = & $ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=12 `
        -o StrictHostKeyChecking=accept-new "$SERVER" "echo SSH_OK" 2>&1
    if ($probe -match "SSH_OK") {
        Ok "Вход по ключу работает"
    } else {
        $reason = ($probe | Where-Object { $_ -and $_.ToString().Trim() } | Select-Object -First 2) -join " | "
        Bad "Вход по ключу не работает: $reason"
        Info "Скорее всего ключ ещё не добавлен на сервере (шаг 3 инструкции)"
    }
}

# ------------------------------------------------------------
Head "4. ТУННЕЛЬ"
# ------------------------------------------------------------
$tunnels = Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" |
    Where-Object { $_.CommandLine -like "*$REMOTE_PORT*" }

if ($tunnels) {
    Ok "Туннель запущен (PID: $($tunnels.ProcessId -join ', '))"
    Info "Порт на сервере: $REMOTE_PORT → локально $LOCAL_PORT"
} else {
    Bad "Туннель НЕ запущен — запустите $TUNNEL_DIR\tunnel.vbs"
}

$allSsh = Get-Process ssh -ErrorAction SilentlyContinue
if ($allSsh) {
    Info "Всего процессов ssh.exe: $($allSsh.Count) (должен быть 1)"
    if ($allSsh.Count -gt 1) {
        Bad "Больше одного ssh — лишние могут мешать, закройте их"
    }
}

if (Test-Path (Join-Path $TUNNEL_DIR "tunnel.vbs")) {
    Ok "Файл tunnel.vbs на месте"
} else {
    Bad "Нет $TUNNEL_DIR\tunnel.vbs — туннель не установлен (шаг 4)"
}

$tunnelPs1 = Join-Path $TUNNEL_DIR "tunnel.ps1"
if (Test-Path $tunnelPs1) {
    $body = Get-Content $tunnelPs1 -Raw
    if ($body -match ":$REMOTE_PORT") {
        Ok "В tunnel.ps1 правильный порт $REMOTE_PORT"
    } else {
        Bad "В tunnel.ps1 НЕ тот порт — должно быть $REMOTE_PORT (сейчас другой)"
    }
    if ($body -match "timeweb_max") {
        Ok "В tunnel.ps1 правильный ключ (timeweb_max)"
    } else {
        Bad "В tunnel.ps1 другой ключ — нужен timeweb_max"
    }
} else {
    Bad "Нет $TUNNEL_DIR\tunnel.ps1 (шаг 4)"
}

# Автозагрузка
$startup = [Environment]::GetFolderPath("Startup")
$lnk = Get-ChildItem $startup -Filter "*unnel*.lnk" -ErrorAction SilentlyContinue
if ($lnk) {
    Ok "Автозагрузка настроена: $($lnk.Name)"
} else {
    Bad "В автозагрузке нет ярлыка туннеля (шаг 5)"
}

# ------------------------------------------------------------
Head "5. ЖУРНАЛ ТУННЕЛЯ"
# ------------------------------------------------------------
if (Test-Path $LOG) {
    $tail = Get-Content $LOG -Tail 6
    foreach ($row in $tail) { Info $row }
    $lastFail = Select-String -Path $LOG -Pattern "упал|failed|Permission|timed out" -ErrorAction SilentlyContinue |
        Select-Object -Last 1
    if ($lastFail) {
        Bad "В журнале есть ошибка: $($lastFail.Line.Trim())"
    }
} else {
    Bad "Журнала нет: $LOG (туннель ни разу не запускался)"
}

# ------------------------------------------------------------
Head "6. ПРОВЕРКА СО СТОРОНЫ СЕРВЕРА"
# ------------------------------------------------------------
if (Test-Path $KEY) {
    $remote = & $ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=12 "$SERVER" `
        "curl -s --max-time 6 http://127.0.0.1:$REMOTE_PORT/status" 2>&1
    if ($remote -match '"code"\s*:\s*0') {
        Ok "Сервер видит ваш AdsPower через туннель"
    } else {
        Bad "Сервер НЕ видит AdsPower (ответ: $($remote | Select-Object -First 1))"
    }
} else {
    Info "Пропущено: нет ключа"
}

# ------------------------------------------------------------
Head "ИТОГ"
# ------------------------------------------------------------
$fails = ($lines | Where-Object { $_ -match '^\[FAIL\]' }).Count
if ($fails -eq 0) {
    Add "Всё в порядке. Можно создавать профили на сайте."
} else {
    Add "Проблем найдено: $fails. Смотрите строки [FAIL] выше."
}

$report = $lines -join "`r`n"

# Показать отчёт в окне.
$report | Write-Host

# Скопировать в буфер обмена — останется только вставить в чат.
try {
    Set-Clipboard -Value $report
    Write-Host ""
    Write-Host "=== ОТЧЁТ СКОПИРОВАН В БУФЕР ОБМЕНА ===" -ForegroundColor Green
    Write-Host "Вставьте его в чат: Ctrl+V" -ForegroundColor Green
} catch {
    Write-Host "Не удалось скопировать автоматически — выделите текст выше." -ForegroundColor Yellow
}

# Сохранить рядом с журналом на всякий случай.
$out = Join-Path $TUNNEL_DIR "diag-report.txt"
try {
    $report | Out-File -FilePath $out -Encoding utf8
    Write-Host "Файл отчёта: $out" -ForegroundColor Gray
} catch { }

Write-Host ""
Write-Host "Нажмите Enter, чтобы закрыть окно..." -ForegroundColor Gray
Read-Host | Out-Null