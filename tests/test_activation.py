"""Тесты активации телефона: выбор цен Spanch и нормализация номера."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"activation_{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH

from app import create_app  # noqa: E402
from app import activation  # noqa: E402

app = create_app()
app.testing = True


def test_price_candidates():
    de_prices = [0.43, 0.79, 0.91, 0.92, 0.94, 0.94, 1.00, 1.06, 1.12, 1.16, 1.22, 1.50, 1.52, 1.59, 1.84]
    at_prices = [0.17, 0.20, 0.21, 0.21, 0.22, 0.24, 0.25, 0.26, 0.50, 0.74]
    original = activation.get_prices

    def fake(country, *args, **kwargs):
        return de_prices if country == "DE" else at_prices

    activation.get_prices = fake
    try:
        with app.app_context():
            app.config["ACTIVATION_MAX_NUMBERS"] = 4
            app.config["ACTIVATION_GERMANY_MAX_PRICE"] = 1.50
            app.config["ACTIVATION_AUSTRIA_MAX_PRICE"] = 0.50
            de = activation.price_candidates("DE")
            assert de == [0.91, 0.94, 1.00, 1.12], de
            at = activation.price_candidates("AT")
            assert at == [0.17, 0.20, 0.21, 0.22], at
            # Германия: 9-я цена дороже лимита 0.90 — берём только подходящие.
            app.config["ACTIVATION_GERMANY_MAX_PRICE"] = 0.90
            de_small = activation.price_candidates("DE")
            assert de_small == [], de_small
    finally:
        activation.get_prices = original
    print("OK: цены Spanch — Германия 3/5/7/9, Австрия дешёвые до лимита")


def test_selected_price_candidates():
    from types import SimpleNamespace
    with app.app_context():
        account = SimpleNamespace(activation_price_candidates='[0.91, 0.94, 0.94, 0.50]')
        assert activation.selected_price_candidates(account) == [0.91, 0.94, 0.50]
        account2 = SimpleNamespace(activation_price_candidates="")
        assert activation.selected_price_candidates(account2) == []
    print("OK: выбранные вручную цены BOB читаются по порядку")


def test_attempt_price_queue():
    with app.app_context():
        app.config["ACTIVATION_MAX_NUMBERS"] = 4
        # одна цена — до 4 номеров по той же цене
        assert activation.attempt_price_queue([1.22]) == [1.22, 1.22, 1.22, 1.22]
        # несколько цен — по кругу до лимита
        assert activation.attempt_price_queue([0.91, 0.94]) == [0.91, 0.94, 0.91, 0.94]
        assert activation.attempt_price_queue([0.91, 0.94], max_numbers=2) == [0.91, 0.94]
        assert activation.attempt_price_queue([]) == []
    assert activation._is_spanch_capacity_error("Spanch getNumber: NO NUMBERS") is True
    assert activation._is_spanch_capacity_error("Spanch getNumber: Insufficient funds") is True
    assert activation._is_spanch_capacity_error("Spanch getNumber: timeout") is False
    print("OK: при одной выбранной цене берётся до 4 номеров по этой же цене")


def test_normalize_local_phone():
    assert activation._normalize_local_phone("4367858220223", "AT") == "67858220223"
    assert activation._normalize_local_phone("4917639216362", "DE") == "17639216362"
    assert activation._normalize_local_phone("+49 176 3921 6362", "DE") == "17639216362"
    print("OK: номер для приложения без кода страны")


def test_tap_contains_prefers_real_button():
    """«Weiter» не должен цеплять текст «... nicht weiter ...»."""
    items = [
        {"bounds": "[48,1443][1032,1632]", "text": "Wir geben deine Telefonnummer nicht weiter und veröffentlichen diese nicht.", "desc": "", "clickable": "false"},
        {"bounds": "[48,1668][1032,1800]", "text": "Weiter", "desc": "", "clickable": "true"},
    ]
    calls = []
    original_snap, original_tap = activation._snap, activation._tap
    activation._snap = lambda phone_id: items
    activation._tap = lambda phone_id, item, wait=1.5: calls.append(item) or (0, 0)
    try:
        assert activation._tap_contains("X", "Weiter") is True
        # до прокрутки есть только текст «... nicht weiter ...» — не тапаем
        activation._snap = lambda phone_id: [items[0]]
        assert activation._tap_contains("X", "Weiter") is False
    finally:
        activation._snap, activation._tap = original_snap, original_tap
    assert calls and len(calls) == 1 and calls[0]["text"] == "Weiter", calls
    print("OK: кнопка Weiter выбирается точно, а не по слову в тексте")


def test_verify_activated_polls_without_restart():
    """«Bereits aktiviert» появляется на 2-й проверке без перезапуска приложения."""
    calls = []
    snaps = [
        [{"text": "Bist du’s wirklich?", "desc": ""}],
        [{"text": "Bereits aktiviert", "desc": ""}],
    ]
    original_adb = activation.adb
    original_snap = activation._snap
    original_sleep = activation.time.sleep
    activation.adb = lambda phone_id, command, timeout=45: calls.append(command) or ""
    activation._snap = lambda phone_id: snaps.pop(0) if snaps else [{"text": "Bereits aktiviert", "desc": ""}]
    activation.time.sleep = lambda seconds: None
    try:
        assert activation._verify_activated("X", "https://example.test") is True
    finally:
        activation.adb = original_adb
        activation._snap = original_snap
        activation.time.sleep = original_sleep
    starts = [c for c in calls if "am start" in c]
    stops = [c for c in calls if "am force-stop" in c]
    assert len(starts) == 1 and len(stops) == 1, (starts, stops)
    print("OK: подтверждение активации ждёт загрузку экрана, не перезапуская приложение")


def test_pur_consent_button():
    items = [
        {"text": "Wie möchtest du Kleinanzeigen nutzen?", "desc": "",
         "clickable": "false", "bounds": "[0,0][1,1]"},
        {"text": "Weiter mit Kleinanzeigen Pur", "desc": "",
         "clickable": "true", "bounds": "[0,0][1,1]"},
    ]
    taps = []
    original_snap, original_tap = activation._snap, activation._tap
    activation._snap = lambda phone_id: items
    activation._tap = lambda phone_id, item, wait=1.5: taps.append(item["text"]) or (0, 0)
    try:
        assert activation._pass_consent(
            "X", "wie möchtest du kleinanzeigen nutzen? weiter mit kleinanzeigen pur"
        ) is True
    finally:
        activation._snap, activation._tap = original_snap, original_tap
    assert taps == ["Weiter mit Kleinanzeigen Pur"], taps
    print("OK: экран Kleinanzeigen Pur проходит кнопкой «Weiter mit Kleinanzeigen Pur»")


def test_play_services_dialog():
    taps = []
    snaps = [[{"text": "Bitte gib den erhaltenen Code ein", "desc": ""}]]
    back = []
    original = activation._tap_contains
    original_snap, original_adb, original_sleep = (
        activation._snap, activation.adb, activation.time.sleep,
    )
    activation._tap_contains = lambda phone_id, label, wait=1.5: taps.append(label) or True
    activation._snap = lambda phone_id: snaps.pop(0) if snaps else [{"text": "Bitte gib den erhaltenen Code ein", "desc": ""}]
    activation.adb = lambda phone_id, cmd, timeout=45: back.append(cmd) or ""
    activation.time.sleep = lambda _s: None
    try:
        blob = ("Aktion durchführen mit Google Play-Dienste "
                "Google Play-Dienste Nur diesmal Immer")
        assert activation._pass_play_dialog("X", blob) is True
        assert taps == ["Nur diesmal"], taps
        assert back == [], back
        # если после нажатия диалог остался — жмём «Назад»
        taps.clear()
        snaps.extend([[{"text": "Aktion durchführen mit Google Play-Dienste Nur diesmal Immer", "desc": ""}]])
        assert activation._pass_play_dialog("X", blob) is True
        assert taps == ["Nur diesmal"], taps
        assert back == ["input keyevent 4"], back
        assert activation._pass_play_dialog("X", "Bereits aktiviert") is False
    finally:
        activation._tap_contains = original
        activation._snap, activation.adb, activation.time.sleep = (
            original_snap, original_adb, original_sleep,
        )
    print("OK: системный диалог Google Play-Dienste закрывается кнопкой «Nur diesmal»")


def test_select_country_waits_for_late_country_field():
    """Строка страны (+49) догружается после заголовка — ждём её, не падаем."""
    snaps = [
        [{"text": "Bitte gib deine Telefonnummer ein", "desc": "", "cls": "TextView"}],
        [{"text": "Bitte gib deine Telefonnummer ein", "desc": "", "cls": "TextView"}],
        [{"text": "&#127465;&#127466;  +49", "desc": "", "cls": "TextView"}],
    ]
    original_snap, original_sleep = activation._snap, activation.time.sleep
    activation._snap = lambda phone_id: snaps.pop(0) if snaps else snaps
    activation.time.sleep = lambda seconds: None
    try:
        activation._select_country("X", "DE")  # не должно бросать ошибку
    finally:
        activation._snap, activation.time.sleep = original_snap, original_sleep
    print("OK: выбор страны дожидается строки с кодом +49")


def test_static_phone_proxy_is_applied_only_when_needed():
    """Статичный прокси на телефоне не переставляется, если телефон уже на нём."""
    from app import db
    from app.models import ActivationPhoneProxy
    with app.app_context():
        ActivationPhoneProxy.query.filter_by(phone_id="TEST_STATIC").delete()
        db.session.commit()
        row = ActivationPhoneProxy(
            phone_id="TEST_STATIC", proxy_type="http", host="50.114.27.215",
            port="50100", username="u", password="p", duoplus_proxy_id="dp1",
        )
        db.session.add(row)
        db.session.commit()

        calls = []
        original_ip, original_duoplus = activation._phone_exit_ip, activation.ka_register._duoplus
        activation._phone_exit_ip = lambda phone_id: "50.114.27.215"
        activation.ka_register._duoplus = lambda path, payload=None, **kw: calls.append(path) or {"code": 200, "data": {}}
        try:
            found = activation.ensure_static_phone_proxy("TEST_STATIC")
            assert found is not None and found.host == "50.114.27.215"
            assert calls == [], calls

            # телефон оказался на другом IP — один раз применяем сохранённый прокси
            ips = ["91.1.1.1", "50.114.27.215"]
            def fake_ip(phone_id):
                return ips.pop(0) if ips else "50.114.27.215"
            activation._phone_exit_ip = fake_ip
            original_sleep = activation.time.sleep
            activation.time.sleep = lambda _s: None
            try:
                activation.ensure_static_phone_proxy("TEST_STATIC")
            finally:
                activation.time.sleep = original_sleep
            assert calls == ["/api/v1/cloudPhone/update"], calls
            update_payload = None
            # повторный вызов с нужным IP снова ничего не меняет
            activation._phone_exit_ip = lambda phone_id: "50.114.27.215"
            activation.ensure_static_phone_proxy("TEST_STATIC")
            assert calls == ["/api/v1/cloudPhone/update"], calls
        finally:
            activation._phone_exit_ip = original_ip
            activation.ka_register._duoplus = original_duoplus
            ActivationPhoneProxy.query.filter_by(phone_id="TEST_STATIC").delete()
            db.session.commit()
    print("OK: статичный прокси ставится один раз, если телефон ещё не на нём")


def test_pur_paywall_can_be_closed_with_back():
    low_blob = "kleinanzeigen pur nur 1,99 € pro monat"
    keys = []
    original_tap, original_adb, original_sleep = (
        activation._tap_contains, activation.adb, activation.time.sleep,
    )
    activation._tap_contains = lambda phone_id, label, wait=1.5: False
    activation.adb = lambda phone_id, cmd, timeout=45: keys.append(cmd) or ""
    activation.time.sleep = lambda seconds: None
    try:
        assert activation._pass_consent("X", low_blob) is True
    finally:
        activation._tap_contains, activation.adb, activation.time.sleep = (
            original_tap, original_adb, original_sleep,
        )
    assert keys == ["input keyevent 4"], keys
    print("OK: пейволл Pur закрывается кнопкой «Назад», если нет кнопки отказа")


def test_activated_phone_saved_to_card_and_accounting():
    from types import SimpleNamespace
    account = SimpleNamespace(
        phone=None, cost_amount=None,
        activation_phone="+4915124902451", activation_phone_cost=1.15,
    )
    activation._apply_activated_to_card(account)
    assert account.phone == "+4915124902451", account.phone
    assert account.cost_amount == 1.15, account.cost_amount
    # пустые данные не затирают уже заполненную карточку
    kept = SimpleNamespace(phone="+49111", cost_amount=2.0,
                           activation_phone=None, activation_phone_cost=None)
    activation._apply_activated_to_card(kept)
    assert kept.phone == "+49111" and kept.cost_amount == 2.0
    print("OK: подтверждённый номер и стоимость пишутся в карточку и бухгалтерию")


def test_snap_never_returns_stale_ui_xml():
    """Старый /sdcard/ui.xml удаляется перед дампом: нет кадра — нет данных."""
    from app import ka_register
    cmd = ka_register.UI_SNAP_CMD
    assert cmd.index("rm -f /sdcard/ui.xml") < cmd.index("uiautomator dump"), cmd
    assert "[ -f /sdcard/ui.xml ]" in cmd, cmd
    assert ">/dev/null 2>&1" in cmd, cmd

    commands = []
    original_adb = activation.adb
    activation.adb = lambda phone_id, command, timeout=45: commands.append(command) or ""
    try:
        assert activation._first_edit_bounds("X") == ""
    finally:
        activation.adb = original_adb
    assert commands, "adb не вызывался"
    assert commands[0].index("rm -f /sdcard/ui.xml") < commands[0].index("uiautomator dump"), commands[0]
    assert "[ -f /sdcard/ui.xml ]" in commands[0], commands[0]
    print("OK: снимок экрана не переиспользует старый ui.xml после сбоя дампа")


def test_activate_skips_account_with_profile_or_cookies():
    """Аккаунт с куками или профилем снимается с очереди без включения телефона."""
    from datetime import date
    from app import db
    from app.models import Account
    with app.app_context():
        for email, extra in (
            ("skip.cookies@test.de", {"cookies_text": '[{"name":"a","value":"1"}]'}),
            ("skip.profile@test.de", {"adspower_profile_id": "p-skip"}),
        ):
            acc = Account(
                reg_date=date(2026, 1, 1), email=email, email_password="p",
                account_password="a", status="online", activation_state="queued",
                activation_country="DE", **extra,
            )
            db.session.add(acc)
            db.session.commit()
            acc_id = acc.id
            calls = []
            original_on = activation.ensure_phone_on
            original_link = activation.second_link.second_link_for_account
            activation.ensure_phone_on = lambda *a, **k: calls.append("phone") or 0
            activation.second_link.second_link_for_account = (
                lambda *a, **k: calls.append("link") or "https://example.test/x"
            )
            try:
                result = activation.activate_account(acc_id, "X")
            finally:
                activation.ensure_phone_on = original_on
                activation.second_link.second_link_for_account = original_link
            assert result["status"] == "ok" and result.get("skipped") is True, result
            assert calls == [], calls
            acc = db.session.get(Account, acc_id)
            assert acc.activation_state == "done", acc.activation_state
    print("OK: аккаунт с куками или профилем снимается с очереди активации без телефона")


if __name__ == "__main__":
    try:
        test_price_candidates()
        test_selected_price_candidates()
        test_attempt_price_queue()
        test_normalize_local_phone()
        test_tap_contains_prefers_real_button()
        test_verify_activated_polls_without_restart()
        test_pur_consent_button()
        test_play_services_dialog()
        test_select_country_waits_for_late_country_field()
        test_static_phone_proxy_is_applied_only_when_needed()
        test_pur_paywall_can_be_closed_with_back()
        test_activated_phone_saved_to_card_and_accounting()
        test_snap_never_returns_stale_ui_xml()
        test_activate_skips_account_with_profile_or_cookies()
        print("Тесты активации пройдены")
    finally:
        try:
            from app import db
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        except Exception:
            pass
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
