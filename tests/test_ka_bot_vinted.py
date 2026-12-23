"""Бот @KL_toVaro4ka_bot: ссылки Vinted идут только в свой канал."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from app import ka_bot, vinted_parser  # noqa: E402

VINTED_HTML = """
<html><head>
<script type="application/ld+json">
{"@type":"Product","name":"316L Cuffs","description":"No Piercing\\nNo drill\\nNew",
 "image":"https://images1.vinted.net/t/05_a/f800/x.webp?s=111",
 "brand":{"@type":"Brand","name":"Nike"},
 "offers":{"@type":"Offer","url":"https://www.vinted.de/items/1-cuffs",
           "priceCurrency":"EUR","price":13,"itemCondition":"UsedCondition"},
 "category":"Damen Ohrringe","color":"Gold","@context":"https://schema.org"}
</script>
</head><body>
<img src="https://images1.vinted.net/t/05_a/70x100/x.webp?s=222">
<img src="https://images1.vinted.net/t/06_b/f800/y.webp?s=333">
<div class="details-list__item" data-testid="item-attributes-status">
  <span>Zustand</span></div><div><span>Sehr gut</span></div>
<div data-testid="item-attributes-brand"><span>Marke</span></div><div><span>Nike</span></div>
<div data-testid="item-attributes-size"><span>Größe</span></div><div><span>M</span></div>
<div data-testid="item-attributes-uploaded"><span>Hochgeladen</span></div><div><span>8 Min.</span></div>
</body></html>
"""


class CallLog:
    def __init__(self):
        self.calls = []

    def __call__(self, method, payload=None, timeout=40, files=None):
        self.calls.append((method, payload or {}))
        if method == "sendMediaGroup":
            return [{"message_id": 11}]
        return {"message_id": 10}


def _sample(**extra):
    data = {
        "platform": "vinted", "title": "Cuffs", "price": "13,00 €",
        "description": "No drill", "images": [], "date": "Hochgeladen 8 Min.",
        "seller_id": "", "source_email": "", "brand": "Nike", "size": "M",
        "condition": "Sehr gut", "url": "https://www.vinted.de/items/1",
    }
    data.update(extra)
    return data


def test_extract_link():
    text = "смотри https://www.vinted.de/items/11293014420-316l-cuffs?x=1 ок"
    assert vinted_parser.extract_link(text) == \
        "https://www.vinted.de/items/11293014420-316l-cuffs?x=1"
    assert vinted_parser.extract_link("просто текст") is None
    assert vinted_parser.extract_link(
        "https://www.kleinanzeigen.de/s-anzeige/x/123-1-2") is None
    print("OK: ссылка Vinted находится, чужие ссылки не цепляются")


def test_parse_html():
    data = vinted_parser.parse_listing_html(VINTED_HTML, url="https://www.vinted.de/items/1")
    assert data["platform"] == "vinted"
    assert data["title"] == "316L Cuffs", data["title"]
    assert data["price"] == "13,00 €", data["price"]
    assert data["description"] == "No Piercing\nNo drill\nNew", data["description"]
    assert data["brand"] == "Nike"
    assert data["size"] == "M"
    assert data["condition"] == "Sehr gut"
    assert data["date"] == "Hochgeladen 8 Min."
    assert len(data["images"]) == 2, data["images"]
    assert all("/f800/" in url for url in data["images"]), data["images"]
    print("OK: из HTML Vinted достаются название, цена, описание, фото и характеристики")


def test_caption_has_details():
    caption = ka_bot.build_caption(_sample())
    assert "Cuffs" in caption and "13,00 €" in caption
    assert "Marke: Nike" in caption and "Größe: M" in caption
    assert "Zustand: Sehr gut" in caption
    print("OK: подпись показывает бренд, размер и состояние")


def test_vinted_goes_only_to_vinted_channel():
    call = CallLog()
    with mock.patch.object(vinted_parser, "parse_url", return_value=_sample()) as parse:
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "https://www.vinted.de/items/11293014420-cuffs",
            }
        }, call, "-1007777777777", owner_ids={1},
            vinted_channel_id="-1004437766990")
    parse.assert_called_once()
    channels = [str(p.get("chat_id")) for m, p in call.calls if m == "sendMessage"]
    assert "-1004437766990" in channels, channels
    assert "-1007777777777" not in channels, channels
    replies = [p["text"] for m, p in call.calls if m == "sendMessage" and p.get("chat_id") == 777]
    assert any("Vinted" in t for t in replies)
    assert any("t.me/c/4437766990/" in t for t in replies)
    print("OK: ссылка Vinted уходит только в канал Vinted, не в канал Kleinanzeigen")


def test_ka_link_does_not_go_to_vinted_channel():
    call = CallLog()
    data = _sample(platform="kleinanzeigen", brand="", size="", condition="")
    with mock.patch.object(ka_bot.ka_parser, "parse_url", return_value=data):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "https://www.kleinanzeigen.de/s-anzeige/x/1234567890-1-2",
            }
        }, call, "-1007777777777", owner_ids={1},
            vinted_channel_id="-1004437766990")
    channels = [str(p.get("chat_id")) for m, p in call.calls if m == "sendMessage"]
    assert "-1007777777777" in channels, channels
    assert "-1004437766990" not in channels, channels
    print("OK: ссылка Kleinanzeigen не попадает в канал Vinted")


def test_vinted_channel_not_configured():
    call = CallLog()
    with mock.patch.object(vinted_parser, "parse_url", return_value=_sample()) as parse:
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 1},
                "text": "https://www.vinted.de/items/11293014420-cuffs",
            }
        }, call, "-1007777777777", owner_ids={1}, vinted_channel_id="")
    parse.assert_not_called()
    replies = [p["text"] for m, p in call.calls if m == "sendMessage"]
    assert any("не настроен" in t for t in replies), replies
    print("OK: без настроенного канала бот честно говорит об этом")


def test_non_admin_vinted_goes_to_own_channel():
    personal = ["-1005555555555"]

    def extras(user_id):
        return personal if str(user_id) == "2" else []

    call = CallLog()
    with mock.patch.object(vinted_parser, "parse_url", return_value=_sample()):
        ka_bot.handle_update({
            "message": {
                "chat": {"id": 888, "type": "private"},
                "from": {"id": 2},
                "text": "https://www.vinted.de/items/11293014420-cuffs",
            }
        }, call, "-1007777777777", owner_ids={1, 2}, admin_id=1,
            vinted_channel_id="-1004437766990",
            extra_channels_provider=extras)
    channels = [str(p.get("chat_id")) for m, p in call.calls
                if m in ("sendMessage", "sendMediaGroup")
                and str(p.get("chat_id", "")).startswith("-100")]
    assert channels == [personal[0]], channels
    assert "-1004437766990" not in channels, "чужой товар не должен падать в Vinted-канал"
    replies = [p["text"] for m, p in call.calls
               if m == "sendMessage" and p.get("chat_id") == 888]
    final = [t for t in replies if "Опубликовано" in t][-1]
    assert "t.me/c/5555555555/" in final, final

    # Без своего канала ничего не публикуем и объясняем, как подключить.
    call2 = CallLog()
    ka_bot.handle_update({
        "message": {
            "chat": {"id": 888, "type": "private"},
            "from": {"id": 2},
            "text": "https://www.vinted.de/items/11293014420-cuffs",
        }
    }, call2, "-1007777777777", owner_ids={1, 2}, admin_id=1,
        vinted_channel_id="-1004437766990",
        extra_channels_provider=lambda user_id: [])
    posts = [p for m, p in call2.calls
             if m in ("sendMessage", "sendMediaGroup")
             and str(p.get("chat_id", "")).startswith("-100")]
    assert posts == [], posts
    replies2 = [p["text"] for m, p in call2.calls
                if m == "sendMessage" and p.get("chat_id") == 888]
    assert any("подключи свой канал" in t.lower() for t in replies2), replies2
    print("OK: Vinted пользователя идёт только в его канал, без канала — объясняем")


if __name__ == "__main__":
    test_extract_link()
    test_parse_html()
    test_caption_has_details()
    test_vinted_goes_only_to_vinted_channel()
    test_ka_link_does_not_go_to_vinted_channel()
    test_vinted_channel_not_configured()
    test_non_admin_vinted_goes_to_own_channel()
    print("Все тесты Vinted-бота прошли")
