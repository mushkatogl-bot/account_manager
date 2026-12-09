"""Миграция: SALE перестал быть статусом, продажа теперь флаг Account.sold.

Запускать ОДИН раз после обновления кода на сервере:

    cd /srv/account_manager/app && ../venv/bin/python deploy/fix_sale_status.py --dry-run
    cd /srv/account_manager/app && ../venv/bin/python deploy/fix_sale_status.py

Что делает с аккаунтами, у которых в базе остался статус 'SALE':
  * sold = True;
  * sold_date, если пустой, берётся из оплаченного заказа витрины,
    иначе из status_history, иначе ставится текущее время;
  * статус восстанавливается по последней записи status_history (то, что было
    до SALE); если истории нет — 'online'.

С ключом --dry-run только показывает, что будет сделано, и ничего не пишет.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, ShopOrder, StatusHistory  # noqa: E402
from app.routes import ACCOUNT_STATUSES  # noqa: E402


def previous_status(account_id):
    """Статус, который был у аккаунта до перехода в SALE."""
    history = db.session.scalars(
        select(StatusHistory)
        .where(StatusHistory.account_id == account_id)
        .order_by(StatusHistory.changed_at.desc(), StatusHistory.id.desc())
    ).all()
    for entry in history:
        candidate = entry.old_status if entry.new_status == "SALE" else entry.new_status
        if candidate in ACCOUNT_STATUSES:
            return candidate
    return None


def sold_when(account):
    """Когда аккаунт ушёл в продажу: дата продажи -> оплата -> смена статуса."""
    if account.sold_date:
        return account.sold_date
    paid_at = db.session.scalar(
        select(ShopOrder.paid_at)
        .where(ShopOrder.account_id == account.id, ShopOrder.paid_at.is_not(None))
        .order_by(ShopOrder.paid_at.desc())
        .limit(1)
    )
    if paid_at:
        return paid_at
    change_at = db.session.scalar(
        select(StatusHistory.changed_at)
        .where(StatusHistory.account_id == account.id, StatusHistory.new_status == "SALE")
        .order_by(StatusHistory.changed_at.desc())
        .limit(1)
    )
    return change_at or datetime.utcnow()


def migrate(dry_run=False):
    """Возвращает список кортежей (аккаунт, новый статус, новая дата продажи)."""
    rows = db.session.scalars(select(Account).where(Account.status == "SALE")).all()
    planned = []
    for account in rows:
        restored = previous_status(account.id) or "online"
        when = sold_when(account)
        planned.append((account, restored, when))
        if not dry_run:
            account.status = restored
            account.sold = True
            account.sold_date = when
    if not dry_run and rows:
        db.session.commit()
    return planned


def main(argv):
    dry_run = "--dry-run" in argv
    app = create_app()
    with app.app_context():
        planned = migrate(dry_run=dry_run)
        if not planned:
            print("Аккаунтов со статусом SALE нет — миграция не нужна.")
        for account, restored, when in planned:
            print(f"#{account.id} {account.email}: SALE -> {restored!r}, sold=True, sold_date={when}")
        if dry_run:
            print(f"Dry-run: затронет {len(planned)} шт. Без --dry-run запишет изменения.")
        else:
            print(f"Готово: обработано {len(planned)}.")


if __name__ == "__main__":
    main(sys.argv[1:])
