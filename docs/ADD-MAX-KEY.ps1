# Добавление публичного ключа Макса на сервер.
#
# Запуск: двойной клик по ADD-MAX-KEY.bat (рядом лежит).
# Скрипт спросит ключ, проверит формат и допишет его в authorized_keys
# на сервере. Повторное добавление того же ключа безопасно.

$ErrorActionPreference = "Stop"

$SERVER = "64.188.58.125"
$ADMIN_KEY = Join-Path $env:USERPROFILE ".ssh\timeweb_account_manager"
$SSH = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"

Write-Host "=== ДОБАВЛЕНИЕ КЛЮЧА МАКСА ===" -ForegroundColor Cyan
Write-Host ""
Write-Host "Вставьте строку, которую прислал Макс (начинается с ssh-ed25519)."
Write-Host "Она одна, без переносов. Затем Enter:"
Write-Host ""

$key = (Read-Host).Trim()

if (-not $key) {
    Write-Host "Пусто. Отменено." -ForegroundColor Red
    Read-Host "Enter, чтобы закрыть"
    exit 1
}

if ($key -notmatch '^ssh-(ed25519|rsa) [A-Za-z0-9+/=]+') {
    Write-Host "Это не похоже на публичный ключ." -ForegroundColor Red
    Write-Host "Должно начинаться с 'ssh-ed25519 AAAA...' или 'ssh-rsa AAAA...'"
    Write-Host "Пришлите строку целиком, без сокращений и многоточий."
    Read-Host "Enter, чтобы закрыть"
    exit 1
}

if ($key.Length -lt 60) {
    Write-Host "Ключ слишком короткий — похоже, скопирован не полностью." -ForegroundColor Red
    Read-Host "Enter, чтобы закрыть"
    exit 1
}

if (-not (Test-Path $ADMIN_KEY)) {
    Write-Host "Не найден ваш ключ: $ADMIN_KEY" -ForegroundColor Red
    Write-Host "Без него скрипт не подключится к серверу."
    Read-Host "Enter, чтобы закрыть"
    exit 1
}

# Ключ содержит только base64 и комментарий, одинарные кавычки в нём
# невозможны, поэтому безопасно обернуть в '...'.
$remote = @"
umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; if grep -qxF '$key' ~/.ssh/authorized_keys; then echo ALREADY; else echo '$key' >> ~/.ssh/authorized_keys; echo ADDED; fi
"@

Write-Host ""
Write-Host "Подключаюсь к серверу..." -ForegroundColor Cyan

$result = & $SSH -i $ADMIN_KEY -o BatchMode=yes -o ConnectTimeout=20 `
    "$SERVER" $remote 2>&1

if ($result -match "ADDED") {
    Write-Host "Ключ добавлен." -ForegroundColor Green
} elseif ($result -match "ALREADY") {
    Write-Host "Этот ключ уже был добавлен — ничего не менял." -ForegroundColor Yellow
} else {
    Write-Host "Не получилось: $result" -ForegroundColor Red
    Read-Host "Enter, чтобы закрыть"
    exit 1
}

Write-Host ""
Write-Host "Теперь Максу нужно запустить MAX-SETUP.bat ещё раз —" -ForegroundColor Green
Write-Host "скрипт проверит вход и запустит туннель сам." -ForegroundColor Green
Write-Host ""
Read-Host "Enter, чтобы закрыть"
