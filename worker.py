"""Точка запуска Telegram-воркера витрины (Render Background Worker).

Стартовая команда в Render: python worker.py
Воркер не поднимает HTTP-сервер: он опрашивает Telegram и выдаёт файлы.
"""
from app import create_app
from app.shopbot import run


app = create_app()

if __name__ == "__main__":
    with app.app_context():
        run()
