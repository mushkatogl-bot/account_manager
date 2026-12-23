"""Тесты привязки кастомных эмодзи и авто-миграции колонок.

id кастомных эмодзи приходят в сообщениях владельца сами (сущность
custom_emoji), искать их руками не нужно. Отдельно проверяем, что навигация по
клавиатуре работает и когда эмодзи уехал из текста кнопки в icon_custom_emoji_id.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from app import create_app, db  # noqa: E402
from app import shopemoji  # noqa: E402
from app.models import Account, ShopOrder, ShopSetting, User  # noqa: E402
from app.shopbot import catalog_buttons, menu_buttons, nav_back, reply_keyboard  # noqa: E402
from app import shopbot  # noqa: E402

OWNER = "123456789"
app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "1:test"
app.config["TELEGRAM_OWNER_ID"] = OWNER

REQ = []
SEQ = [500]


def fake_post(url, timeout=None, json=None, data=None, files=None, **kw):
    method = url.rsplit("/", 1)[-1]
    REQ.append({"method": method, "json": json, "data": data, "files": files})
    if method == "getUpdates":
        return _resp({"ok": True, "result": []})
    if method == "getChatMember":
        return _resp({"ok": True, "result": {"status": "member"}})
    SEQ[0] += 1
    result = {"message_id": SEQ[0], "chat": {"id": int(OWNER)}}
    if method in ("sendPhoto", "editMessageMedia"):
        result["photo"] = [{"file_id": "f1", "file_size": 100}]
    return _resp({"ok": True, "result": result})


def _resp(payload):
    return type("R", (), {"json": lambda self: payload})()


def emoji_message(emoji_id, text="\U0001f44d"):
    """Как Telegram присылает сообщение с кастомным эмодзи."""
    return {"message": {
        "chat": {"id": int(OWNER)},
        "from": {"id": int(OWNER)},
        "text": text,
        "entities": [{"type": "custom_emoji", "offset": 0, "length": 1, "emoji_id": emoji_id}],
    }}


def text_message(text, chat_id=int(OWNER)):
    return {"message": {"chat": {"id": chat_id}, "from": {"id": chat_id}, "text": text}}


def last(method):
    for entry in reversed(REQ):
        if entry["method"] == method:
            return entry
    return None


def sent_text():
    entry = last("sendMessage")
    return (entry["json"] or {}).get("text", "") if entry else ""


def caption_of(entry):
    """Подпись экрана независимо от того, JSON это или multipart."""
    if entry["json"] and "media" in entry["json"]:
        return entry["json"]["media"].get("caption", "")
    if entry["json"]:
        return entry["json"].get("caption") or entry["json"].get("text", "")
    if entry["data"]:
        raw = entry["data"].get("media")
        if isinstance(raw, str):
            return json.loads(raw).get("caption", "")
        return entry["data"].get("caption", "")
    return ""


with app.app_context():
    uid = User.query.filter_by(username="admin").one().id
    shop_setting = db.session.get(ShopSetting, uid) or ShopSetting(user_id=uid)
    shop_setting.enabled = True
    shop_setting.contact_username = "HeisenbergBr35"
    db.session.add(shop_setting)
    db.session.add(Account(created_by=uid, reg_date=date(2026, 12, 1), email="a@x.test",
                           email_password="p", account_password="p", nick="a", status="online",
                           sold_price=20, cookies_text="ck", for_sale=True))
    db.session.commit()

    with mock.patch.object(shopbot.requests, "post", fake_post):
        # ---------- 1. по умолчанию работают присланные владельцем эмодзи ----------
        shopemoji.load_icons()
        buttons = menu_buttons()
        assert buttons[0][0]["icon_custom_emoji_id"] == shopemoji.DEFAULT_ICON["catalog"], buttons
        assert buttons[0][0]["text"] == "Каталог", buttons
        assert reply_keyboard()["keyboard"][0][0]["icon_custom_emoji_id"] == shopemoji.DEFAULT_ICON["catalog"]
        print("OK: дефолтные эмодзи стоят без всякой настройки")

        # без дефолтов — обычный emoji в тексте, чтобы кнопки не остались пустыми
        saved_defaults = dict(shopemoji.DEFAULT_ICON)
        shopemoji.DEFAULT_ICON.clear()
        shopemoji.ICONS.clear()
        assert menu_buttons()[0][0]["text"] == "\U0001f6d2 Каталог"
        assert "icon_custom_emoji_id" not in menu_buttons()[0][0]
        shopemoji.DEFAULT_ICON.update(saved_defaults)
        shopemoji.load_icons()
        print("OK: без id вообще — откат на обычный emoji в тексте")

        # ---------- 2. /emoji catalog -> ждём эмодзи ----------
        REQ.clear()
        shopbot.handle_update(text_message("/emoji catalog"))
        assert "Пришли теперь эмодзи" in sent_text(), sent_text()
        assert shopbot.PENDING_SLOT.get(int(OWNER)) == "catalog"
        print("OK: /emoji catalog ставит слот в ожидание")

        # ---------- 3. присланный эмодзи привязывается сам ----------
        REQ.clear()
        shopbot.handle_update(emoji_message("5368324170671202286"))
        assert shopemoji.ICONS.get("catalog") == "5368324170671202286", shopemoji.ICONS
        assert int(OWNER) not in shopbot.PENDING_SLOT
        with app.app_context():
            stored = db.session.get(ShopSetting, uid).emoji_icons
        assert "5368324170671202286" in stored
        print("OK: id прочитан из сообщения и сохранён в базе")

        # ---------- 4. кнопка теперь с иконкой, текста эмодзи не касается ----------
        buttons = menu_buttons()
        assert buttons[0][0]["text"] == "Каталог", buttons
        assert buttons[0][0]["icon_custom_emoji_id"] == "5368324170671202286"
        print("OK: кнопка «Каталог» с кастомным эмодзи через icon_custom_emoji_id")

        # ---------- 5. навигация по клавиатуре не сломалась ----------
        # текст кнопки изменился (эмодзи уехал в иконку), матчинг по слову
        REQ.clear()
        shopbot.handle_update(text_message("Каталог"))
        assert "editMessageMedia" in [e["method"] for e in REQ] or "sendPhoto" in [e["method"] for e in REQ], [e["method"] for e in REQ]
        REQ.clear()
        shopbot.handle_update(text_message("\U0001f4e6 Мои заказы"))
        entry = last("editMessageMedia") or last("editMessageCaption") or last("sendPhoto")
        assert entry, [e["method"] for e in REQ]
        assert "Ваши заказы" in caption_of(entry), caption_of(entry)
        print("OK: клавиатура работает и без emoji в тексте кнопки")

        # ---------- 6. заголовок экрана использует <tg-emoji> ----------
        REQ.clear()
        shopbot.show_menu(int(OWNER))
        caption = caption_of(last("editMessageMedia") or last("sendPhoto"))
        assert 'tg-emoji emoji-id="5368324170671202286"' in caption, caption
        assert caption.count("\U0001f6d2") <= 1, "обычный emoji остаётся только fallback-ом внутри tg-emoji"
        print("OK: заголовок экрана с кастомным эмодзи, fallback сохранён")

        # ---------- 7. чужой эмодзи не примут ----------
        REQ.clear()
        shopbot.PENDING_SLOT[int(OWNER)] = "buy"
        shopbot.handle_update({"message": {"chat": {"id": 424242}, "from": {"id": 424242},
                                            "text": "\U0001f44d",
                                            "entities": [{"type": "custom_emoji", "offset": 0,
                                                          "length": 1, "emoji_id": "999"}]}})
        assert shopemoji.ICONS.get("buy") == shopemoji.DEFAULT_ICON["buy"], "привязка только для владельца"
        print("OK: посторонний привязать эмодзи не может")

        # ---------- 8. /emojireset снимает свои, дефолты остаются ----------
        REQ.clear()
        shopbot.handle_update(text_message("/emojireset"))
        assert shopemoji.ICONS.get("catalog") == shopemoji.DEFAULT_ICON["catalog"], shopemoji.ICONS
        assert menu_buttons()[0][0]["icon_custom_emoji_id"] == shopemoji.DEFAULT_ICON["catalog"]
        print("OK: /emojireset возвращает дефолтные эмодзи")

        # ---------- 9. список слотов ----------
        REQ.clear()
        shopbot.handle_update(text_message("/emoji"))
        help_text = sent_text()
        for slot in shopemoji.SLOTS:
            assert slot in help_text, (slot, help_text[:200])
        print("OK: /emoji показывает все слоты")

        # ---------- 10. переживает рестарт (читается из базы) ----------
        shopemoji.bind("orders", "7770001112223334")
        shopemoji.ICONS.clear()
        loaded = shopemoji.load_icons()
        assert loaded.get("orders") == "7770001112223334", loaded
        assert menu_buttons()[1][0]["icon_custom_emoji_id"] == "7770001112223334"
        print("OK: привязки переживают рестарт воркера")

        # ---------- 11. битый JSON в базе не роняет бота ----------
        db.session.get(ShopSetting, uid).emoji_icons = "{битый json"
        db.session.commit()
        loaded = shopemoji.load_icons()
        assert loaded.get("catalog") == shopemoji.DEFAULT_ICON["catalog"], loaded
        print("OK: битый JSON в настройках игнорируется, дефолты живы")

        # ---------- 12. авто-миграция колонок ----------
        from app.migrations import ensure_columns
        with app.app_context():
            engine = db.engine
            with engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE shop_settings DROP COLUMN emoji_icons")
            cols = {c["name"] for c in db.inspect(engine).get_columns("shop_settings")}
            assert "emoji_icons" not in cols
            added, failed = ensure_columns(engine)
            assert "shop_settings.emoji_icons" in added, (added, failed)
            assert failed == []
            cols = {c["name"] for c in db.inspect(engine).get_columns("shop_settings")}
            assert "emoji_icons" in cols
            assert ensure_columns(engine) == ([], []), "повторный запуск ничего не добавляет"
            # данные на месте
            assert db.session.get(ShopSetting, uid) is not None
        print("OK: недостающая колонка досоздаётся при старте, повтор безопасен")

        # ---------- 13. отказ по правам не роняет приложение ----------
        import app.migrations as migrations
        with app.app_context():
            with db.engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE shop_settings DROP COLUMN emoji_icons")
            real_add = migrations._add
            try:
                def denied(engine, table, column, sqltype):
                    raise RuntimeError("psycopg.errors.InsufficientPrivilege: must be owner of table shop_settings")
                migrations._add = denied
                added, failed = ensure_columns(db.engine)
            finally:
                migrations._add = real_add
            assert added == [] and len(failed) == 1, (added, failed)
            name, reason, command = failed[0]
            assert name == "shop_settings.emoji_icons"
            assert "owner" in reason and "emoji_icons" in command
            # как только права есть — колонка догоняется без ручных действий
            added, failed = ensure_columns(db.engine)
            assert added == ["shop_settings.emoji_icons"] and failed == []
        print("OK: нехватка прав возвращает готовую команду, а не падение")

print("\nPASS: кастомные эмодзи на кнопках, права владельца, авто-миграция колонок")
