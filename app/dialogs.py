"""Шаблоны авто-диалогов и завершение пары (переписка → Pending TOP)."""
from __future__ import annotations

from datetime import datetime, timedelta

from app import db
from app.models import Account, Log, StatusHistory, Unsubscribe

# Каждый шаблон: [("buyer"|"seller", текст), ...], первое сообщение — покупатель.
DIALOG_TEMPLATES = [
    [
        ("buyer", "Hallo, ist der Artikel noch verfügbar?"),
        ("seller", "Hallo, ja, er ist noch da."),
        ("buyer", "In welchem Zustand ist er?"),
        ("seller", "Gebraucht, aber in gutem Zustand."),
        ("buyer", "Wäre Selbstabholung möglich?"),
        ("seller", "Ja, Selbstabholung ist kein Problem."),
        ("buyer", "Ich wohne in Ihrer Nähe, wäre morgen okay?"),
        ("seller", "Ja, morgen passt gut."),
        ("buyer", "Wann würde es Ihnen zeitlich passen?"),
        ("seller", "Am besten so ab 16 Uhr."),
        ("buyer", "Super, dann melde ich mich kurz vorher."),
        ("seller", "Alles klar, bis morgen."),
    ],
    [
        ("buyer", "Guten Tag, ist der Artikel noch zu haben?"),
        ("seller", "Guten Tag, ja, ist noch verfügbar."),
        ("buyer", "Können Sie etwas zum Zustand sagen?"),
        ("seller", "Er ist gepflegt, nur leichte Gebrauchsspuren."),
        ("buyer", "Und wäre eine Abholung möglich?"),
        ("seller", "Ja, Abholung ist möglich."),
        ("buyer", "Ich komme aus der Nähe, wäre morgen gut?"),
        ("seller", "Morgen würde bei mir gehen."),
        ("buyer", "Gegen welcher Uhrzeit wäre es möglich?"),
        ("seller", "Gegen 17 Uhr passt es mir gut."),
        ("buyer", "Ist das in Ihrem Stadtteil?"),
        ("seller", "Ja, ganz in der Nähe."),
        ("buyer", "Dann bis morgen, vielen Dank."),
        ("seller", "Bis morgen, alles Gute."),
    ],
    [
        ("buyer", "Hallo, ist der Artikel noch verfügbar?"),
        ("seller", "Hallo, ja, noch vorhanden."),
        ("buyer", "Wie ist der allgemeine Zustand?"),
        ("seller", "Alles in Ordnung, normale Nutzungsspuren."),
        ("buyer", "Wäre Abholung bei Ihnen möglich?"),
        ("seller", "Ja, nur Abholung."),
        ("buyer", "Ich wohne nicht weit weg, passt es morgen?"),
        ("seller", "Morgen sollte klappen."),
        ("buyer", "Welche Uhrzeit wäre Ihnen recht?"),
        ("seller", "Am Nachmittag wäre gut."),
        ("buyer", "Sagen wir gegen 15 Uhr?"),
        ("seller", "15 Uhr passt."),
        ("buyer", "Wo genau wäre die Abholung?"),
        ("seller", "In unserem Viertel, Nähe Hauptstraße."),
        ("buyer", "Super, dann komme ich morgen vorbei."),
        ("seller", "Perfekt, dann bis morgen."),
    ],
    [
        ("buyer", "Hallo, ist der Artikel noch da?"),
        ("seller", "Ja, noch verfügbar."),
        ("buyer", "Gibt es irgendwelche Mängel?"),
        ("seller", "Nein, alles funktioniert, nur leichte Spuren."),
        ("buyer", "Kann man es abholen?"),
        ("seller", "Ja, Selbstabholung ist möglich."),
        ("buyer", "Wäre es morgen in Ordnung?"),
        ("seller", "Ja, morgen geht."),
        ("buyer", "Wann passt es Ihnen?"),
        ("seller", "So ab 18 Uhr wäre gut."),
        ("buyer", "Okay, ich schreibe Ihnen kurz vorher."),
        ("seller", "Passt, bis morgen."),
    ],
    [
        ("buyer", "Guten Tag, ist der Artikel noch zu haben?"),
        ("seller", "Guten Tag, ja, noch da."),
        ("buyer", "Können Sie den Zustand kurz beschreiben?"),
        ("seller", "Er ist gut erhalten, mit kleinen Gebrauchsspuren."),
        ("buyer", "Wäre Abholung möglich?"),
        ("seller", "Ja, Abholung ist möglich."),
        ("buyer", "Ich bin in der Nähe, wäre es morgen okay?"),
        ("seller", "Morgen passt es mir gut."),
        ("buyer", "Welche Zeit wäre Ihnen am liebsten?"),
        ("seller", "Am besten am späten Nachmittag."),
        ("buyer", "Gegen 16 oder 17 Uhr?"),
        ("seller", "16 Uhr wäre perfekt."),
        ("buyer", "Wo genau in Ihrer Nähe?"),
        ("seller", "In unserer Nachbarschaft, ich schicke die Adresse."),
        ("buyer", "Alles klar, dann bis morgen."),
        ("seller", "Bis morgen, danke."),
    ],
]


def template_messages(template_id):
    index = int(template_id or 0) % len(DIALOG_TEMPLATES)
    return [{"role": role, "text": text} for role, text in DIALOG_TEMPLATES[index]]


def plan_dialog_pairs(accounts):
    """Разбивает выбранные аккаунты на пары (продавец, покупатель).

    Аккаунты «Льёт с реги» (active_from_registration) НИКОГДА не пишут
    первыми — они всегда продавцы, им пишет покупатель. Если среди
    выбранных есть такие, покупатели берутся только из обычных аккаунтов
    (один обычный может написать нескольким «льёт с реги»).
    Возвращает (pairs, unpaired, error_text).
    """
    accounts = list(accounts)
    if len(accounts) < 2:
        return [], [], "Нужно выбрать минимум 2 аккаунта"
    lsr = [a for a in accounts if a.active_from_registration is not None]
    normal = [a for a in accounts if a.active_from_registration is None]
    pairs = []
    if lsr:
        if not normal:
            return [], [], ("Среди выбранных все «льют с реги» — нужен хотя бы "
                            "один обычный аккаунт-покупатель")
        # Каждому «льёт с реги» — покупатель из обычных (по кругу).
        for index, seller in enumerate(lsr):
            buyer = normal[index % len(normal)]
            pairs.append((seller, buyer))
        # Обычные, не занятые как покупатели, можем спарить между собой.
        used_buyers = {buyer.id for _, buyer in pairs}
        leftover = [n for n in normal if n.id not in used_buyers]
        unpaired = []
        while len(leftover) >= 2:
            pairs.append((leftover.pop(0), leftover.pop(0)))
        if leftover:
            unpaired.append(leftover[0])
        return pairs, unpaired, ""
    # Все обычные — пары по порядку: первый продавец, второй покупатель.
    index = 0
    while index + 1 < len(normal):
        pairs.append((normal[index], normal[index + 1]))
        index += 2
    unpaired = normal[index:] if index < len(normal) else []
    return pairs, unpaired, ""


def finish_dialog_pair(seller_id, buyer_id, message_count, *,
                       template_id=None, actor_username="Dialog"):
    """Записывает переписку в оба аккаунта и ставит им Pending TOP."""
    seller = db.session.get(Account, seller_id)
    buyer = db.session.get(Account, buyer_id)
    if seller is None or buyer is None:
        return False
    now = datetime.utcnow()
    moscow_time = (now + timedelta(hours=3)).strftime("%H:%M")
    today = now.date()
    count = int(message_count or 0)
    text = (
        f"Переписка {today:%d.%m.%Y}: {buyer.email} ↔ {seller.email}, "
        f"{count} сообщений (авто-диалог)."
    )

    # Пара отписок (не дублируем, если повторный complete).
    exists = Unsubscribe.query.filter_by(
        account_id=seller.id, email=buyer.email, date=today
    ).first()
    if exists is None:
        u_a = Unsubscribe(
            account_id=seller.id, email=buyer.email, date=today,
            time=moscow_time, comment=text,
        )
        db.session.add(u_a)
        db.session.flush()
        u_b = Unsubscribe(
            account_id=buyer.id, email=seller.email, date=today,
            time=moscow_time, comment=text, paired_id=u_a.id,
        )
        db.session.add(u_b)
        db.session.flush()
        u_a.paired_id = u_b.id
        db.session.add(Log(
            user_id=seller.created_by, username=actor_username,
            action="add_unsubscribe", target=seller.email,
            details=f"Собеседник: {buyer.email}, {today} {moscow_time}; "
                    f"переписка {count} сообщений",
        ))
        db.session.add(Log(
            user_id=buyer.created_by, username=actor_username,
            action="add_unsubscribe", target=buyer.email,
            details=f"Собеседник: {seller.email}, {today} {moscow_time}; "
                    f"переписка {count} сообщений",
        ))

    for acc, other in ((seller, buyer), (buyer, seller)):
        line = f"Переписка {today:%d.%m.%Y}: с {other.email} ({count} сообщений)."
        if line not in (acc.comment or ""):
            acc.comment = (f"{acc.comment.rstrip()}\n{line}" if acc.comment else line).strip()
        old_status = acc.status
        if old_status != "Pending TOP":
            acc.status = "Pending TOP"
            acc.pending_since = now
            db.session.add(StatusHistory(
                account_id=acc.id, old_status=old_status, new_status="Pending TOP",
                changed_by=None, changed_by_username=actor_username,
            ))
            db.session.add(Log(
                user_id=acc.created_by, username=actor_username,
                action="edit_account", target=acc.email,
                details=f"Статус: {old_status} → Pending TOP (авто-диалог)",
            ))
        # Если аккаунт ещё участвует в других диалогах в очереди — не
        # помечаем его done, пусть остаётся queued/running.
        from app.models import DialogJob
        active_other = DialogJob.query.filter(
            DialogJob.state.in_(["queued", "running"]),
            (DialogJob.seller_id == acc.id) | (DialogJob.buyer_id == acc.id),
        ).first()
        acc.dialog_state = "queued" if active_other else "done"
        acc.dialog_error = None
        acc.dialog_updated_at = now

    db.session.commit()
    return True
