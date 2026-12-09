"""Минимальные авто-миграции схемы.

Полноценный Alembic проекту не нужен, но и на db.create_all() полагаться
нельзя: он создаёт отсутствующие ТАБЛИЦЫ, а существующим таблицам новые
столбцы не дописывает. Из-за этого воркер уже падал в проде
(shop_orders.pay_link). Здесь список колонок, которые досоздаются при старте
приложения; операции идемпотентны.
"""
from __future__ import annotations

from sqlalchemy import inspect, text

# (таблица, колонка, SQL-тип). Типы одинаково валидны для PostgreSQL и SQLite.
MISSING_COLUMNS = [
    ("shop_orders", "pay_link", "VARCHAR(255)"),
    ("shop_settings", "emoji_icons", "TEXT"),
]


def ensure_columns(engine):
    """Добавляет недостающие колонки. Возвращает список того, что добавили."""
    added = []
    tables = set(inspect(engine).get_table_names())
    for table, column, sqltype in MISSING_COLUMNS:
        if table not in tables:
            continue
        # инспектор кэширует результат, поэтому берём новый на каждую колонку
        existing = {c["name"] for c in inspect(engine).get_columns(table)}
        if column in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sqltype}"))
        added.append(f"{table}.{column}")
    return added
