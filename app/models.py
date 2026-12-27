from app import db
from flask_login import UserMixin
from datetime import datetime, timedelta
from math import ceil
import json


# ============================================================
# ПОЛЬЗОВАТЕЛИ
# ============================================================
class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(16), default="user")
    can_view_others = db.Column(db.Boolean, default=False)  # видеть чужие аккаунты
    can_edit_others = db.Column(db.Boolean, default=False)  # редактировать чужие
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Telegram-id для почтовых оповещений. В личке совпадает с chat_id,
    # поэтому по нему бот и пишет человеку.
    telegram_id = db.Column(db.String(32), nullable=True)
    # Свой AdsPower у пользователя (другой ПК). Пусто — общий из env.
    adspower_api_url = db.Column(db.String(255), nullable=True)
    # Свой api-key AdsPower (у новых версий он обязателен). Пусто — общий.
    adspower_api_key = db.Column(db.String(255), nullable=True)
    # Группа для новых профилей AdsPower. Пусто — общая из env. Если такой
    # группы нет, профиль создаётся без группы (иначе AdsPower отвечает
    # «группа удалена»).
    adspower_group_name = db.Column(db.String(120), nullable=True)
    # Свой кошелёк xRocket: счёт создаётся его токеном, деньги идут ему.
    # Пусто — общий токен из окружения (витрина владельца).
    xrocket_api_token = db.Column(db.String(255), nullable=True)
    # Секрет вебхука xRocket для этого токена (подпись события).
    xrocket_webhook_secret = db.Column(db.String(255), nullable=True)
    # Выключено — у пользователя нет Ads вообще: карточка профиля, прокси
    # и все кнопки Ads ему недоступны (бот, почта, аккаунты — работают).
    ads_enabled = db.Column(db.Boolean, default=True, nullable=False)
    # Выключено — раздел PayPal скрыт (сам аккаунт при этом могут видеть
    # администраторы, но пользователь его не открывает).
    paypal_enabled = db.Column(db.Boolean, default=True, nullable=False)
    # Первый вход: заставляем задать свой пароль.
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)

    @property
    def paypal_available(self):
        """Показывать ли раздел PayPal. None в старой базе считаем «да»."""
        if self.paypal_enabled is None:
            return True
        return bool(self.paypal_enabled)

    avatar = db.relationship('UserAvatar', uselist=False, cascade='all, delete-orphan')

    @property
    def ads_available(self):
        """Показывать ли разделы Ads. None в старой базе считаем «да».

        Сравнивать через ``is`` нельзя: SQLite отдаёт 0/1, а ``0 is not False``
        истинно — тогда выключенный Ads считался бы включённым.
        """
        if self.ads_enabled is None:
            return True
        return bool(self.ads_enabled)


class UserAvatar(db.Model):
    __tablename__ = 'user_avatars'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    image = db.Column(db.LargeBinary, nullable=False)


# ============================================================
# АККАУНТЫ
# ============================================================
class Account(db.Model):
    __tablename__ = "accounts"

    id = db.Column(db.Integer, primary_key=True)

    # --- Основное ---
    reg_date = db.Column(db.Date, nullable=False)
    reg_time = db.Column(db.String(8), nullable=True)
    email = db.Column(db.String(255), nullable=False)
    email_password = db.Column(db.String(255), nullable=False)
    nick = db.Column(db.String(255), nullable=True)
    account_password = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(64), nullable=True)

    # --- Статус ---
    status = db.Column(db.String(32), default="online", nullable=False)

    # --- ТОП-плашка ---
    is_top = db.Column(db.Boolean, default=False)
    reliability_badge = db.relationship('ReliabilityBadge', uselist=False, cascade='all, delete-orphan')

    # --- Куки ---
    cookies_text = db.Column(db.Text, nullable=True)

    # --- AdsPower / Ads Browser ---
    # Имя профиля в AdsPower = email аккаунта. Здесь кэшируем id профиля,
    # время последней выгрузки куки и факт удаления после продажи.
    adspower_profile_id = db.Column(db.String(64), nullable=True)
    adspower_cookies_at = db.Column(db.DateTime, nullable=True)
    adspower_deleted_at = db.Column(db.DateTime, nullable=True)

    # --- AdsPower: снапшот профиля для воссоздания ---
    # JSON: прокси, логин/пароль площадки, 2FA, группа, теги, отпечаток.
    adspower_snapshot = db.Column(db.Text, nullable=True)
    adspower_created_at = db.Column(db.DateTime, nullable=True)
    adspower_group_id = db.Column(db.String(32), nullable=True)
    # Отпечаток, с которым профиль создали мы (JSON). У ручных профилей пусто.
    adspower_fingerprint = db.Column(db.Text, nullable=True)

    # --- Почта (IMAP) ---
    # UID последнего обработанного письма: опрашиваем только новое.
    mail_uid_last = db.Column(db.Integer, nullable=True)
    mail_checked_at = db.Column(db.DateTime, nullable=True)
    mail_error = db.Column(db.String(255), nullable=True)
    mail_error_at = db.Column(db.DateTime, nullable=True)
    # Сколько раз подряд вход не удался: пауза растёт (30 мин → 2 ч → 6 ч),
    # чтобы исправленный пароль не ждал шесть часов впустую.
    mail_error_count = db.Column(db.Integer, default=0, nullable=True)

    # --- Стирание почты после продажи (входящие + отправленные) ---
    # Ставится при оплате; разово выполняется воркером через несколько минут.
    mail_wipe_due_at = db.Column(db.DateTime, nullable=True)
    mail_wipe_done_at = db.Column(db.DateTime, nullable=True)
    mail_wipe_error = db.Column(db.String(255), nullable=True)
    mail_wipe_attempts = db.Column(db.Integer, default=0, nullable=True)

    # --- Support ---
    support_date = db.Column(db.Date, nullable=True)            # дата отправки письма
    support_text = db.Column(db.Text, nullable=True)            # текст письма
    is_on_pc = db.Column(db.Boolean, default=False)             # аккаунт залогинен на ПК
    screens_sent = db.Column(db.Boolean, default=False)         # скрины отправлены
    payment_sent = db.Column(db.Boolean, default=False)         # оплата отправлена

    # --- Support: Разблокировка ---
    support_action_date = db.Column(db.Date, nullable=True)  # дата
    support_action_time = db.Column(db.String(8), nullable=True)  # время
    is_unlocked = db.Column(db.Boolean, default=False)  # ✅ UNLOCK
    is_all_gesperrt = db.Column(db.Boolean, default=False)  # ❌ ALL Gesperrt
    support_action_comment = db.Column(db.Text, nullable=True)  # маленький комментарий

    # --- Устройство (на чём зареган почтовый ящик) ---
    device_android = db.Column(db.Boolean, default=False)
    device_iphone11 = db.Column(db.Boolean, default=False)
    device_iphone15 = db.Column(db.Boolean, default=False)

    # --- Продажа ---
    for_sale = db.Column(db.Boolean, default=False)
    sold = db.Column(db.Boolean, default=False)
    sold_date = db.Column(db.DateTime, nullable=True)
    sold_price = db.Column(db.Float, nullable=True)

    # --- Работа ---
    is_work = db.Column(db.Boolean, default=False)
    earned_amount = db.Column(db.Float, nullable=True)
    work_started_at = db.Column(db.DateTime, nullable=True)

    # --- Оплата (сумма) ---
    payment_amount = db.Column(db.Float, nullable=True)

    # --- Бухгалтерия: стоимость номера ---
    cost_amount = db.Column(db.Float, nullable=True)  # NULL у старых аккаунтов означает $2
    email_charge = db.relationship('AccountEmailCharge', uselist=False, cascade='all, delete-orphan')
    active_from_registration = db.relationship('ActiveFromRegistration', uselist=False, cascade='all, delete-orphan')

    # --- Pending TOP ---
    pending_since = db.Column(db.DateTime, nullable=True)

    # --- Комментарий ---
    comment = db.Column(db.Text, nullable=True)
    # Комментарий для покупателя: показывается в карточке аккаунта в боте.
    buyer_note = db.Column(db.Text, nullable=True)

    # --- Автоматическая регистрация KA через облачный телефон DuoPlus ---
    # Ссылка подтверждения создана скриптом; PLZ и прокси на момент регистрации.
    auto_link = db.Column(db.Boolean, default=False, nullable=False)
    auto_link_at = db.Column(db.DateTime, nullable=True)
    reg_plz = db.Column(db.String(16), nullable=True)
    reg_proxy = db.Column(db.String(255), nullable=True)
    # Очередь автоотправки ссылок через облачный телефон (галка в «Добавить пачкой»).
    auto_send = db.Column(db.Boolean, default=False, nullable=False)
    auto_send_at = db.Column(db.DateTime, nullable=True)
    auto_send_error = db.Column(db.String(255), nullable=True)

    # --- Активация телефона через облачный телефон + Spanch SMS ---
    # Страна номера: DE (по умолчанию) или AT.
    activation_country = db.Column(db.String(4), nullable=True)
    activation_phone = db.Column(db.String(32), nullable=True)
    activation_phone_cost = db.Column(db.Float, nullable=True)
    activation_verified_at = db.Column(db.DateTime, nullable=True)
    # queued / running / cooldown / verified / profile_error / failed
    activation_state = db.Column(db.String(24), nullable=True)
    activation_error = db.Column(db.String(255), nullable=True)
    activation_updated_at = db.Column(db.DateTime, nullable=True)
    activation_attempts = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    activation_cooldown_until = db.Column(db.DateTime, nullable=True)
    # JSON-список выбранных вручную цен BOB (по порядку попыток).
    activation_price_candidates = db.Column(db.Text, nullable=True)

    # --- Авто-диалог между парой аккаунтов ---
    # queued / running / error / done
    dialog_state = db.Column(db.String(24), nullable=True)
    dialog_error = db.Column(db.String(500), nullable=True)
    dialog_updated_at = db.Column(db.DateTime, nullable=True)

    # --- Подарок: аккаунт передан другому пользователю ---
    # gifted_from_id — кто подарил: доходы уже у нового владельца, а расходы
    # (номер, почта, оплата) остаются на дарителе и получателю не пишутся.
    gifted_from_id = db.Column(db.Integer, nullable=True)
    gifted_at = db.Column(db.DateTime, nullable=True)

    # --- Служебное ---
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    creator = db.relationship("User", foreign_keys=[created_by], lazy=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # --- Связи (с каскадным удалением) ---
    unsubscribes = db.relationship(
        "Unsubscribe",
        backref="account",
        cascade="all, delete-orphan",
        lazy=True,
    )
    support_tickets = db.relationship(
        "SupportTicket",
        backref="account",
        cascade="all, delete-orphan",
        lazy=True,
    )
    status_history = db.relationship(
        "StatusHistory",
        backref="account",
        cascade="all, delete-orphan",
        lazy=True,
    )

    def __repr__(self):
        return f"<Account {self.email} [{self.status}]>"

    @property
    def support_days(self):
        """Дней от письма в ТП до решения ТП"""
        if not self.support_date or not self.support_action_date:
            return None
        delta = self.support_action_date - self.support_date
        return delta.days

    @property
    def support_result_display(self):
        """Текст для тултипа: '✅ UNLOCK через N дней' или '❌ ALL Gesperrt через N дней'"""
        if self.is_unlocked:
            result = "✅ UNLOCK"
        elif self.is_all_gesperrt:
            result = "❌ ALL Gesperrt"
        else:
            return None

        days = self.support_days
        if days is not None:
            return f"{result} через {days} дн."
        return result

    @property
    def status_history_display(self):
        """Краткая история статусов"""
        if not self.status_history:
            return []
        return sorted(self.status_history, key=lambda h: h.changed_at)

    @property
    def shop_ready(self):
        """Можно ли показать аккаунт в боте: выставлен вручную, есть цена и куки."""
        return bool(self.for_sale and not self.sold and self.sold_price and self.cookies_text)

    @property
    def has_profile(self):
        """Есть ли активный профиль AdsPower."""
        return bool((self.adspower_profile_id or "").strip())

    @property
    def has_cookies(self):
        """Есть ли у аккаунта сохранённые куки (cookies_text или из AdsPower)."""
        if self.adspower_cookies_at is not None:
            return True
        raw = (self.cookies_text or "").strip()
        if not raw:
            return False
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return True
        if isinstance(parsed, (list, dict)):
            return bool(parsed)
        return bool(raw)

    @property
    def needs_phone_activation(self):
        """Нужна ли активация телефона: нет профиля, кук и подтверждённого номера."""
        return not (self.has_profile or self.has_cookies or self.activation_verified_at)

    # ============================================================
    # ВКЛАДКИ
    # ============================================================
    @property
    def tab_category(self):
        """
        К какой вкладке относится аккаунт.
        Возвращает: 'work', 'sold', 'invalid', 'working', 'pending'
        Приоритет: work > sold > invalid > working > pending
        """
        # 1. WORK — наивысший приоритет
        if self.is_work:
            return "work"

        # 2. Проданные — по флагу sold, статус описывает только состояние
        if self.sold:
            return "sold"

        # 3. Полностью заблокированные
        if self.status == "ALL gesperrt":
            return "invalid"

        # 4. В работе — топовые
        if self.status in ("unloc online", "unloc online SMS", "TOP online", "Pending TOP", "online OK"):
            return "working"

        # 5. Всё остальное — pending
        return "pending"

    @property
    def is_work_tab(self):
        return self.tab_category == "work"

    @property
    def is_working_tab(self):
        return self.tab_category == "working"

    @property
    def is_pending_tab(self):
        return self.tab_category == "pending"

    @property
    def is_sold_tab(self):
        return self.tab_category == "sold"

    @property
    def is_invalid_tab(self):
        return self.tab_category == "invalid"

    @property
    def is_shop_tab(self):
        # ????????? ??????? ?? ?????: ?? ??????? ?? ??????? ????????.
        return bool(self.for_sale and not self.sold)

    # ============================================================
    # ПОДСВЕТКА PENDING TOP (ОСТАВЬТЕ ОТЗЫВ)
    # ============================================================
    @property
    def _latest_unsubscribe_created_at(self):
        return max(
            (u.created_at for u in self.unsubscribes if u.created_at),
            default=None,
        )

    @property
    def review_time_left_seconds(self):
        """Сколько секунд до напоминания «ОСТАВЬТЕ ОТЗЫВ»."""
        if self.status != "Pending TOP":
            return None
        latest = self._latest_unsubscribe_created_at
        if latest is None:
            return None
        return max(0, ceil(24 * 3600 - (datetime.utcnow() - latest).total_seconds()))

    @property
    def needs_review(self):
        """True, когда после добавления последней отписки прошло 24 часа."""
        return self.review_time_left_seconds == 0

    # ============================================================
    # ВСПОМОГАТЕЛЬНЫЕ СВОЙСТВА (для тултипа)
    # ============================================================
    @property
    def unsubs_count(self):
        return len(self.unsubscribes)

    @property
    def has_unsubs(self):
        return len(self.unsubscribes) > 0

    @property
    def creator_username(self):
        """Имя пользователя, создавшего аккаунт"""
        return self.creator.username if self.creator else "—"

    @property
    def effective_cost(self):
        """Стоимость номера: cost_amount или $2 по умолчанию"""
        return self.cost_amount if self.cost_amount is not None else 2.0

    @property
    def email_cost(self):
        return self.email_charge.amount if self.email_charge else 0.0

    @property
    def is_gifted(self):
        """Аккаунт получен в подарок: номера и почту оплатил даритель."""
        return bool(self.gifted_from_id)

    @property
    def billable_cost(self):
        """Стоимость номера для бухгалтерии владельца.
        Подаренные номера владельцу не пишутся (платил даритель)."""
        return 0.0 if self.is_gifted else self.effective_cost

    @property
    def billable_email_cost(self):
        """Стоимость почты, которая пишется владельцу (0 у подаренных)."""
        return 0.0 if self.is_gifted else self.email_cost

    @property
    def billable_payment(self):
        """Оплата аккаунта в бухгалтерии владельца (0 у подаренных)."""
        return 0.0 if self.is_gifted else (self.payment_amount or 0.0)

    @property
    def has_billable_costs(self):
        """Есть ли у владельца расходы по этому аккаунту."""
        return not self.is_gifted and (
            self.email_charge is not None
            or bool(self.payment_amount)
            or self.cost_amount is not None
        )

    @property
    def total_earned(self):
        """Общая сумма заработка со всех записей"""
        return sum(w.amount for w in self.work_incomes)

    @property
    def work_incomes_count(self):
        """Кол-во записей о заработке"""
        return len(self.work_incomes)

    @property
    def has_support_letter(self):
        """Письмо в ТП отправлено (есть текст + дата)"""
        return bool(self.support_text and self.support_date)

    # ============================================================
    # ТИКЕТЫ ТП
    # ============================================================
    @property
    def tickets_count(self):
        """Кол-во тикетов"""
        return len(self.support_tickets) if self.support_tickets else 0

    @property
    def has_screens(self):
        """Есть ли скрины хотя бы в одном тикете"""
        return any(t.screens_sent for t in self.support_tickets)

    @property
    def mail_confirmed(self):
        """Письмо «обращение получено» пришло — конвертик с галочкой."""
        return any(getattr(t, "confirmed", False) for t in self.support_tickets)

    @property
    def first_ticket_date(self):
        """Дата первого тикета"""
        if not self.support_tickets:
            return None
        return sorted(self.support_tickets, key=lambda t: t.sent_date)[0].sent_date

    @property
    def has_unlock(self):
        """Был ли хоть один UNLOCK"""
        return any(t.outcome == "unlocked" for t in self.support_tickets)

    @property
    def has_all_gesperrt(self):
        """Был ли хоть один ALL Gesperrt"""
        return any(t.outcome == "all_gesperrt" for t in self.support_tickets)

    def latest_support_decision(self, outcome):
        return max(
            (t for t in self.support_tickets if t.outcome == outcome and t.resolved_date),
            key=lambda t: (t.resolved_date, t.letter_number),
            default=None,
        )

    @property
    def unlock_days(self):
        """Сколько дней прошло до последнего UNLOCK (от письма до решения)"""
        ticket = self.latest_support_decision("unlocked")
        return (ticket.resolved_date - ticket.sent_date).days if ticket and ticket.sent_date else None

    @property
    def all_gesperrt_days(self):
        """Сколько дней прошло до последнего ALL Gesperrt"""
        ticket = self.latest_support_decision("all_gesperrt")
        return (ticket.resolved_date - ticket.sent_date).days if ticket and ticket.sent_date else None

    @property
    def adspower_snapshot_data(self):
        """Снапшот профиля в виде dict (или None)."""
        if not self.adspower_snapshot:
            return None
        try:
            data = json.loads(self.adspower_snapshot)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @property
    def can_recreate_profile(self):
        """Можно ли собрать профиль заново.

        Нужен только email: прокси возьмём из снапшота, из пула (если она
        ещё закреплена) или свободную из пула.
        """
        return bool((self.email or "").strip()) and not self.adspower_profile_id


# ============================================================
# ПУЛ ПРОКСИ ДЛЯ ADSPOWER
# ============================================================
class Proxy(db.Model):
    """Одна прокси из пула. На аккаунт выдаётся ровно одна.

    Статусы: free — свободна, busy — выдана аккаунту, used — списана
    после продажи, dead — не работает.
    """

    __tablename__ = "proxies"

    id = db.Column(db.Integer, primary_key=True)
    raw = db.Column(db.Text, nullable=True)              # строка, как её вставили
    proxy_type = db.Column(db.String(16), default="http")
    host = db.Column(db.String(255), nullable=False)
    port = db.Column(db.String(16), nullable=False)
    username = db.Column(db.String(255), nullable=True)
    password = db.Column(db.String(255), nullable=True)
    stats_url = db.Column(db.Text, nullable=True)        # ссылка в [квадратных скобках]
    country = db.Column(db.String(8), default="DE")
    # Назначение пула: ads — обычный пул для AdsPower, reg — отдельный пул
    # для автоматической регистрации KA через облачный телефон (только админ).
    purpose = db.Column(db.String(16), default="ads", server_default="ads", nullable=False)
    status = db.Column(db.String(16), default="free", nullable=False)
    # Резерв под следующие регистрации: такие прокси берутся первыми и
    # не выдаются профилям AdsPower (0 — обычная прокси).
    reg_priority = db.Column(db.Integer, nullable=False, default=0,
                             server_default="0")
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    # Чей это пул: у каждого пользователя свои прокси.
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    assigned_at = db.Column(db.DateTime, nullable=True)
    used_at = db.Column(db.DateTime, nullable=True)

    account = db.relationship(
        "Account",
        backref=db.backref("proxy_record", uselist=False),
        foreign_keys=[account_id],
    )

    @property
    def address(self):
        return f"{self.host}:{self.port}"

    @property
    def session_tag(self):
        """Короткая метка сессии из пароля.

        У bpproxy все прокси делят один host:port, различаются только
        сессией в пароле (`..._session-OiuVcjgI_lifetime-1440`). Без неё
        строки в списке неотличимы.
        """
        import re as _re
        found = _re.search(r"session-([A-Za-z0-9]+)", self.password or "")
        return found.group(1)[:6] if found else ""

    @property
    def masked(self):
        """Адрес без логина и пароля — для показа в интерфейсе."""
        return self.address

    def to_config(self):
        """user_proxy_config для AdsPower."""
        config = {
            "proxy_soft": "other",
            "proxy_type": self.proxy_type or "http",
            "proxy_host": self.host,
            "proxy_port": str(self.port),
        }
        if self.username:
            config["proxy_user"] = self.username
        if self.password:
            config["proxy_password"] = self.password
        return config

    @property
    def one_line(self):
        """Строка для копирования (без ссылки статистики)."""
        auth = f"{self.username}:{self.password}@" if self.username else ""
        return f"{self.proxy_type}://{auth}{self.host}:{self.port}"

    def __repr__(self):
        return f"<Proxy {self.address} [{self.status}]>"


class ActivationPhoneProxy(db.Model):
    """Постоянный (статичный) прокси для облачного телефона активации.

    На активации прокси не меняется от аккаунта к аккунту: за каждым
    телефоном DuoPlus закрепляется один статичный прокси, приложение
    Kleinanzeigen между попытками только очищается (pm clear).
    """

    __tablename__ = "activation_phone_proxies"

    id = db.Column(db.Integer, primary_key=True)
    phone_id = db.Column(db.String(64), unique=True, nullable=False)
    proxy_type = db.Column(db.String(16), default="http", nullable=False)
    host = db.Column(db.String(255), nullable=False)
    port = db.Column(db.String(16), nullable=False)
    username = db.Column(db.String(255), nullable=True)
    password = db.Column(db.String(255), nullable=True)
    # id прокси в панели DuoPlus (чтобы не добавлять её заново)
    duoplus_proxy_id = db.Column(db.String(64), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def address(self):
        return f"{self.host}:{self.port}"

    @property
    def one_line(self):
        protocol = (self.proxy_type or "http").lower()
        auth = f"{self.username}:{self.password}@" if self.username else ""
        return f"{protocol}://{auth}{self.host}:{self.port}"

    def __repr__(self):
        return f"<ActivationPhoneProxy {self.phone_id} -> {self.host}:{self.port}>"


# ============================================================
# ПИСЬМА ИЗ ПОЧТЫ АККАУНТОВ
# ============================================================
class MailMessage(db.Model):
    """Письмо, найденное в ящике аккаунта при опросе IMAP.

    Храним только то, что нужно для работы: отправителя, тему, короткий
    текст, ссылки и тип. Полное письмо не копим — оно остаётся в ящике.
    """

    __tablename__ = "mail_messages"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    uid = db.Column(db.Integer, nullable=False)      # UID в INBOX
    sender = db.Column(db.String(255), nullable=True)
    subject = db.Column(db.String(255), nullable=True)
    received_at = db.Column(db.DateTime, nullable=True)
    snippet = db.Column(db.Text, nullable=True)
    links = db.Column(db.Text, nullable=True)        # JSON-массив
    # registration / support / ticket_receipt / blocked / other
    kind = db.Column(db.String(16), default="other", nullable=False)
    registration_link = db.Column(db.Text, nullable=True)
    # Все ссылки подтверждения (JSON-массив): в письмах их бывает две.
    registration_links = db.Column(db.Text, nullable=True)
    # Какая это ссылка: first (письмо пришло) / reminder (по ней регистрируемся).
    registration_stage = db.Column(db.String(16), nullable=True)
    # Что ответил ТП: unlocked / all_gesperrt / pending (пусто — не распознали).
    support_outcome = db.Column(db.String(16), nullable=True)
    # Номера удалённых объявлений из писем «Löschung» (JSON-массив).
    ad_numbers = db.Column(db.Text, nullable=True)
    ad_titles = db.Column(db.Text, nullable=True)
    # Новое объявление выставлено: ник, названия товаров (JSON) и номер.
    listing_nick = db.Column(db.String(120), nullable=True)
    listing_titles = db.Column(db.Text, nullable=True)
    ad_id = db.Column(db.String(32), nullable=True)
    ad_price = db.Column(db.String(32), nullable=True)
    # Что сделали с аккаунтом из-за этого письма (для отчёта владельцу).
    account_action = db.Column(db.String(255), nullable=True)
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    # Отправлено ли уведомление в Telegram. Отдельно от is_read: старые
    # письма могут остаться «новыми» на сайте, но не спамить в чат.
    is_notified = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    account = db.relationship(
        "Account",
        backref=db.backref("mail_messages", cascade="all, delete-orphan", lazy=True),
    )

    __table_args__ = (
        db.UniqueConstraint("account_id", "uid", name="uq_mail_account_uid"),
    )

    @property
    def links_list(self):
        if not self.links:
            return []
        try:
            data = json.loads(self.links)
        except (TypeError, ValueError):
            return []
        return data if isinstance(data, list) else []

    @property
    def registration_links_list(self):
        """Все ссылки подтверждения регистрации."""
        if self.registration_links:
            try:
                data = json.loads(self.registration_links)
            except (TypeError, ValueError):
                data = None
            if isinstance(data, list) and data:
                return data
        return [self.registration_link] if self.registration_link else []

    @property
    def ad_numbers_list(self):
        """Номера удалённых объявлений из письма «Löschung»."""
        if not self.ad_numbers:
            return []
        try:
            data = json.loads(self.ad_numbers)
        except (TypeError, ValueError):
            return []
        return data if isinstance(data, list) else []

    @property
    def listing_titles_list(self):
        """Названия товаров из письма о новом объявлении."""
        if not self.listing_titles:
            return []
        try:
            data = json.loads(self.listing_titles)
        except (TypeError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def __repr__(self):
        return f"<MailMessage {self.account_id}#{self.uid} [{self.kind}]>"


# ============================================================
# PAYPAL-АККАУНТЫ
# ============================================================
class PayPalAccount(db.Model):
    """Аккаунт PayPal: почта, пароль от почты, пароль от PayPal, телефон,
    тег и комментарий. Почта опрашивается так же, как у аккаунтов Кляза."""

    __tablename__ = "paypal_accounts"

    id = db.Column(db.Integer, primary_key=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    email = db.Column(db.String(255), nullable=False)
    email_password = db.Column(db.String(255), nullable=True)
    paypal_password = db.Column(db.String(255), nullable=True)
    phone = db.Column(db.String(64), nullable=True)
    comment = db.Column(db.Text, nullable=True)
    tag = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # --- Почта (IMAP) ---
    mail_uid_last = db.Column(db.Integer, nullable=True)
    mail_checked_at = db.Column(db.DateTime, nullable=True)
    mail_error = db.Column(db.String(255), nullable=True)
    mail_error_at = db.Column(db.DateTime, nullable=True)
    mail_error_count = db.Column(db.Integer, default=0, nullable=True)

    def __repr__(self):
        return f"<PayPalAccount {self.email}>"


class PayPalMail(db.Model):
    """Письмо из ящика PayPal-аккаунта."""

    __tablename__ = "paypal_mail"

    id = db.Column(db.Integer, primary_key=True)
    paypal_account_id = db.Column(
        db.Integer, db.ForeignKey("paypal_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    uid = db.Column(db.Integer, nullable=False)
    sender = db.Column(db.String(255), nullable=True)
    subject = db.Column(db.String(255), nullable=True)
    received_at = db.Column(db.DateTime, nullable=True)
    snippet = db.Column(db.Text, nullable=True)
    links = db.Column(db.Text, nullable=True)
    kind = db.Column(db.String(16), default="other", nullable=False)
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    is_notified = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    account = db.relationship(
        "PayPalAccount",
        backref=db.backref("messages", cascade="all, delete-orphan", lazy=True),
    )

    __table_args__ = (
        db.UniqueConstraint("paypal_account_id", "uid", name="uq_paypal_mail_uid"),
    )

    @property
    def links_list(self):
        if not self.links:
            return []
        try:
            data = json.loads(self.links)
        except (TypeError, ValueError):
            return []
        return data if isinstance(data, list) else []


# ============================================================
# ОТПИСКИ
# ============================================================
class Unsubscribe(db.Model):
    __tablename__ = "unsubscribes"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    email = db.Column(db.String(255), nullable=True)
    date = db.Column(db.Date, nullable=True)
    time = db.Column(db.String(8), nullable=True)
    comment = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    paired_id = db.Column(db.Integer, nullable=True)  # id зеркальной отписки

    @property
    def datetime_full(self):
        """Момент отписки в UTC; если время не указано, берём время создания записи."""
        if not self.date:
            return self.created_at
        if self.time:
            try:
                h, m = self.time.split(":")[:2]
                # Форма вводит московское локальное время; храним сравнение в UTC.
                return datetime(
                    self.date.year, self.date.month, self.date.day,
                    int(h), int(m),
                ) - timedelta(hours=3)
            except (ValueError, AttributeError):
                pass
        return self.created_at if self.created_at else datetime(self.date.year, self.date.month, self.date.day)


# ============================================================
# ПОДАРКИ: СЛЕД ДЛЯ БУХГАЛТЕРИИ ДАРИТЕЛЯ
# ============================================================
class GiftTransfer(db.Model):
    """Подаренный аккаунт: у дарителя он исчезает из списка, но его расходы
    (номер, почта, оплата) продолжают учитываться в бухгалтерии дарителя.
    Доход от будущей продажи достаётся получателю, поэтому доход здесь
    хранится только если аккаунт был продан ещё до подарка.
    """

    __tablename__ = "gift_transfers"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    giver_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    email = db.Column(db.String(255), nullable=True)
    reg_date = db.Column(db.Date, nullable=True)
    # Слепок расходов на момент подарка (дальше аккаунт уже не у дарителя).
    cost_amount = db.Column(db.Float, nullable=True)     # как cost_amount у аккаунта (NULL — не было)
    email_amount = db.Column(db.Float, nullable=True)    # почта (email_charge)
    payment_amount = db.Column(db.Float, nullable=True)  # оплата аккаунта
    is_work = db.Column(db.Boolean, default=False, nullable=False)
    was_sold = db.Column(db.Boolean, default=False, nullable=False)
    sold_price = db.Column(db.Float, nullable=True)
    sold_date = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def effective_cost_amount(self):
        """Стоимость номера: как у Account.effective_cost (NULL → $2)."""
        return self.cost_amount if self.cost_amount is not None else 2.0

    @property
    def effective_email_amount(self):
        return self.email_amount or 0.0

    @property
    def effective_payment_amount(self):
        return self.payment_amount or 0.0

    def __repr__(self):
        return f"<GiftTransfer acc={self.account_id} {self.giver_id}->{self.recipient_id}>"


# ============================================================
# ЛОГИ
# ============================================================
class DialogJob(db.Model):
    """Задача авто-диалога для пары аккаунтов (продавец + покупатель)."""
    __tablename__ = "dialog_jobs"

    id = db.Column(db.Integer, primary_key=True)
    seller_id = db.Column(db.Integer, nullable=False)
    buyer_id = db.Column(db.Integer, nullable=False)
    template_id = db.Column(db.Integer, nullable=False, default=0)
    step = db.Column(db.Integer, nullable=False, default=0)
    # queued / running / done / error
    state = db.Column(db.String(16), nullable=False, default="queued")
    error = db.Column(db.String(500), nullable=True)
    worker_message = db.Column(db.String(255), nullable=True)
    created_by = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Log(db.Model):
    __tablename__ = "logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=True)
    username = db.Column(db.String(64), nullable=True)
    action = db.Column(db.String(64), nullable=False)
    target = db.Column(db.String(255), nullable=True)
    details = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<Log {self.username} {self.action}>"


# ============================================================
# РАСХОДЫ (вручную вносимые)
# ============================================================
class Expense(db.Model):
    __tablename__ = "expenses"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)              # дата расхода
    category = db.Column(db.String(32), nullable=False)    # email / proxy / other
    amount = db.Column(db.Float, nullable=False)           # сумма в $ (положительная)
    comment = db.Column(db.Text, nullable=True)            # описание
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<Expense {self.category} ${self.amount}>"


# ============================================================
# ИСТОРИЯ СТАТУСОВ
# ============================================================
class StatusHistory(db.Model):
    __tablename__ = "status_history"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    old_status = db.Column(db.String(32), nullable=True)
    new_status = db.Column(db.String(32), nullable=False)
    changed_by = db.Column(db.Integer, nullable=True)
    changed_by_username = db.Column(db.String(64), nullable=True)
    changed_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Связь описана в Account через backref="status_history"
    # (каскадное удаление настроено там)

    def __repr__(self):
        return f"<StatusHistory {self.account_id}: {self.old_status}→{self.new_status}>"


# ============================================================
# ОБРАЩЕНИЯ В ТП
# ============================================================
class SupportTicket(db.Model):
    __tablename__ = "support_tickets"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    letter_number = db.Column(db.Integer, nullable=False)  # 1, 2, 3, 4, 5
    sent_date = db.Column(db.Date, nullable=False)          # дата письма
    text = db.Column(db.Text, nullable=True)                # текст письма
    screens_sent = db.Column(db.Boolean, default=False)     # скрины
    outcome = db.Column(db.String(32), default="pending")   # pending / unlocked / all_gesperrt
    resolved_date = db.Column(db.Date, nullable=True)       # дата решения
    # Письмо «Wir haben deine Anfrage erhalten» пришло — обращение точно
    # отправлено. Галку ставит человек, но если забыл — поставится сама.
    confirmed = db.Column(db.Boolean, default=False, nullable=False)

    # Связь описана в Account через backref="support_tickets"
    # (каскадное удаление настроено там)

    def __repr__(self):
        return f"<SupportTicket {self.account_id} #{self.letter_number} [{self.outcome}]>"


# ============================================================
# ВИТРИНА (TELEGRAM-БОТ): КАРТИНКА И ЗАКАЗЫ
# ============================================================
class ShopOrder(db.Model):
    __tablename__ = "shop_orders"

    PENDING = "pending"
    PAID = "paid"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "delivery_failed"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False, index=True)
    client_order_id = db.Column(db.String(64), unique=True, nullable=False)
    xrocket_invoice_id = db.Column(db.String(64), unique=True, nullable=True)
    pay_link = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(24), nullable=False, default=PENDING)
    amount = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(16), nullable=False, default="USDT")
    tg_user_id = db.Column(db.String(32), nullable=True)
    tg_username = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    paid_at = db.Column(db.DateTime, nullable=True)
    delivered_at = db.Column(db.DateTime, nullable=True)
    error = db.Column(db.Text, nullable=True)

    account = db.relationship(
        "Account", backref=db.backref("shop_orders", cascade="all, delete-orphan")
    )

    @property
    def is_active(self):
        """Заказ ещё может быть оплачен."""
        return self.status == self.PENDING and self.expires_at > datetime.utcnow()

    def __repr__(self):
        return f"<ShopOrder {self.client_order_id} {self.status}>"


class ShopWebhookEvent(db.Model):
    """Идемпотентность: каждое событие xRocket обрабатывается один раз."""

    __tablename__ = "shop_webhook_events"

    event_id = db.Column(db.String(64), primary_key=True)
    received_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    payload = db.Column(db.Text, nullable=True)


class ShopSetting(db.Model):
    """Настройки витрины одного пользователя."""

    __tablename__ = "shop_settings"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    contact_username = db.Column(db.String(64), nullable=True)
    # JSON вида {"catalog": "5368324170671202286", ...}: кастомные эмодзи
    # Telegram на кнопках витрины. Привязывается прямо в боте командой /emoji.
    emoji_icons = db.Column(db.Text, nullable=True)

    user = db.relationship("User", backref=db.backref("shop_setting", uselist=False, cascade="all, delete-orphan"))


# ============================================================
# РЕФЕРАЛЬНАЯ ПРОГРАММА ВИТРИНЫ
# ============================================================
class ReferralProfile(db.Model):
    """Участник реферальной программы: покупатель/реферер по Telegram id."""

    __tablename__ = "referral_profiles"

    tg_user_id = db.Column(db.String(32), primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    username = db.Column(db.String(64), nullable=True)
    referred_by = db.Column(db.String(32), nullable=True, index=True)
    attributed_at = db.Column(db.DateTime, nullable=True)
    attribution_expires_at = db.Column(db.DateTime, nullable=True)
    # Первая оплата в пределах окна атрибуции закрепляет реферера навсегда.
    qualified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<ReferralProfile {self.tg_user_id} code={self.code}>"


class ReferralAccrual(db.Model):
    """Начисление 5% рефереру за один оплаченный заказ.

    Сумма — расход продавца, а не часть заказа; source хранит источник
    комиссии (admin/tkach), чтобы долг tkach считался отдельно.
    """

    __tablename__ = "referral_accruals"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey("shop_orders.id"), unique=True, nullable=False, index=True
    )
    referrer_tg_id = db.Column(db.String(32), nullable=False, index=True)
    buyer_tg_id = db.Column(db.String(32), nullable=False, index=True)
    order_amount = db.Column(db.Float, nullable=False)
    rate = db.Column(db.Float, nullable=False, default=0.05)
    amount = db.Column(db.Float, nullable=False)
    source = db.Column(db.String(64), nullable=False, default="admin", index=True)
    source_owner_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(16), nullable=False, default="hold")
    hold_until = db.Column(db.DateTime, nullable=False)
    reversed_amount = db.Column(db.Float, nullable=False, default=0.0)
    reversed_at = db.Column(db.DateTime, nullable=True)
    reverse_reason = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    order = db.relationship(
        "ShopOrder", backref=db.backref("referral_accrual", uselist=False)
    )

    @property
    def net_amount(self):
        return max(0.0, round(float(self.amount or 0) - float(self.reversed_amount or 0), 2))

    @property
    def is_reversed(self):
        return self.status == "reversed" or self.net_amount <= 0

    def __repr__(self):
        return f"<ReferralAccrual order={self.order_id} {self.amount} {self.status}>"


class ReferralWithdrawal(db.Model):
    """Заявка на вывод реферального баланса (чек xRocket или ручная выплата)."""

    __tablename__ = "referral_withdrawals"

    id = db.Column(db.Integer, primary_key=True)
    user_tg_id = db.Column(db.String(32), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    asset = db.Column(db.String(16), nullable=False, default="USDT")
    client_cheque_id = db.Column(db.String(64), unique=True, nullable=False)
    status = db.Column(db.String(24), nullable=False, default="pending", index=True)
    cheque_id = db.Column(db.String(64), nullable=True)
    cheque_link = db.Column(db.String(255), nullable=True)
    error = db.Column(db.Text, nullable=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)

    @property
    def reserves_balance(self):
        """Сумма зарезервирована/выплачена и не возвращается на баланс."""
        return self.status not in ("cancelled", "rejected")

    def __repr__(self):
        return f"<ReferralWithdrawal {self.id} {self.amount} {self.status}>"


# ============================================================
# ОТМЕТКА «ЛЬЁТ С РЕГИСТРАЦИИ»
# ============================================================
class ReliabilityBadge(db.Model):
    __tablename__ = 'reliability_badges'

    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), primary_key=True)
    very_reliable = db.Column(db.Boolean, nullable=False, default=False)
    especially_reliable = db.Column(db.Boolean, nullable=False, default=False)


class ActiveFromRegistration(db.Model):
    __tablename__ = 'active_from_registration'

    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), primary_key=True)


class AccountEmailCharge(db.Model):
    __tablename__ = 'account_email_charges'

    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), primary_key=True)
    amount = db.Column(db.Float, nullable=False)


class WorkIncome(db.Model):
    __tablename__ = "work_income"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    date = db.Column(db.Date, nullable=False)
    comment = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    account = db.relationship(
        "Account", backref=db.backref("work_incomes", cascade="all, delete-orphan")
    )

    def __repr__(self):
        return f"<WorkIncome {self.account_id}: ${self.amount}>"


class KaChannel(db.Model):
    """Канал для бота @KL_toVaro4ka_bot (дополнительно к KA_CHANNEL_ID)."""

    __tablename__ = "ka_channels"

    chat_id = db.Column(db.String(64), primary_key=True)
    title = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class KaUserChannel(db.Model):
    """Личный канал пользователя для бота @KL_toVaro4ka_bot.

    Основной канал (KA_CHANNEL_ID) общий и в ответе показывается только
    владельцу; остальным в ответе виден только их личный канал.
    """

    __tablename__ = "ka_user_channels"

    owner_telegram_id = db.Column(db.String(32), primary_key=True)
    chat_id = db.Column(db.String(64), primary_key=True)
    title = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
