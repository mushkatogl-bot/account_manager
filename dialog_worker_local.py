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


def open_conversation(page, recipient):
    """Открывает страницу сообщений и выбранный диалог с получателем."""
    page.goto(MSG_URL, wait_until="domcontentloaded", timeout=60000)
    for _ in range(18):
        page.wait_for_timeout(1500)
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
                            page.wait_for_timeout(1500)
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
    ta.click()
    ta.fill(text)
    page.wait_for_timeout(500)
    btn = page.locator("button[aria-label='Senden']").first
    if not btn.count():
        btn = page.locator("button[type=submit]").last
    btn.click(timeout=10000)
    page.wait_for_timeout(2200)
    body = body_text(page)
    if text[:24] not in body:
        page.wait_for_timeout(2000)
        body = body_text(page)
    if text[:24] not in body:
        raise RuntimeError(f"сообщение не появилось в чате ({account.get('email')})")
    log(f"sent {account.get('email')} -> {text!r}")


def send_first_from_ad(page, ad_url, text):
    page.goto(ad_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    dismiss_consent(page)
    btn = page.get_by_role("button", name="Nachricht schreiben").first
    if not btn.count():
        btn = page.get_by_role("button", name="Nachricht senden").first
    if not btn.count():
        raise RuntimeError("на объявлении нет кнопки «Nachricht schreiben»")
    btn.click(timeout=10000)
    page.wait_for_timeout(2000)
    ta = page.locator("textarea.viewad-contact-message:visible").first
    if not ta.count():
        ta = page.locator("textarea:visible").first
    ta.fill(text)
    page.wait_for_timeout(400)
    send_btn = page.locator("button.viewad-contact-submit:visible").first
    if not send_btn.count():
        send_btn = page.get_by_role("button", name="Nachricht senden").first
    send_btn.click(timeout=10000)
    page.wait_for_timeout(3500)
    body = body_text(page)
    if "Nachricht gesendet" not in body and text[:24] not in body:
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
    with sync_playwright() as p:
        browsers = {}
        pages = {}
        try:
            for acc in (seller, buyer):
                if not acc.get("profile_id"):
                    raise RuntimeError(f"у аккаунта {acc.get('email')} нет профиля AdsPower")
                ws = ads_start(acc["profile_id"])
                browser = p.chromium.connect_over_cdp(ws)
                browsers[acc["id"]] = browser
                ctx = browser.contexts[0]
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                pages[acc["id"]] = page
            seller_page = pages[seller["id"]]
            buyer_page = pages[buyer["id"]]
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
                })
                if index < len(messages) - 1:
                    delay = random.uniform(10.5, 14.5)
                    log(f"JOB {job_id} pause {delay:.1f}s")
                    time.sleep(delay)

            api("POST", "/api/dialog-worker/complete", {
                "job_id": job_id, "step": len(messages),
            })
            log(f"JOB {job_id} DONE")
            ads_stop(seller.get("profile_id"))
            ads_stop(buyer.get("profile_id"))
        except Exception as error:  # noqa: BLE001
            log(f"JOB {job_id} exception: {error}\n{traceback.format_exc()}")
            report_error(job_id, error)


def main():
    log(f"dialog worker started: vps={VPS_BASE}, ads={ADS_API}")
    while True:
        try:
            data = api("GET", "/api/dialog-worker/next", timeout=120)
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
