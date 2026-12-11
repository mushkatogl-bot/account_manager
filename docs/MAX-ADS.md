# Настройка AdsPower для Макса

Задача: сайт `account-manager.com.ru` должен видеть AdsPower, установленный
на **твоём** компьютере, а не на компьютере владельца.

Как это работает: твой AdsPower слушает `127.0.0.1:50325` у тебя локально.
Сайт стоит на сервере и сам до тебя не дотянется. Поэтому мы делаем
**обратный SSH-туннель**: твой компьютер сам подключается к серверу и
пробрасывает туда порт `50326`, а сервер перенаправляет его на твой
`50325`. Снаружи это выглядит так, будто AdsPower стоит на сервере.

Твой порт — **50326**. У владельца — 50325, они не конфликтуют.

---

## Шаг 1. Установить AdsPower и запустить

1. Скачать с `https://www.adspower.com/download` и установить.
2. Запустить и войти в свой аккаунт.
3. Проверить, что API работает: открыть в браузере
   `http://127.0.0.1:50325/status`
   Должно быть: `{"code":0,"msg":"success"}`.

Если не работает — в AdsPower: **Настройки → API** (или «Local API»),
включить.

---

## Шаг 2. Создать SSH-ключ

Ключ нужен, чтобы твой компьютер мог подключаться к серверу без пароля.

1. Нажать `Win + R`, ввести `powershell`, Enter.
2. Вставить одну строку и нажать Enter:

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\timeweb_max" -N '""' -C "max-tunnel"
```

3. Появится два файла. Нужен **публичный** — он заканчивается на `.pub`.
4. Показать его содержимое:

```powershell
Get-Content "$env:USERPROFILE\.ssh\timeweb_max.pub"
```

5. Скопировать всю строку (начинается с `ssh-ed25519 …`) и **отправить
   владельцу**. Это публичная часть, её можно передавать.

Приватный файл `timeweb_max` **никуда не отправлять и никому не показывать**.

---

## Шаг 3. Получить доступ на сервер (делает владелец)

Владелец добавляет присланную строку в `~/.ssh/authorized_keys` на сервере.
После этого проверить у себя:

```powershell
ssh -i "$env:USERPROFILE\.ssh\timeweb_max" -o BatchMode=yes root@64.188.58.125 "echo OK"
```

Должно ответить `OK`. Если просит пароль — ключ ещё не добавлен.

---

## Шаг 4. Установить туннель

1. Создать папку: `C:\Users\<твоё имя>\AppData\Local\adspower-tunnel`
2. В ней создать файл `tunnel.ps1` с таким содержимым (порт **50326**):

```powershell
$ErrorActionPreference = "Continue"
$key = Join-Path $env:USERPROFILE ".ssh\timeweb_max"
$ssh = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
$log = Join-Path $env:LOCALAPPDATA "adspower-tunnel\tunnel.log"

# Один экземпляр: второй запуск ничего не делает.
$existing = Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*50326*" }
if ($existing) {
    "[$(Get-Date -Format 'dd.MM HH:mm:ss')] туннель уже работает" |
        Out-File -Append -Encoding utf8 $log
    exit 0
}

while ($true) {
    & $ssh -N -i $key `
        -o ExitOnForwardFailure=yes `
        -o ServerAliveInterval=20 `
        -o ServerAliveCountMax=3 `
        -o StrictHostKeyChecking=accept-new `
        -R 127.0.0.1:50326:127.0.0.1:50325 `
        root@64.188.58.125 2>&1 | Out-Null

    "[$(Get-Date -Format 'dd.MM HH:mm:ss')] туннель упал, перезапуск через 15 сек" |
        Out-File -Append -Encoding utf8 $log
    Start-Sleep -Seconds 15
}
```

3. Рядом создать `tunnel.vbs` (запускает скрипт без окна):

```vbs
CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & _
    CreateObject("WScript.Shell").ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\adspower-tunnel\tunnel.ps1""", 0, False
```

4. Запустить один раз:

```powershell
wscript.exe "$env:LOCALAPPDATA\adspower-tunnel\tunnel.vbs"
```

5. Проверить, что туннель поднялся (у владельца или через сайт):
   на сервере `curl http://127.0.0.1:50326/status` должен вернуть
   `{"code":0,"msg":"success"}`.

---

## Шаг 5. Автозапуск при включении компьютера

1. Нажать `Win + R`, ввести `shell:startup`, Enter — откроется папка
   «Автозагрузка».
2. Правой кнопкой → **Создать → Ярлык**.
3. В поле «Расположение объекта» вставить:

```
wscript.exe "C:\Users\<твоё имя>\AppData\Local\adspower-tunnel\tunnel.vbs"
```

4. Назвать `AdsPower Tunnel` → Готово.

Теперь после каждого входа в Windows туннель поднимется сам.

---

## Шаг 6. Проверить на сайте

1. Зайти на `https://account-manager.com.ru`.
2. Открыть любой свой аккаунт.
3. В блоке «Профиль Ads Browser» нажать **«Создать профиль»**.

Должен создаться профиль в **твоём** AdsPower (не у владельца).
Если ошибка — смотреть `tunnel.log` и проверять шаг 4.5.

---

## Шаг 7. Загрузить свои прокси

1. Меню **«Прокси»**.
2. Вставить строки вида:

```
http://user:pass@host:port[ссылка]
```

3. Нажать «Загрузить».

Пул у тебя свой: прокси, которые загрузишь ты, видишь только ты, и они
выдаются только твоим аккаунтам. Прокси владельца тебе не достанутся.

---

## Что важно помнить

- **Компьютер должен быть включён**, AdsPower запущен. Если ПК выключен —
  кнопки профилей на сайте будут отвечать ошибкой связи.
- **Порт 50326** — твой. Не меняй его, иначе сайт не найдёт.
- Туннель работает только на **исходящие** соединения, входящие порты на
  твоём роутере открывать не нужно.
- Если сменил компьютер или переустановил Windows — ключ и скрипт нужно
  перенести заново.
- Пароли и приватный ключ в переписке не отправлять.

---

## Если что-то не работает

| Симптом | Что проверить |
|---|---|
| `ssh: connect ... timed out` | интернет, адрес сервера, порт 22 |
| `Permission denied` | ключ не добавлен владельцем |
| `remote port forwarding failed` | порт 50326 уже занят — закрыть лишние `ssh.exe` |
| Сайт пишет «Ads Browser недоступен» | туннель и AdsPower запущены? |
| Профили создаются не там | в админке у пользователя MAX должен быть адрес `http://127.0.0.1:50326` |