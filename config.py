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