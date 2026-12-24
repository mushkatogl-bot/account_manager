"""Локальный воркер авто-диалогов на ПК админа (AdsPower 50325 + Playwright).

Забирает пары с сайта (VPS), воссоздаёт/запускает профили, играет диалог
по шаблону с паузами 10–15 секунд и отчитывается сайту. Ошибка → пара
помечается error, шаг сохраняется для продолжения после ручной правки.
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import traceback

import requests
from playwright.sync_api import sync_playwright

VPS_BASE = os.environ.get("DIALOG_VPS_BASE", "https://account-manager.com.ru").rstrip("/")
TOKEN = os.environ.get("DIALOG_WORKER_TOKEN", "dialog-local-2026")
ADS_API = os.environ.get("ADS_LOCAL_API", "http://127.0.0.1:50325").rstrip("/")
KA_BASE = "https://www.kleinanzeigen.de"
MSG_URL = KA_BASE + "/m-nachrichten.html"
MY_ADS_URL = KA_BASE + "/m-meine-anzeigen.html"
POLL_SECONDS = float(os.environ.get("DIALOG_POLL_SECONDS", "4"))
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dialog_worker.log")
OPEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dialog_open_profiles.json")
LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dialog_worker.lock")
_LOCK_HANDLE = None


def log(message):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def api(method, path, payload=None, timeout=90):
    headers = {"X-Dialog-Token": TOKEN}
    response = requests.request(
        method, VPS_BASE + path, headers=headers, json=payload, timeout=timeout,
    )
    data = response.json()
    if not response.ok or not data.get("ok"):
        raise RuntimeError(data.get("error") or f"HTTP {response.status_code}")
    return data


def ads_start(profile_id):
    response = requests.post(
        ADS_API + "/api/v2/browser-profile/start",
        json={"profile_id": profile_id}, timeout=60,
    )
    data = response.json()
    ws = ((data.get("data") or {}).get("ws") or {}).get("puppeteer")
    if data.get("code") not in (0, 200) or not ws:
        raise RuntimeError(f"AdsPower не запустил профиль {profile_id}: {data.get('msg') or data}")
    return ws


def ads_stop(profile_id):
    try:
        requests.post(
            ADS_API + "/api/v2/browser-profile/stop",
            json={"profile_id": profile_id}, timeout=30,
        )
    except Exception:
        pass


def _read_open():
    try:
        with open(OPEN_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return [str(x) for x in data] if isinstance(data, list) else []
    except Exception:
        return []


def _write_open(ids):
    try:
        ids = [x for x in ids if x]
        if ids:
            with open(OPEN_FILE, "w", encoding="utf-8") as fh:
                json.dump(ids, fh)
        elif os.path.exists(OPEN_FILE):
            os.remove(OPEN_FILE)
    except Exception:
        pass


def remember_open(profile_id):
    if not profile_id:
        return
    ids = _read_open()
    if profile_id not in ids:
        ids.append(profile_id)
        _write_open(ids)


def forget_open(profile_id):
    ids = [x for x in _read_open() if x != profile_id]
    _write_open(ids)


def close_profile(profile_id):
    if not profile_id:
        return
    ads_stop(profile_id)
    forget_open(profile_id)


def cleanup_open_profiles():
    """Закрыть профили, оставшиеся открытыми после прошлого запуска/сбоя."""
    ids = _read_open()
    for profile_id in ids:
        log(f"closing leftover AdsPower profile {profile_id}")
        ads_stop(profile_id)
    _write_open([])


def acquire_single_instance():
    """Не даём запустить второй воркер: не больше двух браузеров одновременно."""
    global _LOCK_HANDLE
    try:
        fh = open(LOCK_FILE, "a+", encoding="utf-8")
        if os.name == "nt":
            import msvcrt
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write("0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_HANDLE = fh
        return True
    except Exception:
        return False


def robust_click(locator, timeout=5000):
    """Клик с обходом перехвата оверлеями (обычный → JS → force)."""
    try:
        if not locator.count():
            return False
    except Exception:
        return False
    try:
        locator.click(timeout=timeout)
        return True
    except Exception:
        pass
    # JS-клик не зависит от перекрывающих элементов и точно бьёт по кнопке
    try:
        locator.evaluate("el => el.click()")
        return True
    except Exception:
        pass
    try:
        locator.click(timeout=2000, force=True)
        return True
    except Exception:
        return False


def wait_for_any(page, needles, timeout_s=8.0):
    needles = [n for n in needles if n]
    deadline = time.time() + timeout_s
    while True:
        body = body_text(page)
        if any(n in body for n in needles):
            return True
        if time.time() >= deadline:
            return False
        page.wait_for_timeout(600)


def dismiss_consent(page):
    for text in ("Alle akzeptieren", "Mit Werbung und Tracking nutzen"):
        try:
            loc = page.get_by_text(text, exact=False)
            for i in range(min(loc.count(), 4)):
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=4000, force=True)
                    page.wait_for_timeout(1000)
                    return
        except Exception:
            pass


def body_text(page):
    try:
        return page.locator("body").inner_text(timeout=7000)
    except Exception:
        return ""


def login_ok(page, account):
    page.goto(MY_ADS_URL, wait_until="domcontentloaded", timeout=60000)
    email = (account.get("email") or "").strip().lower()
    for _ in range(12):
        page.wait_for_timeout(1500)
        dismiss_consent(page)
        body = body_text(page).lower()
        if "angemeldet als:" in body and email in body:
            return True
    raise RuntimeError(f"нет входа в аккаунт {account.get('email')} (url={page.url})")


def find_ad_link(page):
    page.goto(MY_ADS_URL, wait_until="domcontentloaded", timeout=60000)
    for _ in range(12):
        page.wait_for_timeout(1500)
        dismiss_consent(page)
        body = body_text(page)
        if "Meine Anzeigen" not in body and "Wird geladen" in body:
            continue
        try:
            links = page.locator("a").all()
        except Exception:
            links = []
        for a in links:
            try:
                href = a.get_attribute("href") or ""
            except Exception:
                continue
            if "/s-anzeige/" in href:
                return href if href.startswith("http") else KA_BASE + href
        if "1 Anzeigen online" in body or "Anzeigen online" in body:
            # страница загрузилась, но подходящей ссылки нет
            raise RuntimeError("у продавца нет активного объявления")
    raise RuntimeError("не нашёл ссылку объявления у продавца")


def name_candidates(account):
    email = (account.get("email") or "").split("@")[0]
    nick = (account.get("nick") or "").strip()
    out = []
    for value in (nick, email, re.sub(r"\d+", "", email).strip("._-"),
                  email.split(".", 1)[0] if "." in email else ""):
        value = (value or "").strip()
        if value and value.lower() not in [v.lower() for v in out]:
            out.append(value)
    return out


def conversation_selected(body, recipient):
    low = body.lower()
    return any(f"über {cand}".lower() in low for cand in name_candidates(recipient))


def current_chat_ready(page, recipient):
    """Мы уже в чате с получателем — не перезагружаем страницу сообщений."""
    try:
        if "m-nachrichten" not in (page.url or ""):
            return False
        ta = page.locator("textarea").first
        if not (ta.count() and ta.is_visible()):
            return False
        body = body_text(page)
        if "Wird geladen" in body and "Meine Nachrichten" not in body:
            return False
        return conversation_selected(body, recipient)
    except Exception:
        return False


def open_conversation(page, recipient):
    """Открывает страницу сообщений и выбранный диалог с получателем."""
    if current_chat_ready(page, recipient):
        return
    page.goto(MSG_URL, wait_until="domcontentloaded", timeout=60000)
    for _ in range(18):
        page.wait_for_timeout(1200)
        body = body_text(page)
        if "Wird geladen" in body and "Meine Nachrichten" not in body:
            continue
        ta = page.locator("textarea").first
        if ta.count() and ta.is_visible() and "Wird geladen" not in body:
            if conversation_selected(body, recipient):
                return
            # пробуем кликнуть по диалогу в списке
            for cand in name_candidates(recipient):
                try:
                    loc = page.get_by_text(cand, exact=False)
                    for i in range(min(loc.count(), 6)):
                        if loc.nth(i).is_visible():
                            loc.nth(i).click(timeout=4000, force=True)
                            page.wait_for_timeout(1200)
                            if conversation_selected(body_text(page), recipient):
                                return
                except Exception:
                    pass
            # если разметка не дала явного «Über …», считаем, что выбран
            # верхний/последний диалог (он и есть свежий)
            if name_candidates(recipient)[0].lower() in body_text(page).lower():
                return
    # последний шанс — textarea есть
    ta = page.locator("textarea").first
    if ta.count() and ta.is_visible():
        return
    raise RuntimeError(f"не открылся диалог с {recipient.get('email')}")


def send_message_in_chat(page, account, recipient, text):
    open_conversation(page, recipient)
    ta = page.locator("textarea").first
    ta.click(timeout=8000)
    ta.fill(text)
    page.wait_for_timeout(400)
    btn = page.locator("button[aria-label='Senden']").first
    if not btn.count():
        btn = page.locator("button[type=submit]").last
    if not robust_click(btn, timeout=8000):
        raise RuntimeError(f"не нашлась кнопка отправки ({account.get('email')})")
    if not wait_for_any(page, [text[:24]], timeout_s=8.0):
        raise RuntimeError(f"сообщение не появилось в чате ({account.get('email')})")
    log(f"sent {account.get('email')} -> {text!r}")


def send_first_from_ad(page, ad_url, text):
    page.goto(ad_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    dismiss_consent(page)
    btn = page.get_by_role("button", name="Nachricht schreiben").first
    if not btn.count():
        btn = page.get_by_role("button", name="Nachricht senden").first
    if not robust_click(btn, timeout=10000):
        raise RuntimeError("на объявлении нет кнопки «Nachricht schreiben»")
    page.wait_for_timeout(1800)
    ta = page.locator("textarea.viewad-contact-message:visible").first
    if not ta.count():
        ta = page.locator("textarea:visible").first
    if not ta.count():
        raise RuntimeError("не появилось поле для сообщения на объявлении")
    ta.click(timeout=8000, force=True)
    ta.fill(text)
    page.wait_for_timeout(500)
    send_btn = page.locator("button.viewad-contact-submit:visible").first
    if not send_btn.count():
        send_btn = page.get_by_role("button", name="Nachricht senden").last
    if not robust_click(send_btn, timeout=8000):
        raise RuntimeError("не нашлась кнопка «Nachricht senden» на объявлении")
    if not wait_for_any(page, ["Nachricht gesendet", "Nachricht wurde gesendet", text[:24]],
                        timeout_s=10.0):
        raise RuntimeError("первое сообщение не отправилось")
    log(f"first message sent from ad: {text!r}")


def report_error(job_id, error):
    message = str(error)[:500]
    log(f"JOB {job_id} ERROR: {message}")
    try:
        api("POST", "/api/dialog-worker/error", {"job_id": job_id, "error": message})
    except Exception as exc:
        log(f"JOB {job_id} report_error failed: {exc}")


def run_job(job):
    job_id = job["id"]
    step = int(job.get("step") or 0)
    messages = job.get("messages") or []
    seller = job["seller"]
    buyer = job["buyer"]
    log(f"JOB {job_id} start: {seller.get('email')} (seller) <-> {buyer.get('email')} (buyer), step={step}/{len(messages)}")
    cleanup_open_profiles()  # перед стартом не должно быть открытых профилей
    opened = []
    error_to_report = None
    with sync_playwright() as p:
        try:
            for acc in (seller, buyer):
                if not acc.get("profile_id"):
                    raise RuntimeError(f"у аккаунта {acc.get('email')} нет профиля AdsPower")
                ws = ads_start(acc["profile_id"])
                opened.append(acc["profile_id"])
                remember_open(acc["profile_id"])
                browser = p.chromium.connect_over_cdp(ws)
                ctx = browser.contexts[0]
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                acc["_page"] = page
            seller_page = seller["_page"]
            buyer_page = buyer["_page"]
            login_ok(seller_page, seller)
            login_ok(buyer_page, buyer)

            ad_url = ""
            if step == 0:
                ad_url = find_ad_link(seller_page)

            for index in range(step, len(messages)):
                item = messages[index]
                role = item.get("role")
                text = item.get("text") or ""
                if role == "buyer":
                    sender, recipient = buyer, seller
                    sender_page = buyer_page
                else:
                    sender, recipient = seller, buyer
                    sender_page = seller_page
                if index == 0:
                    send_first_from_ad(buyer_page, ad_url, text)
                else:
                    send_message_in_chat(sender_page, sender, recipient, text)
                new_step = index + 1
                api("POST", "/api/dialog-worker/progress", {
                    "job_id": job_id, "step": new_step,
                    "message": f"отправлено {new_step}/{len(messages)}",
                }, timeout=30)
                if index < len(messages) - 1:
                    delay = random.uniform(10.5, 14.5)
                    log(f"JOB {job_id} pause {delay:.1f}s")
                    time.sleep(delay)

            api("POST", "/api/dialog-worker/complete", {
                "job_id": job_id, "step": len(messages),
            }, timeout=30)
            log(f"JOB {job_id} DONE")
        except Exception as error:  # noqa: BLE001
            log(f"JOB {job_id} exception: {error}\n{traceback.format_exc()}")
            error_to_report = error
        finally:
            # Всегда закрываем оба браузера: максимум 2 открытых, даже при ошибке.
            for profile_id in opened:
                close_profile(profile_id)
            log(f"JOB {job_id} browsers closed")
    if error_to_report is not None:
        report_error(job_id, error_to_report)


def main():
    if not acquire_single_instance():
        log("dialog worker already running - second instance exited")
        return
    cleanup_open_profiles()
    log(f"dialog worker started: vps={VPS_BASE}, ads={ADS_API}")
    while True:
        try:
            data = api("GET", "/api/dialog-worker/next", timeout=60)
            job = data.get("job")
            if not job:
                time.sleep(POLL_SECONDS)
                continue
            run_job(job)
        except Exception as error:  # noqa: BLE001
            log(f"worker loop error: {error}")
            time.sleep(max(POLL_SECONDS, 5))


if __name__ == "__main__":
    main()
