"""Автоотправка через облачный телефон, пул регистрации, вторая ссылка, AdsPower.

Проверяем:
* галка «Добавить через облачный телефон» в массовом добавлении (только админ);
* отдельный пул прокси для регистрации (purpose='reg') и его изоляцию от пула Ads;
* вторую ссылку регистрации в модалке (админ), подсветку 24 ч и HTML-переход
  с задержкой для стартовой вкладки AdsPower;
* запись результата авторегистрации в существующий аккаунт (без дубля).
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"ka_auto_features_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from datetime import datetime, timedelta  # noqa: E402
from urllib.parse import quote  # noqa: E402

from werkzeug.security import generate_password_hash  # noqa: E402

from app import create_app, db, adspower, adspower_profiles, ka_bot, ka_register, proxies, second_link  # noqa: E402
from app.models import Account, ActivationPhoneProxy, Log, MailMessage, Proxy, User  # noqa: E402

app = create_app()
app.testing = True
app.config["PUBLIC_BASE_URL"] = "https://example.test"
app.config["ADS_LINK_DELAY_SECONDS"] = 60


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _user(name, role="user"):
    user = User(
        username=name, password_hash=generate_password_hash("pass"),
        role=role, ads_enabled=True, paypal_enabled=False,
        must_change_password=False,
    )
    db.session.add(user)
    db.session.commit()
    return user.id


with app.app_context():
    ADMIN_ID = _user("auto_admin", "admin")
    USER_ID = _user("auto_user", "user")


def test_bulk_auto_send_only_admin():
    client = app.test_client()
    _login(client, ADMIN_ID)
    # В авторежиме дата и пароль не обязательны: воркер проставит их сам
    resp = client.post("/account/add-bulk", data={
        "accounts_text": "auto.one@gmx.de:mailpass1\nauto.two@gmx.de:mailpass2\n",
        "status": "online", "current_tab": "pending", "auto_send": "on",
    })
    assert resp.status_code == 302
    with app.app_context():
        rows = Account.query.filter(Account.email.in_(["auto.one@gmx.de", "auto.two@gmx.de"])).all()
        assert len(rows) == 2 and all(a.auto_send for a in rows)
        assert all(a.created_by == ADMIN_ID for a in rows)
        assert all(a.status == "Anmelden" for a in rows), [a.status for a in rows]
        assert all(a.reg_date == datetime.utcnow().date() for a in rows)
        assert all(a.account_password == "" for a in rows)
        print("OK: админ — галка «через облачный телефон» ставит в очередь без даты и пароля (Anmelden)")

    # Админ может сразу добавить пачку другому владельцу (tkach) — аккаунты
    # создаются у него и ссылки уходят через облачный телефон.
    with app.app_context():
        OWNER_ID = _user("bulk_tkach", "user")
    resp = client.post("/account/add-bulk", data={
        "accounts_text": "auto.tkach1@gmx.de:mailpass4\nauto.tkach2@gmx.de:mailpass5\n",
        "status": "online", "current_tab": "pending", "auto_send": "on",
        "owner_id": str(OWNER_ID),
    })
    assert resp.status_code == 302
    with app.app_context():
        rows = Account.query.filter(
            Account.email.in_(["auto.tkach1@gmx.de", "auto.tkach2@gmx.de"])
        ).all()
        assert len(rows) == 2 and all(a.auto_send for a in rows)
        assert all(a.created_by == OWNER_ID for a in rows), [a.created_by for a in rows]
        assert all(a.status == "Anmelden" for a in rows)
        print("OK: админ выбирает владельца пачки — аккаунты создаются у tkach и идут в очередь")
        tkach_id = OWNER_ID

    client2 = app.test_client()
    _login(client2, USER_ID)
    resp = client2.post("/account/add-bulk", data={
        "reg_date": "2026-12-21", "account_password": "SharedPass1!",
        "accounts_text": "auto.user@gmx.de:mailpass3\n",
        "status": "online", "current_tab": "pending", "auto_send": "on",
        "owner_id": str(tkach_id),
    })
    assert resp.status_code == 302
    with app.app_context():
        acc = Account.query.filter_by(email="auto.user@gmx.de").one()
        assert acc.auto_send is False
        assert acc.created_by == USER_ID, "обычный пользователь не может назначить другого владельца"
        print("OK: обычному пользователю галка недоступна, чужого владельца он не назначит (auto_send не ставится)")

    # В модалке массового добавления галка и выбор владельца есть у админа и скрыты у пользователя
    html_admin = client.get("/?tab=pending").data.decode("utf-8", "replace")
    html_user = client2.get("/?tab=pending").data.decode("utf-8", "replace")
    assert 'name="auto_send"' in html_admin
    assert 'name="auto_send"' not in html_user
    assert 'name="owner_id"' in html_admin and "bulk_tkach" in html_admin
    assert 'name="owner_id"' not in html_user
    print("OK: чекбокс auto_send и выбор владельца в модалке видны только админу")


def test_registration_proxy_pool_isolated():
    with app.app_context():
        added, skipped, bad = proxies.import_text(
            "socks5://user_0047,type_residential:secret@reg.example:1080\n",
            ADMIN_ID, purpose="reg",
        )
        assert added == 1 and not skipped and not bad
        proxies.import_text(
            "http://user:pass@ads.example:8080\n", ADMIN_ID, purpose="ads",
        )
        assert proxies.free_count(ADMIN_ID, purpose="ads") == 1
        assert proxies.free_count(ADMIN_ID, purpose="reg") == 1
        assert proxies.stats(ADMIN_ID).get("free") == 1
        assert proxies.stats(ADMIN_ID, purpose="reg").get("free") == 1
        reg = Proxy.query.filter_by(owner_id=ADMIN_ID, purpose="reg").one()

        # take_free для AdsPower не берёт прокси из пула регистрации
        account = Account(reg_date=datetime.utcnow().date(), email="pool.check@gmx.de",
                          email_password="p", account_password="a", created_by=ADMIN_ID)
        db.session.add(account); db.session.commit()
        Proxy.query.filter_by(owner_id=ADMIN_ID, purpose="ads").update({"status": "dead"})
        db.session.commit()
        app.config["PROXY_VALIDATE"] = False
        assert proxies.take_free(account, owner_id=ADMIN_ID) is None
        db.session.refresh(reg)
        assert reg.status == "free"
        print("OK: пул регистрации изолирован от пула AdsPower")

    client = app.test_client()
    _login(client, USER_ID)
    assert client.get("/proxies/registration").status_code == 403
    _login(client, ADMIN_ID)
    resp = client.get("/proxies/registration")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8", "replace")
    assert "Прокси для регистрации" in html and "reg.example" in html
    assert "ads.example" not in html
    ads_html = client.get("/proxies").data.decode("utf-8", "replace")
    assert "ads.example" in ads_html and "reg.example" not in ads_html
    print("OK: /proxies/registration — только админ, пулы не смешиваются")

    # Массовое удаление на странице регистрации не трогает пул AdsPower
    resp = client.post("/proxies/delete", json={"all": 1, "purpose": "reg"})
    assert resp.status_code == 200 and resp.get_json()["removed"] == 1
    with app.app_context():
        assert Proxy.query.filter_by(owner_id=ADMIN_ID, purpose="reg").count() == 0
        assert Proxy.query.filter_by(owner_id=ADMIN_ID, purpose="ads").count() == 1
        print("OK: удаление пула регистрации не затрагивает Ads-пул")


def _make_account_with_reminder(email, owner_id=ADMIN_ID):
    with app.app_context():
        account = Account(
            reg_date=datetime.utcnow().date(), email=email, email_password="mp",
            account_password="Kx7!pQ2#vL9m", nick="nick", status="online",
            created_by=owner_id,
        )
        db.session.add(account); db.session.flush()
        reminder = MailMessage(
            account_id=account.id, uid=50, sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
            subject="Schließe deine Registrierung ab", kind="registration",
            registration_stage="reminder",
            registration_link="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=test-2",
            registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=test-2"]',
            received_at=datetime.utcnow() - timedelta(hours=1),
            is_notified=True,
        )
        db.session.add(reminder); db.session.commit()
        return account.id


def test_second_link_admin_highlight_modal_and_delay_page():
    account_id = _make_account_with_reminder("second.link@gmx.de")

    admin_client = app.test_client(); _login(admin_client, ADMIN_ID)
    html = admin_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert "am-second-link-row" in html and "2-я ссылка" in html
    assert "data-second-link-seconds=" in html
    assert 'class="am-second-link-copy"' in html and "data-copy-url=" in html
    assert "copySecondLinkFromRow" in html
    data = admin_client.get(f"/account/{account_id}/json").get_json()
    assert data["second_link"].endswith("uuid=test-2")
    assert 46 * 3600 < data["second_link_left_seconds"] <= 48 * 3600
    assert data["second_link_active"] is True
    print("OK: админ видит вторую ссылку в модалке и подсветку с таймером 48 ч")

    user_client = app.test_client(); _login(user_client, USER_ID)
    user_html = user_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert "⏰ 2-я ссылка" not in user_html and "data-second-link-seconds=" not in user_html
    assert 'class="am-second-link-copy"' not in user_html and "data-copy-url=" not in user_html
    print("OK: обычный пользователь вторую ссылку не видит")

    # Профиль AdsPower создан 5 минут назад — подсветка/таймер уже погашены,
    # но кнопка второй ссылки ещё 10 минут видна на главном экране.
    with app.app_context():
        acc = db.session.get(Account, account_id)
        acc.adspower_profile_id = "k1kprofile"
        acc.adspower_created_at = datetime.utcnow() - timedelta(minutes=5)
        db.session.commit()
    logged_html = admin_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert "data-second-link-seconds=" not in logged_html
    assert 'class="am-second-link-copy"' in logged_html and "data-copy-url=" in logged_html
    # Через 10 минут после входа ссылка пропадает с главного экрана.
    with app.app_context():
        acc = db.session.get(Account, account_id)
        acc.adspower_created_at = datetime.utcnow() - timedelta(minutes=11)
        db.session.commit()
    old_html = admin_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert 'class="am-second-link-copy"' not in old_html and "data-copy-url=" not in old_html
    with app.app_context():
        acc = db.session.get(Account, account_id)
        acc.adspower_profile_id = None
        acc.adspower_created_at = None
        acc.cookies_text = '[{"name": "x", "value": "1"}]'
        db.session.commit()
    cookies_html = admin_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert "data-second-link-seconds=" not in cookies_html
    with app.app_context():
        acc = db.session.get(Account, account_id)
        acc.cookies_text = None
        db.session.commit()
    print("OK: после входа вторая ссылка видна 10 минут и пропадает с главной")

    with app.app_context():
        token = second_link.make_token(account_id)
        tab = second_link.startup_tab_url(account_id)
        assert tab == f"https://example.test/go/second-link/{token}"
    resp = admin_client.get(f"/go/second-link/{token}")
    assert resp.status_code == 200
    page = resp.data.decode("utf-8", "replace")
    assert "uuid=test-2" in page and "http-equiv=\"refresh\" content=\"60;" in page
    assert admin_client.get("/go/second-link/broken-token").status_code == 404
    print("OK: страница-задержка для стартовой вкладки AdsPower работает")

    # Вторая ссылка передаётся стартовой вкладкой при создании профиля AdsPower
    calls = {}
    original = {name: getattr(adspower, name) for name in
                ("configured", "find_profile", "build_fingerprint", "group_id_by_name", "create_profile")}
    try:
        with app.app_context():
            account = db.session.get(Account, account_id)
            account.proxy_record  # noqa: B018
            acc_proxy = Proxy.query.filter_by(owner_id=ADMIN_ID, purpose="ads").first()
            acc_proxy.status = "busy"; acc_proxy.account_id = account.id
            account.adspower_profile_id = None
            db.session.commit()
            adspower.configured = lambda owner_id=None: True
            adspower.find_profile = lambda name, owner_id=None: (_ for _ in ()).throw(adspower.ProfileNotFound("no"))
            adspower.build_fingerprint = lambda: {"f": 1}
            adspower.group_id_by_name = lambda name, owner_id=None: "grp1"
            adspower.create_profile = lambda **kw: (calls.update(kw), "prof-2")[1]
            adspower_profiles.create_for_account(account)
    finally:
        for name, func in original.items():
            setattr(adspower, name, func)
    assert calls.get("tabs") == ["https://www.kleinanzeigen.de/"], calls.get("tabs")
    print("OK: профиль AdsPower открывает только главную Kleinanzeigen (без второй ссылки)")

    # adspower.create_profile кладёт tabs в payload (openfb_urls)
    captured = {}
    original_request = adspower._request
    try:
        def fake_request(method, path, *, params=None, payload=None, owner_id=None, attempts=3):
            captured.update(payload or {})
            return {"profile_id": "p-new"}
        adspower._request = fake_request
        with app.app_context():
            adspower.create_profile(
                name="x@gmx.de", proxy_config={"proxy_host": "h", "proxy_port": "1",
                "proxy_type": "http", "proxy_soft": "other"},
                username="x@gmx.de", password="p", fingerprint={"a": 1}, tabs=["https://t.example/x"],
            )
    finally:
        adspower._request = original_request
    assert captured.get("tabs") == ["https://t.example/x"]
    print("OK: adspower.create_profile передаёт tabs в API")


def test_first_link_shown_in_admin_modal():
    """Админ видит в карточке и первую ссылку регистрации, рядом со второй."""
    with app.app_context():
        account = Account(
            reg_date=datetime.utcnow().date(), email="first.link@gmx.de",
            email_password="mp", account_password="Kx7!pQ2#vL9m", nick="nick",
            status="online", created_by=ADMIN_ID,
        )
        db.session.add(account); db.session.flush()
        db.session.add_all([
            MailMessage(
                account_id=account.id, uid=60,
                sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
                subject="Aktiviere dein Konto bei Kleinanzeigen",
                kind="registration", registration_stage="first",
                registration_link="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=first-1",
                registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=first-1"]',
                received_at=datetime.utcnow() - timedelta(hours=2), is_notified=True,
            ),
            MailMessage(
                account_id=account.id, uid=61,
                sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
                subject="Schließe deine Registrierung ab",
                kind="registration", registration_stage="reminder",
                registration_link="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=second-1",
                registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=second-1"]',
                received_at=datetime.utcnow() - timedelta(hours=1), is_notified=True,
            ),
        ])
        db.session.commit()
        account_id = account.id

    admin_client = app.test_client(); _login(admin_client, ADMIN_ID)
    html = admin_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert 'id="e_first_link"' in html and "Первая ссылка на регистрацию" in html
    assert "copyFirstLink()" in html
    data = admin_client.get(f"/account/{account_id}/json").get_json()
    assert data["first_link"].endswith("uuid=first-1"), data.get("first_link")
    assert data["first_link_at"], data.get("first_link_at")
    assert data["second_link"].endswith("uuid=second-1")
    print("OK: админ видит первую ссылку рядом со второй в карточке аккаунта")

    user_client = app.test_client(); _login(user_client, USER_ID)
    user_data = user_client.get(f"/account/{account_id}/json").get_json()
    assert "first_link" not in user_data and "second_link" not in user_data
    user_html = user_client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert 'id="e_first_link"' not in user_html
    print("OK: обычному пользователю первая ссылка в карточке недоступна")


def test_links_visible_for_tkach_and_max_only():
    """Ссылки регистрации (обе) видны админу, tkach и MAX; остальным — нет."""
    viewers = {}
    with app.app_context():
        # Имена важны для проверки доступа — создаём пользователей с точными именами
        for username in ("tkach", "MAX", "plain_user"):
            user = User.query.filter_by(username=username).first()
            if user is None:
                user = User(
                    username=username, password_hash=generate_password_hash("pass"),
                    role="user", ads_enabled=False, paypal_enabled=False,
                    must_change_password=False,
                )
                db.session.add(user)
                db.session.flush()
            account = Account(
                reg_date=datetime.utcnow().date(), email=f"links.{username.lower()}@gmx.de",
                email_password="mp", account_password="Kx7!pQ2#vL9m", nick="nick",
                status="online", created_by=user.id,
            )
            db.session.add(account)
            db.session.flush()
            db.session.add_all([
                MailMessage(
                    account_id=account.id, uid=70,
                    sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
                    subject="Aktiviere dein Konto bei Kleinanzeigen",
                    kind="registration", registration_stage="first",
                    registration_link="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=fl-first",
                    registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=fl-first"]',
                    received_at=datetime.utcnow() - timedelta(hours=2), is_notified=True,
                ),
                MailMessage(
                    account_id=account.id, uid=71,
                    sender="Kleinanzeigen <noreply@kleinanzeigen.de>",
                    subject="Schließe deine Registrierung ab",
                    kind="registration", registration_stage="reminder",
                    registration_link="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=fl-second",
                    registration_links='["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=fl-second"]',
                    received_at=datetime.utcnow() - timedelta(hours=1), is_notified=True,
                ),
            ])
            viewers[username] = (user.id, account.id)
        db.session.commit()

    for username in ("tkach", "MAX"):
        uid, account_id = viewers[username]
        client = app.test_client()
        _login(client, uid)
        html = client.get("/?tab=pending").data.decode("utf-8", "replace")
        assert 'id="e_first_link"' in html and 'id="e_second_link"' in html
        assert "data-second-link-seconds=" in html and "⏰ 2-я ссылка" in html
        data = client.get(f"/account/{account_id}/json").get_json()
        assert data["first_link"].endswith("uuid=fl-first"), data.get("first_link")
        assert data["first_link_at"], data.get("first_link_at")
        assert data["second_link"].endswith("uuid=fl-second"), data.get("second_link")
        assert data["second_link_active"] is True
        print(f"OK: {username} видит обе ссылки и подсветку второй ссылки")

    uid, account_id = viewers["plain_user"]
    client = app.test_client()
    _login(client, uid)
    html = client.get("/?tab=pending").data.decode("utf-8", "replace")
    assert 'id="e_first_link"' not in html and 'id="e_second_link"' not in html
    assert "data-second-link-seconds=" not in html and "⏰ 2-я ссылка" not in html
    data = client.get(f"/account/{account_id}/json").get_json()
    assert "first_link" not in data and "second_link" not in data
    print("OK: остальным пользователям обе ссылки по-прежнему не видны")


def test_register_existing_account_updates_same_row():
    old_link_at = datetime(2025, 12, 25, 11, 51)
    with app.app_context():
        acc = Account(reg_date=datetime(2025, 12, 25).date(), reg_time="11:51",
                      email="existing.reg@gmx.de",
                      email_password="mailpass", account_password="SharedOld1!",
                      nick=None, status="online", created_by=ADMIN_ID, comment="заметка",
                      auto_link=True, auto_link_at=old_link_at)
        db.session.add(acc); db.session.commit()
        acc_id = acc.id
        reg_proxy = Proxy(owner_id=ADMIN_ID, proxy_type="http", host="reg2.example",
                          port="1080", username="u", password="p", purpose="reg", status="free")
        db.session.add(reg_proxy); db.session.commit()
        proxy_id = reg_proxy.id

    fake_geo = {"ip": "1.2.3.4", "plz": "12345", "city": "Berlin", "region": "", "isp": ""}
    mail = {
        "uid": 2, "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
        "subject": "Aktiviere dein Konto bei Kleinanzeigen", "received_at": datetime.utcnow(),
        "snippet": "ok", "links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=1"],
        "kind": "registration",
        "registration_link": "https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=1",
        "registration_links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=1"],
        "registration_stage": "first",
    }
    originals = {
        "ensure_phone_on": ka_register.ensure_phone_on,
        "mailbox_max_uid": ka_register.mailbox_max_uid,
        "_pick_registration_proxy": ka_register._pick_registration_proxy,
        "switch_phone_proxy": ka_register.switch_phone_proxy,
        "register_in_app": ka_register.register_in_app,
        "wait_registration_email": ka_register.wait_registration_email,
    }
    try:
        with app.app_context():
            reg_proxy = db.session.get(Proxy, proxy_id)
            ka_register.ensure_phone_on = lambda phone_id, log=None: 0.0
            ka_register.mailbox_max_uid = lambda email, password: 1
            ka_register._pick_registration_proxy = lambda owner_id, purpose, tried, log: (reg_proxy, fake_geo)
            ka_register.switch_phone_proxy = lambda phone_id, proxy, log=None: ("1.2.3.4", "dp-rec")
            ka_register.register_in_app = lambda phone_id, email, nick, pwd, log=None: True
            ka_register.wait_registration_email = lambda email, password, uid, timeout=0, log=None: (mail, "INBOX")

            result = ka_register.register_existing_account(acc_id, owner_id=ADMIN_ID, phone_id="NF7pa")
            assert result["status"] == "created"
            account = db.session.get(Account, acc_id)
            assert Account.query.filter_by(email="existing.reg@gmx.de").count() == 1
            assert account.nick == "existing"
            assert account.reg_date == datetime.utcnow().date(), account.reg_date
            assert account.auto_link_at > old_link_at, "дата ссылки обновлена на сегодня"
            assert account.status == "Anmelden"
            assert account.auto_link is True and account.reg_plz == "12345"
            assert account.auto_send is False and account.auto_send_error is None
            assert account.account_password != "SharedOld1!"
            assert "заметка" in (account.comment or "") and "Ссылка создана автоматически" in account.comment
            proxy = db.session.get(Proxy, proxy_id)
            assert proxy.status == "busy" and proxy.account_id == acc_id
            assert MailMessage.query.filter_by(account_id=acc_id, uid=2).count() == 1
            print("OK: авторегистрация обновляет существующий аккаунт и закрепляет прокси")
    finally:
        for name, func in originals.items():
            setattr(ka_register, name, func)


def test_static_phone_proxy_sends_auto_send_links_without_switching():
    """Ссылки уходят через постоянный прокси телефона, без смены прокси и пула."""
    with app.app_context():
        static = ActivationPhoneProxy(
            phone_id="STATIC_LINK_TEST", proxy_type="http",
            host="94.176.142.74", port="50100",
            username="tyKqTG1i", password="VGsuIvtgYf",
            duoplus_proxy_id="dp-static",
        )
        acc = Account(
            reg_date=datetime(2020, 1, 1).date(), email="static.link@gmx.de",
            email_password="mailpass", account_password="OldPass1!",
            nick=None, status="online", created_by=ADMIN_ID,
        )
        db.session.add_all([static, acc])
        db.session.commit()
        static_id, acc_id = static.id, acc.id

    fake_geo = {"ip": "94.176.142.74", "plz": "60313", "city": "Frankfurt am Main",
                "region": "Hesse", "isp": "NTT"}
    mail = {
        "uid": 31, "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
        "subject": "Aktiviere dein Konto bei Kleinanzeigen",
        "received_at": datetime.utcnow(), "snippet": "ok",
        "links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=static"],
        "kind": "registration",
        "registration_link": "https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=static",
        "registration_links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=static"],
        "registration_stage": "first",
    }
    calls = {"register": 0, "static": 0, "switch": 0, "reserve": 0, "phone_on": 0}
    originals = {
        "ensure_phone_on": ka_register.ensure_phone_on,
        "mailbox_max_uid": ka_register.mailbox_max_uid,
        "ensure_static_phone_proxy": ka_register.ensure_static_phone_proxy,
        "_static_proxy_geo": ka_register._static_proxy_geo,
        "_reserve_registration_proxy": ka_register._reserve_registration_proxy,
        "switch_phone_proxy": ka_register.switch_phone_proxy,
        "register_in_app": ka_register.register_in_app,
        "wait_registration_email": ka_register.wait_registration_email,
    }
    try:
        with app.app_context():
            static = db.session.get(ActivationPhoneProxy, static_id)

            def fake_phone_on(phone_id, log=None):
                calls["phone_on"] += 1
                return 0.0

            def fake_ensure(phone_id, log=None):
                calls["static"] += 1
                return static

            def fake_reserve(*args, **kwargs):
                calls["reserve"] += 1
                raise AssertionError("пул регистрации не должен использоваться")

            def fake_switch(*args, **kwargs):
                calls["switch"] += 1
                raise AssertionError("прокси телефона не должен переключаться")

            def fake_register(phone_id, email, nick, pwd, log=None):
                calls["register"] += 1
                if calls["register"] == 1:
                    raise ka_register.KaRegisterError("первая попытка не удалась")
                return True

            ka_register.ensure_phone_on = fake_phone_on
            ka_register.mailbox_max_uid = lambda email, password: 1
            ka_register.ensure_static_phone_proxy = fake_ensure
            ka_register._static_proxy_geo = lambda row, log=None: dict(fake_geo)
            ka_register._reserve_registration_proxy = fake_reserve
            ka_register.switch_phone_proxy = fake_switch
            ka_register.register_in_app = fake_register
            ka_register.wait_registration_email = (
                lambda email, password, uid, timeout=0, log=None: (mail, "INBOX")
            )

            result = ka_register.register_existing_account(
                acc_id, owner_id=ADMIN_ID, phone_id="STATIC_LINK_TEST"
            )
            assert result["status"] == "created", result
            assert result["static_proxy"] is True, result
            assert result["proxy"] == "http://tyKqTG1i:VGsuIvtgYf@94.176.142.74:50100", result
            assert calls == {
                "register": 2, "static": 1, "switch": 0, "reserve": 0, "phone_on": 1
            }, calls
            account = db.session.get(Account, acc_id)
            assert account.auto_link is True and account.reg_plz == "60313"
            assert "94.176.142.74:50100" in (account.reg_proxy or "")
            proxy = db.session.get(Proxy, result["proxy_id"])
            assert proxy is not None
            assert proxy.host == "94.176.142.74" and proxy.port == "50100"
            assert proxy.username == "tyKqTG1i" and proxy.password == "VGsuIvtgYf"
            assert proxy.purpose == "reg" and proxy.status == "busy"
            assert proxy.account_id == acc_id
            assert Account.query.filter_by(email="static.link@gmx.de").count() == 1
            print("OK: ссылка отправлена через статичный прокси телефона, без смены прокси и пула")
    finally:
        for name, func in originals.items():
            setattr(ka_register, name, func)
        with app.app_context():
            ActivationPhoneProxy.query.filter_by(phone_id="STATIC_LINK_TEST").delete()
            db.session.commit()


def test_admin_queues_existing_accounts_of_other_owner():
    """Админ может отправить ссылки для аккаунтов другого владельца (tkach)."""
    with app.app_context():
        owner_id = _user("tkach_like", "user")
        waiting = Account(
            reg_date=datetime.utcnow().date(), email="tkach.waiting@gmx.de",
            email_password="mailpass", account_password="", nick="tkachnick",
            status="Anmelden", created_by=owner_id,
        )
        linked = Account(
            reg_date=datetime.utcnow().date(), email="tkach.linked@gmx.de",
            email_password="mailpass", account_password="ap", status="Anmelden",
            created_by=owner_id, auto_link=True, auto_link_at=datetime(2025, 12, 25, 11, 51),
        )
        sold = Account(
            reg_date=datetime.utcnow().date(), email="tkach.sold@gmx.de",
            email_password="mailpass", account_password="ap", status="online",
            created_by=owner_id, sold=True, sold_price=10,
        )
        db.session.add_all([waiting, linked, sold])
        db.session.commit()
        waiting_id, linked_id, sold_id = waiting.id, linked.id, sold.id

    user_client = app.test_client()
    _login(user_client, USER_ID)
    resp = user_client.post("/accounts/bulk/auto-send", json={"ids": [waiting_id]})
    assert resp.status_code == 403, resp.status_code
    html_user = user_client.get("/?tab=pending&user_filter=all").data.decode("utf-8", "replace")
    assert 'onclick="bulkAutoSend()"' not in html_user
    print("OK: обычному пользователю кнопка и маршрут отправки ссылок недоступны")

    admin_client = app.test_client()
    _login(admin_client, ADMIN_ID)
    html_admin = admin_client.get("/?tab=pending&user_filter=all").data.decode("utf-8", "replace")
    assert 'onclick="bulkAutoSend()"' in html_admin and "Отправить ссылки" in html_admin

    resp = admin_client.post(
        "/accounts/bulk/auto-send",
        json={"ids": [waiting_id, linked_id, sold_id]},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] and data["done"] == 2 and data["skipped"] == 1, data
    with app.app_context():
        acc = db.session.get(Account, waiting_id)
        assert acc.auto_send is True and acc.auto_send_error is None
        assert acc.created_by == owner_id, "владелец аккаунта не должен меняться"
        # Аккаунт со старой ссылкой (auto_link=True) тоже можно отправить заново.
        assert db.session.get(Account, linked_id).auto_send is True
        assert db.session.get(Account, linked_id).auto_link_at == datetime(2025, 12, 25, 11, 51)
        assert db.session.get(Account, sold_id).auto_send is False
        log = Log.query.filter_by(
            action="ka_auto_send_queued", target="tkach.waiting@gmx.de"
        ).first()
        assert log is not None and "tkach_like" in (log.details or "")
        resend_log = Log.query.filter_by(
            action="ka_auto_send_queued", target="tkach.linked@gmx.de"
        ).first()
        assert resend_log is not None and "повторно" in (resend_log.details or "")
    print("OK: админ ставит чужие аккаунты в очередь (и повторно со старой ссылкой), владелец сохраняется")

    resp = admin_client.post("/accounts/bulk/auto-send", json={"ids": [waiting_id]})
    data = resp.get_json()
    assert data["skipped"] == 1 and data["done"] == 0, data
    print("OK: повторно уже стоящий в очереди аккаунт пропускается")


def test_registration_prefers_own_socks5_before_admin_http():
    """Для MAX его свободные ads-socks5 берутся раньше общего HTTP админа."""
    with app.app_context():
        owner_id = _user("max_pool_owner", "user")
        own_socks = Proxy(
            owner_id=owner_id, proxy_type="socks5", host="max-socks.example",
            port="1080", username="u", password="p", purpose="ads",
            status="free", note="",
        )
        admin_http = Proxy(
            owner_id=ADMIN_ID, proxy_type="http", host="admin-http.example",
            port="1080", username="u", password="p", purpose="reg",
            status="free", note="exit 9.9.9.9",
        )
        db.session.add_all([own_socks, admin_http])
        db.session.commit()
        own_id = own_socks.id
        original = ka_register.check_proxy_for_registration

        def fake_check(proxy):
            return {"ip": "1.1.1.1", "plz": "10115", "city": "Berlin",
                    "region": "", "isp": ""}, ""

        ka_register.check_proxy_for_registration = fake_check
        try:
            picked, geo = ka_register._pick_registration_proxy(
                owner_id, "reg", set(), lambda *_: None
            )
            assert picked is not None and picked.id == own_id, picked
            assert picked.owner_id == owner_id and picked.proxy_type == "socks5"
            assert ka_register.has_free_registration_proxy(owner_id, "reg") is True
        finally:
            ka_register.check_proxy_for_registration = original
        Proxy.query.filter(Proxy.host.in_(["max-socks.example", "admin-http.example"])).delete(
            synchronize_session=False
        )
        db.session.commit()
    print("OK: MAX — свои socks5-прокси раньше общего HTTP пула админа")


def test_registration_proxy_from_shared_pools():
    """Регистрация чужого аккаунта берёт прокси из общего пула админа,
    а если там пусто — из обычного пула владельца (те же AnyIP)."""
    with app.app_context():
        owner_id = _user("tkach_pool", "user")
        acc = Account(
            reg_date=datetime.utcnow().date(), email="tkach.pool@gmx.de",
            email_password="mailpass", account_password="", nick=None,
            status="Anmelden", created_by=owner_id,
        )
        db.session.add(acc)
        admin_reg = Proxy(
            owner_id=ADMIN_ID, proxy_type="http", host="admin-reg.example",
            port="1080", username="u1", password="p1", purpose="reg",
            status="free", note="exit 7.7.7.7",
        )
        db.session.add_all([acc, admin_reg])
        db.session.commit()
        acc_id, admin_reg_id = acc.id, admin_reg.id

    fake_geo = {"ip": "7.7.7.7", "plz": "10115", "city": "Berlin",
                "region": "", "isp": ""}
    mail = {
        "uid": 21, "sender": "Kleinanzeigen <noreply@kleinanzeigen.de>",
        "subject": "Aktiviere dein Konto bei Kleinanzeigen",
        "received_at": datetime.utcnow(), "snippet": "ok",
        "links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=pool"],
        "kind": "registration",
        "registration_link": "https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=pool",
        "registration_links": ["https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=pool"],
        "registration_stage": "first",
    }
    originals = {
        "ensure_phone_on": ka_register.ensure_phone_on,
        "mailbox_max_uid": ka_register.mailbox_max_uid,
        "check_proxy_for_registration": ka_register.check_proxy_for_registration,
        "switch_phone_proxy": ka_register.switch_phone_proxy,
        "register_in_app": ka_register.register_in_app,
        "wait_registration_email": ka_register.wait_registration_email,
    }
    try:
        with app.app_context():
            ka_register.ensure_phone_on = lambda phone_id, log=None: 0.0
            ka_register.mailbox_max_uid = lambda email, password: 20
            ka_register.check_proxy_for_registration = lambda proxy: (
                dict(fake_geo, ip=("8.8.8.8" if getattr(proxy, "host", "") == "tkach-ads.example" else "7.7.7.7")),
                "",
            )
            ka_register.switch_phone_proxy = lambda phone_id, proxy, log=None: ("7.7.7.7", "dp-pool")
            ka_register.register_in_app = lambda phone_id, email, nick, pwd, log=None: True
            ka_register.wait_registration_email = lambda email, password, uid, timeout=0, log=None: (mail, "INBOX")

            result = ka_register.register_existing_account(
                acc_id, owner_id=owner_id, phone_id="NF7pa"
            )
            assert result["status"] == "created", result
            assert result["proxy_id"] == admin_reg_id, result
            account = db.session.get(Account, acc_id)
            assert account.created_by == owner_id
            assert "admin-reg.example" in (account.reg_proxy or "")
            borrowed = db.session.get(Proxy, admin_reg_id)
            assert borrowed.status == "busy" and borrowed.account_id == acc_id
            assert borrowed.owner_id == ADMIN_ID
            print("OK: чужой аккаунт регистрируется через свободную прокси общего пула админа")

            # В общих пулах регистрации свободных нет — берём ads-прокси владельца
            second = Account(
                reg_date=datetime.utcnow().date(), email="tkach.pool2@gmx.de",
                email_password="mailpass", account_password="", status="Anmelden",
                created_by=owner_id,
            )
            owner_ads = Proxy(
                owner_id=owner_id, proxy_type="http", host="tkach-ads.example",
                port="8080", username="u2", password="p2", purpose="ads",
                status="free", note="exit 8.8.8.8",
            )
            db.session.add_all([second, owner_ads])
            db.session.commit()
            owner_ads_id, second_id = owner_ads.id, second.id

            picked, geo = ka_register._pick_registration_proxy(owner_id, "reg", set(), lambda *_: None)
            assert picked is not None and picked.id == owner_ads_id, picked
            assert picked.purpose == "ads" and picked.owner_id == owner_id
            assert geo["ip"] == "8.8.8.8", geo

            # Долив идёт в общий пул админа, а не в пул чужого владельца
            refill_owner = ka_register.registration_refill_owner(owner_id)
            assert refill_owner != owner_id
            refill_user = db.session.get(User, refill_owner)
            assert refill_user is not None and refill_user.role == "admin"
            assert ka_register.free_registration_proxy_count(owner_id, "reg", reg_only=True) == 0
            assert ka_register.free_registration_proxy_count(owner_id, "reg") >= 1
            print("OK: запасной вариант — обычный пул владельца; пополняется общий пул админа")
    finally:
        for name, func in originals.items():
            setattr(ka_register, name, func)


def test_second_link_uses_fresh_link_after_resend():
    """После повторной отправки ссылки старое напоминание не берётся."""
    with app.app_context():
        acc = Account(
            reg_date=datetime.utcnow().date(), email="resend.link@gmx.de",
            email_password="mp", account_password="ap", status="Anmelden",
            created_by=ADMIN_ID,
        )
        db.session.add(acc)
        db.session.flush()
        old_reminder = MailMessage(
            account_id=acc.id, uid=3, kind="registration",
            registration_stage="reminder",
            received_at=datetime.utcnow() - timedelta(days=4),
            subject="Schließe deine Registrierung bei Kleinanzeigen ab",
            registration_link="https://www.kleinanzeigen.de/old-expired",
        )
        fresh_first = MailMessage(
            account_id=acc.id, uid=4, kind="registration",
            registration_stage="first",
            received_at=datetime.utcnow(),
            subject="Aktiviere dein Konto bei Kleinanzeigen",
            registration_link="https://www.kleinanzeigen.de/fresh-link",
        )
        db.session.add_all([old_reminder, fresh_first])
        db.session.commit()
        acc_id = acc.id
    with app.app_context():
        link = second_link.second_link_for_account(acc_id)
        assert link == "https://www.kleinanzeigen.de/fresh-link", link
        assert second_link.startup_tab_url(acc_id) in (
            "https://www.kleinanzeigen.de/fresh-link",
            second_link.delay_url(acc_id),
        )
    print("OK: после переотправки ссылки активация берёт новую ссылку, а не просроченное напоминание")


def test_activation_queue_endpoint_skips_cookies_and_profile():
    """В очередь активации не берём аккаунты, где уже есть куки или профиль."""
    client = app.test_client()
    _login(client, ADMIN_ID)
    with app.app_context():
        cookie_acc = Account(
            reg_date=datetime.utcnow().date(), email="queue.cookies@gmx.de",
            email_password="mp", account_password="ap", status="online",
            created_by=ADMIN_ID, cookies_text='[{"name":"ka_session","value":"1"}]',
        )
        profile_acc = Account(
            reg_date=datetime.utcnow().date(), email="queue.profile@gmx.de",
            email_password="mp", account_password="ap", status="online",
            created_by=ADMIN_ID, adspower_profile_id="prof-queue",
        )
        clean_acc = Account(
            reg_date=datetime.utcnow().date(), email="queue.clean@gmx.de",
            email_password="mp", account_password="ap", status="online",
            created_by=ADMIN_ID,
        )
        db.session.add_all([cookie_acc, profile_acc, clean_acc])
        db.session.commit()
        cookie_id, profile_id, clean_id = cookie_acc.id, profile_acc.id, clean_acc.id

    resp = client.post("/accounts/bulk/activate", json={
        "ids": [cookie_id, profile_id, clean_id],
        "country": "DE", "prices": [0.94],
    })
    assert resp.status_code == 200
    data = resp.get_json()
    by_id = {row["id"]: row for row in data["results"]}
    for acc_id in (cookie_id, profile_id):
        assert by_id[acc_id]["skipped"] is True, by_id[acc_id]
        assert "куки" in by_id[acc_id]["note"] or "профиль" in by_id[acc_id]["note"]
    assert by_id[clean_id].get("skipped") is not True, by_id[clean_id]
    with app.app_context():
        assert db.session.get(Account, cookie_id).activation_state is None
        assert db.session.get(Account, profile_id).activation_state is None
    print("OK: аккаунты с куками или профилем не ставятся в очередь активации")


def test_anmelden_becomes_online_on_profile_or_cookies():
    with app.app_context():
        first = Account(reg_date=datetime.utcnow().date(), email="flow.profile@gmx.de",
                        email_password="mp", account_password="ap", status="Anmelden",
                        created_by=ADMIN_ID)
        second = Account(reg_date=datetime.utcnow().date(), email="flow.cookies@gmx.de",
                         email_password="mp", account_password="ap", status="Anmelden",
                         created_by=ADMIN_ID)
        third = Account(reg_date=datetime.utcnow().date(), email="flow.locked@gmx.de",
                        email_password="mp", account_password="ap", status="Gesperrt",
                        created_by=ADMIN_ID)
        db.session.add_all([first, second, third]); db.session.flush()
        proxy = Proxy(owner_id=ADMIN_ID, proxy_type="http", host="ads2.example", port="8080",
                      status="busy", account_id=first.id)
        db.session.add(proxy); db.session.commit()
        first_id, second_id, third_id = first.id, second.id, third.id

    # Профиль AdsPower создан → Anmelden становится online
    calls = {}
    original = {name: getattr(adspower, name) for name in
                ("configured", "find_profile", "build_fingerprint", "group_id_by_name", "create_profile")}
    try:
        with app.app_context():
            account = db.session.get(Account, first_id)
            adspower.configured = lambda owner_id=None: True
            adspower.find_profile = lambda name, owner_id=None: (_ for _ in ()).throw(adspower.ProfileNotFound("no"))
            adspower.build_fingerprint = lambda: {"f": 1}
            adspower.group_id_by_name = lambda name, owner_id=None: "grp1"
            adspower.create_profile = lambda **kw: (calls.update(kw), "prof-flow")[1]
            adspower_profiles.create_for_account(account)
            account = db.session.get(Account, first_id)
            assert account.status == "online"
            from app.models import StatusHistory
            hist = StatusHistory.query.filter_by(account_id=first_id, new_status="online").all()
            assert hist and hist[-1].old_status == "Anmelden"
    finally:
        for name, func in original.items():
            setattr(adspower, name, func)
    print("OK: создание профиля AdsPower переводит Anmelden → online")

    # Ручная вставка куки → Anmelden становится online; ручной статус не трогаем
    client = app.test_client(); _login(client, ADMIN_ID)
    resp = client.post(f"/account/{second_id}/cookies/save",
                       json={"cookies_text": '[{"name":"a","value":"b"}]'})
    assert resp.status_code == 200 and resp.get_json()["ok"]
    resp = client.post(f"/account/{third_id}/cookies/save",
                       json={"cookies_text": '[{"name":"a","value":"b"}]'})
    assert resp.status_code == 200 and resp.get_json()["ok"]
    with app.app_context():
        assert db.session.get(Account, second_id).status == "online"
        assert db.session.get(Account, third_id).status == "Gesperrt"
    print("OK: куки переводят Anmelden → online; ручной статус не перезаписывается")


def test_registration_prefers_reserved_proxies():
    """Прокси, отложенные под следующие регистрации, берутся первыми.

    Так можно повторить сессии, которые уже дали «online OK». Но в AdsPower
    такие прокси не выдаются: они только для новых регистраций.
    """
    with app.app_context():
        owner_id = _user("reuse_owner", "user")
        account = Account(
            reg_date=datetime.utcnow().date(), email="reuse.check@gmx.de",
            email_password="p", account_password="a", status="Anmelden",
            created_by=owner_id,
        )
        db.session.add(account)
        db.session.flush()

        used = Proxy(
            owner_id=ADMIN_ID, purpose="reg", proxy_type="http",
            host="ok.example", port="1080", username="ok-ok", password="p",
            status="busy", note="anyip DE exit 1.2.3.4",
        )
        normal = Proxy(
            owner_id=ADMIN_ID, purpose="reg", proxy_type="http",
            host="normal.example", port="1080", username="normal", password="p",
            status="free", note="anyip DE exit 5.6.7.8",
        )
        reserved = Proxy(
            owner_id=ADMIN_ID, purpose="reg", proxy_type="http",
            host="ok.example", port="1080", username="ok-ok", password="p",
            status="free", reg_priority=100,
            note="reuse online OK; anyip DE exit 1.2.3.4",
        )
        db.session.add_all([used, normal, reserved])
        db.session.commit()
        account_id = account.id
        normal_id, reserved_id = normal.id, reserved.id

    original = ka_register.check_proxy_for_registration

    def fake_check(proxy):
        ip = "1.2.3.4" if proxy.host == "ok.example" else "5.6.7.8"
        return {"ip": ip, "plz": "10115", "city": "Berlin",
                "region": "", "isp": ""}, ""

    ka_register.check_proxy_for_registration = fake_check
    try:
        with app.app_context():
            picked, geo = ka_register._pick_registration_proxy(
                owner_id, "reg", set(), lambda *_: None
            )
            assert picked is not None and picked.id == reserved_id, picked
            assert geo["ip"] == "1.2.3.4"

            app.config["PROXY_VALIDATE"] = False
            profile_proxy = proxies.take_free(
                db.session.get(Account, account_id), validate=False,
                owner_id=ADMIN_ID, purpose="reg", http_only=True,
            )
            assert profile_proxy is not None and profile_proxy.id == normal_id
    finally:
        ka_register.check_proxy_for_registration = original
    print("OK: отложенные прокси идут первыми в регистрацию (и не в AdsPower)")


def test_ka_bot_allowed_from_telegram_id():
    """Подключение к боту товарки: достаточно Telegram ID в карточке."""
    with app.app_context():
        user_id = _user("bot_partner", "user")
        user = db.session.get(User, user_id)
        assert user_id not in ka_bot._db_allowed_ids()
        user.telegram_id = "555000111"
        db.session.commit()
        assert 555000111 in ka_bot._db_allowed_ids()
        user.telegram_id = None
        db.session.commit()
        assert 555000111 not in ka_bot._db_allowed_ids()
    print("OK: пользователь подключается к боту указанием Telegram ID")


if __name__ == "__main__":
    try:
        test_bulk_auto_send_only_admin()
        test_registration_proxy_pool_isolated()
        test_second_link_admin_highlight_modal_and_delay_page()
        test_first_link_shown_in_admin_modal()
        test_links_visible_for_tkach_and_max_only()
        test_register_existing_account_updates_same_row()
        test_static_phone_proxy_sends_auto_send_links_without_switching()
        test_admin_queues_existing_accounts_of_other_owner()
        test_registration_prefers_own_socks5_before_admin_http()
        test_registration_proxy_from_shared_pools()
        test_registration_prefers_reserved_proxies()
        test_second_link_uses_fresh_link_after_resend()
        test_activation_queue_endpoint_skips_cookies_and_profile()
        test_anmelden_becomes_online_on_profile_or_cookies()
        test_ka_bot_allowed_from_telegram_id()
        print("Тесты автоотправки, пула регистрации и второй ссылки пройдены")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
