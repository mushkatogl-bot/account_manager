"""Категории витрины для покупателя.

Важно: покупателю нельзя показывать, что аккаунт восстанавливали через ТП.
Поэтому группы называются по признакам, которые и так видны в карточке
(возраст аккаунта, активность с регистрации, надёжность), а «восстановлен»
используется только внутри как условие отнесения к группе.

Группы (по убыванию цены):
  aged    — «Возрастные»: аккаунт восстановлен и дата регистрации далеко от
            текущей, либо дата просто старая.
  proven  — «Проверенные»: аккаунт восстановлен, дата регистрации свежая.
  fresh   — «Активные сразу»: льют с момента регистрации.
  basic   — всё остальное (без признаков), по умолчанию как fresh.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from flask import current_app

AGED = "aged"
PROVEN = "proven"
FRESH = "fresh"
BASIC = "basic"

# Покупательские названия: ни одно не упоминает блокировки и переписку с ТП.
TITLES = {
    AGED: "Возрастные",
    PROVEN: "Проверенные",
    FRESH: "Активные сразу",
    BASIC: "Обычные",
}

TAGLINES = {
    AGED: "старая дата регистрации",
    PROVEN: "активны, надёжные",
    FRESH: "льют с регистрации",
    BASIC: "базовые",
}

ORDER = (FRESH, PROVEN, AGED, BASIC)


def aged_months():
    """Сколько месяцев от даты регистрации считают аккаунт «возрастным»."""
    return int(current_app.config.get("SHOP_AGED_MONTHS", 6))


def months_old(reg_date, today=None):
    if not reg_date:
        return None
    today = today or date.today()
    return (today.year - reg_date.year) * 12 + (today.month - reg_date.month)


def is_recovered(account):
    """Служебный признак: аккаунт разблокировали через ТП. Покупателю не показываем."""
    return bool(account.has_unlock or account.is_unlocked)


def tier_of(account, today=None):
    """Определяет покупательскую группу аккаунта."""
    if account.active_from_registration is not None:
        return FRESH
    age = months_old(account.reg_date, today)
    if is_recovered(account):
        return AGED if age is not None and age >= aged_months() else PROVEN
    return AGED if age is not None and age >= aged_months() else BASIC


@dataclass
class TierSummary:
    key: str
    title: str
    tagline: str
    count: int
    min_price: float | None
    max_price: float | None

    @property
    def price_label(self):
        if self.min_price is None:
            return "цена по запросу"
        if self.min_price == self.max_price:
            return f"от ${self.min_price:.0f}"
        return f"${self.min_price:.0f}–${self.max_price:.0f}"


def summarize(accounts, today=None):
    """Группировка для меню: только непустые группы, в порядке возрастания цены."""
    buckets = {}
    for account in accounts:
        buckets.setdefault(tier_of(account, today), []).append(account)

    result = []
    for key in ORDER:
        rows = buckets.get(key)
        if not rows:
            continue
        prices = [a.sold_price for a in rows if a.sold_price]
        result.append(TierSummary(
            key=key,
            title=TITLES[key],
            tagline=TAGLINES[key],
            count=len(rows),
            min_price=min(prices) if prices else None,
            max_price=max(prices) if prices else None,
        ))
    return result
