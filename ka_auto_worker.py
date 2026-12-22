"""Фоновый воркер автоматической отправки ссылок через облачный телефон.

Берёт аккаунты с ``Account.auto_send = True`` (галка «Добавить через
облачный телефон» в модалке массового добавления), регистрирует их почты в
приложении Kleinanzeigen на облачном телефоне DuoPlus, используя прокси из
отдельного пула ``purpose='reg'``, ждёт письмо и сохраняет результат в тот
же аккаунт. Когда очередь пуста — выключает телефон, чтобы не платить за
простой. Появление новых аккаунтов в очереди снова включает телефон.

Запуск: /srv/account_manager/venv/bin/python ka_auto_worker.py
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime

from app import create_app, db
from app.ka_register import (
    NoProxyError,
    power_off_phone,
    refill_pool,
    register_existing_account,
)
from app.models import Account, Log, Proxy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ka_auto_worker")

POLL_SECONDS = float(os.environ.get("KA_AUTO_POLL_SECONDS", "8"))
NO_PROXY_SLEEP = float(os.environ.get("KA_AUTO_NO_PROXY_SLEEP", "20"))


def _mark_failed(account_id, message):
    """Снимает аккаунт с очереди и сохраняет текст ошибки для админа."""
    db.session.rollback()
    account = db.session.get(Account, account_id)
    if account is None:
        return
    account.auto_send = False
    account.auto_send_at = datetime.utcnow()
    account.auto_send_error = (message or "ошибка автоотправки")[:255]
    db.session.add(Log(
        user_id=account.created_by,
        username="DuoPlus",
        action="ka_auto_send_error",
        target=account.email,
        details=(message or "")[:500],
    ))
    db.session.commit()


def run():
    app = create_app()
    with app.app_context():
        raw_phones = (
            app.config.get("DUOPLUS_PHONE_IDS")
            or app.config.get("DUOPLUS_PHONE_ID")
            or ""
        )
        phone_ids = [item.strip() for item in str(raw_phones).split(",") if item.strip()]
        if not phone_ids:
            log.error("DUOPLUS_PHONE_IDS/DUOPLUS_PHONE_ID не заданы — воркеру нечем регистрировать")
            return
        log.info("Воркер автоотправки запущен, телефоны: %s", ", ".join(phone_ids))
        awake = set()
        phone_index = 0
        while True:
            try:
                account = (
                    Account.query.filter_by(auto_send=True)
                    .order_by(Account.id.asc())
                    .first()
                )
                if account is None:
                    for phone_id in list(awake):
                        power_off_phone(phone_id, log=log.info)
                    awake.clear()
                    db.session.remove()
                    time.sleep(POLL_SECONDS)
                    continue

                account_id, email = account.id, account.email
                phone_id = phone_ids[phone_index % len(phone_ids)]
                phone_index += 1
                log.info("Автоотправка: беру аккаунт #%s %s, телефон %s", account_id, email, phone_id)
                # Перед включением телефона добираем пул прокси (AnyIP
                # residential DE по умолчанию), если свободных стало мало.
                try:
                    owner_id = account.created_by or 1
                    free_count = Proxy.query.filter_by(
                        owner_id=owner_id, purpose="reg", status="free"
                    ).count()
                    min_free = int(app.config.get("GHOSTX_MIN_FREE", 5) or 5)
                    provider = (app.config.get("REGISTER_PROXY_PROVIDER") or "anyip").lower()
                    provider_ready = (
                        bool((app.config.get("ANYIP_USER") or "").strip())
                        if provider in ("anyip", "residential", "res")
                        else bool((app.config.get("GHOSTX_API_KEY") or "").strip())
                    )
                    if free_count < min_free and provider_ready:
                        batch = (
                            int(app.config.get("ANYIP_REFILL_BATCH", 100) or 100)
                            if provider in ("anyip", "residential", "res")
                            else int(app.config.get("GHOSTX_REFILL_BATCH", 20) or 20)
                        )
                        log.info(
                            "Пул регистрации: свободных %s < %s — генерирую %s (%s шт.)",
                            free_count, min_free, provider, batch,
                        )
                        refill = refill_pool(
                            owner_id, quantity=batch, log=log.info,
                        )
                        log.info("%s: добавлено уникальных %s", provider, refill.get("added"))
                except Exception as error:  # noqa: BLE001
                    log.warning("Пул регистрации: не удалось пополнить: %s", error)
                try:
                    # register_existing_account сам включит телефон, только
                    # если в пуле регистрации есть свободная прокси.
                    result = register_existing_account(
                        account_id, phone_id=phone_id, log=log.info, purpose="reg",
                        mail_timeout=int(app.config.get("KA_AUTO_MAIL_TIMEOUT", 90)),
                    )
                    awake.add(phone_id)
                    status = (result or {}).get("status")
                    log.info("Автоотправка #%s %s: %s", account_id, email, status)
                    if status != "created":
                        _mark_failed(
                            account_id,
                            (result or {}).get("error") or f"статус: {status}",
                        )
                except NoProxyError as error:
                    # Пул регистрации пуст (или все прокси отбракованы) —
                    # не снимаем аккаунт с очереди, ждём новые прокси.
                    log.info("Автоотправка #%s ждёт прокси в пуле регистрации: %s", account_id, error)
                    power_off_phone(phone_id, log=log.info)
                    awake.discard(phone_id)
                    db.session.rollback()
                    db.session.remove()
                    time.sleep(NO_PROXY_SLEEP)
                    continue
                except Exception as error:  # noqa: BLE001
                    awake.add(phone_id)
                    log.exception("Автоотправка #%s не удалась: %s", account_id, error)
                    _mark_failed(account_id, str(error))
                db.session.remove()
                time.sleep(2)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка цикла воркера автоотправки")
                try:
                    db.session.rollback()
                    db.session.remove()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(5)


if __name__ == "__main__":
    run()
