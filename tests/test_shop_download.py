"""Тест кнопки «Скачать объявление» в боте магазина."""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"shop_download_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime, timedelta  # noqa: E402
from unittest import mock  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import Account, ShopOrder, ShopSetting, User  # noqa: E402
from app import shopbot  # noqa: E402

app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "123:test"
app.config["TELEGRAM_SUBSCRIPTION_CHANNEL_ID"] = "@shop_test"

REQ = []
MSG_SEQ = [100]


class Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def fake_post(url, timeout=None, json=None, data=None, files=None, **kw):
    method = url.rsplit("/", 1)[-1]
    REQ.append({"method": method, "json": json, "data": data, "files": files})
    if method == "getChatMember":
        return Resp({"ok": True, "result": {"status": "member"}})
    MSG_SEQ[0] += 1
    result = {"message_id": MSG_SEQ[0], "chat": {"id": 777}}
    if method in ("sendPhoto",):
        result["photo"] = [{"file_id": "f1", "file_size": 100}]
    if method == "sendMediaGroup":
        result = [result]
    return Resp({"ok": True, "result": result})


with app.app_context():
    owner_id = User.query.filter_by(username="admin").one().id
    seller = User(username="seller_dl", password_hash="x", role="user", telegram_id="999")
    buyer = User(username="buyer_dl", password_hash="x", role="user", telegram_id="555")
    db.session.add_all([seller, buyer])
    db.session.flush()
    db.session.add(ShopSetting(user_id=owner_id, enabled=True, contact_username="owner_contact"))
    acc = Account(created_by=owner_id, reg_date=date(2026, 12, 20),
                  email="download@test.de", email_password="p", account_password="a",
                  nick="dl", status="TOP online")
    db.session.add(acc)
    db.session.flush()
    db.session.add(ShopOrder(
        account_id=acc.id, client_order_id="dl-order", status=ShopOrder.DELIVERED,
        amount=10, currency="USDT", tg_user_id=str(buyer.telegram_id),
        tg_username="buyer_dl", created_at=datetime.utcnow(),
        expires_at=datetime.utcnow() + timedelta(hours=1),
    ))
    db.session.commit()

fake_listing = {
    "title": "Test Artikel",
    "price": "12 €",
    "description": "Schöner Artikel, kaum benutzt.",
    "images": ["https://img.example/1.jpg"],
    "location": "Berlin",
    "brand": "Test", "size": "M", "condition": "Gut",
}

with mock.patch.object(shopbot.requests, "post", fake_post), \
     mock.patch.object(shopbot.ka_bot, "download_image", lambda url: b"jpegbytes"), \
     mock.patch.object(shopbot.ka_parser, "parse_url", lambda url: dict(fake_listing)):
    with app.app_context():
        # кнопка есть в клавиатуре и меню
        flat = [b.get("text", "") for row in shopbot.reply_keyboard()["keyboard"] for b in row]
        assert any("Скачать объявление" in t for t in flat), flat
        # пользователь без покупки — ссылка не скачивается
        REQ.clear()
        shopbot.handle_update({
            "message": {"chat": {"id": 666}, "from": {"id": 666}, "text":
            "https://www.kleinanzeigen.de/s-anzeige/test/123456789-1-1"},
        })
        texts = [((e["json"] or {}).get("text") or "") for e in REQ if e["method"] in ("sendMessage", "sendPhoto", "editMessageCaption")]
        assert any("после покупки" in t for t in texts), texts
        assert not any(e["method"] == "sendMediaGroup" for e in REQ), [e["method"] for e in REQ]
        assert all(((e["json"] or {}).get("chat_id") or (e["data"] or {}).get("chat_id")) == 666
                   for e in REQ if e["method"] != "getChatMember"), "ответ ушёл не в чат запросившего"

        # покупатель — получает фото, подпись с ценой и описание
        REQ.clear()
        shopbot.handle_update({
            "message": {"chat": {"id": 555}, "from": {"id": 555}, "text":
            "https://www.kleinanzeigen.de/s-anzeige/test/123456789-1-1"},
        })
        methods = [e["method"] for e in REQ]
        assert "sendMediaGroup" in methods, methods
        assert all(((e["json"] or {}).get("chat_id") or (e["data"] or {}).get("chat_id")) == 555
                   for e in REQ if e["method"] != "getChatMember"), "ответ ушёл не в чат запросившего"
        group = next(e for e in REQ if e["method"] == "sendMediaGroup")
        media = json.loads(group["data"]["media"])
        assert "Test Artikel" in media[0]["caption"] and "12 €" in media[0]["caption"]
        assert "Schöner Artikel" in media[0]["caption"], media[0]["caption"]
        assert "<blockquote>" in media[0]["caption"], media[0]["caption"]
        texts = [((e["json"] or {}).get("text") or "") for e in REQ if e["method"] == "sendMessage"]
        assert not any("Schöner Artikel" in t for t in texts), texts
        assert any(e["method"] == "deleteMessage" for e in REQ), [e["method"] for e in REQ]
        print("OK: короткое описание идёт цитатой в подписи, как в канале")

        # длинное описание не влезает в подпись — уходит следом цитатой
        REQ.clear()
        large = dict(fake_listing)
        large["description"] = "Очень длинное описание товара. " * 60
        with mock.patch.object(shopbot.ka_parser, "parse_url", lambda url: dict(large)):
            shopbot.handle_update({
                "message": {"chat": {"id": 555}, "from": {"id": 555}, "text":
                "https://www.kleinanzeigen.de/s-anzeige/test/123456789-1-1"},
            })
        group = next(e for e in REQ if e["method"] == "sendMediaGroup")
        media = json.loads(group["data"]["media"])
        assert "Очень длинное" not in media[0]["caption"]
        quoted = [((e["json"] or {}).get("text") or "") for e in REQ if e["method"] == "sendMessage"]
        assert any("<blockquote expandable>" in t and "Очень длинное" in t for t in quoted), quoted

        # кнопка/команда download
        REQ.clear()
        shopbot.handle_update({"message": {"chat": {"id": 555}, "from": {"id": 555}, "text": "📥 Скачать объявление"}})
        entry = next((e for e in REQ if e["method"] in ("editMessageMedia", "editMessageCaption", "sendPhoto")), None)
        assert entry is not None, [e["method"] for e in REQ]
        print("OK: скачать объявление — только купившим, шлёт фото/цену/описание")

print("Тест скачивания объявления пройден")
