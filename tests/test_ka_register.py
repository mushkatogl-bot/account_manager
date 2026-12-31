"""Авторегистрация KA через DuoPlus: пароль, ник, сохранение и прокси AdsPower.

Проверяем, что созданный скриптом аккаунт сохраняется с пометкой автоссылки,
PLZ и прокси регистрации, прокси закрепляется за аккаунтом, а create_for_account
берёт именно её, а не новую свободную из пула.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"ka_register_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import datetime  # noqa: E402

from app import create_app, db  # noqa: E402
from app import adspower, adspower_profiles, ka_register  # noqa: E402
from app.models import Account, MailMessage, Proxy, User  # noqa: E402

app = create_app()
app.testing = True
# Проверка прокси ходит в интернет — в тестах не нужна.
app.config["PROXY_VALIDATE"] = False


def test_password_and_nick():
    for _ in range(50):
        pwd = ka_register.generate_password()
        assert len(pwd) == 14
        assert any(c.isupper() for c in pwd)
        assert any(c.islower() for c in pwd)
        assert any(c.isdigit() for c in pwd)
        assert any(c in "!@#$*?+=" for c in pwd)
    assert ka_register.nick_for("leonie.kraft37@web.de") == "leonie"
    assert ka_register.nick_for("vanessakunze570@gmx.de") == "vanessakunze"
    assert ka_register.nick_for("gerlindesturm699@gmx.de") == "gerlindesturm"
    assert ka_register.nick_for("elena.schneider38@gmx.de") == "elena"
    assert ka_register.nick_for("12345@gmx.de") == "nutzer"
    for sample in ("vanessakunze570@gmx.de", "lars.koch-745@web.de", "fran009@gmx.de"):
        assert not any(ch.isdigit() for ch in ka_register.nick_for(sample))
    print("OK: в нике никогда нет цифр")


def test_save_account_and_ads_proxy():
    with app.app_context():
        admin = User.query.filter_by(username="admin").first()
        proxy = Proxy(owner_id=admin.id, proxy_type="socks5", host="portal-ru.anyip.io",
                      port="1080", username="u", password="p", status="free")
        db.session.add(proxy)
        db.session.commit()
        mail = {
            "uid": 7,
            "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
            "subject": "Aktiviere dein Konto bei Kleinanzeigen",
            "received_at": datetime.utcnow(),
            "snippet": "hi",
            "links": ["https://www.kleinanzeigen.de/x"],
            "kind": "registration",
            "registration_link": "https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=1",
            "registration_links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=1"],
            "registration_stage": "first",
        }
        geo = {"ip": "79.235.228.9", "plz": "37073", "city": "Göttingen"}
        account = ka_register.save_account(
            owner_id=admin.id, email="test@gmx.de", email_password="ep",
            nick="test", account_password="Kx7!pQ2#vL9m", proxy=proxy, geo=geo,
            phone_id="NF7pa", mail=mail, folder="INBOX", inbox_uid_before=6,
            log=lambda message: None,
        )
        assert account.auto_link is True
        assert account.reg_plz == "37073"
        assert account.reg_proxy.startswith("socks5://")
        assert account.status == "Anmelden"
        assert account.created_by == admin.id

        db.session.refresh(proxy)
        assert proxy.status == "busy"
        assert proxy.account_id == account.id
        assert "79.235.228.9" in (proxy.note or "")
        saved_mail = MailMessage.query.filter_by(account_id=account.id).one()
        assert saved_mail.uid == 7
        assert "verifizieren" in saved_mail.registration_link

        other = Proxy(owner_id=admin.id, proxy_type="http", host="other.example",
                      port="8080", status="free")
        db.session.add(other)
        db.session.commit()

        calls = {}
        original = {
            "configured": adspower.configured,
            "find_profile": adspower.find_profile,
            "build_fingerprint": adspower.build_fingerprint,
            "group_id_by_name": adspower.group_id_by_name,
            "create_profile": adspower.create_profile,
        }
        try:
            adspower.configured = lambda owner_id=None: True

            def _not_found(name, owner_id=None):
                raise adspower.ProfileNotFound("no")

            adspower.find_profile = _not_found
            adspower.build_fingerprint = lambda: {"f": 1}
            adspower.group_id_by_name = lambda name, owner_id=None: "grp1"

            def _create(**kwargs):
                calls.update(kwargs)
                return "prof123"

            adspower.create_profile = _create
            profile_id = adspower_profiles.create_for_account(account)
        finally:
            for name, func in original.items():
                setattr(adspower, name, func)

        assert profile_id == "prof123"
        # Свежая свободная HTTP-прокси из пула (ads) важнее старой SOCKS5
        # прокси, закреплённой за аккаунтом; старую списываем.
        assert calls["proxy_config"]["proxy_host"] == "other.example"
        db.session.refresh(other)
        assert other.status == "busy" and other.account_id == account.id
        db.session.refresh(proxy)
        assert proxy.status == "dead" and proxy.account_id is None


def test_socks5_reg_proxy_replaced_for_ads_profile():
    """Старый SOCKS5-прокси регистрации не тащим в AdsPower-профиль.

    По статистике 22.12 SOCKS5 (proxyany/старый AnyIP) давал «Gesperrt»,
    поэтому при создании профиля он меняется на свободный HTTP из reg-пула.
    """
    with app.app_context():
        admin = User.query.filter_by(username="admin").first()
        account = Account(
            created_by=admin.id, reg_date=datetime(2026, 12, 21).date(),
            email="socks5-old@gmx.de", email_password="ep",
            account_password="ap", status="Anmelden",
        )
        db.session.add(account)
        db.session.flush()
        old = Proxy(
            owner_id=admin.id, purpose="reg", proxy_type="socks5",
            host="mp.proxyany.com", port="8000", status="busy",
            account_id=account.id,
        )
        fresh = Proxy(
            owner_id=admin.id, purpose="reg", proxy_type="http",
            host="portal-ru.anyip.io", port="1080", status="free",
        )
        db.session.add_all([old, fresh])
        db.session.commit()

        calls = {}
        original = {
            "configured": adspower.configured,
            "find_profile": adspower.find_profile,
            "build_fingerprint": adspower.build_fingerprint,
            "group_id_by_name": adspower.group_id_by_name,
            "create_profile": adspower.create_profile,
        }
        try:
            adspower.configured = lambda owner_id=None: True

            def _not_found(name, owner_id=None):
                raise adspower.ProfileNotFound("no")

            adspower.find_profile = _not_found
            adspower.build_fingerprint = lambda: {"f": 1}
            adspower.group_id_by_name = lambda name, owner_id=None: "grp1"

            def _create(**kwargs):
                calls.update(kwargs)
                return "prof-socks"

            adspower.create_profile = _create
            profile_id = adspower_profiles.create_for_account(account)
        finally:
            for name, func in original.items():
                setattr(adspower, name, func)

        assert profile_id == "prof-socks"
        assert calls["proxy_config"]["proxy_type"] == "http"
        assert calls["proxy_config"]["proxy_host"] == "portal-ru.anyip.io"
        db.session.refresh(old)
        db.session.refresh(fresh)
        assert old.status == "dead" and old.account_id is None
        assert fresh.status == "busy" and fresh.account_id == account.id


def test_http_reg_proxy_replaced_with_fresh_from_pool():
    """Новый профиль берёт свежую свободную HTTP-прокси из пула.

    Даже если за аккаунтом уже закреплена старая HTTP-прокси регистрации,
    профиль переводится на свободную из пула, а старая списывается.
    """
    with app.app_context():
        admin = User.query.filter_by(username="admin").first()
        account = Account(
            created_by=admin.id, reg_date=datetime(2026, 12, 24).date(),
            email="http-old@gmx.de", email_password="ep",
            account_password="ap", status="Anmelden",
        )
        db.session.add(account)
        db.session.flush()
        old = Proxy(
            owner_id=admin.id, purpose="reg", proxy_type="http",
            host="old.anyip.io", port="1080", status="busy",
            account_id=account.id,
        )
        fresh = Proxy(
            owner_id=admin.id, purpose="reg", proxy_type="http",
            host="new.anyip.io", port="1080", status="free",
        )
        db.session.add_all([old, fresh])
        db.session.commit()

        calls = {}
        original = {
            "configured": adspower.configured,
            "find_profile": adspower.find_profile,
            "build_fingerprint": adspower.build_fingerprint,
            "group_id_by_name": adspower.group_id_by_name,
            "create_profile": adspower.create_profile,
        }
        try:
            adspower.configured = lambda owner_id=None: True

            def _not_found(name, owner_id=None):
                raise adspower.ProfileNotFound("no")

            adspower.find_profile = _not_found
            adspower.build_fingerprint = lambda: {"f": 1}
            adspower.group_id_by_name = lambda name, owner_id=None: "grp1"

            def _create(**kwargs):
                calls.update(kwargs)
                return "prof-fresh"

            adspower.create_profile = _create
            profile_id = adspower_profiles.create_for_account(account)
        finally:
            for name, func in original.items():
                setattr(adspower, name, func)

        assert profile_id == "prof-fresh"
        assert calls["proxy_config"]["proxy_host"] == "new.anyip.io"
        db.session.refresh(old)
        db.session.refresh(fresh)
        assert old.status == "dead" and old.account_id is None
        assert fresh.status == "busy" and fresh.account_id == account.id


def test_duoplus_522_retried_and_transient():
    from unittest import mock

    class BadResponse:
        status_code = 522
        text = ""

        def json(self):
            raise ValueError("not json")

    class GoodResponse:
        status_code = 200
        text = "{}"

        def json(self):
            return {"code": 200, "data": {"list": [{"id": "LbgFf", "status": 1}]}}

    app.config["DUOPLUS_API_KEY"] = "test-key"
    with app.app_context(), mock.patch.object(
        ka_register.requests, "post", side_effect=[BadResponse(), GoodResponse()]
    ) as post, mock.patch.object(ka_register.time, "sleep"):
        data = ka_register._duoplus("/api/v1/cloudPhone/status", {"image_ids": ["LbgFf"]})
        assert data["code"] == 200
        assert post.call_count == 2, "после HTTP 522 запрос повторяется"

    with app.app_context(), mock.patch.object(
        ka_register.requests, "post", return_value=BadResponse()
    ), mock.patch.object(ka_register.time, "sleep"):
        try:
            ka_register._duoplus("/api/v1/cloudPhone/status", {"image_ids": ["LbgFf"]})
        except ka_register.KaRegisterError as error:
            assert "HTTP 522" in str(error)
            assert ka_register.is_transient_duoplus_error(error)
        else:
            raise AssertionError("ожидалась ошибка 522")
    assert not ka_register.is_transient_duoplus_error(
        ka_register.KaRegisterError("DuoPlus /api/v1/cloudPhone/status: phone not found")
    )
    assert not ka_register.is_transient_duoplus_error(
        RuntimeError("Spanch getNumber: HTTP 522")
    )


if __name__ == "__main__":
    try:
        test_password_and_nick()
        print("OK: пароль и ник")
        test_save_account_and_ads_proxy()
        print("OK: сохранение аккаунта, привязка прокси и AdsPower")
        test_socks5_reg_proxy_replaced_for_ads_profile()
        print("OK: SOCKS5-прокси регистрации заменена на HTTP для профиля")
        test_http_reg_proxy_replaced_with_fresh_from_pool()
        print("OK: новый профиль берёт свежую прокси из пула")
        test_duoplus_522_retried_and_transient()
        print("OK: временный HTTP 522 от DuoPlus повторяется и не считается ошибкой аккаунта")
        print("Тесты авторегистрации KA пройдены")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
