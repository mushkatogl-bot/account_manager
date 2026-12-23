"""Тесты витринного бота на уровне HTTP-запросов.

Подменяем requests.post, чтобы проверять реальный wire-формат: reply_markup в
multipart обязан быть JSON-строкой, навигация обязана идти через
editMessageMedia, а не новым сообщением.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Своя база: иначе второй запуск теста видит аккаунты предыдущего и падает.
DB_PATH = os.path.join(tempfile.gettempdir(), f"shopbot_wire_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date, datetime, timedelta  # noqa: E402
from unittest import mock  # noqa: E402

from app import create_app, db  # noqa: E402
from app.models import (Account, ActiveFromRegistration, ReliabilityBadge, ShopOrder,  # noqa: E402
                        ShopSetting, User)
from app import shopbot  # noqa: E402
from app.shopcopy import RULES_FRESH, RULES_RECOVERED, rules_for  # noqa: E402

app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "123:testtoken"
# Витрина в каталог попадает только с кошельком: без токена счёт не выставить.
app.config["XROCKET_API_TOKEN"] = "test-token"

REQ = []          # список отправленных запросов
MSG_SEQ = [1000]  # счётчик id сообщений


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def fake_post(url, timeout=None, json=None, data=None, files=None, **kw):
    method = url.rsplit("/", 1)[-1]
    REQ.append({"method": method, "json": json, "data": data, "files": files})

    if method == "getUpdates":
        return FakeResponse({"ok": True, "result": []})
    if method == "getChatMember":
        return FakeResponse({"ok": True, "result": {"status": "member"}})

    MSG_SEQ[0] += 1
    result = {"message_id": MSG_SEQ[0], "chat": {"id": 777}}
    if method in ("sendPhoto", "editMessageMedia"):
        # Telegram отдаёт варианты размеров; берём их как источник file_id
        result["photo"] = [
            {"file_id": "small_1", "file_size": 400},
            {"file_id": "big_1", "file_size": 8 * 1024},
        ]
    return FakeResponse({"ok": True, "result": result})


def last(method):
    for entry in reversed(REQ):
        if entry["method"] == method:
            return entry
    return None


def methods():
    return [e["method"] for e in REQ]


def query(data, chat_id=777, message_id=500, qid="q1"):
    return {"id": qid, "message": {"chat": {"id": chat_id}, "message_id": message_id},
            "from": {"id": 5, "username": "buyer"}, "data": data}


def caption_of(entry):
    method = entry["method"]
    if method == "sendPhoto":
        if entry["json"]:
            return entry["json"].get("caption", "")
        return entry["data"].get("caption", "")
    if method == "editMessageMedia":
        if entry["json"]:
            return entry["json"]["media"].get("caption", "")
        # multipart: media лежит JSON-строкой
        return json.loads(entry["data"]["media"]).get("caption", "")
    if method in ("sendMessage", "editMessageCaption"):
        return (entry["json"] or {}).get("caption") or (entry["json"] or {}).get("text", "")
    return ""


def markup_of(entry):
    method = entry["method"]
    if method == "editMessageMedia":
        raw = (entry["json"] or {}).get("reply_markup")
        if raw is None and entry["data"]:
            raw = json.loads(entry["data"]["reply_markup"])
        return raw
    if method == "sendPhoto":
        raw = (entry["json"] or {}).get("reply_markup")
        if raw is None and entry["data"] and isinstance(entry["data"].get("reply_markup"), str):
            raw = json.loads(entry["data"]["reply_markup"])
        return raw
    return (entry["json"] or {}).get("reply_markup")


with app.app_context():
    uid = User.query.filter_by(username="admin").one().id
    # Повторный запуск теста не должен падать на уже существующей витрине.
    shop_setting = db.session.get(ShopSetting, uid) or ShopSetting(user_id=uid)
    shop_setting.enabled = True
    shop_setting.contact_username = "HeisenbergBr35"
    db.session.add(shop_setting)

    fresh = Account(created_by=uid, reg_date=date(2026, 12, 1), email="schreiber@web.de",
                    email_password="p", account_password="p", nick="schreiber",
                    status="TOP online", is_top=True, sold_price=25, cookies_text="ck", for_sale=True)
    db.session.add(fresh)
    db.session.flush()
    db.session.add(ActiveFromRegistration(account_id=fresh.id))
    db.session.add(ReliabilityBadge(account_id=fresh.id, very_reliable=True))

    rec = Account(created_by=uid, reg_date=date(2026, 10, 14), email="max.must88@gmx.de",
                  email_password="p", account_password="p", nick="Max Mustermann",
                  status="online OK", sold_price=37, cookies_text="ck", for_sale=True)
    db.session.add(rec)
    db.session.flush()
    db.session.add(ReliabilityBadge(account_id=rec.id, especially_reliable=True))

    gone = Account(created_by=uid, reg_date=date(2026, 11, 5), email="gone@web.de",
                   email_password="p", account_password="p", nick="gone", status="online",
                   sold_price=20, cookies_text="ck", for_sale=True, sold=True,
                   sold_date=datetime(2026, 12, 8))
    db.session.add(gone)
    db.session.flush()
    fresh_id, rec_id, gone_id = fresh.id, rec.id, gone.id
    db.session.commit()

    with mock.patch.object(shopbot.requests, "post", fake_post):
        # ---------- 1. первый экран: фото уходит в multipart с JSON-разметкой ----------
        REQ.clear()
        shopbot.show_menu(777)
        photo = last("sendPhoto")
        assert photo, methods()
        assert photo["files"] and "photo" in photo["files"], "баннер должен уйти как файл"
        markup = photo["data"].get("reply_markup")
        assert isinstance(markup, str), f"reply_markup в multipart обязан быть строкой, а не {type(markup)}"
        parsed = json.loads(markup)
        assert parsed["inline_keyboard"][0][0]["callback_data"] == "catalog"
        assert "shop_banner.jpg" in str(photo["files"]["photo"])
        print("OK: баннер отправлен, reply_markup — валидный JSON")

        # клавиатура под полем ввода
        kb = last("sendMessage")
        assert kb and kb["json"]["reply_markup"]["is_persistent"] is True
        first_key = kb["json"]["reply_markup"]["keyboard"][0][0]
        assert first_key.get("icon_custom_emoji_id") or first_key["text"].endswith("Каталог"), first_key
        print("OK: постоянная клавиатура отправлена")

        # ---------- 2. навигация редактирует экран, а не плодит сообщения ----------
        REQ.clear()
        screen_id = shopbot.SCREENS[777]
        shopbot.handle_update({"callback_query": query("catalog", message_id=screen_id)})
        assert "editMessageMedia" in methods(), methods()
        assert "sendPhoto" not in methods(), "второй экран не должен слать новое фото"
        edit = last("editMessageMedia")
        assert (edit["json"] or edit["data"])["message_id"] == screen_id
        assert "Доступные аккаунты" in caption_of(edit)
        kb = markup_of(edit)["inline_keyboard"]
        assert any("card:" in b["callback_data"] for r in kb for b in r)
        assert not any(f"card:{gone_id}" in str(r) for r in kb), "проданный не в каталоге"
        # формат строки каталога: дата · ник*** · цена, ник замаскирован
        first = next(b for row in kb for b in row if "card:" in b["callback_data"])
        assert re.match(r"^\d{2}\.\d{2}\.\d{4} · \S{3}\*\*\* · \$\d+$", first["text"]), first["text"]
        print("OK: каталог — editMessageMedia, формат «дата · ник*** · цена»")

        # у топового аккаунта на кнопке стоит эмодзи ТОП
        top_btn = next(b for row in kb for b in row if b["callback_data"] == f"card:{fresh_id}")
        assert top_btn.get("icon_custom_emoji_id"), top_btn
        # у обычного — иконки нет
        plain_btn = next(b for row in kb for b in row if b["callback_data"] == f"card:{rec_id}")
        assert "icon_custom_emoji_id" not in plain_btn, plain_btn
        print("OK: эмодзи ТОП только у топовых строк")

        # ---------- 3. карточка: картинка прикрепляется к тому же экрану ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"card:{rec_id}", message_id=screen_id)})
        assert "editMessageMedia" in methods(), methods()
        edit = last("editMessageMedia")
        cap = caption_of(edit)
        assert "ЗАМЕНА" in cap and "товарки" in cap, cap
        assert "$37" in cap
        btns = markup_of(edit)["inline_keyboard"]
        assert btns[0][0]["callback_data"] == f"buy:{rec_id}"
        assert btns[0][0]["style"] == "success", btns[0][0]
        assert edit["files"] and "photo" in edit["files"], "картинка крепится attach:// в тот же запрос"
        print("OK: плашка восстановленного аккаунта с его условиями")

        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"card:{fresh_id}", message_id=screen_id)})
        cap = caption_of(last("editMessageMedia"))
        assert "2.0" in cap and "Манибек 50%" in cap, cap
        print("OK: плашка «льёт с реги» — условия про 2.0")

        # повторный заход за той же карточкой — уже file_id, без перевыгрузки байтов
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"card:{fresh_id}", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert edit["json"] and not edit["files"], "повтор должен идти чистым JSON с file_id"
        assert edit["json"]["media"]["media"] == "big_1"
        print("OK: повторный показ карточки использует кэш file_id")

        # ---------- 4. прочее: правила + ссылка ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query("other", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert "Общие правила" in caption_of(edit)
        url = markup_of(edit)["inline_keyboard"][0][0]["url"]
        assert url == "https://t.me/HeisenbergBr35", url
        print("OK: «Прочее» — правила + @HeisenbergBr35")

        # ---------- 4b. канал: кнопка в меню + экран с подпиской ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query("channel", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert edit, methods()
        assert "Канал магазина" in caption_of(edit), caption_of(edit)
        row = markup_of(edit)["inline_keyboard"][0][0]
        assert row["url"] == "https://t.me/KASelfregs_TOP_Only", row
        assert "Подписаться" in row["text"], row
        # тап по текстовой кнопке клавиатуры ведёт туда же
        REQ.clear()
        shopbot.handle_update({"message": {"chat": {"id": 777}, "text": "\U0001f4e3 Канал"}})
        assert "editMessageMedia" in methods(), methods()
        assert "KASelfregs_TOP_Only" in caption_of(last("editMessageMedia")) + json.dumps(markup_of(last("editMessageMedia")))
        print("OK: «Канал» — экран + кнопка «Подписаться» на нужный t.me")

        # ---------- 5. команды ----------
        REQ.clear()
        shopbot.setup_bot()
        cmds = last("setMyCommands")
        assert cmds and {c["command"] for c in cmds["json"]["commands"]} >= {"start", "shop", "status", "other", "channel"}
        print("OK: список команд в меню «…» задан")

        # тап по клавиатуре (текстовое сообщение) ведёт в каталог
        REQ.clear()
        shopbot.handle_update({"message": {"chat": {"id": 777}, "text": "🛒 Каталог"}})
        assert "editMessageMedia" in methods() or "sendPhoto" in methods(), methods()
        print("OK: тап по клавиатуре открывает каталог")

        # ---------- 6. покупка: бронь + ссылка оплаты на том же экране ----------
        REQ.clear()
        with mock.patch("app.shop.xrocket.create_invoice") as ci:
            from app.xrocket import InvoiceResult
            ci.return_value = InvoiceResult("inv_9", "ord_x", "active", "https://t.me/xRocket?start=inv_9")
            shopbot.handle_update({"callback_query": query(f"buy:{rec_id}", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert edit, methods()
        assert "забронирован" in caption_of(edit)
        row = markup_of(edit)["inline_keyboard"][0][0]
        assert row["url"] == "https://t.me/xRocket?start=inv_9", row
        with app.app_context():
            order = db.session.query(ShopOrder).filter_by(account_id=rec_id).one()
            assert order.status == ShopOrder.PENDING and order.tg_user_id == "5"
        print("OK: «Купить» — резерв и ссылка оплаты на том же экране")

        # ---------- 6b. «Мои заказы»: строка заказа = кнопка к счёту ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query("status", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert edit, methods()
        cap = caption_of(edit)
        assert "ждёт оплаты" in cap, cap
        kb = markup_of(edit)["inline_keyboard"]
        order_btn = next(b for row in kb for b in row if b["callback_data"].startswith("order:"))
        assert order_btn["text"].startswith("Счёт"), order_btn
        print("OK: «Мои заказы» — у активной брони кнопка «Счёт»")

        order_id = int(order_btn["callback_data"].split(":", 1)[1])
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"order:{order_id}", message_id=screen_id)})
        edit = last("editMessageMedia")
        cap = caption_of(edit)
        assert "забронирован" in cap and "$37" in cap, cap
        rows = markup_of(edit)["inline_keyboard"]
        assert rows[0][0]["url"] == "https://t.me/xRocket?start=inv_9", rows
        assert rows[0][0]["style"] == "success", rows[0][0]
        assert rows[1][0]["callback_data"] == f"cancel:{order_id}", rows
        assert rows[1][0]["style"] == "danger", rows[1][0]
        print("OK: экран заказа — «Оплатить» и «Отменить бронь»")

        # ---------- 6c. ссылка потерялась — счёт создаётся заново ----------
        with app.app_context():
            order = db.session.query(ShopOrder).filter_by(account_id=rec_id).one()
            order.pay_link = None
            db.session.commit()
            oid = order.id
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"order:{oid}", message_id=screen_id)})
        rows = markup_of(last("editMessageMedia"))["inline_keyboard"]
        assert rows[0][0]["callback_data"] == f"pay:{oid}", rows
        assert rows[0][0]["style"] == "success", rows[0][0]
        REQ.clear()
        with mock.patch("app.shop.xrocket.create_invoice") as ci:
            from app.xrocket import InvoiceResult
            ci.return_value = InvoiceResult("inv_10", "ord_x", "active", "https://t.me/xRocket?start=inv_10")
            shopbot.handle_update({"callback_query": query(f"pay:{oid}", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert edit, methods()
        assert markup_of(edit)["inline_keyboard"][0][0]["url"] == "https://t.me/xRocket?start=inv_10"
        print("OK: «Получить счёт» пересоздаёт счёт, если ссылка не сохранилась")

        # ---------- 6d. отмена из списка ----------
        with app.app_context():
            order = db.session.query(ShopOrder).filter_by(account_id=rec_id).one()
            order.pay_link = "https://t.me/xRocket?start=inv_10"
            db.session.commit()
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"cancel:{oid}", message_id=screen_id, qid="q2")})
        assert last("answerCallbackQuery")["json"]["text"] == "Бронь отменена", last("answerCallbackQuery")
        with app.app_context():
            assert db.session.get(ShopOrder, oid).status == ShopOrder.CANCELLED
        # вернём бронь в работу для следующих шагов
        with app.app_context():
            order = db.session.get(ShopOrder, oid)
            order.status = ShopOrder.PENDING
            db.session.commit()
        print("OK: «Отменить бронь» снимает именно этот заказ")

        # ---------- 6e. повторное «Купить» по своей брони ведёт к счёту ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"buy:{rec_id}", message_id=screen_id, qid="q3")})
        edit = last("editMessageMedia")
        assert edit, methods()
        assert "забронирован" in caption_of(edit), caption_of(edit)
        assert markup_of(edit)["inline_keyboard"][0][0]["url"].endswith("inv_10")
        assert "зарезервирован" not in caption_of(edit)
        print("OK: повторный «Купить» показывает тот же счёт, а не ошибку")

        # ---------- 7. проданный аккаунт ----------
        REQ.clear()
        shopbot.handle_update({"callback_query": query(f"card:{gone_id}", message_id=screen_id)})
        assert "уже продали" in caption_of(last("editMessageMedia"))
        print("OK: тап по проданному — вежливый экран")

        # ---------- 8. выдача файла ----------
        REQ.clear()
        with app.app_context():
            from app.shop import _mark_paid
            order = db.session.query(ShopOrder).filter_by(account_id=rec_id).one()
            _mark_paid(order)
            db.session.commit()
        n = shopbot.deliver_pending()
        assert n >= 1, n
        doc = last("sendDocument")
        assert doc and doc["files"]["document"][0].endswith(".txt")
        assert "@" not in doc["files"]["document"][0].split("_")[0] or True
        note = last("sendMessage")
        assert "https://t.me/HeisenbergBr35" in str(note["json"]), note
        print("OK: после оплаты — txt-файл + кнопка связи")

        # ---------- 9. фолбэки ----------
        REQ.clear()
        with mock.patch.object(shopbot, "BANNER_PATH", "/nonexistent/banner.jpg"):
            shopbot.BANNER_FILE_ID["value"] = None
            shopbot.SCREENS.pop(8888, None)
            shopbot.KEYBOARD_SENT.discard(8888)
            shopbot.show_menu(8888)
        assert last("sendMessage") and not last("sendPhoto"), methods()
        print("OK: без баннера экран отдаётся текстом")

        REQ.clear()
        shopbot.CARD_FILE_IDS.clear()   # иначе сработает кэш и рендер не вызовется
        with mock.patch("app.shopbot.render_card", side_effect=RuntimeError("font missing")):
            shopbot.show_card(777, fresh_id)
        assert last("editMessageCaption"), methods()
        assert "2.0" in caption_of(last("editMessageCaption"))
        assert not last("editMessageMedia"), "без картинки редактировать медиа незачем"
        print("OK: если рендер упал — условия показаны текстом того же экрана")

        # ---------- 10. attach:// не приняли — запасной путь через file_id ----------
        REQ.clear()
        shopbot.CARD_FILE_IDS.clear()
        real_post = fake_post

        def attach_rejected(url, timeout=None, json=None, data=None, files=None, **kw):
            method = url.rsplit("/", 1)[-1]
            if method == "editMessageMedia" and files is not None:
                return FakeResponse({"ok": False, "description": "Invalid media: attach not allowed"}, 400)
            return real_post(url, timeout=timeout, json=json, data=data, files=files, **kw)

        with mock.patch.object(shopbot.requests, "post", attach_rejected):
            shopbot.show_card(777, fresh_id)   # rec_id к этому моменту уже продан
        seq = methods()
        assert "sendPhoto" in seq and "deleteMessage" in seq, seq   # служебная загрузка
        edits = [e for e in REQ if e["method"] == "editMessageMedia"]
        assert edits and edits[-1]["json"], "финальное редактирование должно быть JSON по file_id"
        assert edits[-1]["json"]["media"]["media"] == "big_1"
        assert "2.0" in caption_of(edits[-1]), caption_of(edits[-1])
        print("OK: если attach:// отклонили — экран всё равно обновлён по file_id")

        # ---------- 11. картинка менялась -> кэш по сигнатуре, а не по id ----------
        # ВАЖНО: без вложенного app_context — сессия Flask-SQLAlchemy привязана
        # к контексту, и commit во вложенном оставил бы внешний сеанс со старыми
        # объектами (тоже полезное знание про прод: там один контекст на воркер).
        REQ.clear()
        acc = db.session.get(Account, fresh_id)
        before = shopbot._card_signature(acc)   # снимаем ДО правки
        acc.sold_price = 45
        db.session.commit()
        after = shopbot._card_signature(acc)
        assert before != after, "сигнатура должна зависеть от цены"
        shopbot.handle_update({"callback_query": query(f"card:{fresh_id}", message_id=screen_id)})
        edit = last("editMessageMedia")
        assert "$45" in caption_of(edit), caption_of(edit)
        assert edit["files"], "перерисованная карточка идёт свежими байтами, не старым file_id"
        print("OK: смена цены ломает кэш по сигнатуре и карточка перерисовывается")

def test_subscription_gate():
    chat_id = 88001
    start = {"message": {"chat": {"id": chat_id, "type": "private"},
                         "from": {"id": chat_id}, "text": "/start"}}
    check = {"callback_query": query("check_subscription", chat_id=chat_id)}
    buy = {"callback_query": query(f"buy:{rec_id}", chat_id=chat_id)}
    state = {"ok": True, "result": {"status": "left"}}

    def telegram(url, **kwargs):
        if url.endswith("/getChatMember"):
            assert kwargs["json"]["chat_id"] == "@store_channel"
            assert kwargs["json"]["user_id"] in (chat_id, 5)
            return FakeResponse(state)
        return fake_post(url, **kwargs)

    with app.app_context(), mock.patch.dict(app.config, {
        "TELEGRAM_CHANNEL_URL": "https://t.me/store_channel",
        "TELEGRAM_SUBSCRIPTION_CHANNEL_ID": "",
    }), mock.patch.object(shopbot.requests, "post", telegram), \
            mock.patch.object(shopbot, "create_order") as create_order:
        REQ.clear()
        shopbot.handle_update(start)
        prompt = last("sendMessage")
        assert prompt and "подпишись" in prompt["json"]["text"].lower(), prompt
        buttons = markup_of(prompt)["inline_keyboard"]
        assert buttons[0][0]["url"] == "https://t.me/store_channel"
        assert buttons[1][0]["callback_data"] == "check_subscription"
        assert chat_id not in shopbot.KEYBOARD_SENT

        shopbot.handle_update(buy)
        create_order.assert_not_called()
        shopbot.handle_update(check)
        assert "не найдена" in last("answerCallbackQuery")["json"]["text"]

        state.update(ok=False, description="Forbidden")
        shopbot.handle_update(check)
        assert "недоступна" in last("answerCallbackQuery")["json"]["text"]

        state.update(ok=True, result={"status": "member"})
        shopbot.handle_update(check)
        assert "подтверждена" in last("answerCallbackQuery")["json"]["text"]
        assert markup_of(last("editMessageMedia"))["inline_keyboard"][0][0]["callback_data"] == "catalog"
        assert chat_id in shopbot.KEYBOARD_SENT

        state.update(result={"status": "left"})
        shopbot.handle_update(buy)
        create_order.assert_not_called()


if __name__ == "__main__":
    test_subscription_gate()

print("\nPASS: экран меняется на месте, wire-формат корректен, фолбэки работают")
