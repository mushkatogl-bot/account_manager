"""Воркер бота @KL_toVaro4ka_bot: ссылка Kleinanzeigen -> пост в канал."""
import logging

from app import create_app
from app.ka_bot import run


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

app = create_app()

if __name__ == "__main__":
    with app.app_context():
        run()
