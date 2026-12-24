"""Минимальные авто-миграции схемы.

Полноценный Alembic проекту не нужен, но и на db.create_all() полагаться
нельзя: он создаёт отсутствующие ТАБЛИЦЫ, а существующим таблицам новые
столбцы не дописывает. Из-за этого воркер уже падал в проде
(shop_orders.pay_link). Здесь список колонок, которые досоздаются при старте
приложения; операции идемпотентны.

Права: если таблицы достались другой роли (дамп Render поднимали через
postgres — таблицы остались за postgres, а приложение ходит как
account_manager), ALTER не пройдёт. Такую колонку возвращаем в failed, чтобы
вызовущий показал готовую команду, а не ронял всё приложение.
"""
from __future__ import annotations

from sqlalchemy import inspect, text

# (таблица, колонка, SQL-тип). Типы одинаково валидны для PostgreSQL и SQLite.
MISSING_COLUMNS = [
    ("shop_orders", "pay_link", "VARCHAR(255)"),
    ("shop_settings", "emoji_icons", "TEXT"),
    ("accounts", "adspower_profile_id", "VARCHAR(64)"),
    ("accounts", "adspower_cookies_at", "TIMESTAMP"),
    ("accounts", "adspower_deleted_at", "TIMESTAMP"),
    ("accounts", "adspower_snapshot", "TEXT"),
    ("accounts", "adspower_created_at", "TIMESTAMP"),
    ("accounts", "adspower_group_id", "VARCHAR(32)"),
    ("accounts", "adspower_fingerprint", "TEXT"),
    ("accounts", "mail_uid_last", "INTEGER"),
    ("accounts", "mail_checked_at", "TIMESTAMP"),
    ("accounts", "mail_error", "VARCHAR(255)"),
    ("accounts", "mail_error_at", "TIMESTAMP"),
    ("accounts", "mail_error_count", "INTEGER DEFAULT 0"),
    ("accounts", "mail_wipe_due_at", "TIMESTAMP"),
    ("accounts", "mail_wipe_done_at", "TIMESTAMP"),
    ("accounts", "mail_wipe_error", "VARCHAR(255)"),
    ("accounts", "mail_wipe_attempts", "INTEGER DEFAULT 0"),
    ("accounts", "buyer_note", "TEXT"),
    ("accounts", "auto_link", "BOOLEAN DEFAULT FALSE"),
    ("accounts", "auto_link_at", "TIMESTAMP"),
    ("accounts", "reg_plz", "VARCHAR(16)"),
    ("accounts", "reg_proxy", "VARCHAR(255)"),
    ("accounts", "auto_send", "BOOLEAN DEFAULT FALSE"),
    ("accounts", "auto_send_at", "TIMESTAMP"),
    ("accounts", "auto_send_error", "VARCHAR(255)"),
    ("accounts", "activation_country", "VARCHAR(4)"),
    ("accounts", "activation_phone", "VARCHAR(32)"),
    ("accounts", "activation_phone_cost", "DOUBLE PRECISION"),
    ("accounts", "activation_verified_at", "TIMESTAMP"),
    ("accounts", "activation_state", "VARCHAR(24)"),
    ("accounts", "activation_error", "VARCHAR(255)"),
    ("accounts", "activation_updated_at", "TIMESTAMP"),
    ("accounts", "activation_attempts", "INTEGER DEFAULT 0"),
    ("accounts", "activation_cooldown_until", "TIMESTAMP"),
    ("accounts", "activation_price_candidates", "TEXT"),
    ("accounts", "dialog_state", "VARCHAR(24)"),
    ("accounts", "dialog_error", "VARCHAR(500)"),
    ("accounts", "dialog_updated_at", "TIMESTAMP"),
    ("accounts", "gifted_from_id", "INTEGER"),
    ("accounts", "gifted_at", "TIMESTAMP"),
    ("mail_messages", "registration_links", "TEXT"),
    ("mail_messages", "support_outcome", "VARCHAR(16)"),
    ("mail_messages", "registration_stage", "VARCHAR(16)"),
    ("mail_messages", "ad_numbers", "TEXT"),
    ("mail_messages", "ad_titles", "TEXT"),
    ("mail_messages", "listing_nick", "VARCHAR(120)"),
    ("mail_messages", "listing_titles", "TEXT"),
    ("mail_messages", "ad_id", "VARCHAR(32)"),
    ("mail_messages", "ad_price", "VARCHAR(32)"),
    ("mail_messages", "account_action", "VARCHAR(255)"),
    ("mail_messages", "is_notified", "BOOLEAN DEFAULT FALSE"),
    ("support_tickets", "confirmed", "BOOLEAN DEFAULT FALSE"),
    ("users", "telegram_id", "VARCHAR(32)"),
    ("users", "adspower_api_url", "VARCHAR(255)"),
    ("users", "adspower_api_key", "VARCHAR(255)"),
    ("users", "adspower_group_name", "VARCHAR(120)"),
    ("users", "xrocket_api_token", "VARCHAR(255)"),
    ("users", "xrocket_webhook_secret", "VARCHAR(255)"),
    ("users", "ads_enabled", "BOOLEAN DEFAULT TRUE"),
    ("users", "paypal_enabled", "BOOLEAN DEFAULT TRUE"),
    ("users", "must_change_password", "BOOLEAN DEFAULT FALSE"),
    ("proxies", "owner_id", "INTEGER"),
    ("proxies", "purpose", "VARCHAR(16) DEFAULT 'ads'"),
    ("proxies", "reg_priority", "INTEGER DEFAULT 0"),
]


def alter_statement(table, column, sqltype):
    """Команда для ручного выполнения от владельца таблицы."""
    return f'alter table {table} add column if not exists {column} {sqltype};'


def _columns(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def _add(engine, table, column, sqltype):
    """Добавляет колонку.

    IF NOT EXISTS не используем: его не понимает SQLite (локальный запуск).
    Гонку нескольких воркеров gunicorn закрывает проверка после ошибки —
    если колонка появилась, значит её успел добавить сосед, это успех.
    """
    with engine.begin() as connection:
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sqltype}"))


def ensure_columns(engine):
    """Добавляет недостающие колонки.

    Возвращает (added, failed). Каждую колонку добавляем отдельно, чтобы
    отказ по правам не мешал остальным.
    """
    added, failed = [], []
    try:
        tables = set(inspect(engine).get_table_names())
    except Exception:  # noqa: BLE001 — нет доступа к метаданным, молча выходим
        return added, failed

    for table, column, sqltype in MISSING_COLUMNS:
        if table not in tables:
            continue
        try:
            if column in _columns(engine, table):
                continue
            _add(engine, table, column, sqltype)
            added.append(f"{table}.{column}")
        except Exception as error:  # noqa: BLE001 — права/таймаут/заблокированная таблица
            if column in _columns(engine, table):
                continue  # колонку добавил параллельный воркер — это успех
            failed.append((f"{table}.{column}", str(error).splitlines()[0],
                           alter_statement(table, column, sqltype)))
    return added, failed
