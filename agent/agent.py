"""Агент автоматической регистрации. Живёт на ПК владельца рядом с AdsPower.

Что делает:
1. Спрашивает у сайта задачу (зарегистрировать / войти).
2. Открывает профиль AdsPower (Playwright подключается к нему по CDP —
   прокси и отпечаток остаются профиля).
3. Выполняет шаги, делает скриншоты.
4. Отчитывается на сайт и обязательно закрывает браузер.

Память: один профиль ≈ 785 МБ. Поэтому строго по одному, с паузой
и проверкой свободной памяти перед стартом.

Запуск:
    python agent.py                 # обычный режим, опрос каждые 10 сек
    python agent.py --probe URL     # открыть ссылку и снять скриншот+HTML
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime

import requests

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("Нет Playwright. Установите: pip install playwright")
    sys.exit(1)


# ============================================================
# НАСТРОЙКИ
# ============================================================
BASE_URL = os.environ.get("AGENT_SERVER", "https://account-manager.com.ru").rstrip("/")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "").strip()
ADSPOWER = os.environ.get("ADSPOWER_API_URL", "http://127.0.0.1:50325").rstrip("/")

POLL_SECONDS = int(os.environ.get("AGENT_POLL_SECONDS", "10"))
# Минимум свободной памяти, МБ — иначе ждём, чтобы не вешать машину.
MIN_FREE_MB = int(os.environ.get("AGENT_MIN_FREE_MB", "1500"))
# Пауза между аккаунтами, сек.
BETWEEN_ACCOUNTS = int(os.environ.get("AGENT_BETWEEN_SECONDS", "45"))

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = os.path.join(HERE, "shots")
os.makedirs(SHOTS, exist_ok=True)


def log(text):
    stamp = datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {text}"
    print(line, flush=True)
    try:
        with open(os.path.join(HERE, "agent.log"), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


# ============================================================
# СВЯЗЬ С САЙТОМ
# ============================================================
def api(path, payload=None, method="POST"):
    url = f"{BASE_URL}/agent{path}"
    headers = {"X-Agent-Token": AGENT_TOKEN}
    try:
        if method == "GET":
            response = requests.get(url, headers=headers, timeout=30)
        else:
            response = requests.post(url, headers=headers, json=payload or {}, timeout=60)
    except requests.RequestException as error:
        log(f"сеть: {error}")
        return None

    if response.status_code == 403:
        log("сервер отверг токен — проверьте AGENT_TOKEN")
        return None
    try:
        return response.json()
    except ValueError:
        log(f"не JSON от сервера: {response.text[:200]}")
        return None


def report(account_id, task, ok, message="", code=""):
    result = api("/report", {
        "account_id": account_id,
        "task": task,
        "ok": ok,
        "message": message,
        "code": code,
    })
    if result is None:
        log("не удалось отправить отчёт")
    return result


# ============================================================
# ПАМЯТЬ И БРАУЗЕР
# ============================================================
def free_memory_mb():
    try:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return int(status.ullAvailPhys / (1024 * 1024))
    except Exception:  # noqa: BLE001
        return 9999


def start_browser(profile_id):
    """Открывает профиль. Возвращает (ws_endpoint, debug_port) или (None, None)."""
    try:
        response = requests.get(
            f"{ADSPOWER}/api/v1/browser/start",
            params={"user_id": profile_id},
            timeout=180,
        )
        data = response.json()
    except Exception as error:  # noqa: BLE001
        log(f"AdsPower не открыл профиль: {error}")
        return None, None

    if data.get("code") != 0:
        log(f"AdsPower ответил ошибкой: {data.get('msg')}")
        return None, None

    body = data.get("data") or {}
    ws = (body.get("ws") or {}).get("puppeteer") or ""
    port = str(body.get("debug_port") or "")
    return (ws or None), (port or None)


def stop_browser(profile_id):
    try:
        requests.get(
            f"{ADSPOWER}/api/v1/browser/stop",
            params={"user_id": profile_id},
            timeout=60,
        )
    except Exception:  # noqa: BLE001
        pass


def shot(page, name):
    path = os.path.join(SHOTS, f"{name}.png")
    try:
        page.screenshot(path=path, full_page=False)
        log(f"скриншот: {path}")
    except Exception:  # noqa: BLE001
        pass
    return path


def dump_html(page, name):
    path = os.path.join(SHOTS, f"{name}.html")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(page.content())
        log(f"HTML: {path}")
    except Exception:  # noqa: BLE001
        pass
    return path


# ============================================================
# РАЗВЕДКА: открыть ссылку и снять всё
# ============================================================
def probe(url, profile_id):
    """Открывает ссылку в профиле и сохраняет скриншот + HTML."""
    if free_memory_mb() < MIN_FREE_MB:
        log(f"мало памяти ({free_memory_mb()} МБ) — освободите и повторите")
        return

    ws, port = start_browser(profile_id)
    if not ws:
        log("не удалось открыть профиль")
        return

    log(f"профиль открыт (порт {port})")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(ws)
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()

            log(f"открываю {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(5000)

            stamp = datetime.now().strftime("%H%M%S")
            shot(page, f"probe_{stamp}")
            dump_html(page, f"probe_{stamp}")

            # Собираем все поля формы, чтобы понять селекторы.
            fields = page.evaluate("""() => {
                const out = [];
                document.querySelectorAll('input, select, textarea, button').forEach(el => {
                    out.push({
                        tag: el.tagName.toLowerCase(),
                        type: el.type || '',
                        name: el.name || '',
                        id: el.id || '',
                        placeholder: el.placeholder || '',
                        text: (el.innerText || '').trim().slice(0, 60),
                        autocomplete: el.autocomplete || '',
                    });
                });
                return out;
            }""")
            path = os.path.join(SHOTS, f"fields_{stamp}.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(fields, handle, ensure_ascii=False, indent=2)
            log(f"полей найдено: {len(fields)} → {path}")

            for item in fields:
                log(f"   {item['tag']} type={item['type']} name={item['name']} "
                    f"id={item['id']} placeholder={item['placeholder'][:40]} "
                    f"text={item['text'][:40]}")

            browser.close()
    except Exception:  # noqa: BLE001
        log("ошибка при разведке:\n" + traceback.format_exc())
    finally:
        stop_browser(profile_id)
        log("профиль закрыт")


def main():
    parser = argparse.ArgumentParser(description="Агент регистрации Kleinanzeigen")
    parser.add_argument("--probe", help="открыть ссылку и снять скриншот+HTML")
    parser.add_argument("--profile", help="profile_id для --probe")
    args = parser.parse_args()

    if not AGENT_TOKEN:
        print("Нет AGENT_TOKEN. Задайте переменную окружения.")
        sys.exit(1)

    if args.probe:
        if not args.profile:
            print("Для --probe нужен --profile <profile_id>")
            sys.exit(1)
        probe(args.probe, args.profile)
        return

    log(f"агент запущен, сервер {BASE_URL}")
    while True:
        try:
            answer = api("/task", method="POST")
            if answer is None:
                time.sleep(POLL_SECONDS * 3)
                continue

            task = answer.get("task")
            if not task:
                time.sleep(POLL_SECONDS)
                continue

            log(f"задача: {task.get('task')} для {task.get('email')}")
            # Обработчики появятся после разведки формы.
            report(
                task["account_id"], task.get("task"), False,
                "агент ещё не умеет выполнять эту задачу — сначала разведка формы",
            )
            time.sleep(BETWEEN_ACCOUNTS)
        except KeyboardInterrupt:
            log("остановлен пользователем")
            break
        except Exception:  # noqa: BLE001
            log("ошибка цикла:\n" + traceback.format_exc())
            time.sleep(POLL_SECONDS * 3)


if __name__ == "__main__":
    main()