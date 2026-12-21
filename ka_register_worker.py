"""CLI массовой автоматической регистрации Kleinanzeigen через DuoPlus.

Запуск на сервере (из каталога приложения, с env):
    /srv/account_manager/venv/bin/python ka_register_worker.py --owner admin \
        vanessakunze570@gmx.de:j9Gs!s9t9r ... [--keep-on]

Каждая строка — «почта:пароль почты» (пароль может содержать двоеточия,
поэтому делим по первому). Аккаунты сохраняются владельцу (по умолчанию admin).
"""
from __future__ import annotations

import argparse
import sys
import time

from app import create_app, db
from app.ka_register import (
    KaRegisterError,
    ensure_phone_on,
    power_off_phone,
    register_email,
)
from app.models import User


def parse_pair(line):
    raw = (line or "").strip()
    if not raw:
        return None
    if ":" in raw:
        email, password = raw.split(":", 1)
    elif "\t" in raw:
        email, password = raw.split("\t", 1)
    elif " " in raw:
        email, password = raw.split(" ", 1)
    else:
        return None
    email, password = email.strip(), password.strip()
    if "@" not in email or not password:
        return None
    return email, password


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pairs", nargs="*", help="email:password ...")
    parser.add_argument("--file", help="файл со строками email:password")
    parser.add_argument("--owner", default="admin", help="владелец новых аккаунтов (username)")
    parser.add_argument("--phone", default="", help="id облачного телефона DuoPlus")
    parser.add_argument("--keep-on", action="store_true", help="не выключать телефон после работы")
    parser.add_argument("--mail-timeout", type=int, default=210)
    parser.add_argument("--max-proxy-tries", type=int, default=3)
    args = parser.parse_args()

    lines = list(args.pairs)
    if args.file:
        with open(args.file, "r", encoding="utf-8") as handle:
            lines += handle.read().splitlines()
    pairs, errors = [], []
    seen = set()
    for number, line in enumerate(lines, 1):
        if not (line or "").strip():
            continue
        pair = parse_pair(line)
        if pair is None:
            errors.append(f"строка {number}: не разобрать «{line.strip()[:80]}»")
            continue
        if pair[0].lower() in seen:
            errors.append(f"строка {number}: {pair[0]} повторяется")
            continue
        seen.add(pair[0].lower())
        pairs.append(pair)
    for message in errors:
        print("ПРОПУСК:", message, flush=True)
    if not pairs:
        print("Нет строк email:password", flush=True)
        return 2

    app = create_app()
    results = []
    with app.app_context():
        owner = User.query.filter_by(username=args.owner).first()
        if owner is None:
            print(f"Владелец {args.owner} не найден", flush=True)
            return 2
        phone_id = args.phone or (app.config.get("DUOPLUS_PHONE_ID") or "").strip()
        if not phone_id:
            print("Не задан DUOPLUS_PHONE_ID", flush=True)
            return 2

        def log(message):
            print(message, flush=True)

        log(f"Старт: {len(pairs)} почт, владелец {owner.username} (id {owner.id}), телефон {phone_id}")
        try:
            ensure_phone_on(phone_id, log=log)
        except Exception as error:  # noqa: BLE001
            log(f"Телефон не включился: {error}")
            return 3

        try:
            for index, (email, password) in enumerate(pairs, 1):
                log("=" * 60)
                log(f"[{index}/{len(pairs)}] {email}")
                started = time.time()
                try:
                    result = register_email(
                        email, password,
                        owner_id=owner.id, phone_id=phone_id, log=log,
                        max_proxy_tries=args.max_proxy_tries,
                        mail_timeout=args.mail_timeout,
                    )
                except KaRegisterError as error:
                    result = {"status": "failed", "email": email, "error": str(error)}
                except Exception as error:  # noqa: BLE001
                    db.session.rollback()
                    result = {"status": "failed", "email": email,
                              "error": f"{type(error).__name__}: {error}"}
                result["total_seconds"] = round(time.time() - started, 1)
                results.append(result)
                log(f"ИТОГ {email}: {result.get('status')} за {result['total_seconds']} с"
                    + (f" — {result.get('error')}" if result.get("error") else ""))
        finally:
            if not args.keep_on:
                power_off_phone(phone_id, log=log)

    print("\n" + "=" * 60)
    print("СВОДКА:")
    for result in results:
        status = result.get("status")
        line = f"  {result.get('email')}: {status}"
        if status == "created":
            line += (
                f" | id {result.get('account_id')} | ник {result.get('nick')} | "
                f"пароль {result.get('password')} | прокси {result.get('proxy')} | "
                f"PLZ {result.get('plz')} | письмо за {result.get('mail_seconds')} с | {result.get('link')}"
            )
        elif result.get("error"):
            line += f" | {result.get('error')}"
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
