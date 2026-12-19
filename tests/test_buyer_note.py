"""Комментарий для покупателя виден в карточке аккаунта в боте."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"buyer_note_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402

from app import create_app, db, shopbot  # noqa: E402
from app.models import Account  # noqa: E402

app = create_app()
app.testing = True


def test_note_in_card_caption():
    with app.app_context():
        account = Account(
            reg_date=date(2026, 1, 1), email="buyer@test.de",
            email_password="m", account_password="a", nick="nick",
            sold_price=25, buyer_note="Есть нюанс: <b>без чехла</b>",
        )
        db.session.add(account)
        db.session.commit()
        caption = shopbot.card_caption(account)

    assert "📝" in caption
    assert "Есть нюанс: &lt;b&gt;без чехла&lt;/b&gt;" in caption
    print("OK: комментарий покупателя попадает в карточку и экранируется")


def test_empty_note_not_shown():
    with app.app_context():
        account = Account(
            reg_date=date(2026, 1, 1), email="nonote@test.de",
            email_password="m", account_password="a", nick="nick", sold_price=25,
        )
        db.session.add(account)
        db.session.commit()
        caption = shopbot.card_caption(account)
    assert "📝" not in caption
    print("OK: без комментария карточка выглядит как раньше")


def test_long_note_trimmed():
    with app.app_context():
        account = Account(
            reg_date=date(2026, 1, 1), email="long@test.de",
            email_password="m", account_password="a", nick="nick", sold_price=25,
            buyer_note="я" * 600,
        )
        db.session.add(account)
        db.session.commit()
        caption = shopbot.card_caption(account)
    assert "…" in caption
    note_part = caption.split("📝", 1)[1].split("\n", 1)[0]
    assert len(note_part) <= 405, len(note_part)
    print("OK: длинный комментарий обрезается, карточка не раздувается")


if __name__ == "__main__":
    try:
        test_note_in_card_caption()
        test_empty_note_not_shown()
        test_long_note_trimmed()
        print("Все тесты комментария покупателю прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
