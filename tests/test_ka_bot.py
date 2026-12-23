"""Бот @KL_toVaro4ka_bot: разбор ссылки и публикация в канал."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from app import ka_bot, ka_parser  # noqa: E402

HTML = """
<h1 id="viewad-title" class="boxedarticle--title">
    Arbeitshandschuhe <b>PROCERA</b>
</h1>
<div class="boxedarticle--flex--container">
    <h2 class="boxedarticle--price" id="viewad-price"> 111,38 € </h2>
</div>
<div id="viewad-extra-info" class="boxedarticle--details--full">
    <div><i class="icon icon-calendar"></i><span>18.12.2026</span></div>
</div>
<p id="viewad-description-text" class="text-force-linebreak" itemprop="description">
    Первая строка<br>Вторая &amp; ещё
</p>
<img data-imgsrc="https://img.kleinanzeigen.de/api/v1/prod-ads/images/aa/aaa?rule=$_59.AUTO">
<img data-imgsrc="https://img.kleinanzeigen.de/api/v1/prod-ads/images/aa/aaa?rule=$_57.AUTO">
<img data-imgsrc="https://img.kleinanzeigen.de/api/v1/prod-ads/images/bb/bbb?rule=$_59.AUTO">
<script>{"posterid":"161635592","adid":"3384575911"}</script>
"""


def test_parse_html():
    data = ka_parser.parse_listing_html(HTML, url="https://www.kleinanzeigen.de/s-anzeige/x/3384575911-1-2")
    assert data["title"] == "Arbeitshandschuhe PROCERA", data["title"]
    assert data["price"] == "111,38 €", data["price"]
    assert data["description"] == "Первая строка\nВторая & ещё", data["description"]
    assert data["images"] == [
        "https://img.kleinanzeigen.de/api/v1/prod-ads/images/aa/aaa?rule=$_59.JPG",
        "https://img.kleinanzeigen.de/api/v1/prod-ads/images/bb/bbb?rule=$_59.JPG",
    ], data["images"]
    assert data["date"] == "18.12.2026"
    assert data["seller_id"] == "161635592"
    assert data["ad_id"] == "3384575911"
    print("OK: из HTML достаются название, цена, описание, фото, дата, ID продавца")


def test_extract_link():
    text = "Смотри https://www.kleinanzeigen.de/s-anzeige/foo-bar/1234567890-1-2?x=1, круто"
    assert ka_parser.extract_link(text) == \
        "https://www.kleinanzeigen.de/s-anzeige/foo-bar/1234567890-1-2?x=1"
    assert ka_parser.extract_link("просто текст") is None
    print("OK: ссылка находится в тексте сообщения")


def test_parse_url_errors():
    class Resp:
        status_code = 200
        text = "<html>no title</html>"

    with mock.patch.object(ka_parser.requests, "get", return_value=Resp()):
        try:
            ka_parser.parse_url("https://www.kleinanzeigen.de/s-anzeige/x/1-1-1")
        except ka_parser.KaParseError as error:
            assert "не найдено" in str(error).lower()
        else:
            raise AssertionError("ожидали ошибку разбора")

    class Bad:
        status_code = 403
        text = ""

    with mock.patch.object(ka_parser.requests, "get", return_value=Bad()):
        try:
            ka_parser.parse_url("https://www.kleinanzeigen.de/s-anzeige/x/1-1-1")
        except ka_parser.KaParseError:
            pass
        else:
            raise AssertionError("ожидали ошибку 403")
    print("OK: битая/недоступная страница даёт понятную ошибку")


class CallLog:
    def __init__(self):
        self.calls = []
        self.files = []

    def __call__(self, method, payload=None, timeout=40, files=None):
        self.calls.append((method, payload))
        self.files.append(files)
        if method == "sendMediaGroup":
            return [{"message_id": 100 + i} for i, _ in enumerate(payload.get("media") or [])]
        if method == "sendMessage":
            return {"message_id": 200}
        if method == "getChatMember":
            return {"status": "administrator"}
        return {}


def _sample(**kw):
    data = {
        "title": "Шкаф <б/у>",
        "price": "50 €",
        "description": "Отличный шкаф, самовывоз.",
        "images": [f"https://img.kleinanzeigen.de/api/v1/x{i}?rule=$_59.JPG" for i in range(12)],
        "date": "18.12.2026",
        "seller_id": "12345",
    }
    data.update(kw)
    return data


def test_short_description_in_caption_as_quote():
    call = CallLog()
    data = _sample(images=["https://img/1", "https://img/2"], description="Коротко и ясно.",
                   source_email="acc@web.de")
    with mock.patch.object(ka_bot, "download_image", return_value=b"jpeg-bytes"):
        first = ka_bot.post_listing(call, "-1001", data)
    assert first == 100
    method, payload = call.calls[0]
    assert method == "sendMediaGroup"
    assert len(payload["media"]) == 2
    assert payload["media"][0]["media"].startswith("attach://")
    assert set(call.files[0]) == {"photo0", "photo1"}, call.files[0]
    caption = payload["media"][0]["caption"]
    assert "🪧" in caption and "💶" in caption and "📍" in caption
    assert "<b>Шкаф &lt;б/у&gt;</b>" in caption
    assert "<b>50 €</b>" in caption
    assert "18.12.2026" in caption and "12345" in caption
    assert "📧" in caption and "acc@web.de" in caption
    assert "<blockquote>Коротко и ясно.</blockquote>" in caption
    assert len(call.calls) == 1, "описание уже в подписи — лишних сообщений нет"
    print("OK: короткое описание идёт цитатой в подписи, фото грузятся файлами")


def test_long_description_quote_after_photos():
    call = CallLog()
    long_desc = "Длинное описание. " * 200  # ~3600 символов
    data = _sample(description=long_desc)
    with mock.patch.object(ka_bot, "download_image", return_value=b"jpeg-bytes"):
        first = ka_bot.post_listing(call, "-1001", data)
    assert first == 100
    methods = [m for m, _ in call.calls]
    assert methods[0] == "sendMediaGroup" and methods[1] == "sendMediaGroup"
    assert len(call.calls[0][1]["media"]) == 10
    assert len(call.calls[1][1]["media"]) == 2
    quote_calls = [p for m, p in call.calls if m == "sendMessage"]
    assert quote_calls, "описание не отправлено отдельным сообщением"
    assert "<blockquote expandable>" in quote_calls[0]["text"]
    assert "</blockquote>" in quote_calls[0]["text"]
    assert "</blockquote expandable>" not in quote_calls[0]["text"], "битый закрывающий тег"
    full = "".join(p["text"] for p in quote_calls)
    assert "Длинное описание." in full
    print("OK: 12 фото -> два альбома, длинное описание — цитатой следом")


def test_broken_photos_fall_back_to_text():
    call = CallLog()
    data = _sample(images=["https://img/bad"], description="Текст остался.")
    with mock.patch.object(ka_bot, "download_image", return_value=None):
        first = ka_bot.post_listing(call, "-1001", data)
    assert first == 200
    method, payload = call.calls[0]
    assert method == "sendMessage", "при битых фото объявление должно уйти текстом"
    assert "<b>Шкаф &lt;б/у&gt;</b>" in payload["text"]
    print("OK: если фото не скачались — пост уходит текстом, не теряется")


def test_split_text():
    parts = ka_bot.split_text("абзац\n" * 1000, limit=3500)
    assert len(parts) > 1
    assert all(len(p) <= 3500 for p in parts)
    print("OK: длинный текст режется на куски по лимиту Telegram")


def test_handle_update_flow():
    call = CallLog()
    data = _sample(images=["https://img/1"], description="Ок")

    with mock.patch.object(ka_parser, "parse_url", return_value=data) as parse, \
            mock.patch.object(ka_bot, "download_image", return_value=b"jpeg"):
        result = ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "глянь https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call, "-1005674602667", owner_ids={1})
    assert result is data
    parse.assert_called_once()
    replies = [p["text"] for m, p in call.calls if m == "sendMessage"]
    assert any("Разбираю" in t for t in replies)
    assert any("Опубликовано" in t for t in replies)
    assert any("t.me/c/5674602667/" in t for t in replies)

    # Чужому нельзя.
    call2 = CallLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 888, "type": "private"},
            "from": {"id": 999},
            "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
        }
    }, call2, "-1005674602667", owner_ids={1})
    assert "не подключён" in call2.calls[0][1]["text"]

    # /start подсказывает, что делать.
    call3 = CallLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 1},
            "text": "/start",
        }
    }, call3, "-1005674602667", owner_ids={1})
    assert "Пришли ссылку" in call3.calls[0][1]["text"]

    # Пересланный из канала пост — бот показывает id канала.
    call4 = CallLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 1},
            "text": "пост",
            "forward_from_chat": {"id": -100999, "type": "channel", "title": "Канал"},
        }
    }, call4, "-1005674602667", owner_ids={1})
    replies4 = [p["text"] for m, p in call4.calls if m == "sendMessage"]
    assert any("-100999" in text for text in replies4), replies4
    print("OK: бот отвечает на ссылку, /start, пересланный пост и закрыт для чужих")


def test_multiple_channels_and_forward_callback():
    # Несколько каналов: пост уходит в каждый.
    call = CallLog()
    data = _sample(images=[], description="Ок")
    with mock.patch.object(ka_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call, ["-1001", "-1002"], owner_ids={1})
    channel_msgs = [p for m, p in call.calls
                    if m == "sendMessage" and str(p.get("chat_id")) in ("-1001", "-1002")]
    assert len(channel_msgs) == 2, len(channel_msgs)

    # Пересланный из канала пост добавляет канал в публикации.
    seen = []

    def remember(title, cid, user_id):
        seen.append((title, cid, user_id))
        return True

    call2 = CallLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 1},
            "text": "пост",
            "forward_from_chat": {"id": -1005555555555, "type": "channel", "title": "Товарка"},
        }
    }, call2, ["-1001111111111"], owner_ids={1}, on_channel_forward=remember)
    assert seen == [("Товарка", -1005555555555, 1)]
    replies2 = [p["text"] for m, p in call2.calls if m == "sendMessage"]
    assert any("Добавлен" in text for text in replies2), replies2

    # Канал, где человек не админ, подключать нельзя.
    class MemberLog(CallLog):
        def __call__(self, method, payload=None, timeout=40, files=None):
            if method == "getChatMember":
                self.calls.append((method, payload))
                self.files.append(files)
                return {"status": "member"}
            return super().__call__(method, payload, timeout=timeout, files=files)

    seen2 = []
    call3 = MemberLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 777, "type": "private"},
            "from": {"id": 1},
            "text": "пост",
            "forward_from_chat": {"id": -1006666666666, "type": "channel", "title": "Чужой"},
        }
    }, call3, ["-1001111111111"], owner_ids={1},
        on_channel_forward=lambda *args: seen2.append(args) or True)
    assert seen2 == []
    replies3 = [p["text"] for m, p in call3.calls if m == "sendMessage"]
    assert any("Не могу подключить" in text for text in replies3), replies3
    print("OK: пост уходит во все каналы, новый канал добавляется пересылкой")


def test_personal_channel_routing():
    base = ["-1009999999999"]          # общий канал админа
    personal = ["-1005555555555"]      # личный канал подключённого пользователя
    admin_extra = ["-1007777777777"]   # дополнительный канал админа

    def extras(user_id):
        if str(user_id) == "2":
            return personal
        if str(user_id) == "1":
            return admin_extra
        return []

    data = _sample(images=[], description="Ок")

    # Подключённый пользователь: товар уходит ТОЛЬКО в его канал.
    call = CallLog()
    with mock.patch.object(ka_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 2},
                "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call, base, owner_ids={1, 2},
            extra_channels_provider=extras, admin_id=1)
    posted_ids = [str(p.get("chat_id")) for m, p in call.calls
                  if m in ("sendMessage", "sendMediaGroup")
                  and str(p.get("chat_id")) in (base[0], personal[0], admin_extra[0])]
    assert posted_ids == [personal[0]], posted_ids
    assert base[0] not in posted_ids, "товар пользователя не должен падать админу"
    replies = [p["text"] for m, p in call.calls
               if m == "sendMessage" and p.get("chat_id") == 777]
    final = [t for t in replies if "Опубликовано" in t][-1]
    assert "t.me/c/5555555555/" in final, final
    assert "t.me/c/9999999999" not in final, "общий канал пользователю не показываем"

    # Владелец: общий канал + его дополнительный.
    call2 = CallLog()
    with mock.patch.object(ka_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call2, base, owner_ids={1, 2},
            extra_channels_provider=extras, admin_id=1)
    replies2 = [p["text"] for m, p in call2.calls
                if m == "sendMessage" and p.get("chat_id") == 777]
    final2 = [t for t in replies2 if "Опубликовано" in t][-1]
    assert "t.me/c/7777777777/" in final2 and "t.me/c/9999999999/" in final2

    # Пользователь без своего канала: никуда не публикуем и объясняем, что делать.
    call3 = CallLog()
    with mock.patch.object(ka_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 3},
                "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call3, base, owner_ids={1, 2, 3},
            extra_channels_provider=extras, admin_id=1)
    channel_posts = [p for m, p in call3.calls
                     if m in ("sendMessage", "sendMediaGroup")
                     and str(p.get("chat_id")) in (base[0], personal[0], admin_extra[0])]
    assert channel_posts == [], channel_posts
    replies3 = [p["text"] for m, p in call3.calls
                if m == "sendMessage" and p.get("chat_id") == 777]
    assert any("подключи свой канал" in t.lower() for t in replies3), replies3

    # Vinted подключённого пользователя — в его канал, не в общий Vinted-канал.
    call4 = CallLog()
    with mock.patch.object(ka_bot.vinted_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 2},
                "text": "https://www.vinted.de/items/12345",
            }
        }, call4, base, owner_ids={1, 2},
            extra_channels_provider=extras, admin_id=1,
            vinted_channel_id="-1004437766990")
    vinted_posts = [str(p.get("chat_id")) for m, p in call4.calls
                    if m in ("sendMessage", "sendMediaGroup")
                    and str(p.get("chat_id", "")).startswith("-100")]
    assert vinted_posts == [personal[0]], vinted_posts
    assert "-1004437766990" not in vinted_posts
    print("OK: товар пользователя идёт только в его канал (KA и Vinted)")


if __name__ == "__main__":
    test_parse_html()
    test_extract_link()
    test_parse_url_errors()
    test_short_description_in_caption_as_quote()
    test_long_description_quote_after_photos()
    test_broken_photos_fall_back_to_text()
    test_split_text()
    test_handle_update_flow()
    test_multiple_channels_and_forward_callback()
    test_personal_channel_routing()
    print("Все тесты бота Kleinanzeigen прошли")
