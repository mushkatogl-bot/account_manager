#!/usr/bin/env bash
# Возвращает таблицы и последовательности владельцу приложения и доводит
# схему до актуального состояния.
#
# Нужно после восстановления дампа, снятого с Render: pg_restore от роли
# postgres оставляет таблицы за postgres, а приложение подключается как
# account_manager и не может добавить недостающую колонку — сервисы
# зацикливаются на рестарте с InsufficientPrivilege.
#
# Идемпотентно: можно запускать сколько угодно раз.
#
#   sudo bash deploy/fix_db_ownership.sh
#
set -euo pipefail

DB_NAME="${DB_NAME:-account_manager}"
DB_USER="${DB_USER:-account_manager}"

if [ "$(id -u)" != "0" ]; then
  echo "запускать от root: sudo bash $0" >&2
  exit 1
fi

echo "1. владельцем таблиц делаем ${DB_USER}"
sudo -u postgres psql -d "$DB_NAME" -tAqc "
  select 'alter table public.' || quote_ident(tablename) || ' owner to ${DB_USER};'
  from pg_tables
  where schemaname = 'public' and tableowner <> '${DB_USER}'
" | sudo -u postgres psql -d "$DB_NAME" -q

echo "2. владельцем последовательностей тоже ${DB_USER}"
sudo -u postgres psql -d "$DB_NAME" -tAqc "
  select 'alter sequence public.' || quote_ident(sequencename) || ' owner to ${DB_USER};'
  from pg_sequences
  where schemaname = 'public' and sequenceowner <> '${DB_USER}'
" | sudo -u postgres psql -d "$DB_NAME" -q

echo "3. недостающие колонки (то же, что делает приложение при старте)"
# список должен совпадать с app/migrations.py: MISSING_COLUMNS
sudo -u postgres psql -d "$DB_NAME" -v ON_ERROR_STOP=1 -q -c "
  alter table if exists shop_orders add column if not exists pay_link varchar(255);
  alter table if exists shop_settings add column if not exists emoji_icons text;
" || echo "  (часть колонок могла уже быть добавлена приложением — это нормально)"

echo "4. что теперь принадлежит приложению:"
sudo -u postgres psql -d "$DB_NAME" -c "
  select tablename as table, tableowner as owner from pg_tables
  where schemaname = 'public' order by tablename;
"

echo "5. рестарт сервисов"
systemctl restart account-manager account-manager-bot
sleep 3
systemctl is-active account-manager account-manager-bot

echo
echo "готово. если что-то из сервисов не active — смотри:"
echo "  journalctl -u account-manager-bot -n 30 --no-pager"
