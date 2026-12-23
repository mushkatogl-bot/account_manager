"""Тесты чтения почты: разбор писем, классификация, опрос одного ящика."""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"mailbox_test_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import create_app, db, mailbox, mailpoll  # noqa: E402
from app.models import Account, MailMessage, User  # noqa: E402

app = create_app()
app.testing = True
app.config["MAIL_POLL_ENABLED"] = True
app.config["MAIL_POLL_TABS"] = "pending"
app.config["MAIL_POLL_EVERY_MINUTES"] = 10
app.config["MAIL_POLL_TEST_EMAIL"] = ""
# В тестах не ждём паузы между ящиками.
app.config["MAIL_CHECK_DELAY"] = 0

REGISTRATION_MAIL = b"""From: Kleinanzeigen <noreply@mail.kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?Qml0dGUgYmVzdMOkdGlnZW4gU2llIElocmUgRS1NYWlsLUFkcmVzc2U=?=
Date: Mon, 07 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Willkommen bei Kleinanzeigen!

Bitte bestaetigen Sie Ihre E-Mail-Adresse:
https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=abc123
"""

# Реальное письмо: ссылка есть только в HTML, вокруг — логотип, соцсети,
# помощь и условия. Забирать надо только verifizieren.
REGISTRATION_HTML = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?U2NobGllw59lIGRlaW5lIFJlZ2lzdHJpZXJ1bmcgYmVpIEtsZWluYW56ZWlnZW4gYWI=?=
Date: Tue, 08 Dec 2026 09:00:00 +0100
MIME-Version: 1.0
Content-Type: text/html; charset=utf-8

<html><body>
<a href="https://www.kleinanzeigen.de?utm_source=email&amp;utm_content=Logo">Logo</a>
<a href="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=0c75710f-1111&amp;targetExperience=ANDROID_APP&amp;utm_campaign=email-UserRegistration">Konto aktivieren</a>
<a href="https://www.kleinanzeigen.de/m-benutzer-verifizieren.html?uuid=0c75710f-1111&amp;utm_campaign=UserRegistrationReminder">Registrierung abschliessen</a>
<a href="https://www.kleinanzeigen.de/">Startseite</a>
<a href="https://www.facebook.com/Kleinanzeigen/">Facebook</a>
<a href="https://hilfe.kleinanzeigen.de/hc/de">Hilfe</a>
<a href="https://themen.kleinanzeigen.de/nutzungsbedingungen/">AGB</a>
<a href="https://www.kleinanzeigen.de/impressum.html">Impressum</a>
</body></html>
"""

# Отказ ТП: реальная формулировка из вкладки «ALL gesperrt».
REFUSAL_MAIL = b"""From: Support - Kleinanzeigen <service@kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?W0tsZWluYW56ZWlnZW5dIEJldHJlZmY6IFJlOiBTcGVycnVuZyBkZWluZXMgTnV0emVya29udG9z?=
Date: Wed, 09 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Hallo, vielen Dank fuer Ihre Nachricht. Die Anmeldung ueber Ihr Nutzerkonto
ist nicht mehr moeglich. Diese Entscheidung ist endgueltig und wir bitten Sie
daher Abstand von unserem Marktplatz zu nehmen.
"""

# Разблокировка: реальная формулировка.
UNLOCK_MAIL = b"""From: Support - Kleinanzeigen <service@kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?W0tsZWluYW56ZWlnZW5dIEJldHJlZmY6IFRlbGVmb25udW1tZXI=?=
Date: Thu, 10 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Hallo, vielen Dank fuer die Nennung deiner hinterlegten Telefonnummer. Somit
koennen wir dein Nutzerkonto verifizieren. Klicke bitte auf "Passwort
vergessen" und erstelle ein neues Passwort. Danach kannst du dich wieder wie
gewohnt in dein Nutzerkonto einloggen.
"""

SUPPORT_MAIL = b"""From: Support - Kleinanzeigen <service@kleinanzeigen.de>
To: test@example.com
Subject: =?UTF-8?B?W0tsZWluYW56ZWlnZW5dIEJldHJlZmY6IFJlOiBTcGVycnVuZyBkZWluZXMgTnV0emVya29udG9z?=
Date: Tue, 08 Dec 2026 12:30:00 +0100
Content-Type: text/plain; charset=utf-8

Guten Tag, wir haben Ihre Anfrage geprueft.
Ihr Konto wurde entsperrt.
"""

OTHER_MAIL = b"""From: Shop <news@example.com>
Subject: Weekend sale
Date: Wed, 09 Dec 2026 09:00:00 +0100
Content-Type: text/plain; charset=utf-8

Buy now!
"""

RECEIPT_MAIL = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
Subject: Wir haben deine Anfrage erhalten
Date: Sun, 13 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Hallo, gute Nachricht: Deine Anfrage (3608449) ist bei uns eingegangen und
wird bearbeitet.
"""

DELETION_MAIL = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
Subject: =?UTF-8?B?TMO2c2NodW5nIERlaW5lciBBbnplaWdlIGJlaSBLbGVpbmFuemVpZ2Vu?=
Date: Mon, 14 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Deine Anzeige wurde geloescht Hallo, deine Anzeige "Babybett Himmel Set"
(3559372032) wurde geloescht. Ausserdem: "Spielessen Set" (3559373939).
"""


def test_parse_registration():
    parsed = mailbox.parse_message(REGISTRATION_MAIL, 101)
    assert parsed["uid"] == 101
    assert "kleinanzeigen" in parsed["sender"].lower()
    assert "best" in parsed["subject"].lower()
    assert parsed["kind"] == "registration"
    assert "uuid=abc123" in parsed["registration_link"]
    assert parsed["received_at"].year == 2026
    print("OK: письмо регистрации распознано, ссылка вытащена")


def test_registration_links_from_html():
    """Ссылки берутся из HTML, мусор (логотип, соцсети, помощь) отброшен."""
    parsed = mailbox.parse_message(REGISTRATION_HTML, 111)
    assert parsed["kind"] == "registration", parsed["kind"]

    links = parsed["registration_links"]
    assert len(links) == 2, links
    assert all("m-benutzer-verifizieren.html" in url for url in links)
    assert links[0] != links[1]  # разные параметры — обе ссылки нужны

    joined = " ".join(links).lower()
    for noise in ("facebook", "hilfe.kleinanzeigen", "impressum", "nutzungsbedingungen"):
        assert noise not in joined, noise
    print("OK: из HTML достаются обе ссылки подтверждения, мусор отброшен")


def test_support_outcomes():
    refusal = mailbox.parse_message(REFUSAL_MAIL, 121)
    assert refusal["kind"] == "support", refusal["kind"]
    assert refusal["support_outcome"] == "all_gesperrt", refusal["support_outcome"]

    unlock = mailbox.parse_message(UNLOCK_MAIL, 122)
    assert unlock["kind"] == "support"
    assert unlock["support_outcome"] == "unlocked", unlock["support_outcome"]
    print("OK: отказ и разблокировка ТП распознаются по реальным формулировкам")


def test_ad_restored_is_unlocked():
    """«Deine Anzeige wurde wiederhergestellt» — это разблокировка.

    ТП восстанавливает объявление, а не аккаунт, поэтому старый список
    маркеров («konto wurde entsperrt») такое письмо не ловил.
    """
    restored = (
        "Hallo, vielen Dank für deine Nachricht. Wir haben deine Anzeige "
        "nochmals überprüft und haben entschieden, dass die Anzeige unseren "
        "Grundsätzen entspricht. Deine Anzeige wurde wiederhergestellt. Wir "
        "bitten dich um Entschuldigung für die Unannehmlichkeiten."
    )
    assert mailbox.support_outcome("Gartenbank wird entfernt", restored) == "unlocked"

    # То же в ASCII-написании (письмо могло прийти без умлаутов).
    ascii_restored = (
        "Wir haben entschieden, dass die Anzeige unseren Grundsaetzen "
        "entspricht. Deine Anzeige wurde wiederhergestellt."
    )
    assert mailbox.support_outcome("", ascii_restored) == "unlocked"

    # Отказ должен оставаться отказом, даже если рядом есть слово «Anzeige».
    refusal = (
        "Wir haben deine Anzeige geprüft. Die Entscheidung ist endgültig, "
        "eine Anzeige ist nicht mehr möglich."
    )
    assert mailbox.support_outcome("", refusal) == "all_gesperrt"

    # Извинение само по себе — не повод ставить разблокировку.
    sorry = (
        "Vielen Dank für Ihre Nachricht. Leider können wir Ihrem Wunsch "
        "nicht nachkommen. Wir bitten um Entschuldigung für die "
        "Unannehmlichkeiten."
    )
    assert mailbox.support_outcome("", sorry) == "", mailbox.support_outcome("", sorry)
    print("OK: восстановление объявления ставит разблокировку, отказ — нет")


def test_account_unrestricted_is_unlocked():
    """«Nutzerkonto wieder uneingeschränkt zur Verfügung» — это разблокировка."""
    body = (
        "Hallo, vielen Dank für deine Nachricht. Wir haben die Einschränkung "
        "erneut überprüft und können mitteilen, dass dir dein Nutzerkonto "
        "wieder uneingeschränkt zur Verfügung steht. Für die "
        "Unannehmlichkeiten bitten wir dich um Entschuldigung."
    )
    assert mailbox.support_outcome("Bitte um Prüfung", body) == "unlocked"

    # Без умлаутов — тоже.
    ascii_body = (
        "wir haben die Einschraenkung erneut ueberprueft und koennen "
        "mitteilen, dass dir dein Nutzerkonto wieder uneingeschraenkt zur "
        "Verfuegung steht."
    )
    assert mailbox.support_outcome("", ascii_body) == "unlocked"

    # Автоуведомление о блокировке — НЕ отказ: статус ставит mailpoll.
    blocked = b"""From: Kleinanzeigen <noreply@mail.kleinanzeigen.de>
Subject: Grundsatzverstoss - Sperrung deines Nutzerkontos bei Kleinanzeigen
Date: Fri, 11 Dec 2026 20:12:17 +0100
Content-Type: text/plain; charset=utf-8

Dein Kleinanzeigen-Konto wurde von uns gesperrt. Du kannst daher nicht mehr
auf unsere Plattform zugreifen.
"""
    parsed = mailbox.parse_message(blocked, 901)
    assert parsed["kind"] == "blocked", parsed["kind"]
    assert parsed["support_outcome"] == "", parsed["support_outcome"]
    print("OK: снятие блокировки распознаётся, автоуведомление не помечается отказом")


def test_support_not_confused_with_buyer_chat():
    buyer = b"""From: Kleinanzeigen <noreply@mail.kleinanzeigen.de>
Subject: =?UTF-8?B?TnV0emVyLUFuZnJhZ2UgenUgZGVpbmVyIEFuemVpZ2U=?=
Date: Fri, 11 Dec 2026 10:00:00 +0100
Content-Type: text/plain; charset=utf-8

Ein Interessent hat eine Anfrage zu deiner Anzeige.
"""
    parsed = mailbox.parse_message(buyer, 123)
    assert parsed["kind"] == "other", parsed["kind"]
    assert parsed["support_outcome"] == ""
    print("OK: переписка с покупателем не считается ответом ТП")


def test_parse_support_and_other():
    support = mailbox.parse_message(SUPPORT_MAIL, 102)
    assert support["kind"] == "support", support["kind"]

    other = mailbox.parse_message(OTHER_MAIL, 103)
    assert other["kind"] == "other"
    assert other["registration_link"] == ""
    print("OK: ответ ТП и постороннее письмо различаются")


def test_poll_one_saves_messages():
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id,
            reg_date=date(2026, 1, 1),
            email="poll@example.com",
            email_password="mail-pass",
            account_password="acc-pass",
            status="online",
        )
        db.session.add(account)
        db.session.commit()
        account_id = account.id

    fake = [
        mailbox.parse_message(REGISTRATION_MAIL, 201),
        mailbox.parse_message(SUPPORT_MAIL, 202),
    ]

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new", return_value=fake
    ) as fetch:
        account = db.session.get(Account, account_id)
        fresh = mailpoll.poll_one(account)
        assert len(fresh) == 2
        assert account.mail_uid_last == 202
        assert account.mail_checked_at is not None
        assert account.mail_error is None
        fetch.assert_called_once()

        # Повторный опрос: fetch_new вернёт те же UID — дублей быть не должно.
        again = mailpoll.poll_one(account)
        assert again == []
        assert MailMessage.query.filter_by(account_id=account_id).count() == 2
    print("OK: письма сохраняются, повторный опрос не создаёт дублей")


def test_auth_error_backoff():
    with app.app_context():
        account = Account.query.filter_by(email="poll@example.com").one()
        account_id = account.id
        account.mail_error_at = None
        account.mail_checked_at = None
        # Письма из предыдущего теста могли сменить статус — возвращаем.
        account.status = "online"
        db.session.commit()

    with app.app_context(), mock.patch.object(
        mailbox, "fetch_new", side_effect=mailbox.MailAuthError("Неверный пароль почты")
    ):
        account = db.session.get(Account, account_id)
        try:
            mailpoll.poll_one(account)
        except mailbox.MailAuthError:
            pass
        else:
            raise AssertionError("ожидали ошибку входа")
        assert "Неверный пароль" in (account.mail_error or "")
        assert account.mail_error_at is not None

        # После ошибки ящик не попадает в опрос, пока не истечёт пауза.
        assert account not in mailpoll.poll_accounts()

        account.mail_error_at = datetime.utcnow() - timedelta(hours=10)
        account.mail_checked_at = datetime.utcnow() - timedelta(hours=10)
        db.session.commit()
        assert account in mailpoll.poll_accounts()
    print("OK: неверный пароль ставит паузу и не долбит сервер")


def test_only_pending_tab_and_test_email():
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        # «В работе» — при MAIL_POLL_TABS=pending не опрашивается.
        working = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="working@example.com", email_password="p",
            account_password="a", status="TOP online",
        )
        # «Ожидание» — должна.
        pending = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="pending@example.com", email_password="p",
            account_password="a", status="online",
        )
        db.session.add_all([working, pending])
        db.session.commit()

        ready = [a.email for a in mailpoll.poll_accounts()]
        assert "pending@example.com" in ready
        assert "working@example.com" not in ready

        # Со вкладкой «В работе» — опрашивается и она (блокировки видны).
        app.config["MAIL_POLL_TABS"] = "pending,working,sold"
        try:
            ready = [a.email for a in mailpoll.poll_accounts()]
            assert "pending@example.com" in ready
            assert "working@example.com" in ready, ready
        finally:
            app.config["MAIL_POLL_TABS"] = "pending"

        # Тестовый режим: только один адрес.
        app.config["MAIL_POLL_TEST_EMAIL"] = "pending@example.com"
        try:
            ready = [a.email for a in mailpoll.poll_accounts()]
            assert ready == ["pending@example.com"], ready
        finally:
            app.config["MAIL_POLL_TEST_EMAIL"] = ""
    print("OK: опрашиваются «Ожидание» и «В работе», тестовый адрес ограничивает")


def test_anmelden_not_polled():
    """Аккаунты в статусе «Anmelden» почту не опрашиваем."""
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        waiting = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="anmelden-skip@example.com", email_password="p",
            account_password="a", status="Anmelden",
        )
        db.session.add(waiting)
        db.session.commit()
        ready = [a.email for a in mailpoll.poll_accounts()]
        assert "anmelden-skip@example.com" not in ready, ready
    print("OK: «Anmelden» не попадает в опрос почты")


def test_sold_account_mail_until_blocked():
    """Проданные: живой опрашиваем (ловим товар), заблокированный — нет."""
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        app.config["MAIL_POLL_TABS"] = "pending,working,sold"
        app.config["MAIL_SOLD_EVERY_MINUTES"] = 60
        alive = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="sold-alive@example.com", email_password="p",
            account_password="a", status="TOP online", sold=True,
        )
        blocked = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="sold-blocked@example.com", email_password="p",
            account_password="a", status="Gesperrt", sold=True,
        )
        db.session.add_all([alive, blocked])
        db.session.commit()
        try:
            ready = {a.email for a in mailpoll.poll_accounts()}
            assert "sold-alive@example.com" in ready, ready
            assert "sold-blocked@example.com" not in ready, ready
        finally:
            app.config["MAIL_POLL_TABS"] = "pending"
            app.config["MAIL_SOLD_EVERY_MINUTES"] = 180
    print("OK: проданный живой аккаунт опрашивается, заблокированный — нет")


def test_host_detection():
    assert mailbox.host_for("a@gmx.de") == "imap.gmx.net"
    assert mailbox.host_for("a@web.de") == "imap.web.de"
    assert mailbox.host_for("a@gmx.net") == "imap.gmx.net"
    assert mailbox.host_for("a@example.com") == "imap.example.com"
    print("OK: почтовый сервер определяется по домену")


def test_receipt_and_deletion():
    receipt = mailbox.parse_message(RECEIPT_MAIL, 131)
    assert receipt["kind"] == "receipt", receipt["kind"]

    deletion = mailbox.parse_message(DELETION_MAIL, 132)
    assert deletion["kind"] == "deletion", deletion["kind"]
    assert deletion["ad_numbers"] == ["3559372032", "3559373939"], deletion["ad_numbers"]
    assert deletion["ad_titles"][0].startswith("Babybett")
    print("OK: «обращение получено» и номера удалённых объявлений распознаны")


def test_registration_stage():
    first = mailbox.registration_stage("Aktiviere dein Konto bei Kleinanzeigen")
    reminder = mailbox.registration_stage(
        "Schließe deine Registrierung bei Kleinanzeigen ab"
    )
    assert first == "first", first
    assert reminder == "reminder", reminder
    print("OK: первая ссылка и напоминание различаются")


def test_outcome_changes_account():
    """Ответ ТП меняет статус и вкладку аккаунта."""
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="outcome@example.com", email_password="p",
            account_password="a", status="online",
        )
        db.session.add(account)
        db.session.commit()
        account_id = account.id

        refusal = MailMessage(
            account_id=account_id, uid=1, kind="support",
            support_outcome="all_gesperrt", subject="Re: Sperrung",
        )
        db.session.add(refusal)
        db.session.commit()
        mailpoll.apply_to_account(refusal)

        account = db.session.get(Account, account_id)
        assert account.status == "ALL gesperrt", account.status
        assert account.tab_category == "invalid", account.tab_category

        unlock = MailMessage(
            account_id=account_id, uid=2, kind="support",
            support_outcome="unlocked", subject="Re: Sperrung",
        )
        db.session.add(unlock)
        db.session.commit()
        mailpoll.apply_to_account(unlock)

        account = db.session.get(Account, account_id)
        assert account.status == "unloc online", account.status
        assert account.tab_category == "working", account.tab_category
        assert account.is_unlocked is True
    print("OK: отказ -> ALL gesperrt, разблокировка -> unloc online")


def test_receipt_confirms_ticket():
    from app.models import SupportTicket

    with app.app_context():
        account = Account.query.filter_by(email="outcome@example.com").one()
        ticket = SupportTicket(
            account_id=account.id, letter_number=1,
            sent_date=date(2026, 12, 10), outcome="pending",
        )
        db.session.add(ticket)
        db.session.commit()
        ticket_id = ticket.id

        message = MailMessage(
            account_id=account.id, uid=3, kind="receipt",
            subject="Wir haben deine Anfrage erhalten",
            received_at=datetime(2026, 12, 10, 12, 0),
        )
        db.session.add(message)
        db.session.commit()
        mailpoll.apply_to_account(message)

        ticket = db.session.get(SupportTicket, ticket_id)
        assert ticket.confirmed is True, "галка не проставилась"
    print("OK: письмо «обращение получено» само ставит галку в тикете")


def test_blocked_mail_sets_gesperrt():
    """Письмо о блокировке ставит «Gesperrt», но не «ALL gesperrt».

    Вкладка остаётся «Ожидание»: работа продолжается, ждём ответ ТП.
    """
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="blocked@example.com", email_password="p",
            account_password="a", status="online Loshung",
        )
        db.session.add(account)
        db.session.commit()
        account_id = account.id

        message = MailMessage(
            account_id=account_id, uid=1, kind="blocked",
            support_outcome="all_gesperrt",
            subject="Sperrung deines Nutzerkontos bei Kleinanzeigen",
        )
        db.session.add(message)
        db.session.commit()
        mailpoll.apply_to_account(message)

        account = db.session.get(Account, account_id)
        assert account.status == "Gesperrt", account.status
        assert account.tab_category == "pending", account.tab_category
        assert account.is_all_gesperrt is False

        # Повторное письмо не должно трогать «ALL gesperrt».
        account.status = "ALL gesperrt"
        db.session.commit()
        mailpoll.apply_to_account(message)
        account = db.session.get(Account, account_id)
        assert account.status == "ALL gesperrt", account.status
    print("OK: письмо о блокировке ставит Gesperrt, «ALL gesperrt» не понижает")


def test_owner_chat_for_message():
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        admin.telegram_id = "6668127953"
        db.session.commit()

        account = Account.query.filter_by(email="outcome@example.com").one()
        message = MailMessage(account_id=account.id, uid=99, kind="support")
        db.session.add(message)
        db.session.commit()

        chat, name = mailpoll.owner_chat_for(message)
        assert chat == "6668127953", chat
        assert name == "admin"
    print("OK: письмо уходит владельцу аккаунта по его Telegram ID")


LISTING_MAIL = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
Subject: =?UTF-8?B?QW56ZWlnZSDigJ5Cb3dlcnMgV2lsa2lucyBETTYwMSBTMyBwYWFy4oCfIGVyZm9sZ3JlaWNoIHZlcsO2ZmZlbnRsaWNodC4=?=
Date: Tue, 15 Dec 2026 10:00:00 +0100
Content-Type: text/html; charset=utf-8

<html><body>
Vielen Dank, inesmadav! Deine Anzeige wurde erfolgreich ver&ouml;ffentlicht. &#x1F389;
Bowers Wilkins DM601 S3 paar
Bowers &amp; Wilkins DM601 S3 - Lautsprecherpaar Verkaufe ein Paar hochwertige... 200 &euro; VB
Anzeige verwalten
<a href="https://www.kleinanzeigen.de/m-meine-anzeigen.html?articles=3537609914:65">Anzeige verwalten</a>
</body></html>
"""

# Спам Кляза про ЧУЖИЕ объявления — нам не нужен.
SPAM_LISTING_MAIL = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
Subject: =?UTF-8?B?TmV1ZSBBbnplaWdlIHZvbiBLYW1pbA==?=
Date: Tue, 15 Dec 2026 10:00:00 +0100
Content-Type: text/html; charset=utf-8

<html><body>
Neue Anzeige Kamil hat eine neue Anzeige aufgegeben.
50968 Siemens Waschmaschine WM 14 E 2 B 1 Anzeige ansehen
</body></html>
"""


def test_listing_email():
    parsed = mailbox.parse_message(LISTING_MAIL, 141)
    assert parsed["kind"] == "listing", parsed["kind"]
    assert parsed["listing_nick"] == "inesmadav", parsed["listing_nick"]
    assert parsed["listing_titles"] == ["Bowers Wilkins DM601 S3 paar"], parsed["listing_titles"]
    assert parsed["ad_id"] == "3537609914", parsed["ad_id"]
    print("OK: из письма о публикации достаётся название, ник и номер")


def test_spam_listing_ignored():
    parsed = mailbox.parse_message(SPAM_LISTING_MAIL, 142)
    assert parsed["kind"] == "other", parsed["kind"]
    print("OK: спам «Neue Anzeige von …» про чужие объявления игнорируется")


def test_sold_account_only_listing_notified():
    """Проданному аккаунту шлём только «объявление выставлено»."""
    with app.app_context():
        account = Account.query.filter_by(email="outcome@example.com").one()
        account.sold = True
        db.session.commit()

        listing = MailMessage(account_id=account.id, uid=201, kind="listing")
        support = MailMessage(account_id=account.id, uid=202, kind="support")
        db.session.add_all([listing, support])
        db.session.commit()

        assert mailpoll.should_notify(listing, account) is True
        assert mailpoll.should_notify(support, account) is False
    print("OK: проданный аккаунт — только письма о новых объявлениях")


OFFER_MAIL = b"""From: Kleinanzeigen <noreply@kleinanzeigen.de>
Subject: =?UTF-8?B?RHUgaGFzdCBlaW4gQW5nZWJvdCBmw7xyICJWZWVoIGhhcmZlIiBlcmhhbHRlbg==?=
Date: Wed, 16 Dec 2026 10:00:00 +0100
Content-Type: text/html; charset=utf-8

<html><body>Hallo! Du hast ein neues Angebot zu deiner Anzeige erhalten.
Registriere dich, um zu antworten.</body></html>
"""


def test_offer_is_not_registration():
    parsed = mailbox.parse_message(OFFER_MAIL, 151)
    assert parsed["kind"] == "other", parsed["kind"]
    print("OK: «Du hast ein Angebot …» не считается регистрацией")


def test_check_login_detects_short_password():
    """Проверка входа: короткий пароль ловится до похода на сервер."""
    with app.app_context():
        admin = User.query.filter_by(username="admin").one()
        account = Account(
            created_by=admin.id, reg_date=date(2026, 1, 1),
            email="short@test.de", email_password="ab",
            account_password="acc", status="online",
        )
        db.session.add(account)
        db.session.commit()
        account_id = account.id
        admin_id = admin.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True

    # Сеть в тестах не нужна: считаем, что все ящики пускают.
    with mock.patch.object(
        mailbox, "check_login", return_value=(True, "Вход работает")
    ):
        found = None
        offset = 0
        for _ in range(60):
            response = client.post(
                "/mail/check-batch", json={"offset": offset, "limit": 6}
            )
            assert response.status_code == 200, response.data
            payload = response.get_json()
            assert payload["ok"] is True

            for item in payload["checked"]:
                if item["email"] == "short@test.de":
                    found = item
                    break
            if found or payload.get("done") or payload.get("stopped"):
                break
            offset = payload["next_offset"]

    assert found, "аккаунт не попал в проверку"
    assert found["ok"] is False
    assert "короткий" in found["message"].lower(), found["message"]

    with app.app_context():
        account = db.session.get(Account, account_id)
        assert account.mail_error
    print("OK: короткий пароль ловится без обращения к серверу")


def test_cycle_stops_on_mass_auth_failures():
    """Три отказа входа подряд — лимит сервера, ложные ошибки не пишутся."""
    with app.app_context():
        mailpoll._pause_until = None
        admin = User.query.filter_by(username="admin").one()
        # Нужно минимум три ящика, чтобы сработал предохранитель.
        for index in range(3):
            email = f"mass{index}@test.de"
            if Account.query.filter_by(email=email).first() is None:
                db.session.add(Account(
                    created_by=admin.id, reg_date=date(2026, 1, 1),
                    email=email, email_password="secret12",
                    account_password="acc", status="online",
                ))
        db.session.query(Account).update({
            "mail_error": None,
            "mail_error_at": None,
            "mail_checked_at": None,
        })
        db.session.commit()

        with mock.patch.object(
            mailbox, "fetch_new",
            side_effect=mailbox.MailAuthError("Неверный пароль почты"),
        ):
            checked, fresh, errors = mailpoll.run_cycle(limit=6)

        assert checked >= 3, checked
        assert fresh == 0
        assert errors == [], errors
        assert mailpoll.paused() is True, "опрос должен встать на паузу"
        left = Account.query.filter(Account.mail_error.isnot(None)).count()
        assert left == 0, f"осталось ложных ошибок: {left}"

        mailpoll._pause_until = None
    print("OK: массовые отказы входа — это лимит, ложные ошибки не пишутся")


if __name__ == "__main__":
    try:
        test_host_detection()
        test_parse_registration()
        test_registration_links_from_html()
        test_support_outcomes()
        test_ad_restored_is_unlocked()
        test_account_unrestricted_is_unlocked()
        test_support_not_confused_with_buyer_chat()
        test_receipt_and_deletion()
        test_registration_stage()
        test_listing_email()
        test_spam_listing_ignored()
        test_offer_is_not_registration()
        test_parse_support_and_other()
        test_poll_one_saves_messages()
        test_auth_error_backoff()
        test_only_pending_tab_and_test_email()
        test_anmelden_not_polled()
        test_outcome_changes_account()
        test_receipt_confirms_ticket()
        test_blocked_mail_sets_gesperrt()
        test_sold_account_only_listing_notified()
        test_sold_account_mail_until_blocked()
        test_owner_chat_for_message()
        test_cycle_stops_on_mass_auth_failures()
        test_check_login_detects_short_password()
        print("Все тесты почты прошли")
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)