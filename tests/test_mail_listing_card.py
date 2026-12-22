"""Товарка из почты: письмо «объявление выставлено» -> карточка в канал."""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"mail_listing_card_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, ka_bot, ka_parser, shopbot  # noqa: E402
from app.models import Account, MailMessage, User  # noqa: E402

app = create_app()
app.testing = True
app.config["KA_BOT_TOKEN"] = "123:test"
app.config["MAIL_LISTING_CHANNEL"] = "-1003739073630"

with app.app_context():
    admin = User(username="listing_card_admin", password_hash=generate_password_hash("p"),
                 role="admin", ads_enabled=True, must_change_password=False)
    db.session.add(admin)
    db.session.commit()
    account = Account(
        created_by=admin.id, reg_date=date(2026, 1, 1), email="seller@web.de",
        email_password="m", account_password="a", status="TOP online",
    )
    db.session.add(account)
    db.session.commit()
    MESSAGE_ID = None
    message = MailMessage(
        account_id=account.id, uid=77, sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
        subject="Deine Anzeige wurde veröffentlicht", snippet="...",
        kind="listing", listing_titles='["Шкаф"]', ad_id="3602500162",
        ad_price="180 €", is_notified=False,
        links=json.dumps([
            "http://www.facebook.com/dialog/share?app_id=1&href="
            "https%3A%2F%2Fwww.kleinanzeigen.de%2Fs-anzeige%2Ftest-ad%2F"
            "3602500162-285-30487%3Futm_source%3Dfacebook",
        ]),
    )
    db.session.add(message)
    db.session.commit()
    MESSAGE_ID = message.id

SAMPLE = {
    "title": "Шкаф", "price": "180 €", "description": "Описание",
    "images": ["https://img/1"], "date": "18.12.2026",
    "seller_id": "111", "ad_id": "3602500162",
}


def test_card_uses_email_and_parser():
    with app.app_context():
        message = db.session.get(MailMessage, MESSAGE_ID)
        with mock.patch.object(ka_parser, "parse_url", return_value=dict(SAMPLE)) as parse, \
                mock.patch.object(ka_bot, "post_listing", return_value=555) as post:
            ok = shopbot._post_listing_card(message, "seller@web.de", "-1003739073630")

    assert ok is True
    parse.assert_called_once_with(
        "https://www.kleinanzeigen.de/s-anzeige/test-ad/3602500162-285-30487"
    )
    _call, channel, data = post.call_args.args
    assert channel == "-1003739073630"
    assert data["source_email"] == "seller@web.de"
    caption = ka_bot.build_caption(data)
    assert "📧" in caption and "seller@web.de" in caption
    print("OK: письмо о публикации уходит карточкой с почтой аккаунта")


def test_card_falls_back_when_parse_fails():
    with app.app_context():
        message = db.session.get(MailMessage, MESSAGE_ID)
        with mock.patch.object(
            ka_parser, "parse_url", side_effect=ka_parser.KaParseError("нет")
        ), mock.patch.object(ka_bot, "post_listing") as post:
            ok = shopbot._post_listing_card(message, "seller@web.de", "-1003739073630")
    assert ok is False
    post.assert_not_called()
    print("OK: если страница не разобралась — сработает старая текстовая карточка")


def test_listing_goes_to_channel_not_support():
    """Рабочий (не проданный) аккаунт: объявление всё равно идёт в канал."""
    with app.app_context():
        message = db.session.get(MailMessage, MESSAGE_ID)
        message.is_notified = False
        db.session.commit()
        sent = []

        def fake_send(text, chat=None):
            sent.append((chat, text))
            return True

        with mock.patch.object(shopbot.mailbot, "configured", return_value=True), \
                mock.patch.object(shopbot.mailbot, "send", side_effect=fake_send), \
                mock.patch.object(shopbot, "_post_listing_card", return_value=True) as card, \
                mock.patch.object(shopbot.mailpoll, "pending_notifications",
                                  return_value=[message]):
            shopbot.notify_mail()

    assert card.called, "карточка объявления не опубликована"
    assert card.call_args.args[2] == "-1003739073630", card.call_args.args
    assert not any("Ответ ТП" in text for _chat, text in sent), sent
    print("OK: объявление рабочего аккаунта уходит в канал, а не в «Ответ ТП»")


if __name__ == "__main__":
    try:
        test_card_uses_email_and_parser()
        test_card_falls_back_when_parse_fails()
        test_listing_goes_to_channel_not_support()
        print("Все тесты карточки из почты прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
