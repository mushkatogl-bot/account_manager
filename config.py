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
    # --- Реферальная программа витрины ---
    REFERRAL_RATE = float(os.environ.get("REFERRAL_RATE", "0.05"))
    REFERRAL_HOLD_HOURS = int(os.environ.get("REFERRAL_HOLD_HOURS", "48"))
    REFERRAL_ATTRIBUTION_DAYS = int(os.environ.get("REFERRAL_ATTRIBUTION_DAYS", "90"))
    REFERRAL_MIN_WITHDRAWAL = float(os.environ.get("REFERRAL_MIN_WITHDRAWAL", "10"))
    # Автовывод персональным чеком xRocket. По умолчанию ВЫКЛ: включаем
    # только после проверки режима приложения и тестового выпуска/погашения.
    REFERRAL_AUTO_PAYOUTS = os.environ.get("REFERRAL_AUTO_PAYOUTS", "0") in (
        "1", "true", "True", "yes", "on"
    )
    # Автопроверка выпущенных чеков и ручных заявок в воркере (секунды).
    REFERRAL_RECONCILE_SECONDS = int(os.environ.get("REFERRAL_RECONCILE_SECONDS", "60"))
    # Имя бота для реферальной ссылки; пусто — узнаём через getMe.
    TELEGRAM_BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    SHOP_RESERVE_MINUTES = int(os.environ.get("SHOP_RESERVE_MINUTES", "15"))
    # Telegram id владельца витрины: только он может привязывать кастомные
    # эмодзи командой /emoji (их id приходят в его же сообщениях).
    TELEGRAM_OWNER_ID = os.environ.get("TELEGRAM_OWNER_ID", "")
    # Публичный канал магазина: ссылка на кнопку «Канал» в боте.
    TELEGRAM_CHANNEL_URL = os.environ.get("TELEGRAM_CHANNEL_URL", "https://t.me/KASelfregs_TOP_Only")
    TELEGRAM_SUBSCRIPTION_CHANNEL_ID = os.environ.get("TELEGRAM_SUBSCRIPTION_CHANNEL_ID", "").strip()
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
    # Проверять прокси перед выдачей (в тестах выключается).
    PROXY_VALIDATE = os.environ.get("PROXY_VALIDATE", "1") not in ("0", "false", "False")
    # Через сколько минут после выдачи заказа удалять профиль AdsPower.
    ADSPOWER_DELETE_AFTER_MINUTES = int(
        os.environ.get("ADSPOWER_DELETE_AFTER_MINUTES", "60")
    )

    # --- Почта (IMAP): GMX / WEB.DE ---
    # Опрос включён. Выключается MAIL_POLL_ENABLED=0.
    MAIL_POLL_ENABLED = os.environ.get("MAIL_POLL_ENABLED", "1") not in ("0", "false", "False")
    # Какие вкладки опрашивать. «pending» — ожидание, «working» — в работе
    # (чтобы видеть блокировки/удаления у живых аккаунтов), «sold» — проданные
    # (у них нужны только письма о новых объявлениях).
    MAIL_POLL_TABS = os.environ.get("MAIL_POLL_TABS", "pending,working,sold")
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
    # Ручная пауза опроса до указанного времени (ISO, UTC), например
    # 2026-12-11T12:00:00. Пусто — без ручной паузы.
    MAIL_PAUSE_UNTIL = os.environ.get("MAIL_PAUSE_UNTIL", "").strip()
    # Канал (или chat_id) для сообщений о новых объявлениях проданных аккаунтов.
    MAIL_LISTING_CHANNEL = os.environ.get("MAIL_LISTING_CHANNEL", "").strip()
    # Слать новые письма владельцу в Telegram.
    MAIL_NOTIFY_TELEGRAM = os.environ.get("MAIL_NOTIFY_TELEGRAM", "1") not in ("0", "false", "False")
    # Как часто воркер заходит в почту (секунды).
    MAIL_CYCLE_SECONDS = int(os.environ.get("MAIL_CYCLE_SECONDS", "120"))
    # Тестовый режим: опрашивать только этот ящик (пусто — обычный режим).
    MAIL_POLL_TEST_EMAIL = os.environ.get("MAIL_POLL_TEST_EMAIL", "").strip()
    # Пауза между ящиками при ручной проверке (секунды). GMX не любит
    # частые входы подряд и начинает отбивать таймаутом.
    MAIL_CHECK_DELAY = float(os.environ.get("MAIL_CHECK_DELAY", "2.5"))

    # Ответы с сайта: редко и с жёстким дневным лимитом на пользователя.
    MAIL_REPLY_MAX_PER_DAY = int(os.environ.get("MAIL_REPLY_MAX_PER_DAY", "2"))
    # Сколько ящиков проверять за один запрос массовой проверки.
    MAIL_CHECK_CHUNK = int(os.environ.get("MAIL_CHECK_CHUNK", "3"))

    # Стирание входящих и отправленных у проданного аккаунта: разово, через
    # N минут после оплаты. Ошибки входа повторяем с паузой, но не бесконечно.
    MAIL_WIPE_DELAY_MINUTES = int(os.environ.get("MAIL_WIPE_DELAY_MINUTES", "2"))
    MAIL_WIPE_RETRY_MINUTES = int(os.environ.get("MAIL_WIPE_RETRY_MINUTES", "30"))

    # --- Отдельный бот для почтовых оповещений ---
    # Токен нового бота от @BotFather. Пусто — шлём через основного бота.
    MAIL_BOT_TOKEN = os.environ.get("MAIL_BOT_TOKEN", "").strip()
    # Кому шлём. Пусто — TELEGRAM_OWNER_ID (id в личке одинаков для всех ботов).
    MAIL_BOT_CHAT_ID = os.environ.get("MAIL_BOT_CHAT_ID", "").strip()

    # --- Бот @KL_toVaro4ka_bot: ссылка Kleinanzeigen -> пост в канал ---
    KA_BOT_TOKEN = os.environ.get("KA_BOT_TOKEN", "").strip()
    KA_CHANNEL_ID = os.environ.get("KA_CHANNEL_ID", "").strip()
    # Отдельный канал для ссылок Vinted (бот @KL_toVaro4ka_bot админ в нём).
    VINTED_CHANNEL_ID = os.environ.get("VINTED_CHANNEL_ID", "-1004437766990").strip()
    # Резидентная прокси для запросов к Vinted (пусто — напрямую с сервера).
    VINTED_PROXY = os.environ.get("VINTED_PROXY", "").strip()
    # Кому можно присылать ссылки (id через запятую). Пусто — TELEGRAM_OWNER_ID.
    KA_BOT_ALLOWED_IDS = os.environ.get("KA_BOT_ALLOWED_IDS", "").strip()

    # --- DuoPlus: облачный телефон для автоматической регистрации KA ---
    DUOPLUS_API_URL = os.environ.get(
        "DUOPLUS_API_URL", "https://openapi.duoplus.cn"
    ).rstrip("/")
    DUOPLUS_API_KEY = os.environ.get("DUOPLUS_API_KEY", "").strip()
    DUOPLUS_PHONE_ID = os.environ.get("DUOPLUS_PHONE_ID", "").strip()
    # Можно несколько облачных телефонов через запятую — воркер чередует их.
    DUOPLUS_PHONE_IDS = os.environ.get(
        "DUOPLUS_PHONE_IDS", os.environ.get("DUOPLUS_PHONE_ID", "")
    ).strip()
    # --- GhostX Proxy API: мобильные премиум-прокси DE для регистрации KA ---
    GHOSTX_API_URL = os.environ.get(
        "GHOSTX_API_URL", "https://api.ghostxproxy.com/v1"
    ).rstrip("/")
    GHOSTX_API_KEY = os.environ.get("GHOSTX_API_KEY", "").strip()
    GHOSTX_COUNTRY = os.environ.get("GHOSTX_COUNTRY", "DE").strip().upper()
    # Сколько генерировать за один раз и ниже какого свободного остатка
    # воркер сам добирает пул через API.
    GHOSTX_REFILL_BATCH = int(os.environ.get("GHOSTX_REFILL_BATCH", "20"))
    GHOSTX_MIN_FREE = int(os.environ.get("GHOSTX_MIN_FREE", "5"))

    # --- AnyIP: residential DE (Telekom AS3320), sticky-сессии как у Макса ---
    # ANYIP_USER/ANYIP_PASSWORD — proxy-пользователь из дашборда, его хватает
    # для генерации сессий: подставляем уникальный session_* на каждый аккаунт.
    ANYIP_USER = os.environ.get("ANYIP_USER", "").strip()
    ANYIP_PASSWORD = os.environ.get("ANYIP_PASSWORD", "").strip()
    ANYIP_HOST = os.environ.get("ANYIP_HOST", "portal-ru.anyip.io").strip()
    ANYIP_PORT = os.environ.get("ANYIP_PORT", "1080").strip()
    ANYIP_ASN = os.environ.get("ANYIP_ASN", "3320").strip()
    ANYIP_SESSION_MINUTES = os.environ.get(
        "ANYIP_SESSION_MINUTES", "10080"
    ).strip()
    # REST API (тариф, трафик, профили): ключ и team id из dashboard.anyip.io
    ANYIP_API_URL = os.environ.get(
        "ANYIP_API_URL", "https://dashboard.anyip.io"
    ).rstrip("/")
    ANYIP_API_KEY = os.environ.get("ANYIP_API_KEY", "").strip()
    ANYIP_TEAM_ID = os.environ.get("ANYIP_TEAM_ID", "").strip()
    ANYIP_REFILL_BATCH = int(os.environ.get("ANYIP_REFILL_BATCH", "100"))
    # Чем пополнять пул регистрации: anyip (residential DE) или ghostx (mobile).
    REGISTER_PROXY_PROVIDER = os.environ.get(
        "REGISTER_PROXY_PROVIDER", "anyip"
    ).strip().lower()
    # Сколько ждать письмо KA после регистрации в приложении (секунды).
    # Если за это время не пришло — меняем прокси и пробуем снова.
    KA_AUTO_MAIL_TIMEOUT = int(os.environ.get("KA_AUTO_MAIL_TIMEOUT", "90"))
    # Задержка перед открытием второй ссылки в стартовой вкладке AdsPower (сек).
    ADS_LINK_DELAY_SECONDS = int(os.environ.get("ADS_LINK_DELAY_SECONDS", "60"))
    # Открывать ли вторую ссылку в стартовой вкладке профиля AdsPower.
    # По умолчанию НЕТ: KA блокирует аккаунт при таком открытии — грузим
    # только главную страницу Kleinanzeigen.
    ADS_OPEN_SECOND_LINK = os.environ.get(
        "ADS_OPEN_SECOND_LINK", "0"
    ).strip().lower() in ("1", "true", "yes", "on")

    # --- Spanch SMS: активация телефона по второй ссылке ---
    SPANCH_API_URL = os.environ.get(
        "SPANCH_API_URL", "https://spanch-projects.com/api"
    ).strip()
    SPANCH_API_KEY = os.environ.get("SPANCH_API_KEY", "").strip()
    # Сколько секунд ждать SMS с одного номера, прежде чем брать следующий.
    ACTIVATION_SMS_WAIT_SECONDS = int(
        os.environ.get("ACTIVATION_SMS_WAIT_SECONDS", "120")
    )
    # Максимум номеров за один цикл; потом пауза.
    ACTIVATION_MAX_NUMBERS = int(os.environ.get("ACTIVATION_MAX_NUMBERS", "4"))
    ACTIVATION_COOLDOWN_MINUTES = int(
        os.environ.get("ACTIVATION_COOLDOWN_MINUTES", "70")
    )
    # Лимиты цены номера по странам (USD).
    ACTIVATION_AUSTRIA_MAX_PRICE = float(
        os.environ.get("ACTIVATION_AUSTRIA_MAX_PRICE", "0.50")
    )
    ACTIVATION_GERMANY_MAX_PRICE = float(
        os.environ.get("ACTIVATION_GERMANY_MAX_PRICE", "1.50")
    )
    # Токен локального воркера авто-диалогов (AdsPower на ПК админа).
    DIALOG_WORKER_TOKEN = os.environ.get(
        "DIALOG_WORKER_TOKEN", "dialog-local-2026"
    ).strip()