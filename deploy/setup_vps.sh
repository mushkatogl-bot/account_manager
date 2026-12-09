#!/usr/bin/env bash
# Установка Account Manager на VPS Timeweb (Ubuntu 24.04, Амстердам).
# Запуск: bash /root/setup_vps.sh
# Повторный запуск безопасен: шаги пропускаются, если уже выполнены.
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive

DOMAIN="account-manager.com.ru"
APP_DIR="/srv/account_manager"
REPO="https://github.com/mushkatogl-bot/account_manager.git"
DB_NAME="account_manager"
DB_USER="account_manager"

step() { echo ""; echo "=== $* ==="; }
die()  { echo "ОШИБКА: $*" >&2; exit 1; }

# ---------------------------------------------------------------- 1. APT
step "1. Зеркала Ubuntu (timeweb-зеркало из AMS недоступно)"
cat > /etc/apt/sources.list.d/ubuntu.sources <<'SOURCES'
Types: deb
URIs: http://archive.ubuntu.com/ubuntu
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu
Suites: noble-security
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
SOURCES

# Чистим любые прежние записи PGDG: два Signed-By для одного источника
# ломают apt целиком (именно так и произошло при первом запуске).
clean_pgdg() {
  grep -rl 'apt\.postgresql\.org' /etc/apt/sources.list.d/ 2>/dev/null \
    | xargs -r rm -f
  rm -f /etc/apt/keyrings/postgresql.gpg /etc/apt/keyrings/pgdg.gpg \
        /usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg 2>/dev/null
}
clean_pgdg

apt-get update -qq || die "apt-get update не прошёл"

step "2. Базовые пакеты"
apt-get install -y -qq nginx git curl ca-certificates gnupg unzip \
  python3 python3-venv python3-pip certbot python3-certbot-nginx \
  postgresql-common fonts-dejavu-core >/dev/null || die "не удалось поставить пакеты"

# ---------------------------------------------------------------- 2. PostgreSQL 18
step "3. PostgreSQL 18 (дамп Render снят 18-й версией)"
# Репозиторий PGDG настраивает штатный скрипт из пакета postgresql-common.
# Свой .list и свой keyring не создаём: два Signed-By для одного источника
# ломают apt целиком.
if [ ! -f /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh ]; then
  die "нет /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh - переустанови postgresql-common"
fi
yes '' | /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y >/dev/null 2>&1
apt-get update -qq || die "apt-get update не прошёл (PGDG)"
apt-get install -y -qq postgresql-18 postgresql-client-18 >/dev/null || die "postgresql-18 не поставился"

# pgdg тянет за собой cluster 18, но стандартный пакет мог оставить cluster 16
# на том же порту 5432. Оставляем только 18-й.
PG_MAJOR=$(pg_lsclusters -h 2>/dev/null | awk '$2=="18"{print $1; exit}')
if [ -n "$PG_MAJOR" ]; then
  pg_lsclusters -h | awk '$2!="18"{print $1, $2}' | while read -r name ver; do
    echo "останавливаю и удаляю cluster $ver ($name)"
    pg_dropcluster --stop "$ver" "$name" || true
  done
  pg_ctlcluster 18 main start || true
fi

psql --version
systemctl enable --now postgresql >/dev/null 2>&1
systemctl is-active --quiet postgresql || die "postgresql не запущен"

# Подбираем параметры под 1 ГБ RAM.
sudo -u postgres psql -v ON_ERROR_STOP=1 <<'SQL'
ALTER SYSTEM SET shared_buffers = '128MB';
ALTER SYSTEM SET effective_cache_size = '512MB';
ALTER SYSTEM SET work_mem = '4MB';
ALTER SYSTEM SET maintenance_work_mem = '32MB';
ALTER SYSTEM SET max_connections = 60;
SQL
systemctl restart postgresql
sleep 2
systemctl is-active --quiet postgresql || die "postgresql не перезапустился"

# ---------------------------------------------------------------- 3. Swap
step "4. Файл подкачки (страховка для 1 ГБ RAM)"
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null \
    && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
free -m | awk '/Swap/ {print "swap: " $2 " MB"}'

# ---------------------------------------------------------------- 4. База
step "5. Пользователь и база данных"
# При повторном запуске берём существующий пароль, чтобы .env не рассинхронизировался.
DB_PASS=$(openssl rand -hex 16)
if [ -f "${APP_DIR}/.env" ]; then
  EXISTING=$(sed -n "s|^DATABASE_URL=.*://[^:]*:\([^@]*\)@.*$|\1|p" "${APP_DIR}/.env" | head -1)
  [ -n "$EXISTING" ] && DB_PASS="$EXISTING"
fi
sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
  ELSE
    ALTER ROLE ${DB_USER} WITH LOGIN PASSWORD '${DB_PASS}';
  END IF;
END \$\$;
SELECT 'CREATE DATABASE ${DB_NAME} OWNER ${DB_USER}'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '${DB_NAME}')\gexec
GRANT ALL PRIVILEGES ON DATABASE ${DB_NAME} TO ${DB_USER};
SQL

# ---------------------------------------------------------------- 5. Приложение
step "6. Код приложения"
mkdir -p "${APP_DIR}"
if [ -d "${APP_DIR}/app/.git" ]; then
  git -C "${APP_DIR}/app" fetch -q origin && git -C "${APP_DIR}/app" reset -q --hard origin/main
else
  rm -rf "${APP_DIR}/app"
  git clone -q "$REPO" "${APP_DIR}/app" || die "git clone не прошёлся"
fi
git -C "${APP_DIR}/app" log -1 --oneline

python3 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/pip" install -q --upgrade pip
"${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/app/requirements.txt" \
  || die "pip install не прошёлся"

# ---------------------------------------------------------------- 6. Окружение
step "7. Файл секретов ${APP_DIR}/.env"
ENV_FILE="${APP_DIR}/.env"
if [ -f "$ENV_FILE" ]; then
  echo ".env уже существует — не трогаю, секреты сохранены."
  chmod 600 "$ENV_FILE"
else
  cat > "$ENV_FILE" <<ENV
DATABASE_URL=postgresql+psycopg://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}
SECRET_KEY=$(openssl rand -hex 32)
PUBLIC_BASE_URL=https://${DOMAIN}
TELEGRAM_BOT_TOKEN=
XROCKET_API_TOKEN=
XROCKET_WEBHOOK_SECRET=
XROCKET_ASSET=USDT
SHOP_RESERVE_MINUTES=15
ENV
  chmod 600 "$ENV_FILE"
  echo "Создан ${ENV_FILE}. Три токена пока пустые — их заполнишь в консоли:"
  echo "    nano ${ENV_FILE}"
fi

# ---------------------------------------------------------------- 7. Службы
step "8. Системные службы (сайт и бот)"
cat > /etc/systemd/system/account-manager.service <<UNIT
[Unit]
Description=Account Manager (web)
After=network.target postgresql.service
[Service]
WorkingDirectory=${APP_DIR}/app
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/venv/bin/gunicorn -w 2 -k gthread --threads 2 -b 127.0.0.1:8080 --timeout 60 run:app
Restart=always
RestartSec=3
User=root
[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/account-manager-bot.service <<UNIT
[Unit]
Description=Account Manager (Telegram bot)
After=network.target postgresql.service
[Service]
WorkingDirectory=${APP_DIR}/app
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/venv/bin/python worker.py
Restart=always
RestartSec=5
User=root
[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable account-manager >/dev/null 2>&1
systemctl restart account-manager
sleep 3
systemctl is-active --quiet account-manager && echo "web: running" || echo "web: НЕ запущен (см. journalctl -u account-manager)"

# Бот стартуем только если токен уже заполнен.
if grep -q '^TELEGRAM_BOT_TOKEN=..*' "$ENV_FILE"; then
  systemctl enable account-manager-bot >/dev/null 2>&1
  systemctl restart account-manager-bot
  sleep 2
  systemctl is-active --quiet account-manager-bot && echo "bot: running" || echo "bot: НЕ запущен"
else
  echo "bot: токен пустой, служба включится после заполнения .env"
fi

# ---------------------------------------------------------------- 8. Nginx + TLS
step "9. Nginx и HTTPS"
cat > /etc/nginx/sites-available/account-manager <<'NGINX'
server {
    listen 80;
    listen [::]:80;
    server_name account-manager.com.ru;

    location /.well-known/acme-challenge/ { root /var/www/html; }

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}
NGINX
ln -sf /etc/nginx/sites-available/account-manager /etc/nginx/sites-enabled/account-manager
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

if [ ! -d /etc/letsencrypt/live/${DOMAIN} ]; then
  certbot --nginx -d "${DOMAIN}" --non-interactive --agree-tos \
    --register-unsafely-without-email --redirect 2>&1 | tail -5
else
  echo "сертификат уже есть"
fi

# ---------------------------------------------------------------- 9. Файрвол
step "10. Файрвол (только SSH, HTTP, HTTPS)"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow OpenSSH >/dev/null
ufw allow 'Nginx Full' >/dev/null
ufw --force enable >/dev/null
ufw status | head -8

echo ""
echo "=== ГОТОВО ==="
echo "Сайт:      https://${DOMAIN}"
echo "Webhook xRocket: https://${DOMAIN}/webhooks/xrocket"
echo "Дальше:    nano ${ENV_FILE}   (вписать 3 токена)"
echo "           systemctl restart account-manager account-manager-bot"
