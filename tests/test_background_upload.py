"""Тест загрузки фонов карточек через бота (команда /bg).

Проверяет wire-часть (скачивание файла по getFile) и запись на диск: имя
берётся из справочника, а не из того, что пришло с картинкой, битый файл не
перезаписывает хороший, и после сохранения карточки перерисовываются.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Своя база: иначе второй запуск теста упирается в данные предыдущего.
DB_PATH = os.path.join(tempfile.gettempdir(), f"bg_upload_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from PIL import Image  # noqa: E402

from app import create_app, db  # noqa: E402
from app import shopbot, shopcard  # noqa: E402
from app.models import Account, ShopSetting, User  # noqa: E402

OWNER = "123456789"
app = create_app()
app.testing = True
app.config["TELEGRAM_BOT_TOKEN"] = "1:test"
app.config["TELEGRAM_OWNER_ID"] = OWNER

REQ = []
SEQ = [900]


class Resp:
    def __init__(self, payload, status=200, content=b""):
        self._payload = payload
        self.status_code = status
        self.content = content

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def fake_post(url, timeout=None, json=None, data=None, files=None, **kw):
    method = url.rsplit("/", 1)[-1]
    REQ.append({"method": method, "json": json, "data": data})
    SEQ[0] += 1
    if method == "getChatMember":
        return _resp({"ok": True, "result": {"status": "member"}})
    if method == "getFile":
        return _resp({"ok": True, "result": {"file_path": f"photos/{SEQ[0]}.jpg"}})
    return _resp({"ok": True, "result": {"message_id": SEQ[0], "photo": [{"file_id": "f", "file_size": 10}]}})


def _resp(payload):
    return type("R", (), {"json": lambda self: payload})()


def fake_get(url, timeout=None, **kw):
    return Resp({}, status=200, content=BG_JPEG)


def photo_message(file_id="img_1", caption=""):
    return {"message": {"chat": {"id": int(OWNER)}, "from": {"id": int(OWNER)},
                        "photo": [{"file_id": file_id, "file_size": 5000}], "caption": caption}}


def document_message(file_id="doc_1", name="art.jpg"):
    return {"message": {"chat": {"id": int(OWNER)}, "from": {"id": OWNER},
                        "document": {"file_id": file_id, "file_name": name, "file_size": 5000}}}


# картинка-фон как на арте: 1080x432
BG = Image.new("RGB", (1080, 432), (255, 255, 255))
buf = io.BytesIO()
BG.save(buf, format="JPEG", quality=90)
BG_JPEG = buf.getvalue()

with app.app_context():
    uid = User.query.filter_by(username="admin").one().id
    db.session.add(ShopSetting(user_id=uid, enabled=True))
    db.session.add(Account(created_by=uid, reg_date=date(2026, 12, 1), email="a@x.test",
                           email_password="p", account_password="p", nick="artem",
                           status="TOP online", is_top=True, sold_price=25,
                           cookies_text="ck", for_sale=True))
    db.session.commit()

    tmp = tempfile.mkdtemp(prefix="shop_bg_test_")
    original_dir = shopcard.BACKGROUNDS_DIR
    shopcard.BACKGROUNDS_DIR = tmp
    shopcard._background_cache.clear()

    def sent():
        for entry in reversed(REQ):
            if entry["method"] == "sendMessage":
                return entry["json"]["text"]
        return ""

    try:
        with mock.patch.object(shopbot.requests, "post", fake_post), \
             mock.patch.object(shopbot.requests, "get", fake_get):

            # ---------- 1. /bg без аргумента — список и статус ----------
            REQ.clear()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": int(OWNER)},
                                               "text": "/bg"}})
            text = sent()
            for key in shopcard.BACKGROUND_FILES:
                assert key in text, (key, text[:200])
            assert "нет файла" in text
            print("OK: /bg показывает какие фоны есть и каких нет")

            # ---------- 2. /bg top_sehr ждёт картинку ----------
            REQ.clear()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": int(OWNER)},
                                               "text": "/bg top_sehr"}})
            assert shopbot.PENDING_BG.get(int(OWNER)) == "top_sehr"
            assert "Пришли картинку" in sent()
            print("OK: /bg top_sehr переводит бота в режим ожидания картинки")

            # ---------- 3. фото сохраняется под каноническим именем ----------
            REQ.clear()
            shopbot.handle_update(photo_message())
            path = shopcard.background_path("top_sehr")
            assert os.path.exists(path), path
            assert "сохранён" in sent(), sent()
            assert shopbot.PENDING_BG.get(int(OWNER)) is None
            with Image.open(path) as saved:
                assert saved.size == (1080, 432)
            print("OK: фон сохранён в app/static/shop_bg/top_sehr.jpg")

            # ---------- 4. документ тоже принимается ----------
            REQ.clear()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": OWNER},
                                               "text": "/bg plain"}})
            shopbot.handle_update(document_message(name="whatever.jpg"))
            assert os.path.exists(shopcard.background_path("plain"))
            # имя из сообщения не использовалось: файл лежит как plain.jpg
            assert not os.path.exists(os.path.join(tmp, "whatever.jpg"))
            print("OK: картинку файлом тоже принимаем, имя задаёт бот")

            # ---------- 5. посторонний фон не запишет ----------
            REQ.clear()
            shopbot.PENDING_BG[424242] = "top_besonders"
            shopbot.handle_update({"message": {"chat": {"id": 424242}, "from": {"id": 424242},
                                               "photo": [{"file_id": "x", "file_size": 10}]}})
            assert not os.path.exists(shopcard.background_path("top_besonders"))
            print("OK: чужое фото фон не перезаписывает")

            # ---------- 6. битый файл не портит хороший ----------
            good = open(shopcard.background_path("plain"), "rb").read()
            REQ.clear()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": OWNER},
                                               "text": "/bg plain"}})
            broken = "не картинка".encode("utf-8")
            with mock.patch.object(shopbot.requests, "get", lambda *a, **k: Resp({}, 200, broken)):
                shopbot.handle_update(photo_message())
            assert open(shopcard.background_path("plain"), "rb").read() == good, "битый файл перезаписал хороший"
            assert "Не вышло" in sent(), sent()
            print("OK: битые данные отклонены, старый фон цел")

            # ---------- 7. новое поколение ломает кэш карточек ----------
            before = shopcard.background_generation()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": OWNER},
                                               "text": "/bg top_base"}})
            shopbot.handle_update(photo_message())
            assert shopcard.background_generation() > before
            print("OK: после сохранения фона поколение выросло")

            # ---------- 8. карточка использует новый фон ----------
            acc = Account.query.filter_by(email="a@x.test").one()
            data = shopcard.data_from_account(acc)
            png = shopcard.render_card(data)
            assert len(png) > 1000
            assert data.background == "top_base"
            print(f"OK: карточка рендерится на загруженном фоне ({len(png)//1024} KB)")

            # ---------- 8b. широкий арт не обрезается по краям ----------
            wide = Image.new("RGB", (1500, 540), (255, 255, 255))
            wide_buf = io.BytesIO()
            wide.save(wide_buf, format="PNG")
            shopcard.save_background("plain", wide_buf.getvalue())
            data = shopcard.CardData(name="art***", since="01.12.2026",
                                     price="$25", background="plain")
            with Image.open(io.BytesIO(shopcard.render_card(data))) as card:
                assert card.size == (1500, 540), card.size
            print("OK: широкий фон остаётся 1500x540, без кропа краёв")

            # ---------- 9. /bg с неизвестным ключом ----------
            REQ.clear()
            shopbot.handle_update({"message": {"chat": {"id": int(OWNER)}, "from": {"id": OWNER},
                                               "text": "/bg ../../etc/passwd"}})
            assert "Неизвестный фон" in sent(), sent()
            assert int(OWNER) not in shopbot.PENDING_BG
            print("OK: произвольный/опасный ключ отклонён")

        # ---------- 10. save_background не пишет за пределы папки ----------
        for evil in ("../evil.jpg", "/tmp/evil.jpg", "sub/dir/evil.jpg"):
            try:
                shopcard.save_background(evil, BG_JPEG)
                raise AssertionError(f"принял опасный ключ: {evil}")
            except ValueError:
                pass
        print("OK: ключ вне справочника фонов отвергается до записи")

        # ---------- 11. слишком большой файл ----------
        try:
            shopcard.save_background("plain", b"0" * (shopcard.MAX_IMAGE_BYTES + 1))
            raise AssertionError("принял файл сверх лимита")
        except ValueError as error:
            assert "МБ" in str(error)
        print("OK: файл больше лимита отклонён")
    finally:
        shopcard.BACKGROUNDS_DIR = original_dir
        shutil.rmtree(tmp, ignore_errors=True)

print("\nPASS: /bg принимает фоны от владельца и сохраняет их безопасно")
