from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from config import Config

db = SQLAlchemy()
login_manager = LoginManager()


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)

    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Пожалуйста, войдите, чтобы получить доступ."

    from app import routes, auth, admin, accounting, shop_views, adspower_views, mail_views, agent_api, reg_views
    app.register_blueprint(shop_views.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(routes.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(accounting.bp)
    app.register_blueprint(adspower_views.bp)
    app.register_blueprint(mail_views.bp)
    app.register_blueprint(agent_api.bp)
    app.register_blueprint(reg_views.bp)
    # терпимость к хвостовой точке в URL вебхука xRocket
    shop_views.install_path_tolerance(app)

    with app.app_context():
        db.create_all()
        # create_all не дописывает колонки существующим таблицам.
        # Неудачу (например, таблицы принадлежат другой роли) не считаем
        # фатальной: без этой колонки работает только витрина-косметика,
        # а падать всему сайту из-за миграции нельзя.
        from app.migrations import ensure_columns
        added, failed = ensure_columns(db.engine)
        for name in added:
            print(f"ℹ️ Добавлена колонка {name}")
        for name, reason, command in failed:
            print(f"⚠️ Не удалось добавить {name}: {reason}\n"
                  f"   Выполни от владельца таблиц, например:\n"
                  f"   sudo -u postgres psql -d account_manager -c \"{command}\"")

        # ==================================================
        # ВРЕМЕННО: автосоздание двух пользователей
        # После первого деплоя — УБРАТЬ этот блок!
        # ==================================================
        from app.models import User
        from werkzeug.security import generate_password_hash

        users_to_create = [
            {"username": "admin", "password": "Pass79461355!", "role": "admin"},
            {"username": "MAX",   "password": "Mn558899",      "role": "user"},
        ]

        for u in users_to_create:
            existing = User.query.filter_by(username=u["username"]).first()
            if not existing:
                new_user = User(
                    username=u["username"],
                    password_hash=generate_password_hash(u["password"]),
                    role=u["role"],
                )
                db.session.add(new_user)
                print(f"✅ Создан пользователь: {u['username']} ({u['role']})")
            else:
                print(f"ℹ️ Пользователь {u['username']} уже существует")

        db.session.commit()
        # ==================================================
        # КОНЕЦ временного блока
        # ==================================================

    return app