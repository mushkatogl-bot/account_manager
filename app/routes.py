from flask import Blueprint, render_template, request, redirect, url_for, flash, Response, session, abort, current_app, jsonify
import json
from io import BytesIO
from secrets import compare_digest, token_urlsafe
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.orm import selectinload
from flask_login import login_required, current_user
from werkzeug.security import check_password_hash, generate_password_hash
from datetime import datetime, timedelta
from math import isfinite

from app.models import Account, DialogJob, GiftTransfer, Log, Unsubscribe, SupportTicket, StatusHistory, WorkIncome, UserAvatar, AccountEmailCharge, ActiveFromRegistration, ReliabilityBadge, ShopOrder, MailMessage, User
from app import db, shop, proxies, second_link, dialogs
from sqlalchemy import select

bp = Blueprint("routes", __name__)

ACCOUNT_STATUSES = (
    "online", "online OK", "Gesperrt", "TOP online", "unloc online", "unloc online SMS", "online Loshung",
    "Pending TOP", "Anmelden", "ALL gesperrt",
)

# SALE больше не статус: «продан» — это отдельный флаг Account.sold. Статус
# описывает состояние аккаунта (заблокирован, онлайн и т.п.) и после продажи
# остаётся прежним.


@bp.app_template_global()
def account_status_options():
    return ACCOUNT_STATUSES


# Кому, кроме админа, показывать первую и вторую ссылки регистрации в
# карточке аккаунта и подсвечивать вторую ссылку в списке.
REGISTRATION_LINK_VIEWERS = {"tkach", "max"}

# Сколько минут после первого входа (создания профиля AdsPower/появления
# кук) вторая ссылка ещё видна на главном экране, потом пропадает.
SECOND_LINK_AFTER_LOGIN_MINUTES = 10


def _can_view_registration_links(user):
    """Доступ к блокам ссылок регистрации: админу всегда, tkach и MAX — тоже."""
    if (getattr(user, "role", "") or "").lower() == "admin":
        return True
    username = (getattr(user, "username", "") or "").strip().lower()
    return username in REGISTRATION_LINK_VIEWERS


@bp.app_template_global()
def shop_block_reason(account):
    missing = []
    if not account.sold_price:
        missing.append('цена')
    if not account.cookies_text:
        missing.append('куки')
    return 'Нет: ' + ', '.join(missing) if missing else ''


@bp.app_template_filter('shop_countdown')
def shop_countdown(value):
    seconds = max(0, int((value - datetime.utcnow()).total_seconds()))
    if not seconds:
        return 'истёк'
    minutes, seconds = divmod(seconds, 60)
    return f'{minutes}:{seconds:02d}'


@bp.app_template_filter('review_time')
def format_review_time(seconds):
    if seconds is None:
        return ''
    minutes_total = (max(0, int(seconds)) + 59) // 60
    hours, minutes = divmod(minutes_total, 60)
    if hours:
        return f'{hours} ч {minutes:02d} мин'
    return f'{minutes} мин'


@bp.app_template_global()
def account_status_csrf():
    if 'account_status_csrf' not in session:
        session['account_status_csrf'] = token_urlsafe(32)
    return session['account_status_csrf']


# Плашка «TOP Zufriedenheit» на Kleinanzeigen стоит рядом с плашкой надёжности
# и не конкурирует с ней: TOP — это Account.is_top, надёжность — ReliabilityBadge.
# Базовый уровень надёжности («Zuverlässig») рисуется на фоне автоматически,
# поэтому в базе у него нет отдельного флага: это ТОП без sehr и besonders.
RELIABILITY_BASE, RELIABILITY_SEHR, RELIABILITY_BESONDERS = "zuverlaessig", "sehr", "besonders"
RELIABILITY_CHOICES = (RELIABILITY_BASE, RELIABILITY_SEHR, RELIABILITY_BESONDERS)


def _reliability_choice(account):
    """Текущий уровень надёжности: besonders > sehr > базовый Zuverlässig."""
    badge = account.reliability_badge
    if badge and badge.especially_reliable:
        return RELIABILITY_BESONDERS
    if badge and badge.very_reliable:
        return RELIABILITY_SEHR
    return RELIABILITY_BASE


def _apply_reliability_choice(account, value):
    """Sehr и besonders взаимоисключающие; базовый уровень — оба сняты."""
    if value in (RELIABILITY_SEHR, RELIABILITY_BESONDERS):
        if account.reliability_badge is None:
            account.reliability_badge = ReliabilityBadge()
        account.reliability_badge.very_reliable = value == RELIABILITY_SEHR
        account.reliability_badge.especially_reliable = value == RELIABILITY_BESONDERS
    else:
        account.reliability_badge = None


def _apply_badges_from_form(account):
    """TOP — отдельная галка, надёжность — одиночный выбор из трёх."""
    account.is_top = request.form.get("is_top") == "on"

    value = (request.form.get("reliability") or "").strip()
    if value not in RELIABILITY_CHOICES:
        # Закешированная страница со старыми чекбоксами: берём сильнейший.
        if request.form.get("especially_reliable") == "on":
            value = RELIABILITY_BESONDERS
        elif request.form.get("very_reliable") == "on":
            value = RELIABILITY_SEHR
        else:
            value = RELIABILITY_BASE
    _apply_reliability_choice(account, value)


def _ensure_top_badge(account):
    """«TOP online» без ТОП-плашки не бывает — она ставится автоматически."""
    if account.status == "TOP online":
        account.is_top = True


def _apply_account_status(account, old_status):
    """Статус описывает состояние аккаунта и больше не влияет на флаг продажи.

    Раньше «SALE» был статусом, поэтому смена статуса после продажи (например,
    аккаунт заблокировали) стирала продажу: sold=False и sold_date=None, хотя
    деньги уже пришли и файл отдан. Теперь sold — отдельный признак, который
    меняется только явно (оплата в боте, кнопка «Продан», чекбокс в модалке).
    """
    if account.status == "Pending TOP" and old_status != "Pending TOP":
        account.pending_since = datetime.utcnow()
    elif account.status != "Pending TOP":
        account.pending_since = None

    # «TOP online» без плашки не бывает — держим инвариант на любой смене статуса
    _ensure_top_badge(account)


def _record_status_change(account, old_status):
    if old_status != account.status:
        db.session.add(StatusHistory(
            account_id=account.id,
            old_status=old_status,
            new_status=account.status,
            changed_by=current_user.id,
            changed_by_username=current_user.username,
        ))


@bp.post('/account/<int:acc_id>/status')
@login_required
def account_quick_status(acc_id):
    token = session.get('account_status_csrf')
    if not token or not compare_digest(request.headers.get('X-Status-CSRF', '').encode(), token.encode()):
        abort(403)
    account = Account.query.get_or_404(acc_id)
    if account.created_by != current_user.id and not (
        current_user.role == 'admin' or (current_user.can_view_others and current_user.can_edit_others)
    ):
        abort(403)

    new_status = request.form.get('status')
    if new_status not in ACCOUNT_STATUSES:
        return {'error': 'invalid_status'}, 400
    old_status = account.status
    if new_status == old_status:
        return '', 204

    account.status = new_status
    _apply_account_status(account, old_status)
    _record_status_change(account, old_status)
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username, action='edit_account',
        target=account.email, details=f'Статус: {old_status} → {new_status}',
    ))
    db.session.commit()
    return '', 204


@bp.post('/account/<int:acc_id>/shop-listing')
@login_required
def account_shop_listing(acc_id):
    """Отдельный признак «в бота»: не меняет статус аккаунта."""
    account = Account.query.get_or_404(acc_id)
    if not _can_manage_work_income(account):
        abort(403)
    token = session.get('account_status_csrf')
    if not token or not compare_digest(request.headers.get('X-Status-CSRF', '').encode(), token.encode()):
        abort(403)

    enable = request.form.get('enabled') == '1'
    if enable and account.sold:
        return {'error': 'already_sold'}, 409

    # В каталог — только со свежими куками: иначе покупатель получит старые.
    if enable:
        from app import adspower, adspower_profiles

        if adspower.configured(account.created_by):
            try:
                adspower_profiles.pull_cookies(account)
            except adspower.ProfileNotFound:
                return {
                    'error': 'В AdsPower нет профиля с именем этой почты. '
                             'Создайте профиль или выгрузите куки вручную.',
                }, 404
            except adspower.AdsPowerError as error:
                return {
                    'error': f'Не удалось выгрузить свежие куки: {error}',
                }, 502
            except Exception as error:  # noqa: BLE001 — не включаем без куки
                current_app.logger.exception(
                    'shop listing: не удалось выгрузить куки %s', account.email
                )
                return {'error': f'Не удалось выгрузить куки: {error}'}, 502

    account.for_sale = enable
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username, action='edit_account',
        target=account.email, details='Витрина: в бота' if enable else 'Витрина: снят с продажи',
    ))
    db.session.commit()
    return '', 204


@bp.post('/account/<int:acc_id>/mark-sold')
@login_required
def account_mark_sold(acc_id):
    """Ручная продажа (например, в личке, не через бота)."""
    account = Account.query.get_or_404(acc_id)
    if not _can_manage_work_income(account):
        abort(403)
    token = session.get('account_status_csrf')
    if not token or not compare_digest(request.headers.get('X-Status-CSRF', '').encode(), token.encode()):
        abort(403)

    raw = request.form.get('price', '').strip()
    try:
        price = float(raw) if raw else account.sold_price
        if price is not None and (not isfinite(price) or price < 0):
            raise ValueError
    except ValueError:
        return {'error': 'invalid_price'}, 400

    account.sold_price = price
    account.sold = True
    account.for_sale = False
    if not account.sold_date:
        account.sold_date = datetime.utcnow()
    # Статус не трогаем: продажа — отдельный флаг, а состояние аккаунта
    # (online / ALL gesperrt / …) остаётся прежним.
    # Открытая бронь через бота больше не имеет смысла: аккаунт продан вручную,
    # а счёт в xRocket надо закрыть, иначе покупатель отдаст деньги за уже
    # проданный аккаунт.
    open_orders = db.session.scalars(
        select(ShopOrder).where(
            ShopOrder.account_id == account.id,
            ShopOrder.status.in_([ShopOrder.PENDING, ShopOrder.FAILED]),
        )
    ).all()
    db.session.add(Log(
        user_id=current_user.id, username=current_user.username, action='edit_account',
        target=account.email,
        details='Продан вручную' + (f', цена ${price:.2f}' if price is not None else ''),
    ))
    db.session.commit()
    for order in open_orders:
        shop.cancel_reservation(order)
    return '', 204


@bp.route('/export/support-patterns')
@login_required
def export_support_patterns():
    from audit_support_patterns import report

    lines = []
    with db.engine.connect() as conn:
        report(conn, current_user.username, emit=lambda *parts: lines.append(' '.join(map(str, parts))))
    return Response('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8', headers={
        'Content-Disposition': 'attachment; filename="support-patterns.txt"',
        'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff',
    })


@bp.route('/export/support-anamnesis')
@login_required
def export_support_anamnesis():
    from app.support_anamnesis import build_anamnesis

    return Response(build_anamnesis(current_user.id), content_type='text/plain; charset=utf-8', headers={
        'Content-Disposition': 'attachment; filename="support-anamnesis.txt"',
        'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff',
    })


@bp.post('/account/<int:acc_id>/shop-price')
@login_required
def account_shop_price(acc_id):
    account = Account.query.get_or_404(acc_id)
    if not _can_manage_work_income(account):
        abort(403)
    raw = request.form.get('price', '').strip()
    try:
        price = float(raw) if raw else None
        if price is not None and (not isfinite(price) or price < 0):
            raise ValueError
    except ValueError:
        return {'error': 'invalid_price'}, 400
    account.sold_price = price
    db.session.commit()
    return '', 204


# ============================================================
# ВТОРАЯ ССЫЛКА: страница с задержкой для стартовой вкладки AdsPower
# ============================================================
@bp.route("/go/second-link/<token>")
def second_link_redirect(token):
    """Открывает вторую ссылку регистрации через ADS_LINK_DELAY_SECONDS.

    Страница публичная (без логина): её открывает профиль AdsPower. Доступ
    защищён подписанным токеном с id аккаунта. Если ссылки уже нет — 404.
    """
    data = second_link.parse_token(token)
    if not data:
        abort(404)
    account = db.session.get(Account, int(data.get("id") or 0))
    if account is None:
        abort(404)
    info = second_link.reminder_info(second_link.reminder_for(account.id))
    if not info["url"]:
        abort(404)
    delay = max(0, int(current_app.config.get("ADS_LINK_DELAY_SECONDS", 60)))
    return render_template(
        "second_link_redirect.html",
        url=info["url"], delay=delay, email=account.email,
        left_seconds=info["left_seconds"],
    )


# ============================================================
# ГЛАВНАЯ
# ============================================================
@bp.route("/")
@login_required
def index():
    tab = request.args.get("tab", "working")
    q = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "reg_date")
    user_filter = request.args.get("user_filter", "mine").strip()

    # --- Новые фильтры ---
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    filter_statuses = request.args.getlist("status")
    filter_devices = request.args.getlist("device")
    filter_payment = request.args.get("payment", "")
    filter_screens = request.args.get("screens", "")

    # --- Базовый запрос ---
    query = Account.query

    # --- Права ---
    is_admin = (current_user.role == "admin")
    can_view_registration_links = _can_view_registration_links(current_user)
    can_view_others = is_admin or current_user.can_view_others
    can_edit_others = is_admin or current_user.can_edit_others

    if not can_view_others:
        query = query.filter(Account.created_by == current_user.id)
    elif user_filter:
        if user_filter == "mine":
            query = query.filter(Account.created_by == current_user.id)
        elif user_filter != "all":
            try:
                uid = int(user_filter)
                query = query.filter(Account.created_by == uid)
            except ValueError:
                pass

    # --- Поиск ---
    if q:
        query = query.filter(
            (Account.email.ilike(f"%{q}%")) | (Account.nick.ilike(f"%{q}%"))
        )

    # --- Фильтр по дате ---
    if date_from:
        try:
            d_from = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date >= d_from)
        except ValueError:
            pass
    if date_to:
        try:
            d_to = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date <= d_to)
        except ValueError:
            pass

    # --- Фильтр по статусам ---
    if filter_statuses:
        query = query.filter(Account.status.in_(filter_statuses))

    # --- Фильтр по устройствам ---
    if filter_devices:
        from sqlalchemy import or_
        conditions = []
        if "android" in filter_devices:
            conditions.append(Account.device_android == True)
        if "iphone11" in filter_devices:
            conditions.append(Account.device_iphone11 == True)
        if "iphone15" in filter_devices:
            conditions.append(Account.device_iphone15 == True)
        if conditions:
            query = query.filter(or_(*conditions))

    # --- Оплата ---
    if filter_payment == "yes":
        query = query.filter(Account.payment_sent == True)
    elif filter_payment == "no":
        query = query.filter(Account.payment_sent == False)

    # --- Скрины (есть в любом тикете) ---
    if filter_screens:
        subq_has = db.session.query(SupportTicket.account_id).filter(SupportTicket.screens_sent == True)
        if filter_screens == "yes":
            query = query.filter(Account.id.in_(subq_has))
        elif filter_screens == "no":
            query = query.filter(~Account.id.in_(subq_has))

    # --- Сортировка ---
    # Во вкладке ПРОДАНЫ по умолчанию сортируем по дате продажи (флаг sold),
    # а не по дате регистрации аккаунта.
    if tab == "sold" and sort_by == "reg_date":
        sort_by = "sold_date"
    if sort_by == "status":
        query = query.order_by(
            Account.status.asc(),
            Account.reg_date.desc(),
            Account.created_at.is_(None).asc(),
            Account.created_at.desc(),
            Account.id.desc(),
        )
    elif sort_by == "email":
        query = query.order_by(
            Account.email.asc(),
            Account.reg_date.desc(),
            Account.created_at.is_(None).asc(),
            Account.created_at.desc(),
            Account.id.desc(),
        )
    elif sort_by == "sold_date":
        query = query.order_by(
            Account.sold_date.desc().nullslast(),
            Account.reg_date.desc(),
            Account.created_at.is_(None).asc(),
            Account.created_at.desc(),
            Account.id.desc(),
        )
    else:
        # Дата регистрации — главная, но при одинаковой дате порядок не должен
        # «скакать»: выше тот, кого добавили последним.
        query = query.order_by(
            Account.reg_date.desc(),
            Account.created_at.is_(None).asc(),
            Account.created_at.desc(),
            Account.id.desc(),
        )

    query = query.options(selectinload(Account.active_from_registration), selectinload(Account.reliability_badge))
    if tab == 'work':
        query = query.options(selectinload(Account.work_incomes))
    if tab == 'shop':
        query = query.options(selectinload(Account.shop_orders), selectinload(Account.email_charge))
    all_accounts = query.all()

    # --- Вторая ссылка регистрации (письмо-напоминание) ---
    # Подсвечиваем аккаунт, если вторая ссылка пришла и 48 часов с момента
    # прихода письма ещё не истекли. Видят админ, tkach и MAX.
    for account in all_accounts:
        account.second_link_active = False
        account.second_link_left_seconds = 0
        account.second_link_at = None
        account.second_link_url = ""
        account.second_link_show = False
    if can_view_registration_links and all_accounts:
        now_utc = datetime.utcnow()
        ids = [account.id for account in all_accounts]
        reminder_rows = (
            MailMessage.query
            .filter(
                MailMessage.account_id.in_(ids),
                MailMessage.kind == "registration",
                MailMessage.registration_stage == "reminder",
                MailMessage.registration_link.isnot(None),
                MailMessage.registration_link != "",
            )
            .order_by(
                db.func.coalesce(MailMessage.received_at, MailMessage.created_at).asc(),
                MailMessage.id.asc(),
            )
            .all()
        )
        latest = {}
        for message in reminder_rows:
            latest[message.account_id] = message
        for account in all_accounts:
            message = latest.get(account.id)
            if message is None:
                continue
            info = second_link.reminder_info(message, now=now_utc)
            # Вход выполнен, если профиль AdsPower уже создавали или есть куки.
            # Время первого входа — самая ранняя из известных отметок.
            login_times = [
                stamp for stamp in (
                    account.adspower_created_at, account.adspower_cookies_at,
                ) if stamp is not None
            ]
            login_at = min(login_times) if login_times else None
            logged_in = (
                login_at is not None
                or bool((account.adspower_profile_id or "").strip())
                or bool((account.cookies_text or "").strip())
            )
            # После первого входа ссылка ещё 10 минут видна на главном экране,
            # потом пропадает (в карточке аккаунта она остаётся).
            linger = (
                login_at is not None
                and now_utc - login_at <= timedelta(minutes=SECOND_LINK_AFTER_LOGIN_MINUTES)
            )
            account.second_link_active = info["active"] and not logged_in
            account.second_link_left_seconds = info["left_seconds"]
            account.second_link_at = info["at"]
            account.second_link_url = info["url"]
            account.second_link_show = bool(info["url"]) and (not logged_in or linger)

    # --- Вкладки (5 штук) ---
    work    = [a for a in all_accounts if a.is_work_tab]
    working = [a for a in all_accounts if a.is_working_tab]
    pending = [a for a in all_accounts if a.is_pending_tab]
    sold    = [a for a in all_accounts if a.is_sold_tab]
    invalid = [a for a in all_accounts if a.is_invalid_tab]
    shop    = [a for a in all_accounts if a.is_shop_tab]

    # --- Краткая статистика по текущей выборке ---
    # Витрина — это накладка поверх вкладок (аккаунт может быть и в WORK, и в Витрине),
    # поэтому в статистику её не добавляем, чтобы не считать один аккаунт дважды.
    rescued_accounts = work + sold + working
    # «Льёт с реги» — не разблокировка: такие аккаунты убираем из «Разблокированы»
    # и показываем отдельным списком.
    afr_accounts = [
        a for a in rescued_accounts if a.active_from_registration is not None
    ]
    rescued_count = len(rescued_accounts) - len(afr_accounts)
    afr_count = len(afr_accounts)
    blocked_count = len(invalid)
    stats_total = len(all_accounts)
    decided_count = rescued_count + blocked_count
    rescued_percent = (rescued_count / decided_count * 100) if decided_count else 0
    blocked_percent = (blocked_count / decided_count * 100) if decided_count else 0

    # --- Список юзеров ---
    from app.models import User
    users_for_filter = []
    if can_view_others:
        users_for_filter = User.query.order_by(User.username.asc()).all()

    # Кому можно подарить аккаунты: список грузится по запросу (см.
    # gift_recipients), чтобы чужие логины не попадали в HTML всем подряд.
    gift_available = User.query.filter(User.id != current_user.id).count() > 0

    # --- Настройки витрины (бот) ---
    from app.models import ShopSetting
    shop_setting = db.session.get(ShopSetting, current_user.id)
    shop_enabled = bool(shop_setting and shop_setting.enabled)
    shop_contact = shop_setting.contact_username if shop_setting else None
    # Свой кошелёк xRocket: без токена аккаунты в каталог не попадают.
    from app import shop as shop_module

    own_token = (getattr(current_user, "xrocket_api_token", "") or "").strip()
    own_secret = (getattr(current_user, "xrocket_webhook_secret", "") or "").strip()
    shop_pay_token_set = bool(own_token)
    shop_pay_token_tail = own_token[-4:] if own_token else ""
    shop_pay_secret_set = bool(own_secret)
    # Общий кошелёк — только владельцу: остальным без своего токена продавать нечем.
    shop_pay_fallback = bool(not own_token and shop_module.pay_token(current_user.id))

    # --- Активные фильтры ---
    has_active_filters = bool(
        date_from or date_to or filter_statuses or filter_devices
        or filter_payment or filter_screens or sort_by != "reg_date"
    )

    return render_template(
        "index.html",
        tab=tab, q=q, sort_by=sort_by, user_filter=user_filter,
        date_from=date_from, date_to=date_to,
        filter_statuses=filter_statuses,
        filter_devices=filter_devices,
        filter_payment=filter_payment,
        filter_screens=filter_screens,
        has_active_filters=has_active_filters,
        users_for_filter=users_for_filter,
        gift_available=gift_available,
        can_view_others=can_view_others,
        can_edit_others=can_edit_others,
        can_view_links=can_view_registration_links,
        work=work, working=working, pending=pending, sold=sold, invalid=invalid,
        work_count=len(work), working_count=len(working), pending_count=len(pending),
        sold_count=len(sold), invalid_count=len(invalid), shop=shop, shop_count=len(shop),
        rescued_count=rescued_count, blocked_count=blocked_count,
        afr_count=afr_count, afr_accounts=afr_accounts,
        stats_total=stats_total, rescued_percent=rescued_percent,
        blocked_percent=blocked_percent,
        shop_enabled=shop_enabled, shop_contact=shop_contact,
        shop_pay_token_set=shop_pay_token_set, shop_pay_token_tail=shop_pay_token_tail,
        shop_pay_secret_set=shop_pay_secret_set, shop_pay_fallback=shop_pay_fallback,
        reg_free_count=(proxies.free_count(current_user.id, purpose="reg") if is_admin else 0),
    )


@bp.app_template_global()
def avatar_token():
    if 'avatar_token' not in session:
        session['avatar_token'] = token_urlsafe(32)
    return session['avatar_token']


@bp.route('/profile/password', methods=['GET', 'POST'])
@login_required
def profile_password():
    """Свой пароль: пользователь задаёт его сам при первом входе."""
    forced = bool(current_user.must_change_password)

    if request.method == 'POST':
        current = request.form.get('current_password') or ''
        new = (request.form.get('new_password') or '').strip()
        repeat = (request.form.get('repeat_password') or '').strip()

        # Пока пароль не задан самим пользователем, текущий не спрашиваем:
        # его всё равно выдал админ и он временный.
        if not forced and not check_password_hash(current_user.password_hash, current):
            flash('Текущий пароль неверный', 'danger')
            return redirect(url_for('routes.profile_password'))

        if len(new) < 6:
            flash('Пароль должен быть не короче 6 символов', 'danger')
            return redirect(url_for('routes.profile_password'))
        if new != repeat:
            flash('Пароли не совпадают', 'danger')
            return redirect(url_for('routes.profile_password'))
        if new == current and not forced:
            flash('Новый пароль совпадает со старым', 'warning')
            return redirect(url_for('routes.profile_password'))

        current_user.password_hash = generate_password_hash(new)
        current_user.must_change_password = False
        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action='self_change_password',
            target=request.remote_addr,
            details='',
        ))
        db.session.commit()
        flash('Пароль сохранён', 'success')
        return redirect(url_for('routes.index'))

    return render_template('password.html', forced=forced)


@bp.route('/profile/avatar', methods=['GET', 'POST'])
@login_required
def profile_avatar():
    if request.method == 'GET':
        avatar = current_user.avatar
        if avatar is None:
            abort(404)
        return Response(avatar.image, mimetype='image/webp', headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        })

    request.max_content_length = 2 * 1024 * 1024 + 64 * 1024
    token = session.get('avatar_token')
    if not token or not compare_digest(request.form.get('avatar_token', '').encode(), token.encode()):
        abort(403)

    if request.form.get('remove') == '1':
        current_user.avatar = None
        db.session.commit()
        flash('Аватар удалён', 'success')
        return redirect(url_for('routes.index'))

    avatar = request.files.get('avatar')
    raw = avatar.read(2 * 1024 * 1024 + 1) if avatar else b''
    if not raw or len(raw) > 2 * 1024 * 1024:
        flash('Выберите изображение размером до 2 МБ', 'danger')
        return redirect(url_for('routes.index'))
    try:
        with Image.open(BytesIO(raw), formats=('PNG', 'JPEG', 'WEBP', 'GIF')) as source:
            if source.width * source.height > 16_000_000:
                raise ValueError('Image dimensions too large')
            image = ImageOps.exif_transpose(source).convert('RGBA')
            image.thumbnail((128, 128))
            output = BytesIO()
            image.save(output, format='WEBP', quality=85)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        flash('Не удалось открыть изображение. Выберите PNG, JPG, WebP или GIF до 16 мегапикселей.', 'danger')
        return redirect(url_for('routes.index'))

    if current_user.avatar is None:
        current_user.avatar = UserAvatar(image=output.getvalue())
    else:
        current_user.avatar.image = output.getvalue()
    db.session.commit()
    flash('Аватар обновлён', 'success')
    return redirect(url_for('routes.index'))


# ============================================================
# ДОБАВЛЕНИЕ АККАУНТА
# ============================================================
@bp.route("/account/add", methods=["POST"])
@login_required
def account_add():
    reg_date_str = request.form.get("reg_date")
    reg_time = request.form.get("reg_time") or None
    email = request.form.get("email", "").strip()
    email_password = request.form.get("email_password", "").strip()
    nick = request.form.get("nick", "").strip() or None
    account_password = request.form.get("account_password", "").strip()
    phone = request.form.get("phone", "").strip() or None
    status = request.form.get("status", "Anmelden")
    if status not in ACCOUNT_STATUSES:
        status = "Anmelden"

    if not reg_date_str or not email or not email_password or not account_password:
        flash("Заполните все обязательные поля!", "danger")
        return redirect(url_for("routes.index"))

    try:
        reg_date = datetime.strptime(reg_date_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Неверный формат даты", "danger")
        return redirect(url_for("routes.index"))

    cost_str = request.form.get("cost_amount", "").strip()
    try:
        cost_amount = float(cost_str) if cost_str else 1.0
        if not isfinite(cost_amount) or cost_amount < 0:
            raise ValueError
    except ValueError:
        flash("Укажите корректную стоимость номера", "danger")
        return redirect(url_for("routes.index", tab=request.form.get("current_tab", "working")))

    a = Account(
        reg_date=reg_date,
        reg_time=reg_time,
        email=email,
        email_password=email_password,
        nick=nick,
        account_password=account_password,
        phone=phone,
        status=status,
        cost_amount=cost_amount,
        email_charge=AccountEmailCharge(amount=0.50),
        buyer_note=request.form.get("buyer_note", "").strip() or None,
        created_by=current_user.id,
    )

    a.payment_sent = request.form.get("payment_sent") == "on"
    a.is_on_pc = request.form.get("is_on_pc") == "on"

    a.device_android = request.form.get("device_android") == "on"
    a.device_iphone11 = request.form.get("device_iphone11") == "on"
    a.device_iphone15 = request.form.get("device_iphone15") == "on"

    _apply_badges_from_form(a)
    _ensure_top_badge(a)
    if request.form.get('active_from_registration') == 'on':
        a.active_from_registration = ActiveFromRegistration()

    # --- Работа ---
    a.is_work = request.form.get("is_work") == "on"
    if a.is_work:
        a.work_started_at = datetime.utcnow()

    # --- Оплата (сумма) ---
    pay_str = request.form.get("payment_amount", "").strip()
    try:
        a.payment_amount = float(pay_str) if pay_str else None
    except ValueError:
        a.payment_amount = None
    if a.payment_amount and a.payment_amount > 0:
        a.payment_sent = True

    if status == "Pending TOP":
        a.pending_since = datetime.utcnow()

    db.session.add(a)
    db.session.flush()

    history = StatusHistory(
        account_id=a.id,
        old_status=None,
        new_status=a.status,
        changed_by=current_user.id,
        changed_by_username=current_user.username,
    )
    db.session.add(history)

    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="create_account",
        target=email,
        details=f"Статус: {status}",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Аккаунт {email} добавлен", "success")
    current_tab = request.form.get("current_tab", "working")
    return redirect(url_for("routes.index", tab=current_tab))


# ============================================================
# МАССОВОЕ ДОБАВЛЕНИЕ АККАУНТОВ
# ============================================================
def parse_bulk_accounts(text):
    """Разбирает пачку строк «почта:пароль» в список (email, password).

    Возвращает (items, errors): items — пары без повторов внутри пачки,
    errors — описания строк, которые не разобрать. Пароль может содержать
    двоеточия, поэтому делим только по первому. Если двоеточия нет,
    пробуем разделить по первому пробелу/табуляции.
    """
    items = []
    errors = []
    seen = set()

    for number, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if ":" in line:
            left, right = line.split(":", 1)
        elif "\t" in line:
            left, right = line.split("\t", 1)
        elif " " in line:
            left, right = line.split(" ", 1)
        else:
            errors.append(f"строка {number}: нет пароля")
            continue

        email = left.strip()
        password = right.strip()

        if (
            not email
            or "@" not in email
            or " " in email
            or "." not in email.rsplit("@", 1)[-1]
        ):
            errors.append(f"строка {number}: неверная почта «{left.strip()[:60]}»")
            continue
        if not password:
            errors.append(f"строка {number}: пустой пароль почты для {email}")
            continue

        key = email.lower()
        if key in seen:
            errors.append(f"строка {number}: {email} повторяется в списке")
            continue
        seen.add(key)
        items.append((email, password))

    return items, errors


@bp.route("/account/add-bulk", methods=["POST"])
@login_required
def account_add_bulk():
    current_tab = request.form.get("current_tab", "working")
    reg_date_str = (request.form.get("reg_date") or "").strip()
    reg_time = (request.form.get("reg_time") or "").strip() or None
    account_password = (request.form.get("account_password") or "").strip()
    accounts_text = request.form.get("accounts_text") or ""
    status = request.form.get("status", "Anmelden")
    if status not in ACCOUNT_STATUSES:
        status = "Anmelden"
    # Галка «Добавить через облачный телефон» доступна только админу:
    # аккаунты создаются сразу, а фоновый воркер сам отправит ссылки.
    # В этом режиме дата регистрации и пароль не обязательны: дата ставится
    # при фактической регистрации, пароль генерируется для каждого аккаунта.
    auto_send = request.form.get("auto_send") == "on" and current_user.role == "admin"
    # Кому будут принадлежать аккаунты: по умолчанию — себе. Админ может
    # сразу добавить пачку другому пользователю (например, tkach), и тогда
    # ссылки через облачный телефон запишутся в его аккаунты.
    target_owner = current_user
    owner_raw = (request.form.get("owner_id") or "").strip()
    if current_user.role == "admin" and owner_raw:
        try:
            owner_id = int(owner_raw)
        except ValueError:
            owner_id = current_user.id
        owner = db.session.get(User, owner_id)
        if owner is None:
            flash("Пользователь-владелец не найден", "danger")
            return redirect(url_for("routes.index", tab=current_tab))
        target_owner = owner

    if not accounts_text.strip():
        flash("Вставьте список почт с паролями!", "danger")
        return redirect(url_for("routes.index", tab=current_tab))
    if not auto_send and (not reg_date_str or not account_password):
        flash(
            "Заполните дату регистрации, пароль от аккаунта и список почт с паролями!",
            "danger",
        )
        return redirect(url_for("routes.index", tab=current_tab))

    if reg_date_str:
        try:
            reg_date = datetime.strptime(reg_date_str, "%Y-%m-%d").date()
        except ValueError:
            if not auto_send:
                flash("Неверный формат даты", "danger")
                return redirect(url_for("routes.index", tab=current_tab))
            reg_date = datetime.utcnow().date()
    else:
        # Для авторежима — временная дата; воркер заменит её на фактическую
        # дату регистрации, когда письмо KA придёт.
        reg_date = datetime.utcnow().date()

    cost_str = (request.form.get("cost_amount") or "").strip()
    try:
        cost_amount = float(cost_str) if cost_str else 1.0
        if not isfinite(cost_amount) or cost_amount < 0:
            raise ValueError
    except ValueError:
        flash("Укажите корректную стоимость номера", "danger")
        return redirect(url_for("routes.index", tab=current_tab))

    items, errors = parse_bulk_accounts(accounts_text)
    if not items:
        flash("В списке нет ни одной строки «почта:пароль»", "danger")
        if errors:
            flash("Не разобрано: " + "; ".join(errors[:5]), "warning")
        return redirect(url_for("routes.index", tab=current_tab))

    existing_emails = {
        email.lower()
        for (email,) in db.session.query(Account.email)
        .filter(db.func.lower(Account.email).in_([email.lower() for email, _ in items]))
        .all()
        if email
    }

    is_on_pc = request.form.get("is_on_pc") == "on"
    buyer_note = (request.form.get("buyer_note") or "").strip() or None
    # Аккаунт из очереди облачного телефона ещё не вошёл — стартует с «Anmelden»;
    # после создания профиля AdsPower / появления куки статус станет online.
    if auto_send:
        status = "Anmelden"

    created = []
    skipped = []
    base_time = datetime.utcnow()
    for email, email_password in items:
        if email.lower() in existing_emails:
            skipped.append(email)
            continue
        existing_emails.add(email.lower())

        a = Account(
            reg_date=reg_date,
            reg_time=reg_time,
            email=email,
            email_password=email_password,
            nick=None,
            account_password=account_password,
            phone=None,
            status=status,
            cost_amount=cost_amount,
            email_charge=AccountEmailCharge(amount=0.50),
            buyer_note=buyer_note,
            created_by=target_owner.id,
        )
        a.is_on_pc = is_on_pc
        a.auto_send = auto_send
        a.device_android = request.form.get("device_android") == "on"
        a.device_iphone11 = request.form.get("device_iphone11") == "on"
        a.device_iphone15 = request.form.get("device_iphone15") == "on"

        _apply_badges_from_form(a)
        _ensure_top_badge(a)
        if request.form.get("active_from_registration") == "on":
            a.active_from_registration = ActiveFromRegistration()

        db.session.add(a)
        created.append(a)

    # Порядок как при добавлении по одной: последняя строка списка — самая
    # свежая и оказывается сверху (сортировка по created_at desc). Значит,
    # первой созданной строке даём самый старый created_at.
    for position, a in enumerate(created):
        a.created_at = base_time - timedelta(
            microseconds=len(created) - 1 - position
        )

    db.session.flush()

    for a in created:
        db.session.add(StatusHistory(
            account_id=a.id,
            old_status=None,
            new_status=a.status,
            changed_by=current_user.id,
            changed_by_username=current_user.username,
        ))

    if created:
        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action="create_accounts_bulk",
            target="bulk",
            details=(
                f"Добавлено {len(created)}: "
                + ", ".join(a.email for a in created[:25])
                + ("…" if len(created) > 25 else "")
                + (
                    f"; владелец {target_owner.username}"
                    if target_owner.id != current_user.id else ""
                )
                + ("; ☁️ автоотправка через облачный телефон" if auto_send else "")
            ),
        ))
    db.session.commit()

    message = f"Добавлено аккаунтов: {len(created)}"
    if target_owner.id != current_user.id:
        message += f" (владелец: {target_owner.username})"
    if skipped:
        message += f", пропущено (уже есть): {len(skipped)}"
    if errors:
        message += f", не разобрано строк: {len(errors)}"
    flash(message, "success" if created else "warning")
    if auto_send and created:
        flash(
            f"☁️ Автоотправка через облачный телефон: {len(created)} в очереди — "
            "ссылки уйдут по мере появления свободных прокси в пуле регистрации.",
            "success",
        )
    if errors:
        tail = "; ".join(errors[:5]) + ("…" if len(errors) > 5 else "")
        flash("Не разобрано: " + tail, "warning")

    return redirect(url_for("routes.index", tab=current_tab))


@bp.route("/accounts/bulk/auto-send", methods=["POST"])
@login_required
def account_bulk_auto_send():
    """Ставит выбранные аккаунты в очередь отправки ссылок через облачный телефон.

    Только админ: телефоны DuoPlus общие, а аккаунты могут принадлежать
    другому пользователю (например, tkach) — владелец аккаунта не меняется.
    Прокси для регистрации берутся из пула владельца или общего пула админа.
    """
    if current_user.role != "admin":
        return jsonify(
            ok=False,
            error="Отправлять ссылки через облачный телефон может только админ",
        ), 403

    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    results = []
    queued = 0
    skipped = 0

    for raw_id in ids:
        try:
            acc_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        account = db.session.get(Account, acc_id)
        if account is None:
            results.append({"id": acc_id, "ok": False, "error": "не найден"})
            continue
        email = (account.email or "").strip()
        if account.sold:
            skipped += 1
            results.append({
                "id": acc_id, "ok": True, "skipped": True,
                "email": email, "note": "аккаунт продан",
            })
            continue
        if account.auto_link:
            skipped += 1
            results.append({
                "id": acc_id, "ok": True, "skipped": True,
                "email": email, "note": "ссылка уже создана",
            })
            continue
        if not email or not (account.email_password or "").strip():
            results.append({
                "id": acc_id, "ok": False, "email": email,
                "error": "нет почты или пароля почты",
            })
            continue
        if account.auto_send:
            skipped += 1
            results.append({
                "id": acc_id, "ok": True, "skipped": True,
                "email": email, "note": "уже в очереди",
            })
            continue

        account.auto_send = True
        account.auto_send_at = None
        account.auto_send_error = None
        owner = db.session.get(User, account.created_by)
        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action="ka_auto_send_queued",
            target=email,
            details=(
                f"В очередь автоотправки ссылки через облачный телефон; "
                f"аккаунт #{account.id}, владелец "
                f"{owner.username if owner else '—'}"
            )[:500],
        ))
        queued += 1
        results.append({"id": acc_id, "ok": True, "email": email})

    db.session.commit()
    return jsonify(
        ok=True, done=queued, skipped=skipped, total=len(results), results=results
    )


@bp.route("/activation/prices")
@login_required
def activation_prices():
    """Доступные цены BOB для активации телефона (только админ)."""
    if current_user.role != "admin":
        return jsonify(ok=False, error="Только админ"), 403
    country = (request.args.get("country") or "DE").strip().upper()
    if country not in ("DE", "AT"):
        country = "DE"
    from app import activation
    try:
        prices = [round(p, 2) for p in activation.get_prices(country)]
    except Exception as error:  # noqa: BLE001
        return jsonify(ok=False, error=str(error)[:300]), 502
    unique = []
    for price in prices:
        if price > 0 and price not in unique:
            unique.append(price)
    return jsonify(ok=True, country=country, prices=unique)


@bp.route("/accounts/bulk/activate", methods=["POST"])
@login_required
def account_bulk_activate():
    """Ставит выбранные аккаунты в очередь активации телефона (DuoPlus+Spanch)."""
    if current_user.role != "admin":
        return jsonify(
            ok=False, error="Активацию через облачный телефон может запускать только админ"
        ), 403

    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    country = (data.get("country") or "DE").strip().upper()
    if country not in ("DE", "AT"):
        country = "DE"
    selected_prices = []
    for raw_price in data.get("prices") or []:
        try:
            price = round(float(raw_price), 2)
        except (TypeError, ValueError):
            continue
        if price > 0 and price not in selected_prices:
            selected_prices.append(price)
    selected_prices = selected_prices[:4]
    if not selected_prices:
        return jsonify(ok=False, error="Выбери хотя бы одну цену номера BOB"), 400
    results = []
    queued = 0
    skipped = 0
    now = datetime.utcnow()

    for raw_id in ids:
        try:
            acc_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        account = db.session.get(Account, acc_id)
        if account is None:
            results.append({"id": acc_id, "ok": False, "error": "не найден"})
            continue
        email = (account.email or "").strip()
        if account.sold:
            skipped += 1
            results.append({"id": acc_id, "ok": True, "skipped": True,
                            "email": email, "note": "аккаунт продан"})
            continue
        if account.has_profile or account.has_cookies or account.activation_verified_at:
            skipped += 1
            results.append({"id": acc_id, "ok": True, "skipped": True,
                            "email": email, "note": "уже есть куки или профиль / номер подтверждён"})
            continue
        if account.activation_state in ("queued", "running"):
            skipped += 1
            results.append({"id": acc_id, "ok": True, "skipped": True,
                            "email": email, "note": "уже в очереди активации"})
            continue
        if not second_link.second_link_for_account(account.id):
            results.append({"id": acc_id, "ok": False, "email": email,
                            "error": "нет второй ссылки регистрации"})
            continue
        if not (account.proxy_record or account.reg_proxy):
            results.append({"id": acc_id, "ok": False, "email": email,
                            "error": "у аккаунта нет прокси"})
            continue

        account.activation_country = country
        account.activation_state = "queued"
        account.activation_attempts = 0
        account.activation_error = None
        account.activation_cooldown_until = None
        account.activation_updated_at = now
        account.activation_phone = None
        account.activation_phone_cost = None
        account.activation_verified_at = None
        account.activation_price_candidates = json.dumps(selected_prices)
        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action="activation_queued",
            target=email,
            details=(f"В очередь активации телефона; страна {country}; "
                     f"цены BOB {selected_prices}; аккаунт #{account.id}"),
        ))
        queued += 1
        results.append({"id": acc_id, "ok": True, "email": email, "country": country})

    db.session.commit()
    return jsonify(
        ok=True, done=queued, skipped=skipped, total=len(results), results=results
    )


# ============================================================
# ПОДАРИТЬ (ПЕРЕДАТЬ) АККАУНТЫ ДРУГОМУ ПОЛЬЗОВАТЕЛЮ
# ============================================================
@bp.route("/accounts/gift/recipients")
@login_required
def account_gift_recipients():
    """Список пользователей, которым можно подарить аккаунты (все, кроме себя)."""
    users = (
        User.query.filter(User.id != current_user.id)
        .order_by(User.username.asc())
        .all()
    )
    return jsonify(ok=True, recipients=[
        {"id": u.id, "username": u.username} for u in users
    ])

@bp.route("/accounts/bulk/gift", methods=["POST"])
@login_required
def account_bulk_gift():
    """Передаёт выбранные аккаунты другому пользователю.

    Переносится всё: почта, пароли, куки, снапшот AdsPower, тикеты,
    отписки, история и т.д. У дарителя аккаунт исчезает, у получателя
    появляется с пометкой «подарок»: расходы (номер, почта, оплата)
    получателю не пишутся — их уже оплатил даритель.
    """
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("ids") or []
    try:
        recipient_id = int(data.get("recipient_id") or 0)
    except (TypeError, ValueError):
        recipient_id = 0
    recipient = db.session.get(User, recipient_id) if recipient_id else None
    if recipient is None:
        return jsonify(ok=False, error="Выберите получателя"), 400
    if recipient.id == current_user.id:
        return jsonify(ok=False, error="Нельзя подарить аккаунты самому себе"), 400

    ids = []
    for raw_id in raw_ids:
        try:
            acc_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if acc_id not in ids:
            ids.append(acc_id)
    if not ids:
        return jsonify(ok=False, error="Ничего не выбрано"), 400

    from app import adspower, adspower_profiles
    from app.models import Proxy

    is_admin = current_user.role == "admin"
    now = datetime.utcnow()
    results = []
    gifted = 0
    skipped = 0
    cancelled_orders = []

    for acc_id in ids:
        account = db.session.get(Account, acc_id)
        if account is None:
            results.append({"id": acc_id, "ok": False, "error": "не найден"})
            continue
        email = (account.email or "").strip()
        if account.created_by != current_user.id and not is_admin:
            results.append({"id": acc_id, "ok": False, "email": email,
                            "error": "нет прав"})
            continue
        if account.created_by == recipient.id:
            skipped += 1
            results.append({"id": acc_id, "ok": True, "skipped": True,
                            "email": email, "note": "уже у получателя"})
            continue

        giver_id = account.created_by
        giver = db.session.get(User, giver_id) if giver_id else None
        giver_name = giver.username if giver else "—"

        # Открытые брони в витрине дарителя снимаем, а с витрины убираем:
        # иначе покупатель мог бы оплатить уже подаренный аккаунт.
        open_orders = db.session.scalars(
            select(ShopOrder).where(
                ShopOrder.account_id == account.id,
                ShopOrder.status.in_([ShopOrder.PENDING, ShopOrder.FAILED]),
            )
        ).all()
        cancelled_orders.extend((order, giver_id) for order in open_orders)
        account.for_sale = False

        # Профиль в AdsPower живёт в аккаунте дарителя. Снимаем снапшот
        # (куки + отпечаток + прокси) и удаляем профиль, чтобы получатель
        # мог воссоздать его у себя; если AdsPower недоступен — просто
        # отвязываем профиль, данные аккаунта при этом не теряются.
        if account.adspower_profile_id:
            if adspower.configured(giver_id):
                try:
                    adspower_profiles.snapshot_and_delete(account)
                except Exception:  # noqa: BLE001 — перенос важнее чистки профиля
                    db.session.rollback()
                    account = db.session.get(Account, acc_id)
                    account.adspower_profile_id = None
                    account.is_on_pc = False
            else:
                account.adspower_profile_id = None
                account.is_on_pc = False

        # Прокси, закреплённая за аккаунтом, переезжает вместе с ним.
        Proxy.query.filter_by(account_id=account.id).update(
            {"owner_id": recipient.id}, synchronize_session=False
        )

        # Фоновые очереди дарителя к аккаунту больше не относятся.
        account.auto_send = False
        account.auto_send_at = None
        account.auto_send_error = None
        account.dialog_state = None
        account.dialog_error = None

        # Слепок для бухгалтерии дарителя: расходы на аккаунт остаются у него.
        db.session.add(GiftTransfer(
            account_id=account.id,
            giver_id=giver_id,
            recipient_id=recipient.id,
            email=email,
            reg_date=account.reg_date,
            cost_amount=account.cost_amount,
            email_amount=account.email_charge.amount if account.email_charge else None,
            payment_amount=account.payment_amount,
            is_work=bool(account.is_work),
            was_sold=bool(account.sold),
            sold_price=account.sold_price,
            sold_date=account.sold_date,
            created_at=now,
        ))

        account.created_by = recipient.id
        account.gifted_from_id = giver_id
        account.gifted_at = now
        account.updated_at = now

        db.session.add(Log(
            user_id=current_user.id,
            username=current_user.username,
            action="gift_account",
            target=email,
            details=f"Подарен: {giver_name} → {recipient.username}",
        ))
        db.session.flush()
        gifted += 1
        results.append({"id": acc_id, "ok": True, "email": email,
                        "recipient": recipient.username})

    # Потом снимаем внешние счета отменённых броней (сеть — после коммита).
    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="gift_accounts",
        target="bulk",
        details=(f"Передано {gifted} акк. получателю {recipient.username}: "
                 + ", ".join(r.get("email", "") for r in results if r.get("ok") and not r.get("skipped"))[:400]),
    ))
    db.session.commit()

    # Брони сняты в БД; счета в xRocket закрываем токеном дарителя
    # (после переноса владелец аккаунта уже другой).
    if cancelled_orders:
        from app import xrocket
        for order, giver_id in cancelled_orders:
            order.status = ShopOrder.CANCELLED
        db.session.commit()
        for order, giver_id in cancelled_orders:
            try:
                xrocket.cancel_invoice(
                    client_invoice_id=order.client_order_id, owner_id=giver_id
                )
            except Exception:  # noqa: BLE001 — бронь уже снята в БД
                pass

    return jsonify(
        ok=True, done=gifted, skipped=skipped, total=len(results),
        recipient=recipient.username, results=results,
    )


# ============================================================
# АВТО-ДИАЛОГИ МЕЖДУ ПАРАМИ АККАУНТОВ
# ============================================================
def _dialog_worker_token_ok():
    token = (current_app.config.get("DIALOG_WORKER_TOKEN") or "").strip()
    if not token:
        return True
    got = (request.headers.get("X-Dialog-Token") or "").strip()
    return bool(got) and compare_digest(got, token)


def _dialog_account_payload(account):
    return {
        "id": account.id,
        "email": account.email or "",
        "nick": account.nick or "",
        "owner_id": account.created_by or 1,
        "profile_id": account.adspower_profile_id or "",
    }


def _dialog_stop_job(job, message, *, usernames=None):
    now = datetime.utcnow()
    job.state = "error"
    job.error = (message or "ошибка диалога")[:500]
    job.updated_at = now
    for acc_id in (job.seller_id, job.buyer_id):
        acc = db.session.get(Account, acc_id)
        if acc is not None:
            acc.dialog_state = "error"
            acc.dialog_error = (message or "ошибка диалога")[:500]
            acc.dialog_updated_at = now
    db.session.add(Log(
        user_id=job.created_by, username="Dialog", action="dialog_error",
        target=f"#{job.id}",
        details=(message or "")[:500],
    ))
    db.session.commit()


@bp.route("/accounts/bulk/dialog", methods=["POST"])
@login_required
def account_bulk_dialog():
    """Разбивает выбранные аккаунты на пары и ставит авто-диалоги в очередь."""
    if current_user.role != "admin":
        return jsonify(ok=False, error="Авто-диалоги может запускать только админ"), 403
    data = request.get_json(silent=True) or {}
    ids = []
    for raw_id in data.get("ids") or []:
        try:
            ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    now = datetime.utcnow()
    results = []
    queued = 0
    skipped = 0
    accounts = []
    for acc_id in ids:
        account = db.session.get(Account, acc_id)
        if account is None:
            results.append({"id": acc_id, "ok": False, "error": "аккаунт не найден"})
            continue
        if account.dialog_state in ("queued", "running"):
            skipped += 1
            results.append({"id": account.id, "ok": True, "skipped": True,
                            "email": account.email, "note": "уже в очереди диалога"})
            continue
        accounts.append(account)
    if len(accounts) < 2:
        return jsonify(ok=False, error="Нужно выбрать минимум 2 свободных аккаунта",
                       results=results), 400

    pairs, unpaired, error_text = dialogs.plan_dialog_pairs(accounts)
    if error_text:
        return jsonify(ok=False, error=error_text, results=results), 400
    for acc in unpaired:
        results.append({
            "id": acc.id, "ok": False, "email": acc.email,
            "error": "остался без пары",
        })
    template_base = DialogJob.query.count()

    for seller, buyer in pairs:
        job = DialogJob.query.filter_by(
            seller_id=seller.id, buyer_id=buyer.id, state="error"
        ).order_by(DialogJob.id.desc()).first()
        if job is None:
            template_id = (template_base + queued) % len(dialogs.DIALOG_TEMPLATES)
            job = DialogJob(
                seller_id=seller.id, buyer_id=buyer.id,
                template_id=template_id, step=0, state="queued",
                created_by=current_user.id, created_at=now, updated_at=now,
            )
            db.session.add(job)
        else:
            # После ручной правки продолжаем с сохранённого шага.
            job.state = "queued"
            job.error = None
            job.worker_message = None
            job.updated_at = now
        for acc in (seller, buyer):
            acc.dialog_state = "queued"
            acc.dialog_error = None
            acc.dialog_updated_at = now
        db.session.add(Log(
            user_id=current_user.id, username=current_user.username,
            action="dialog_queued", target=f"{seller.email} ↔ {buyer.email}",
            details=f"Пара #{seller.id}/{buyer.id}, шаблон {job.template_id}",
        ))
        queued += 1
        results.append({"id": seller.id, "ok": True,
                        "email": seller.email, "buyer": buyer.email})
    db.session.commit()
    return jsonify(ok=True, done=queued, skipped=skipped, results=results)


@bp.route("/api/dialog-worker/next")
def dialog_worker_next():
    """Локальный воркер забирает следующую пару (или продолжает running)."""
    if not _dialog_worker_token_ok():
        return jsonify(ok=False, error="forbidden"), 403
    from app import adspower_profiles
    while True:
        job = (
            DialogJob.query
            .filter(DialogJob.state.in_(["queued", "running"]))
            .order_by(DialogJob.id.asc())
            .first()
        )
        if job is None:
            return jsonify(ok=True, job=None)
        now = datetime.utcnow()
        if job.state == "queued":
            job.state = "running"
            job.started_at = job.started_at or now
            job.updated_at = now
            db.session.commit()
        seller = db.session.get(Account, job.seller_id)
        buyer = db.session.get(Account, job.buyer_id)
        if seller is None or buyer is None:
            _dialog_stop_job(job, "один из аккаунтов пары не найден")
            continue
        failure = ""
        for acc in (seller, buyer):
            if not acc.adspower_profile_id:
                try:
                    adspower_profiles.recreate_for_account(acc)
                except Exception as error:  # noqa: BLE001
                    db.session.rollback()
                    failure = f"профиль {acc.email}: {error}"
                    break
        if failure:
            _dialog_stop_job(job, failure)
            continue
        db.session.commit()
        return jsonify(ok=True, job={
            "id": job.id,
            "template_id": job.template_id,
            "step": int(job.step or 0),
            "messages": dialogs.template_messages(job.template_id),
            "seller": _dialog_account_payload(seller),
            "buyer": _dialog_account_payload(buyer),
        })


@bp.route("/api/dialog-worker/progress", methods=["POST"])
def dialog_worker_progress():
    if not _dialog_worker_token_ok():
        return jsonify(ok=False, error="forbidden"), 403
    data = request.get_json(silent=True) or {}
    job = db.session.get(DialogJob, int(data.get("job_id") or 0))
    if job is None:
        return jsonify(ok=False, error="job not found"), 404
    now = datetime.utcnow()
    job.step = int(data.get("step") or 0)
    job.worker_message = (str(data.get("message") or ""))[:255] or None
    job.updated_at = now
    job.state = "running"
    db.session.commit()
    return jsonify(ok=True)


@bp.route("/api/dialog-worker/error", methods=["POST"])
def dialog_worker_error():
    if not _dialog_worker_token_ok():
        return jsonify(ok=False, error="forbidden"), 403
    data = request.get_json(silent=True) or {}
    job = db.session.get(DialogJob, int(data.get("job_id") or 0))
    if job is None:
        return jsonify(ok=False, error="job not found"), 404
    _dialog_stop_job(job, str(data.get("error") or "ошибка диалога"))
    return jsonify(ok=True)


@bp.route("/api/dialog-worker/complete", methods=["POST"])
def dialog_worker_complete():
    if not _dialog_worker_token_ok():
        return jsonify(ok=False, error="forbidden"), 403
    data = request.get_json(silent=True) or {}
    job = db.session.get(DialogJob, int(data.get("job_id") or 0))
    if job is None:
        return jsonify(ok=False, error="job not found"), 404
    if job.state == "done":
        return jsonify(ok=True)
    step = int(data.get("step") or job.step or 0)
    job.step = step
    job.state = "done"
    job.error = None
    job.finished_at = datetime.utcnow()
    job.updated_at = job.finished_at
    db.session.commit()
    dialogs.finish_dialog_pair(
        job.seller_id, job.buyer_id, step or len(dialogs.template_messages(job.template_id)),
        template_id=job.template_id,
    )
    return jsonify(ok=True)


# ============================================================
# JSON ДАННЫХ АККАУНТА (для модалки и тултипа)
# ============================================================
@bp.route("/account/<int:acc_id>/json")
@login_required
def account_json(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    is_owner = (a.created_by == current_user.id)
    can_view_others = is_admin or current_user.can_view_others

    # Если не владелец, не админ и не имеет права видеть — запрет
    if not is_owner and not can_view_others:
        return {"error": "forbidden"}, 403

    # Если может видеть чужие, но НЕ редактировать — возвращаем урезанные данные
    can_edit_others = is_admin or current_user.can_edit_others
    can_full_access = is_owner or can_edit_others

    if not can_full_access:
        # Только базовая инфа, без паролей, куки, тикетов
        return {
            "id": a.id,
            "reg_date": a.reg_date.strftime("%Y-%m-%d") if a.reg_date else "",
            "reg_time": a.reg_time or "",
            "email": a.email or "",
            "nick": a.nick or "",
            "status": a.status or "online",
            "is_top": a.is_top,
            "is_work": a.is_work,
            "device_android": a.device_android,
            "device_iphone11": a.device_iphone11,
            "device_iphone15": a.device_iphone15,
            "restricted": True,
            "creator_username": a.creator_username,
        }

    # Полный доступ
    result = {
        "id": a.id,
        "reg_date": a.reg_date.strftime("%Y-%m-%d") if a.reg_date else "",
        "reg_time": a.reg_time or "",
        "email": a.email or "",
        "email_password": a.email_password or "",
        "nick": a.nick or "",
        "account_password": a.account_password or "",
        "phone": a.phone or "",
        "status": a.status or "online",
        "is_top": a.is_top,
        "reliability": _reliability_choice(a),
        "very_reliable": bool(a.reliability_badge and a.reliability_badge.very_reliable),
        "especially_reliable": bool(a.reliability_badge and a.reliability_badge.especially_reliable),
        "for_sale": a.for_sale,
        "sold": a.sold,
        "sold_price": a.sold_price or "",
        "sold_date": a.sold_date.strftime("%Y-%m-%d %H:%M") if a.sold_date else "",
        "has_cookies": bool(a.cookies_text),
        "cookies_text": a.cookies_text or "",
        "adspower_profile_id": a.adspower_profile_id or "",
        "adspower_created_at": (
            a.adspower_created_at.strftime("%d.%m.%Y %H:%M")
            if a.adspower_created_at else ""
        ),
        "activation_country": a.activation_country or "",
        "activation_phone": a.activation_phone or "",
        "activation_phone_cost": (
            a.activation_phone_cost if a.activation_phone_cost is not None else ""
        ),
        "activation_state": a.activation_state or "",
        "activation_error": a.activation_error or "",
        "activation_verified_at": (
            a.activation_verified_at.strftime("%d.%m.%Y %H:%M")
            if a.activation_verified_at else ""
        ),
        "activation_updated_at": (
            a.activation_updated_at.strftime("%d.%m.%Y %H:%M")
            if a.activation_updated_at else ""
        ),
        "dialog_state": a.dialog_state or "",
        "dialog_error": a.dialog_error or "",
        "dialog_updated_at": (
            a.dialog_updated_at.strftime("%d.%m.%Y %H:%M")
            if a.dialog_updated_at else ""
        ),
        "adspower_cookies_at": (
            a.adspower_cookies_at.strftime("%d.%m.%Y %H:%M")
            if a.adspower_cookies_at else ""
        ),
        "adspower_deleted_at": (
            a.adspower_deleted_at.strftime("%d.%m.%Y %H:%M")
            if a.adspower_deleted_at else ""
        ),
        "adspower_can_recreate": a.can_recreate_profile,
        "mail_checked_at": (
            a.mail_checked_at.strftime("%d.%m.%Y %H:%M") if a.mail_checked_at else ""
        ),
        "mail_error": a.mail_error or "",
        "is_on_pc": a.is_on_pc,
        "payment_sent": a.payment_sent,
        "payment_amount": a.payment_amount if a.payment_amount is not None else "",
        "is_work": a.is_work,
        "total_earned": a.total_earned,
        "work_incomes": _serialize_work_incomes(a),
        "device_android": a.device_android,
        "device_iphone11": a.device_iphone11,
        "device_iphone15": a.device_iphone15,
        "active_from_registration": a.active_from_registration is not None,
        "tickets": [
            {
                "id": t.id,
                "letter_number": t.letter_number,
                "sent_date": t.sent_date.strftime("%Y-%m-%d") if t.sent_date else "",
                "text": t.text or "",
                "screens_sent": t.screens_sent,
                "outcome": t.outcome,
                "resolved_date": t.resolved_date.strftime("%Y-%m-%d") if t.resolved_date else "",
            }
            for t in sorted(a.support_tickets, key=lambda x: x.letter_number)
        ],
        "support_result_display": a.support_result_display or "",
        "support_days": a.support_days,
        "status_history": [
            {
                "old_status": h.old_status or "—",
                "new_status": h.new_status,
                "changed_at": h.changed_at.strftime("%d.%m.%Y %H:%M"),
                "changed_by": h.changed_by_username or "—",
            }
            for h in a.status_history_display
        ],
        "comment": a.comment or "",
        "buyer_note": a.buyer_note or "",
        "auto_link": bool(a.auto_link),
        "auto_link_at": (
            a.auto_link_at.strftime("%d.%m.%Y %H:%M") if a.auto_link_at else ""
        ),
        "reg_plz": a.reg_plz or "",
        "reg_proxy": a.reg_proxy or "",
        "auto_send": bool(a.auto_send),
        "auto_send_at": (
            a.auto_send_at.strftime("%d.%m.%Y %H:%M") if a.auto_send_at else ""
        ),
        "auto_send_error": a.auto_send_error or "",
        "cost_amount": a.cost_amount if a.cost_amount is not None else "",
        "created_by": a.created_by or 0,
        "creator_username": a.creator_username,
        "restricted": False,
    }
    if _can_view_registration_links(current_user) and (is_admin or is_owner):
        info = second_link.reminder_info(second_link.reminder_for(a.id))
        first = second_link.first_link_for(a.id)
        first_at = (first.received_at or first.created_at) if first else None
        result.update({
            "first_link": (
                (first.registration_link or "").strip() if first else ""
            ),
            "first_link_at": (
                first_at.strftime("%d.%m.%Y %H:%M") if first_at else ""
            ),
            "second_link": info["url"],
            "second_link_at": (
                info["at"].strftime("%d.%m.%Y %H:%M") if info["at"] else ""
            ),
            "second_link_deadline": (
                info["deadline"].strftime("%d.%m.%Y %H:%M") if info["deadline"] else ""
            ),
            "second_link_left_seconds": info["left_seconds"],
            "second_link_active": info["active"],
            "second_link_expired": info["expired"],
        })
    return result


# ============================================================
# СОХРАНЕНИЕ ИЗМЕНЕНИЙ АККАУНТА
# ============================================================
@bp.route("/account/<int:acc_id>/edit", methods=["POST"])
@login_required
def account_edit(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        flash("Нет прав редактировать этот аккаунт", "danger")
        return redirect(url_for("routes.index"))

    old_status = a.status

    a.reg_date = datetime.strptime(request.form["reg_date"], "%Y-%m-%d").date()
    a.reg_time = request.form.get("reg_time") or None
    a.email = request.form.get("email", "").strip()
    old_mail_password = a.email_password
    new_mail_password = request.form.get("email_password", "").strip()
    a.email_password = new_mail_password
    # Пароль исправили — снимаем старую ошибку входа, бот попробует снова
    # на ближайшем цикле, не дожидаясь паузы.
    if new_mail_password and new_mail_password != old_mail_password:
        a.mail_error = None
        a.mail_error_at = None
        a.mail_error_count = 0
        a.mail_checked_at = None
    a.nick = request.form.get("nick", "").strip() or None
    a.account_password = request.form.get("account_password", "").strip()
    a.phone = request.form.get("phone", "").strip() or None
    a.status = request.form.get("status", "online")
    if a.status not in ACCOUNT_STATUSES:
        a.status = "online"  # SALE и прочие неизвестные статусы не записываем
    a.comment = request.form.get("comment", "").strip() or None
    a.buyer_note = request.form.get("buyer_note", "").strip() or None
    cost_str = request.form.get("cost_amount", "").strip()
    try:
        if cost_str:
            cost_amount = float(cost_str)
            if not isfinite(cost_amount) or cost_amount < 0:
                raise ValueError
            a.cost_amount = cost_amount
    except ValueError:
        flash("Укажите корректную стоимость номера", "danger")
        return redirect(url_for("routes.index", tab=request.form.get("current_tab", "working")))

    # --- Продажа ---
    price_str = request.form.get("sold_price", "").strip()
    try:
        a.sold_price = float(price_str) if price_str else None
    except ValueError:
        a.sold_price = None

    # sold — самостоятельный флаг: ставится/снимается чекбоксом в модалке
    # (или кнопкой «Продан» / оплатой в боте) и не зависит от статуса.
    a.sold = request.form.get("sold") == "on"
    if a.sold and not a.sold_date:
        a.sold_date = datetime.utcnow()
    if not a.sold:
        a.sold_date = None

    _apply_account_status(a, old_status)

    # --- Support (простые поля) ---
    a.is_on_pc = request.form.get("is_on_pc") == "on"
    a.payment_sent = request.form.get("payment_sent") == "on"

    # --- Устройство ---
    a.device_android = request.form.get("device_android") == "on"
    a.device_iphone11 = request.form.get("device_iphone11") == "on"
    a.device_iphone15 = request.form.get("device_iphone15") == "on"

    # --- Плашка (ровно одна) ---
    _apply_badges_from_form(a)
    _ensure_top_badge(a)
    if request.form.get('active_from_registration') == 'on':
        if a.active_from_registration is None:
            a.active_from_registration = ActiveFromRegistration()
    else:
        a.active_from_registration = None

    # --- Работа ---
    old_is_work = a.is_work
    a.is_work = request.form.get("is_work") == "on"

    if a.is_work and not old_is_work:
        a.work_started_at = datetime.utcnow()
    elif not a.is_work:
        a.work_started_at = None

    # --- Оплата (сумма) ---
    pay_str = request.form.get("payment_amount", "").strip()
    try:
        a.payment_amount = float(pay_str) if pay_str else None
    except ValueError:
        a.payment_amount = None
    if a.payment_amount and a.payment_amount > 0:
        a.payment_sent = True

    # --- Куки ---
    # Поле в карточке скрыто и не отправляется. Пустое значение не должно
    # стирать куки: их пишут только кнопки AdsPower и ручная вставка.
    if request.form.get("cookies_text", "").strip():
        from app import adspower_profiles
        a.cookies_text = request.form["cookies_text"].strip()
        adspower_profiles.mark_logged_in(a, reason="куки сохранены в карточке аккаунта")

    _record_status_change(a, old_status)

    db.session.commit()

    changes = []
    if old_status != a.status:
        changes.append(f"Статус: {old_status} → {a.status}")
    if a.sold:
        changes.append("Продан")

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="edit_account",
        target=a.email,
        details="; ".join(changes) if changes else "Изменения",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Аккаунт {a.email} обновлён", "success")
    current_tab = request.form.get("current_tab", "working")
    return redirect(url_for("routes.index", tab=current_tab))


# ============================================================
# КУКИ: СКАЧАТЬ
# ============================================================
@bp.route("/account/<int:acc_id>/cookies/download")
@login_required
def cookies_download(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    is_owner = (a.created_by == current_user.id)
    can_edit_others = is_admin or current_user.can_edit_others
    if not is_owner and not can_edit_others:
        flash("Нет прав скачать куки этого аккаунта", "danger")
        return redirect(url_for("routes.index"))

    if not a.cookies_text:
        flash("У этого аккаунта нет куки", "warning")
        return redirect(url_for("routes.index"))

    email = a.email or "account"
    date_str = a.reg_date.strftime("%Y-%m-%d") if a.reg_date else "no-date"
    filename = f"{email}_{date_str}.txt"

    # В файле только сами cookies: ни логина/пароля почты, ни пароля аккаунта.
    full_text = a.cookies_text

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="download_cookies",
        target=a.email,
        details="",
    )
    db.session.add(log)
    db.session.commit()

    return Response(
        full_text,
        mimetype="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ============================================================
# КУКИ: ЗАГРУЗИТЬ ИЗ ADSPOWER
# ============================================================
@bp.route("/account/<int:acc_id>/cookies/adspower", methods=["POST"])
@login_required
def cookies_from_adspower(acc_id):
    """Берёт cookies профиля AdsPower (имя профиля = email) и сохраняет их."""
    a = Account.query.get_or_404(acc_id)

    is_admin = (current_user.role == "admin")
    is_owner = (a.created_by == current_user.id)
    if not is_owner and not (is_admin or current_user.can_edit_others):
        return jsonify(ok=False, error="Нет прав менять куки этого аккаунта"), 403

    from app import adspower, adspower_profiles

    try:
        pulled = adspower.pull_cookies(a.email, a.created_by)
    except adspower.AdsPowerNotConfigured as error:
        return jsonify(ok=False, error=str(error)), 503
    except adspower.ProfileNotFound as error:
        return jsonify(ok=False, error=str(error)), 404
    except adspower.AdsPowerError as error:
        current_app.logger.warning(
            "AdsPower cookies %s failed: %s", a.email, error
        )
        return jsonify(ok=False, error=str(error)), 502

    a.cookies_text = pulled.text
    a.adspower_profile_id = pulled.profile_id
    a.adspower_cookies_at = datetime.utcnow()
    adspower_profiles.mark_logged_in(a, reason="куки получены из AdsPower")

    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="adspower_cookies",
        target=a.email,
        details=(
            f"профиль {pulled.profile_id}; cookies: {pulled.count} "
            f"из {pulled.total}"
        ),
    ))
    db.session.commit()

    return jsonify(
        ok=True,
        cookies=pulled.text,
        count=pulled.count,
        total=pulled.total,
        profile_id=pulled.profile_id,
        synced_at=a.adspower_cookies_at.strftime("%d.%m.%Y %H:%M"),
    )


# ============================================================
# КУКИ: РУЧНАЯ ВСТАВКА
# ============================================================
def _parse_cookies_text(text):
    """Разбирает вставленный текст cookies.

    Возвращает (текст для сохранения, сколько cookies) либо (None, 0), если
    это не похоже на cookies. Понимает JSON-массив, JSON вида {"cookies": [...]}
    (экспорт расширений) и Netscape-текст (строки через табуляцию).
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict) and isinstance(parsed.get("cookies"), list):
        parsed = parsed["cookies"]
    if isinstance(parsed, list):
        if not parsed:
            return None, 0
        return json.dumps(parsed, ensure_ascii=False, indent=2), len(parsed)

    rows = [
        line for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    tabbed = [line for line in rows if len(line.split("\t")) >= 6]
    if tabbed and len(tabbed) >= max(1, len(rows) - 1):
        return text, len(tabbed)

    return None, 0


@bp.route("/account/<int:acc_id>/cookies/save", methods=["POST"])
@login_required
def cookies_save(acc_id):
    """Ручная вставка cookies: вставил текст — сохранили.

    Куки — единственное, без чего аккаунт не попадает в витрину, а из
    AdsPower они есть не у всех, поэтому путь руками должен работать.
    """
    a = Account.query.get_or_404(acc_id)

    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return jsonify(ok=False, error="Нет прав менять куки этого аккаунта"), 403

    payload = request.get_json(silent=True) or request.form
    raw = (payload.get("cookies_text") or "").strip()
    if not raw:
        return jsonify(ok=False, error="Вставьте текст cookies"), 400

    text, count = _parse_cookies_text(raw)
    if text is None:
        return jsonify(
            ok=False,
            error="Не похоже на cookies: нужен JSON из расширения или "
                  "Netscape-текст (строки через табуляцию)",
        ), 400

    a.cookies_text = text
    from app import adspower_profiles
    adspower_profiles.mark_logged_in(a, reason="куки вставлены вручную")
    db.session.add(Log(
        user_id=current_user.id,
        username=current_user.username,
        action="cookies_paste",
        target=a.email,
        details=f"ручная вставка: {count} cookies",
    ))
    db.session.commit()

    current_app.logger.info("cookies вставлены руками: %s (%s)", a.email, count)
    return jsonify(
        ok=True,
        count=count,
        cookies=text,
        synced_at=datetime.utcnow().strftime("%d.%m.%Y %H:%M"),
    )


# ============================================================
# КУКИ: УДАЛИТЬ
# ============================================================
@bp.route("/account/<int:acc_id>/cookies/delete", methods=["POST"])
@login_required
def cookies_delete(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        flash("Нет прав удалить куки этого аккаунта", "danger")
        return redirect(url_for("routes.index"))

    a.cookies_text = None
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="delete_cookies",
        target=a.email,
        details="",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Куки аккаунта {a.email} удалены", "warning")
    return redirect(url_for("routes.index"))


# ============================================================
# ОТПИСКИ: СПИСОК
# ============================================================
@bp.route("/account/<int:acc_id>/unsubs/json")
@login_required
def unsubs_json(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    is_owner = (a.created_by == current_user.id)
    can_edit_others = is_admin or current_user.can_edit_others
    if not is_owner and not can_edit_others:
        return []

    return [
        {
            "id": u.id,
            "email": u.email or "",
            "date": u.date.strftime("%Y-%m-%d") if u.date else "",
            "time": u.time or "",
            "comment": u.comment or "",
            "paired_id": u.paired_id,
        }
        for u in a.unsubscribes
    ]


# ============================================================
# ОТПИСКИ: ДОБАВИТЬ
# ============================================================
@bp.route("/account/<int:acc_id>/unsubs/add", methods=["POST"])
@login_required
def unsubs_add(acc_id):
    a = Account.query.get_or_404(acc_id)

    # Проверка прав
    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    email = request.form.get("email", "").strip() or None
    date_str = request.form.get("date", "").strip()
    time_str = request.form.get("time", "").strip() or None
    comment = request.form.get("comment", "").strip() or None

    unsub_date = None
    if date_str:
        try:
            unsub_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    u_a = Unsubscribe(
        account_id=a.id,
        email=email,
        date=unsub_date,
        time=time_str,
        comment=comment,
    )
    db.session.add(u_a)
    db.session.flush()

    if email:
        account_b = Account.query.filter_by(email=email).first()
        if account_b and account_b.id != a.id:
            u_b = Unsubscribe(
                account_id=account_b.id,
                email=a.email,
                date=unsub_date,
                time=time_str,
                comment=comment,
                paired_id=u_a.id,
            )
            db.session.add(u_b)
            db.session.flush()
            u_a.paired_id = u_b.id

    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="add_unsubscribe",
        target=a.email,
        details=f"Собеседник: {email}, {date_str} {time_str or ''}",
    )
    db.session.add(log)
    db.session.commit()

    return {"ok": True, "id": u_a.id}


# ============================================================
# ОТПИСКИ: УДАЛИТЬ
# ============================================================
@bp.route("/unsubs/<int:unsub_id>/delete", methods=["POST"])
@login_required
def unsubs_delete(unsub_id):
    u = Unsubscribe.query.get_or_404(unsub_id)
    a = u.account

    # Проверка прав
    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    acc_email = a.email if a else ""

    if u.paired_id:
        paired = Unsubscribe.query.get(u.paired_id)
        if paired:
            db.session.delete(paired)

    db.session.delete(u)
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="delete_unsubscribe",
        target=acc_email,
        details=f"ID отписки: {unsub_id}",
    )
    db.session.add(log)
    db.session.commit()

    return {"ok": True}


# ============================================================
# ОТПИСКИ: РЕДАКТИРОВАТЬ
# ============================================================
@bp.route("/unsubs/<int:unsub_id>/edit", methods=["POST"])
@login_required
def unsubs_edit(unsub_id):
    u = Unsubscribe.query.get_or_404(unsub_id)

    # Проверка прав — владелец аккаунта
    a = u.account
    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    date_str = request.form.get("date", "").strip()
    time_str = request.form.get("time", "").strip() or None
    comment = request.form.get("comment", "").strip() or None

    unsub_date = None
    if date_str:
        try:
            unsub_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    u.date = unsub_date
    u.time = time_str
    u.comment = comment

    if u.paired_id:
        paired = Unsubscribe.query.get(u.paired_id)
        if paired:
            paired.date = unsub_date
            paired.time = time_str
            paired.comment = comment

    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="edit_unsubscribe",
        target=a.email if a else "",
        details=f"ID: {unsub_id}",
    )
    db.session.add(log)
    db.session.commit()

    return {"ok": True}


# ============================================================
# ЛОГИ
# ============================================================
@bp.route("/logs")
@login_required
def logs():
    """Журнал действий. Обычный пользователь видит только свои записи."""
    user_filter = request.args.get("user", "").strip()
    action_filter = request.args.get("action", "").strip()

    query = Log.query

    # Чужие логи — это чужие почты и аккаунты: не показываем их никому,
    # кроме администратора.
    if current_user.role != "admin":
        query = query.filter(Log.user_id == current_user.id)

    if user_filter:
        query = query.filter(Log.username.ilike(f"%{user_filter}%"))
    if action_filter:
        query = query.filter(Log.action == action_filter)

    logs_list = query.order_by(Log.created_at.desc()).limit(500).all()
    if current_user.role == "admin":
        all_actions = [r[0] for r in db.session.query(Log.action).distinct().all()]
    else:
        all_actions = [r[0] for r in db.session.query(Log.action)
                       .filter(Log.user_id == current_user.id).distinct().all()]

    return render_template(
        "logs.html",
        logs=logs_list,
        user_filter=user_filter,
        action_filter=action_filter,
        all_actions=all_actions,
    )


# ============================================================
# УДАЛЕНИЕ АККАУНТА
# ============================================================
@bp.route("/account/<int:acc_id>/delete", methods=["POST"])
@login_required
def account_delete(acc_id):
    a = Account.query.get_or_404(acc_id)

    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others

    if a.created_by != current_user.id and not can_edit_others:
        flash("Нет прав удалить этот аккаунт", "danger")
        return redirect(url_for("routes.index"))

    email = a.email

    # Прокси ссылаются на аккаунт через proxies.account_id — отвязываем их,
    # иначе внешний ключ не даст удалить аккаунт (500 в модалке).
    from app.models import Proxy
    for proxy in Proxy.query.filter_by(account_id=a.id).all():
        proxy.account_id = None
        if proxy.status == "busy":
            proxy.status = "free"
            proxy.assigned_at = None
    db.session.flush()

    db.session.delete(a)
    db.session.commit()

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="delete_account",
        target=email,
        details="Аккаунт удалён",
    )
    db.session.add(log)
    db.session.commit()

    flash(f"Аккаунт {email} удалён", "warning")
    return redirect(url_for("routes.index"))


# ============================================================
# ТИКЕТЫ: ДОБАВИТЬ
# ============================================================
@bp.route("/account/<int:acc_id>/ticket/add", methods=["POST"])
@login_required
def ticket_add(acc_id):
    a = Account.query.get_or_404(acc_id)

    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    if len(a.support_tickets) >= 5:
        return {"error": "max_tickets"}, 400

    sent_date_str = request.form.get("sent_date", "").strip()
    if not sent_date_str:
        return {"error": "no_date"}, 400

    try:
        sent_date = datetime.strptime(sent_date_str, "%Y-%m-%d").date()
    except ValueError:
        return {"error": "bad_date"}, 400

    next_number = 1
    if a.support_tickets:
        next_number = max(t.letter_number for t in a.support_tickets) + 1

    outcome = request.form.get("outcome", "pending")
    resolved_date_str = request.form.get("resolved_date", "").strip()
    resolved_date = None
    if resolved_date_str and outcome != "pending":
        try:
            resolved_date = datetime.strptime(resolved_date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    t = SupportTicket(
        account_id=a.id,
        letter_number=next_number,
        sent_date=sent_date,
        text=request.form.get("text", "").strip() or None,
        screens_sent=request.form.get("screens_sent") == "on",
        outcome=outcome,
        resolved_date=resolved_date,
    )
    db.session.add(t)
    db.session.commit()

    result = {"ok": True, "id": t.id}

    # Письмо в ТП: собираем данные профиля и удаляем его из Ads Browser.
    if (outcome == "pending"
            and request.form.get("remove_profile") == "on"
            and a.adspower_profile_id):
        from app import adspower_profiles
        try:
            snapshot = adspower_profiles.snapshot_and_delete(a)
        except Exception as error:  # noqa: BLE001 — тикет важнее профиля
            current_app.logger.warning(
                "AdsPower snapshot %s failed: %s", a.email, error
            )
            result["profile_error"] = str(error)
        else:
            result["profile_removed"] = True
            result["profile_cookies"] = len(snapshot.get("cookies") or [])

    return result


# ============================================================
# ТИКЕТЫ: РЕДАКТИРОВАТЬ
# ============================================================
@bp.route("/ticket/<int:ticket_id>/edit", methods=["POST"])
@login_required
def ticket_edit(ticket_id):
    t = SupportTicket.query.get_or_404(ticket_id)
    a = t.account

    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    sent_date_str = request.form.get("sent_date", "").strip()
    if sent_date_str:
        try:
            t.sent_date = datetime.strptime(sent_date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    t.text = request.form.get("text", "").strip() or None
    t.screens_sent = request.form.get("screens_sent") == "on"
    t.outcome = request.form.get("outcome", "pending")

    resolved_date_str = request.form.get("resolved_date", "").strip()
    if resolved_date_str and t.outcome != "pending":
        try:
            t.resolved_date = datetime.strptime(resolved_date_str, "%Y-%m-%d").date()
        except ValueError:
            t.resolved_date = None
    else:
        t.resolved_date = None

    db.session.commit()
    return {"ok": True}


# ============================================================
# ТИКЕТЫ: УДАЛИТЬ
# ============================================================
@bp.route("/ticket/<int:ticket_id>/delete", methods=["POST"])
@login_required
def ticket_delete(ticket_id):
    t = SupportTicket.query.get_or_404(ticket_id)
    a = t.account

    is_admin = (current_user.role == "admin")
    can_edit_others = is_admin or current_user.can_edit_others
    if a.created_by != current_user.id and not can_edit_others:
        return {"error": "forbidden"}, 403

    db.session.delete(t)
    db.session.commit()
    return {"ok": True}


# ============================================================
# ВЫГРУЗКА СТАТИСТИКИ В EXCEL
# ============================================================
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter


@bp.route("/export/excel", methods=["POST"])
@login_required
def export_excel():
    is_admin = (current_user.role == "admin")
    can_view_others = is_admin or current_user.can_view_others

    user_filter = request.form.get("user_filter", "").strip()
    date_from_str = request.form.get("date_from", "").strip()
    date_to_str = request.form.get("date_to", "").strip()
    statuses = request.form.getlist("status")

    query = Account.query

    if not can_view_others:
        query = query.filter(Account.created_by == current_user.id)
    elif user_filter and user_filter != "all":
        try:
            uid = int(user_filter)
            query = query.filter(Account.created_by == uid)
        except ValueError:
            pass

    if date_from_str:
        try:
            d_from = datetime.strptime(date_from_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date >= d_from)
        except ValueError:
            pass
    if date_to_str:
        try:
            d_to = datetime.strptime(date_to_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date <= d_to)
        except ValueError:
            pass

    if statuses:
        query = query.filter(Account.status.in_(statuses))

    accounts = query.order_by(Account.reg_date.desc()).all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Аккаунты"

    headers = [
        "Дата регистрации", "Email", "Телефон", "Стоимость номера ($)",
        "Текущий статус", "ТОП", "История статусов",
        "Комментарий к аккаунту",
        "Оплата отправлена",
    ]
    for i in range(1, 6):
        headers += [
            f"Тикет {i}: дата", f"Тикет {i}: скрины", f"Тикет {i}: текст",
            f"Тикет {i}: результат", f"Тикет {i}: дата решения"
        ]
    headers.append("Дней между 1 и 2 письмом")

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4B0082")
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row_idx, a in enumerate(accounts, 2):
        history_str = "; ".join([
            f"{h.changed_at.strftime('%d.%m.%Y')}: {h.old_status or '—'}→{h.new_status}"
            for h in a.status_history_display
        ])

        col = 1
        ws.cell(row=row_idx, column=col, value=a.reg_date.strftime("%d.%m.%Y") if a.reg_date else ""); col += 1
        ws.cell(row=row_idx, column=col, value=a.email or ""); col += 1
        ws.cell(row=row_idx, column=col, value=a.phone or ""); col += 1
        ws.cell(row=row_idx, column=col, value=a.cost_amount if a.cost_amount is not None else 2.0); col += 1
        ws.cell(row=row_idx, column=col, value=a.status or ""); col += 1
        ws.cell(row=row_idx, column=col, value="👑" if a.is_top else ""); col += 1
        ws.cell(row=row_idx, column=col, value=history_str); col += 1
        ws.cell(row=row_idx, column=col, value=a.comment or ""); col += 1
        ws.cell(row=row_idx, column=col, value="Да" if a.payment_sent else "Нет"); col += 1

        tickets = sorted(a.support_tickets, key=lambda t: t.letter_number)

        for i in range(5):
            if i < len(tickets):
                t = tickets[i]
                outcome_text = {
                    "pending": "⏳ Ожидание",
                    "unlocked": "✅ UNLOCK",
                    "all_gesperrt": "❌ ALL Gesperrt",
                }.get(t.outcome, t.outcome)
                ws.cell(row=row_idx, column=col, value=t.sent_date.strftime("%d.%m.%Y") if t.sent_date else ""); col += 1
                ws.cell(row=row_idx, column=col, value="Да" if t.screens_sent else "Нет"); col += 1
                ws.cell(row=row_idx, column=col, value=t.text or ""); col += 1
                ws.cell(row=row_idx, column=col, value=outcome_text); col += 1
                ws.cell(row=row_idx, column=col, value=t.resolved_date.strftime("%d.%m.%Y") if t.resolved_date else ""); col += 1
            else:
                for _ in range(5):
                    ws.cell(row=row_idx, column=col, value=""); col += 1

        days_between = ""
        if len(tickets) >= 2 and tickets[0].sent_date and tickets[1].sent_date:
            days_between = (tickets[1].sent_date - tickets[0].sent_date).days
        ws.cell(row=row_idx, column=col, value=days_between)

    widths = [15, 30, 15, 12, 15, 8, 40, 35, 12]
    for _ in range(5):
        widths += [15, 10, 40, 20, 15]
    widths += [15]

    for col, width in enumerate(widths, 1):
        letter = get_column_letter(col)
        ws.column_dimensions[letter].width = width

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"accounts_export_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.xlsx"

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="export_excel",
        target="",
        details=f"Выгружено: {len(accounts)}",
    )
    db.session.add(log)
    db.session.commit()

    return Response(
        buf.read(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ============================================================
# ВЫГРУЗКА СТАТИСТИКИ В TXT
# ============================================================
@bp.route("/export/txt", methods=["POST"])
@login_required
def export_txt():
    from io import BytesIO
    from datetime import datetime

    is_admin = (current_user.role == "admin")
    can_view_others = is_admin or current_user.can_view_others

    user_filter = request.form.get("user_filter", "").strip()
    date_from_str = request.form.get("date_from", "").strip()
    date_to_str = request.form.get("date_to", "").strip()
    statuses = request.form.getlist("status")

    query = Account.query

    if not can_view_others:
        query = query.filter(Account.created_by == current_user.id)
    elif user_filter and user_filter != "all":
        try:
            uid = int(user_filter)
            query = query.filter(Account.created_by == uid)
        except ValueError:
            pass

    if date_from_str:
        try:
            d_from = datetime.strptime(date_from_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date >= d_from)
        except ValueError:
            pass
    if date_to_str:
        try:
            d_to = datetime.strptime(date_to_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date <= d_to)
        except ValueError:
            pass

    if statuses:
        query = query.filter(Account.status.in_(statuses))

    accounts = query.order_by(Account.reg_date.desc()).all()

    lines = []
    lines.append("=" * 70)
    lines.append(f"ВЫГРУЗКА АККАУНТОВ")
    lines.append(f"Дата выгрузки: {datetime.utcnow().strftime('%d.%m.%Y %H:%M')}")
    lines.append(f"Пользователь: {current_user.username}")
    lines.append(f"Всего аккаунтов: {len(accounts)}")
    lines.append("=" * 70)
    lines.append("")

    for i, a in enumerate(accounts, 1):
        lines.append(f"--- АККАУНТ #{i} (ID: {a.id}) ---")
        lines.append(f"Дата регистрации: {a.reg_date.strftime('%d.%m.%Y') if a.reg_date else '—'}")
        lines.append(f"Email: {a.email or '—'}")
        lines.append(f"Телефон: {a.phone or '—'}")
        lines.append(f"Стоимость номера: ${a.effective_cost:.2f}")
        lines.append(f"Статус: {a.status or '—'}")

        if a.comment:
            lines.append(f"Комментарий: {a.comment}")

        if a.support_tickets:
            tickets = sorted(a.support_tickets, key=lambda t: t.letter_number)
            lines.append(f"Обращения в ТП ({len(tickets)} шт.):")
            for t in tickets:
                outcome_map = {
                    "pending": "⏳ Ожидание",
                    "unlocked": "✅ UNLOCK",
                    "all_gesperrt": "❌ ALL Gesperrt",
                }
                outcome = outcome_map.get(t.outcome, t.outcome)
                lines.append(f"  📨 Тикет #{t.letter_number}")
                lines.append(f"     Дата письма: {t.sent_date.strftime('%d.%m.%Y') if t.sent_date else '—'}")
                lines.append(f"     Результат: {outcome}")
                if t.resolved_date:
                    lines.append(f"     Дата решения: {t.resolved_date.strftime('%d.%m.%Y')}")

        if a.unsubscribes:
            lines.append(f"Отписки ({len(a.unsubscribes)} шт.):")
            for u in a.unsubscribes:
                unsub_str = f"  📨 {u.email or '—'}"
                if u.date:
                    unsub_str += f" — {u.date.strftime('%d.%m.%Y')}"
                if u.time:
                    unsub_str += f" {u.time}"
                if u.paired_id:
                    unsub_str += " 🔗"
                lines.append(unsub_str)

        lines.append("")
        lines.append("-" * 70)
        lines.append("")

    full_text = "\n".join(lines)

    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="export_txt",
        target="",
        details=f"Выгружено: {len(accounts)}",
    )
    db.session.add(log)
    db.session.commit()

    filename = f"accounts_export_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.txt"

    return Response(
        full_text,
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )

# ============================================================
# ВЫГРУЗКА ПИСЕМ В ТП (только тикеты)
# ============================================================
@bp.route("/export/letters", methods=["POST"])
@login_required
def export_letters_txt():
    from datetime import datetime

    # --- Права ---
    is_admin = (current_user.role == "admin")
    can_view_others = is_admin or current_user.can_view_others

    # --- Фильтры (те же, что и для аккаунтов) ---
    user_filter = request.form.get("user_filter", "").strip()
    date_from_str = request.form.get("date_from", "").strip()
    date_to_str = request.form.get("date_to", "").strip()
    statuses = request.form.getlist("status")

    query = Account.query

    if not can_view_others:
        query = query.filter(Account.created_by == current_user.id)
    elif user_filter and user_filter != "all":
        try:
            uid = int(user_filter)
            query = query.filter(Account.created_by == uid)
        except ValueError:
            pass

    if date_from_str:
        try:
            d_from = datetime.strptime(date_from_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date >= d_from)
        except ValueError:
            pass
    if date_to_str:
        try:
            d_to = datetime.strptime(date_to_str, "%Y-%m-%d").date()
            query = query.filter(Account.reg_date <= d_to)
        except ValueError:
            pass

    if statuses:
        query = query.filter(Account.status.in_(statuses))

    accounts = query.order_by(Account.reg_date.desc()).all()

    # --- Генерация текста (только письма) ---
    lines = []
    lines.append("=" * 70)
    lines.append(f"ВЫГРУЗКА ПИСЕМ В ТП")
    lines.append(f"Дата выгрузки: {datetime.utcnow().strftime('%d.%m.%Y %H:%M')}")
    lines.append(f"Пользователь: {current_user.username}")
    lines.append(f"Аккаунтов с фильтром: {len(accounts)}")
    lines.append("=" * 70)
    lines.append("")

    total_letters = 0

    for i, a in enumerate(accounts, 1):
        if not a.support_tickets:
            continue

        tickets = sorted(a.support_tickets, key=lambda t: t.letter_number)

        lines.append(f"--- АККАУНТ #{i}: {a.email or '—'} (ID: {a.id}) ---")
        lines.append(f"Дата регистрации: {a.reg_date.strftime('%d.%m.%Y') if a.reg_date else '—'}")
        lines.append(f"Текущий статус: {a.status or '—'}")
        lines.append("")

        for t in tickets:
            outcome_map = {
                "pending": "⏳ Ожидание",
                "unlocked": "✅ UNLOCK",
                "all_gesperrt": "❌ ALL Gesperrt",
            }
            outcome = outcome_map.get(t.outcome, t.outcome)

            lines.append(f"📨 Тикет #{t.letter_number}")
            lines.append(f"   Дата письма: {t.sent_date.strftime('%d.%m.%Y') if t.sent_date else '—'}")
            lines.append(f"   Скрины: {'Да' if t.screens_sent else 'Нет'}")
            lines.append(f"   Результат: {outcome}")
            if t.resolved_date:
                lines.append(f"   Дата решения: {t.resolved_date.strftime('%d.%m.%Y')}")
                if t.sent_date:
                    days = (t.resolved_date - t.sent_date).days
                    lines.append(f"   Дней до решения: {days}")
            if t.text:
                lines.append(f"   Текст письма:")
                for line in t.text.split("\n"):
                    lines.append(f"      {line}")
            lines.append("")
            total_letters += 1

        lines.append("-" * 70)
        lines.append("")

    lines.insert(5, f"Всего писем: {total_letters}")

    full_text = "\n".join(lines)

    # Лог
    log = Log(
        user_id=current_user.id,
        username=current_user.username,
        action="export_letters",
        target="",
        details=f"Писем: {total_letters}",
    )
    db.session.add(log)
    db.session.commit()

    filename = f"letters_export_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.txt"

    return Response(
        full_text,
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ============================================================
# WORK INCOME
# ============================================================
def _serialize_work_incomes(account):
    return [
        {"id": w.id, "amount": w.amount, "date": w.date.isoformat(), "comment": w.comment or ""}
        for w in sorted(account.work_incomes, key=lambda w: (w.date, w.id), reverse=True)
    ]


def _can_manage_work_income(account):
    return (
        account.created_by == current_user.id
        or current_user.role == "admin"
        or current_user.can_edit_others
    )


@bp.route("/account/<int:acc_id>/work_income/add", methods=["POST"])
@login_required
def work_income_add(acc_id):
    a = Account.query.get_or_404(acc_id)
    if not _can_manage_work_income(a):
        return {"error": "forbidden"}, 403

    amount_str = request.form.get("amount", "").strip()
    date_str = request.form.get("date", "").strip()
    if not amount_str or not date_str:
        return {"error": "no_data"}, 400

    try:
        amount = float(amount_str)
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return {"error": "bad_format"}, 400
    if not isfinite(amount) or amount < 0 or not isfinite(a.total_earned + amount):
        return {"error": "bad_amount"}, 400

    w = WorkIncome(
        account_id=a.id,
        amount=amount,
        date=date_obj,
        comment=request.form.get("comment", "").strip() or None,
    )
    db.session.add(w)
    db.session.commit()
    return {"ok": True, "id": w.id, "total": a.total_earned}


@bp.route("/account/<int:acc_id>/work_income/json")
@login_required
def work_income_json(acc_id):
    a = Account.query.get_or_404(acc_id)
    if not _can_manage_work_income(a) or not (
        a.created_by == current_user.id or current_user.role == "admin" or current_user.can_view_others
    ):
        return {"error": "forbidden"}, 403
    return {"items": _serialize_work_incomes(a), "total": a.total_earned}


@bp.route("/work_income/<int:income_id>/delete", methods=["POST"])
@login_required
def work_income_delete(income_id):
    w = WorkIncome.query.get_or_404(income_id)
    a = w.account
    if not _can_manage_work_income(a):
        return {"error": "forbidden"}, 403

    db.session.delete(w)
    db.session.commit()
    return {"ok": True, "total": a.total_earned}
