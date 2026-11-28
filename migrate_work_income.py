import argparse
from datetime import date
from math import isfinite

from flask import Flask
from sqlalchemy import select

from app import db
from app.models import Account, WorkIncome
from config import Config


LEGACY_COMMENT = "Перенесено из старого поля"


def migrate_legacy_income(apply=False):
    if apply:
        WorkIncome.__table__.create(bind=db.engine, checkfirst=True)

    stmt = select(Account.id, Account.earned_amount, Account.work_started_at).where(
        Account.earned_amount > 0
    )
    if db.inspect(db.engine).has_table(WorkIncome.__tablename__):
        stmt = stmt.where(~Account.work_incomes.any(WorkIncome.comment == LEGACY_COMMENT))

    count = 0
    for account_id, amount, started_at in db.session.execute(stmt):
        if not isfinite(amount):
            continue
        if apply:
            db.session.add(WorkIncome(
                account_id=account_id,
                amount=amount,
                date=started_at.date() if started_at else date.today(),
                comment=LEGACY_COMMENT,
            ))
        count += 1
    if apply:
        db.session.commit()
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Перенос старых сумм earned_amount в work_income")
    parser.add_argument("--apply", action="store_true", help="Записать изменения (по умолчанию только проверка)")
    args = parser.parse_args()

    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    with app.app_context():
        count = migrate_legacy_income(apply=args.apply)
    print(f"{'Перенесено' if args.apply else 'К переносу'}: {count}")
