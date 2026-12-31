"""Фоновый воркер автоматической отправки ссылок через облачные телефоны.

Берёт аккаунты с ``Account.auto_send = True`` (галка «Добавить через
облачный телефон» в модалке массового добавления), регистрирует их почты в
приложении Kleinanzeigen на облачных телефонах DuoPlus. Если за телефоном
закреплён постоянный прокси (``ActivationPhoneProxy``), ссылка отправляется
через него без смены прокси (те же три статичных прокси, что и для
активации); иначе прокси берётся из отдельного пула ``purpose='reg'``.
Ждёт письмо и сохраняет результат в тот же аккаунт.

Телефонов может быть несколько: на каждый запускается свой поток, поэтому
два аккаунта регистрируются одновременно. Когда очередь пуста — телефоны
выключаются, чтобы не платить за простой; появление новых аккаунтов снова
их включает.

Запуск: /srv/account_manager/venv/bin/python ka_auto_worker.py
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from datetime import datetime

from app import create_app, db
from app.activation import activate_account, mark_activation_failed, mark_activation_retry
from app.ka_register import (
    NoProxyError,
    free_registration_proxy_count,
    get_static_phone_proxy,
    is_transient_duoplus_error,
    power_off_phone,
    refill_pool,
    register_existing_account,
    registration_refill_owner,
)
from app.models import Account, Log

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ka_auto_worker")

POLL_SECONDS = float(os.environ.get("KA_AUTO_POLL_SECONDS", "8"))
NO_PROXY_SLEEP = float(os.environ.get("KA_AUTO_NO_PROXY_SLEEP", "20"))
DUOPLUS_RETRY_SLEEP = float(os.environ.get("DUOPLUS_RETRY_SLEEP", "180"))


def _mark_auto_retry(account_id, message):
    """Временный сбой DuoPlus: оставляет автоотправку в очереди на повтор."""
    db.session.rollback()
    account = db.session.get(Account, account_id)
    if account is None:
        return
    account.auto_send_at = datetime.utcnow()
    account.auto_send_error = (message or "DuoPlus временно недоступен")[:255]
    db.session.add(Log(
        user_id=account.created_by,
        username="DuoPlus",
        action="ka_auto_send_retry",
        target=account.email,
        details=(message or "")[:500],
    ))
    db.session.commit()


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


class PhoneWorker(threading.Thread):
    """Один телефон = один поток: берёт задачи из очереди и регистрирует."""

    def __init__(self, app, phone_id, tasks, results, mail_timeout):
        super().__init__(daemon=True, name=f"duoplus-{phone_id}")
        self.app = app
        self.phone_id = phone_id
        self.tasks = tasks
        self.results = results
        self.mail_timeout = mail_timeout

    def run(self):
        with self.app.app_context():
            while True:
                task = self.tasks.get()
                if task is None:
                    self.tasks.task_done()
                    return
                kind, account_id = task
                try:
                    if kind == "activation":
                        result = activate_account(
                            account_id, phone_id=self.phone_id, log=log.info,
                        )
                        status = (result or {}).get("status") or "?"
                        log.info("Активация #%s (%s): %s", account_id, self.phone_id, status)
                        self.results.put((kind, account_id, self.phone_id, "ok", result))
                    else:
                        result = register_existing_account(
                            account_id, phone_id=self.phone_id, log=log.info,
                            purpose="reg", mail_timeout=self.mail_timeout,
                        )
                        status = (result or {}).get("status") or "?"
                        log.info("Автоотправка #%s (%s): %s", account_id, self.phone_id, status)
                        self.results.put((kind, account_id, self.phone_id, "ok", result))
                except NoProxyError as error:
                    log.info("Автоотправка #%s ждёт прокси в пуле регистрации: %s",
                             account_id, error)
                    self.results.put((kind, account_id, self.phone_id, "no_proxy", str(error)))
                except Exception as error:  # noqa: BLE001 — один аккаунт не роняет поток
                    try:
                        db.session.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    if is_transient_duoplus_error(error):
                        # EdgeOne/DuoPlus периодически отдаёт 522: это не ошибка
                        # аккаунта — держим задачу в очереди и повторяем позже.
                        log.warning(
                            "%s #%s: DuoPlus временно недоступен, повтор позже: %s",
                            kind, account_id, error,
                        )
                        try:
                            if kind == "activation":
                                mark_activation_retry(account_id, str(error))
                            else:
                                _mark_auto_retry(account_id, str(error))
                        except Exception:  # noqa: BLE001
                            log.exception("Не удалось сохранить повтор %s #%s", kind, account_id)
                        self.results.put(
                            (kind, account_id, self.phone_id, "duoplus_down", str(error))
                        )
                    else:
                        log.exception("%s #%s не удалась: %s", kind, account_id, error)
                        if kind == "activation":
                            try:
                                mark_activation_failed(account_id, str(error))
                            except Exception:  # noqa: BLE001
                                pass
                        self.results.put((kind, account_id, self.phone_id, "error", str(error)))
                finally:
                    try:
                        db.session.remove()
                    except Exception:  # noqa: BLE001
                        pass
                    self.tasks.task_done()


def _refill_if_needed(app, owner_id):
    """Добирает общий пул регистрации, если свободных прокси мало.

    Аккаунты могут принадлежать разным владельцам (например, tkach), но
    прокси для регистрации общие: считаем свободные по всем пулам
    регистрации, а пополняем общий пул админа.
    """
    try:
        free_count = free_registration_proxy_count(owner_id, "reg", reg_only=True)
        min_free = int(app.config.get("GHOSTX_MIN_FREE", 5) or 5)
        provider = (app.config.get("REGISTER_PROXY_PROVIDER") or "anyip").lower()
        provider_ready = (
            bool((app.config.get("ANYIP_USER") or "").strip())
            if provider in ("anyip", "residential", "res")
            else bool((app.config.get("GHOSTX_API_KEY") or "").strip())
        )
        if free_count >= min_free or not provider_ready:
            return
        batch = (
            int(app.config.get("ANYIP_REFILL_BATCH", 100) or 100)
            if provider in ("anyip", "residential", "res")
            else int(app.config.get("GHOSTX_REFILL_BATCH", 20) or 20)
        )
        target_owner = registration_refill_owner(owner_id)
        log.info("Пул регистрации: свободных %s < %s — генерирую %s (%s шт.)",
                 free_count, min_free, provider, batch)
        refill = refill_pool(target_owner, quantity=batch, log=log.info)
        log.info("%s: добавлено уникальных %s", provider, refill.get("added"))
    except Exception as error:  # noqa: BLE001
        log.warning("Пул регистрации: не удалось пополнить: %s", error)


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
        mail_timeout = int(app.config.get("KA_AUTO_MAIL_TIMEOUT", 90))
        log.info(
            "Воркер автоотправки запущен, телефоны (%s потоков): %s",
            len(phone_ids), ", ".join(phone_ids),
        )

        tasks = queue.Queue()
        results = queue.Queue()
        workers = {}
        in_flight = {}          # (kind, account_id) -> phone_id
        awake = set(phone_ids)  # при простое выключим и те, что уже были включены
        cooldown_until = 0.0    # пауза, если пул прокси пуст

        def start_worker(phone_id):
            worker = PhoneWorker(app, phone_id, tasks, results, mail_timeout)
            worker.start()
            workers[phone_id] = worker

        for phone_id in phone_ids:
            start_worker(phone_id)

        while True:
            try:
                # 1. Разбираем результаты выполненных задач.
                while True:
                    try:
                        kind, account_id, phone_id, result_kind, payload = results.get_nowait()
                    except queue.Empty:
                        break
                    in_flight.pop((kind, account_id), None)
                    if result_kind == "ok":
                        # Автоотправка может завершиться статусом no_mail/failed —
                        # снимаем флаг, иначе воркер будет бесконечно её повторять
                        # и держать телефон включённым (жгутся минуты).
                        if kind == "auto_send" and isinstance(payload, dict):
                            status = (payload.get("status") or "").lower()
                            if status in ("no_mail", "failed"):
                                _mark_failed(
                                    account_id,
                                    payload.get("error") or f"автоотправка: {status}",
                                )
                        awake.add(phone_id)
                        continue
                    if result_kind == "duoplus_down":
                        cooldown_until = time.time() + DUOPLUS_RETRY_SLEEP
                        log.warning(
                            "DuoPlus временно недоступен — пауза %.0f с, задача %s #%s "
                            "остаётся в очереди", DUOPLUS_RETRY_SLEEP, kind, account_id,
                        )
                        power_off_phone(phone_id, log=log.info)
                        awake.discard(phone_id)
                        continue
                    if result_kind == "no_proxy":
                        cooldown_until = time.time() + NO_PROXY_SLEEP
                        power_off_phone(phone_id, log=log.info)
                        awake.discard(phone_id)
                        continue
                    awake.add(phone_id)
                    if kind == "auto_send":
                        _mark_failed(account_id, payload)

                # 2. Перезапускаем умершие потоки.
                for phone_id in phone_ids:
                    worker = workers.get(phone_id)
                    if worker is None or not worker.is_alive():
                        log.warning("Поток телефона %s не работает — перезапускаю", phone_id)
                        start_worker(phone_id)

                # 3. Если очередь пуста — выключаем телефоны и ждём.
                if time.time() < cooldown_until:
                    db.session.remove()
                    time.sleep(POLL_SECONDS)
                    continue

                now = datetime.utcnow()
                # 3a. Аккаунты с уже созданным профилем или сохранёнными
                # куками не требуют активации — снимаем их с очереди, чтобы
                # не тратить номера и не держать телефон включённым.
                queued_rows = (
                    Account.query.filter(
                        Account.activation_state.in_(["queued", "running", "cooldown"])
                    ).order_by(Account.id.asc()).all()
                )
                cleaned = False
                for acc in queued_rows:
                    if ("activation", acc.id) in in_flight:
                        continue
                    if acc.has_profile or acc.has_cookies:
                        acc.activation_state = "done"
                        acc.activation_error = None
                        acc.activation_attempts = 0
                        acc.activation_cooldown_until = None
                        acc.activation_updated_at = now
                        cleaned = True
                        log.info("Активация #%s: уже есть профиль/куки — снимаю с очереди", acc.id)
                if cleaned:
                    db.session.commit()

                # 3b. Аккаунты, у которых истекла пауза после 4 номеров,
                # возвращаем в очередь (счётчик попыток с нуля).
                cooling = (
                    Account.query.filter(
                        Account.activation_state == "cooldown",
                        Account.activation_cooldown_until.isnot(None),
                        Account.activation_cooldown_until <= now,
                    ).all()
                )
                for acc in cooling:
                    acc.activation_state = "queued"
                    acc.activation_attempts = 0
                    acc.activation_cooldown_until = None
                    acc.activation_updated_at = now
                    log.info("Активация #%s: пауза прошла, снова в очереди", acc.id)
                if cooling:
                    db.session.commit()

                pending = (
                    Account.query.filter_by(auto_send=True)
                    .order_by(Account.id.asc())
                    .all()
                )
                available = [
                    acc for acc in pending if ("auto_send", acc.id) not in in_flight
                ]
                activation_pending = (
                    Account.query.filter(
                        Account.activation_state.in_(["queued", "running"])
                    )
                    .order_by(Account.id.asc())
                    .all()
                )
                activation_available = [
                    acc for acc in activation_pending
                    if ("activation", acc.id) not in in_flight
                    and not acc.has_profile and not acc.has_cookies
                ]

                if not pending and not activation_pending and not in_flight:
                    for phone_id in list(awake):
                        power_off_phone(phone_id, log=log.info)
                    awake.clear()
                    db.session.remove()
                    time.sleep(POLL_SECONDS)
                    continue

                # 4. Раздаём свободным телефонам по одной задаче.
                free_phones = [pid for pid in phone_ids if pid not in in_flight.values()]
                jobs = [("auto_send", acc) for acc in available]
                jobs += [("activation", acc) for acc in activation_available]
                for phone_id, (kind, account) in zip(free_phones, jobs):
                    if kind == "auto_send":
                        # Добираем пул регистрации только телефонам без
                        # постоянного прокси: статичные не переключаем и пул
                        # для них не нужен.
                        if get_static_phone_proxy(phone_id) is None:
                            _refill_if_needed(app, account.created_by or 1)
                        log.info("Автоотправка: беру аккаунт #%s %s, телефон %s",
                                 account.id, account.email, phone_id)
                    else:
                        log.info("Активация: беру аккаунт #%s %s, телефон %s",
                                 account.id, account.email, phone_id)
                    in_flight[(kind, account.id)] = phone_id
                    tasks.put((kind, account.id))
                if not free_phones and (pending or activation_pending):
                    awake.update(phone_ids)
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
