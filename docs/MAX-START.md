# Настройка AdsPower для Макса — короткая версия

Всё уже готово на сервере. Осталось поднять туннель у тебя на компьютере.

---

## Шаг 1. Проверить, что AdsPower запущен

Открой AdsPower и войди в свой аккаунт. Потом открой в браузере:

```
http://127.0.0.1:50325/status
```

Должно быть `{"code":0,"msg":"success"}`.

Если не работает — в AdsPower: **Настройки → API** → включить Local API.

---

## Шаг 2. Запустить туннель

`Win + R` → `powershell` → Enter. Вставь блок целиком:

```powershell
$d = "$env:LOCALAPPDATA\adspower-tunnel"
Remove-Item "$d\tunnel.pid" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
  Where-Object { $_.CommandLine -like "*adspower-tunnel\tunnel.ps1*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Process wscript.exe -ArgumentList "`"$d\tunnel.vbs`"" -WindowStyle Hidden
Start-Sleep 8
Get-Content "$d\tunnel.log" -Tail 4
```

В журнале должно быть примерно:

```
[13.12 15:20:11] start, PID 1234
[13.12 15:20:11] connecting to 64.188.58.125
```

Если появилось `closed (code 255), retry in 15s` — туннель не подключился,
скажи владельцу, он посмотрит с сервера.

---

## Шаг 3. Проверить, что работает

На сайте открой любой свой аккаунт и нажми **«Создать профиль»**.

Профиль должен появиться **в твоём** AdsPower. Если пишет
«Ads Browser недоступен» — туннель не поднялся, вернись к шагу 2.

---

## Шаг 4. Свои прокси

Меню **«Прокси»** → вставить строки → «Загрузить».

Формат:

```
http://user:pass@host:port[ссылка]
```

Пул у тебя свой. Прокси владельца тебе не выдаются, и наоборот.

---

## Автозагрузка

Уже настроена — туннель поднимется сам при входе в Windows.
Если переустановишь Windows или сменишь компьютер, попроси владельца
сделать заново.

---

## Если не работает

| Что видно | Что делать |
|---|---|
| Сайт: «Ads Browser недоступен» | туннель не запущен — шаг 2 |
| В журнале `Permission denied` | ключ не на сервере — скажи владельцу |
| В журнале `remote port forwarding failed` | лишние `ssh.exe` — перезагрузи ПК |
| Кнопка «Создать профиль»: «Свободных прокси нет» | загрузи прокси, шаг 4 |

Журнал целиком:

```powershell
Get-Content "$env:LOCALAPPDATA\adspower-tunnel\tunnel.log" -Tail 30
```

---

## Важно

- Компьютер должен быть **включён**, AdsPower запущен. Иначе кнопки
  профилей на сайте будут отвечать ошибкой связи.
- Порт `50326` — твой, не меняй.
- Приватный ключ `timeweb_max` никому не отправляй.
