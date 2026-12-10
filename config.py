import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "fgfgfgjhdjshdjhdjs667878")

    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL",
        "sqlite:///" + os.path.join(BASE_DIR, "instance", "app.db")
    )

    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # --- Telegram-бот и xRocket Pay (витрина) ---
    # Секреты берутся только из окружения Render, никогда из кода.
    TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    XROCKET_API_TOKEN = os.environ.get("XROCKET_API_TOKEN", "")
    XROCKET_WEBHOOK_SECRET = os.environ.get("XROCKET_WEBHOOK_SECRET", "")
    XROCKET_BASE_URL = os.environ.get(
        "XROCKET_BASE_URL", "https://pay.api.xrocket.exchange"
    )
    XROCKET_ASSET = os.environ.get("XROCKET_ASSET", "USDT")
    SHOP_RESERVE_MINUTES = int(os.environ.get("SHOP_RESERVE_MINUTES", "15"))
    # Telegram id владельца витрины: только он может привязывать кастомные
    # эмодзи командой /emoji (их id приходят в его же сообщениях).
    TELEGRAM_OWNER_ID = os.environ.get("TELEGRAM_OWNER_ID", "")
    # Публичный канал магазина: ссылка на кнопку «Канал» в боте.
    TELEGRAM_CHANNEL_URL = os.environ.get("TELEGRAM_CHANNEL_URL", "https://t.me/KASelfregs_TOP_Only")
    # Публичный базовый URL сайта — для callback и deep-link'ов бота.
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "")

    # --- AdsPower / Ads Browser (Local API) ---
    # Адрес локального API. Пока не задан — интеграция выключена: кнопка
    # на сайте честно говорит «не настроено», а воркер не дёргает сеть.
    # Если Ads Browser запущен на сервере рядом с сайтом — укажите
    # http://127.0.0.1:50325. Если на другом компьютере — адрес туннеля.
    ADSPOWER_API_URL = os.environ.get("ADSPOWER_API_URL", "").rstrip("/")
    # API Key из AdsPower (Settings → API). Пусто — если проверка выключена.
    ADSPOWER_API_KEY = os.environ.get("ADSPOWER_API_KEY", "")
    # Куки какого домена забирать из профиля. Пусто — забирать все.
    ADSPOWER_COOKIE_DOMAIN = os.environ.get(
        "ADSPOWER_COOKIE_DOMAIN", "kleinanzeigen.de"
    )
    # Группа, в которую складываются новые профили.
    ADSPOWER_GROUP_NAME = os.environ.get("ADSPOWER_GROUP_NAME", "Online")    # Площадка профиля.
    ADSPOWER_PLATFORM = os.environ.get("ADSPOWER_PLATFORM", "kleinanzeigen.de")
    # Сколько прокси проверять при выдаче, если первая не открывает Кляза.
    PROXY_CHECK_TRIES = int(os.environ.get("PROXY_CHECK_TRIES", "8"))
    # Через сколько минут после выдачи заказа удалять профиль AdsPower.
    ADSPOWER_DELETE_AFTER_MINUTES = int(
        os.environ.get("ADSPOWER_DELETE_AFTER_MINUTES", "60")
    )

    # --- Почта (IMAP): GMX / WEB.DE ---
    # Опрос включён. Выключается MAIL_POLL_ENABLED=0.
    MAIL_POLL_ENABLED = os.environ.get("MAIL_POLL_ENABLED", "1") not in ("0", "false", "False")
    # Какие вкладки опрашивать. «pending» — ожидание, «sold» — проданные
    # (у них нужны только письма о новых объявлениях).
    MAIL_POLL_TABS = os.environ.get("MAIL_POLL_TABS", "pending,sold")
    # Как часто перепроверять один ящик (минуты). Не частим: GMX не любит
    # частые логины и может временно закрыть доступ.
    MAIL_POLL_EVERY_MINUTES = int(os.environ.get("MAIL_POLL_EVERY_MINUTES", "20"))
    # Проданные аккаунты опрашиваем реже — раз в 3 часа.
    MAIL_SOLD_EVERY_MINUTES = int(os.environ.get("MAIL_SOLD_EVERY_MINUTES", "180"))
    # Сколько ящиков за один проход воркера (защита от лавины логинов).
    MAIL_MAX_PER_CYCLE = int(os.environ.get("MAIL_MAX_PER_CYCLE", "8"))
    # Сколько часов не трогать ящик после ошибки входа.
    MAIL_AUTH_BACKOFF_HOURS = float(os.environ.get("MAIL_AUTH_BACKOFF_HOURS", "6"))
    # Пауза всего опроса, если почтовый сервер намекнул на лимит (минуты).
    MAIL_PAUSE_MINUTES = int(os.environ.get("MAIL_PAUSE_MINUTES", "60"))
    # Канал (или chat_id) для сообщений о новых объявлениях проданных аккаунтов.
    MAIL_LISTING_CHANNEL = os.environ.get("MAIL_LISTING_CHANNEL", "").strip()
    # Слать новые письма владельцу в Telegram.
    MAIL_NOTIFY_TELEGRAM = os.environ.get("MAIL_NOTIFY_TELEGRAM", "1") not in ("0", "false", "False")
    # Как часто воркер заходит в почту (секунды).
    MAIL_CYCLE_SECONDS = int(os.environ.get("MAIL_CYCLE_SECONDS", "120"))
    # Тестовый режим: опрашивать только этот ящик (пусто — обычный режим).
    MAIL_POLL_TEST_EMAIL = os.environ.get("MAIL_POLL_TEST_EMAIL", "").strip()

    # --- bob-sms: покупка номеров для регистрации ---
    # Ключ API. Пусто — покупка номеров выключена.
    BOB_SMS_API_KEY = os.environ.get("BOB_SMS_API_KEY", "").strip()
    # Какие провайдеры разрешены (через запятую). По умолчанию только bob.
    BOB_ALLOWED_GATEWAYS = os.environ.get("BOB_ALLOWED_GATEWAYS", "bob")
    # Максимальная цена номера, $.
    BOB_MAX_PRICE = float(os.environ.get("BOB_MAX_PRICE", "0.6"))
    # Сервис и страна для покупки.
    BOB_SERVICE = os.environ.get("BOB_SERVICE", "kleinanzeigen")
    BOB_COUNTRY = os.environ.get("BOB_COUNTRY", "DE")

    # --- Автоматическая регистрация (агент на ПК) ---
    # Агент забирает задачи у сайта. Ключ — общий секрет.
    AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "").strip()
    # Сколько минут ждать письмо с первой ссылкой, прежде чем сдаться.
    REG_WAIT_FIRST_LINK_MINUTES = int(
        os.environ.get("REG_WAIT_FIRST_LINK_MINUTES", "10")
    )

    # --- Отдельный бот для почтовых оповещений ---
    # Токен нового бота от @BotFather. Пусто — шлём через основного бота.
    MAIL_BOT_TOKEN = os.environ.get("MAIL_BOT_TOKEN", "").strip()
    # Кому шлём. Пусто — TELEGRAM_OWNER_ID (id в личке одинаков для всех ботов).
    MAIL_BOT_CHAT_ID = os.environ.get("MAIL_BOT_CHAT_ID", "").strip()