"""Тесты разбивки авто-диалогов: «льёт с реги» никогда не пишет первым."""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///test_dialog_plan.db")

from app.dialogs import plan_dialog_pairs  # noqa: E402


def acc(i, lsr=False):
    return SimpleNamespace(id=i, email=f"a{i}@test.de",
                           active_from_registration=object() if lsr else None)


def test_one_normal_writes_to_three_lsr():
    accounts = [acc(1, True), acc(2, True), acc(3, True), acc(4, False)]
    pairs, unpaired, error = plan_dialog_pairs(accounts)
    assert error == "" and not unpaired
    assert len(pairs) == 3, pairs
    assert all(buyer.id == 4 and seller.active_from_registration is not None
               for seller, buyer in pairs), pairs
    print("OK: 1 обычный пишет трём «льёт с реги»")


def test_all_lsr_error():
    pairs, unpaired, error = plan_dialog_pairs([acc(1, True), acc(2, True)])
    assert not pairs and error
    print("OK: если все «льют с реги» — понятная ошибка")


def test_normal_pairs_unchanged():
    pairs, unpaired, error = plan_dialog_pairs([acc(1), acc(2), acc(3), acc(4)])
    assert error == "" and not unpaired
    assert [(s.id, b.id) for s, b in pairs] == [(1, 2), (3, 4)], pairs
    print("OK: обычные аккаунты по-прежнему парами по порядку")


if __name__ == "__main__":
    test_one_normal_writes_to_three_lsr()
    test_all_lsr_error()
    test_normal_pairs_unchanged()
    print("Тесты плана диалогов пройдены")
