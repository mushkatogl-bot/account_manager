"""Связка аккаунта сайта с профилем AdsPower.

Одна точка входа для кнопок «Создать профиль», «Собрать и удалить»,
«Воссоздать профиль»: и сайт, и бот ходят сюда, чтобы логика не
разъезжалась.
"""
from __future__ import annotations

import json
from datetime import datetime

from flask import current_app

from app import adspower, db, proxies
from app.models import Account, Log, Proxy, StatusHistory


class ProfileError(RuntimeError):
    """Понятная ошибка для показа в интерфейсе."""


# «Воссоздать» — профиль уже был в работе, вторую ссылку не открываем:
# стартовая вкладка ведёт просто на Kleinanzeigen.
KLEINANZEIGEN_HOME = "https://www.kleinanzeigen.de/"


def _platform():
    return current_app.config.get("ADSPOWER_PLATFORM") or adspower.DEFAULT_PLATFORM


def _group(owner_id=None):
    """id группы для новых профилей: личная настройка, иначе общая.

    Если группы нет (например, у нового пользователя вообще нет групп или
    её удалили), создаём её: AdsPower без group_id отвечает
    «group_id is required», а с «0» — «группа удалена».
    """
    from app.models import User

    name = ""
    if owner_id:
        user = db.session.get(User, owner_id)
        name = (getattr(user, "adspower_group_name", "") or "").strip()
    if not name:
        name = (current_app.config.get("ADSPOWER_GROUP_NAME") or "").strip()
    if not name:
        return None
    gid = adspower.group_id_by_name(name, owner_id)
    if gid:
        return gid
    return adspower.create_group(name, owner_id)


def _owner(account):
    """Чей это AdsPower: id владельца аккаунта."""
    return account.created_by


def _config_from_snapshot(snapshot):
    """user_proxy_config из снапшота (на случай, если пул уже не тот)."""
    proxy = (snapshot or {}).get("proxy") or {}
    if not proxy.get("proxy_host"):
        return None
    config = {
        "proxy_soft": proxy.get("proxy_soft") or "other",
        "proxy_type": proxy.get("proxy_type") or "http",
        "proxy_host": proxy.get("proxy_host"),
        "proxy_port": str(proxy.get("proxy_port") or ""),
    }
    if proxy.get("proxy_user"):
        config["proxy_user"] = proxy["proxy_user"]
    if proxy.get("proxy_password"):
        config["proxy_password"] = proxy["proxy_password"]
    return config


def _log(action, account, details):
    db.session.add(Log(
        user_id=None,
        username="system",
        action=action,
        target=account.email,
        details=(details or "")[:500],
    ))


def mark_logged_in(account, *, reason=""):
    """Вход выполнен (создан профиль AdsPower / появились куки): Anmelden → online.

    Дальше статус меняется только вручную. Если статус уже не «Anmelden»
    (например, «Gesperrt» или «TOP online») — не трогаем.
    """
    if (account.status or "").strip() != "Anmelden":
        return False
    account.status = "online"
    db.session.add(StatusHistory(
        account_id=account.id,
        old_status="Anmelden",
        new_status="online",
        changed_by=None,
        changed_by_username="AdsPower",
    ))
    _log("status_after_login", account,
         reason or "вход выполнен (профиль/куки): статус Anmelden → online")
    return True


def _startup_tabs(account):
    """Стартовые вкладки профиля AdsPower.

    Открываем только главную Kleinanzeigen. Вторую ссылку в профиле не
    дёргаем: KA на такое открытие реагирует блокировкой аккаунта. Ссылка
    остаётся в карточке — её можно открыть вручную, когда нужно.
    """
    if not current_app.config.get("ADS_OPEN_SECOND_LINK"):
        return [KLEINANZEIGEN_HOME]
    try:
        from app import second_link

        tab = second_link.startup_tab_url(account.id)
    except Exception:  # noqa: BLE001 — вкладка не должна ломать создание профиля
        current_app.logger.exception("не удалось подготовить стартовую вкладку %s", account.email)
        tab = ""
    return [tab] if tab else [KLEINANZEIGEN_HOME]


def build_snapshot(profile, *, fingerprint=None, cookies=None):
    """Снапшот профиля: всё, что нужно, чтобы собрать его заново."""
    profile = profile or {}
    proxy = dict(profile.get("user_proxy_config") or {})
    return {
        "profile_id": str(profile.get("profile_id") or ""),
        "profile_name": str(profile.get("name") or ""),
        "group_id": str(profile.get("group_id") or ""),
        "group_name": str(profile.get("group_name") or ""),
        "platform": str(profile.get("platform") or _platform()),
        "username": str(profile.get("username") or ""),
        "password": str(profile.get("password") or ""),
        "fakey": str(profile.get("fakey") or ""),
        "remark": str(profile.get("remark") or ""),
        "proxy": proxy,
        "cookies": list(cookies or []),
        "fingerprint": fingerprint or {},
        "created_at": str(profile.get("created_time") or ""),
        "snapshot_at": datetime.utcnow().isoformat(timespec="seconds"),
    }


def _take_profile_proxy(account, owner_id, validate):
    """Прокси для профиля AdsPower: сначала мобильная из пула регистрации,
    затем обычный пул Ads (если мобильных не осталось).

    Пул регистрации — только HTTP: SOCKS5-прокси (proxyany, старый AnyIP)
    на практике приводят к блокировке аккаунта. В обычном пуле HTTP тоже
    предпочитаем, но у владельца может не быть других.
    """
    # Новому аккаунту без прокси можно отдать отложенную под регистрацию
    # (например, повторяем сессию, которая уже дала «online OK»).
    allow_reserved = account.proxy_record is None
    proxy = proxies.take_free(
        account, validate=validate, owner_id=owner_id, purpose="reg",
        http_only=True, allow_reserved=allow_reserved,
    )
    if proxy is not None:
        return proxy
    proxy = proxies.take_free(
        account, validate=validate, owner_id=owner_id, purpose="ads",
        http_only=True, allow_reserved=allow_reserved,
    )
    if proxy is not None:
        return proxy
    return proxies.take_free(
        account, validate=validate, owner_id=owner_id, purpose="ads",
        allow_reserved=allow_reserved,
    )


def create_for_account(account, actor=None, keep_current_proxy=False):
    """Создаёт профиль под аккаунт и занимает прокси из пула.

    Сначала берём свежую свободную HTTP-прокси из пула (сначала ``reg``,
    затем ``ads`` — куда пользователь загружает обновлённые прокси).
    Старую закреплённую за аккаунтом списываем; если свободных нет —
    оставляем её. ``keep_current_proxy`` оставлен для совместимости.
    Возвращает profile_id. Бросает ProfileError с текстом для человека.
    """
    owner_id = _owner(account)

    if not adspower.configured(owner_id):
        raise ProfileError(
            "Ads Browser не настроен: задайте ADSPOWER_API_URL в окружении сервера"
        )
    if not (account.email or "").strip():
        raise ProfileError("У аккаунта не заполнен email")
    if account.adspower_profile_id:
        raise ProfileError(
            f"У аккаунта уже есть профиль {account.adspower_profile_id}"
        )

    try:
        adspower.find_profile(account.email, owner_id)
    except adspower.ProfileNotFound:
        pass
    else:
        raise ProfileError(
            f"В Ads Browser уже есть профиль с именем {account.email} — "
            "сначала разберитесь с ним, чтобы не было дубля"
        )

    # Новым профилям берём свежую свободную HTTP-прокси из пула: сначала
    # регистрационную (reg), затем обычную (ads) — туда пользователь и
    # загружает обновлённые прокси. Старую закреплённую за аккаунтом
    # (например, прокси регистрации, уже использованную) списываем;
    # если свободных нет — оставляем старую.
    old_proxy = (
        Proxy.query.filter_by(account_id=account.id, status="busy")
        .order_by(Proxy.id.desc()).first()
        or account.proxy_record
    )
    replaced_old = None
    allow_reserved = old_proxy is None
    # Для профиля годится только HTTP-прокси: SOCKS5 (proxyany,
    # старый пул AnyIP) уже приводил к «Sperrung des Nutzerkontos».
    proxy = proxies.take_free(
        account, validate=True, owner_id=owner_id, purpose="reg",
        http_only=True, allow_reserved=allow_reserved,
    )
    if proxy is None:
        proxy = proxies.take_free(
            account, validate=True, owner_id=owner_id, purpose="ads",
            http_only=True, allow_reserved=allow_reserved,
        )
    if proxy is not None and old_proxy is not None:
        replaced_old = old_proxy
        old_proxy.status = "dead"
        old_proxy.account_id = None
        old_proxy.assigned_at = None
        old_proxy.note = "заменена: профиль переведён на свежую прокси из пула"[:255]
    if proxy is None:
        if old_proxy is not None:
            proxy = old_proxy
        else:
            proxy = _take_profile_proxy(account, owner_id, True)

    if proxy is None:
        raise ProfileError(
            "В пуле не осталось свободных прокси — загрузите новые"
        )
    proxy.status = "busy"
    proxy.account_id = account.id
    if proxy.assigned_at is None:
        proxy.assigned_at = datetime.utcnow()

    fingerprint = adspower.build_fingerprint()
    group_id = _group(owner_id)
    startup_tabs = _startup_tabs(account)
    try:
        profile_id = adspower.create_profile(
            name=account.email,
            proxy_config=proxy.to_config(),
            username=account.email,
            password=account.account_password,
            fingerprint=fingerprint,
            group_id=group_id,
            platform=_platform(),
            tabs=startup_tabs,
            owner_id=owner_id,
        )
    except Exception:
        # Профиль не создался — новую прокси возвращаем в пул, старую
        # (если это была замена) возвращаем аккаунту.
        proxy.status = "free"
        proxy.account_id = None
        proxy.assigned_at = None
        if replaced_old is not None:
            replaced_old.status = "busy"
            replaced_old.account_id = account.id
            if replaced_old.assigned_at is None:
                replaced_old.assigned_at = datetime.utcnow()
        db.session.commit()
        raise

    account.adspower_profile_id = profile_id
    account.adspower_created_at = datetime.utcnow()
    account.adspower_deleted_at = None
    account.adspower_group_id = group_id or ""
    account.adspower_fingerprint = json.dumps(fingerprint, ensure_ascii=False)
    account.is_on_pc = True
    mark_logged_in(account, reason=f"профиль AdsPower {profile_id} создан")

    _log("adspower_profile_created", account,
         f"профиль {profile_id}; прокси {proxy.address}")
    db.session.commit()
    return profile_id


def snapshot_and_delete(account, *, actor=None):
    """Снимает снапшот и удаляет профиль.

    Если профиль уже удалён в AdsPower — сохраняем то, что знаем, но
    НИКОГДА не затираем хороший снапшот пустым: повторное нажатие кнопки
    не должно отнимать куки.
    """
    profile_id = (account.adspower_profile_id or "").strip()
    profile = None
    cookies = []
    owner_id = _owner(account)

    if profile_id:
        # Закрываем запущенный профиль: иначе AdsPower не сохраняет свежие
        # куки на диск и может не удалить профиль (он остаётся в списке).
        adspower.stop_profile(profile_id, owner_id)
        try:
            profile = adspower.profile_by_id(profile_id, owner_id)
        except adspower.AdsPowerError as error:
            raise ProfileError(f"Не удалось прочитать профиль: {error}") from error

        if profile is not None:
            try:
                cookies = adspower.filter_by_domain(
                    adspower.cookies_of(profile_id, owner_id)
                )
            except adspower.AdsPowerError:
                cookies = []

    old_snapshot = account.adspower_snapshot_data or {}

    # Куки: свежие из профиля -> из прошлого снапшота -> из поля аккаунта.
    if not cookies:
        cookies = list(old_snapshot.get("cookies") or [])
    if not cookies and account.cookies_text:
        try:
            parsed = json.loads(account.cookies_text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            cookies = [c for c in parsed if isinstance(c, dict)]

    fingerprint = {}
    if account.adspower_fingerprint:
        try:
            fingerprint = json.loads(account.adspower_fingerprint) or {}
        except (TypeError, ValueError):
            fingerprint = {}
    if not fingerprint:
        fingerprint = old_snapshot.get("fingerprint") or {}

    snapshot = build_snapshot(
        profile or {
            "profile_id": profile_id or old_snapshot.get("profile_id", ""),
            "name": account.email,
            "username": old_snapshot.get("username") or account.email,
            "password": old_snapshot.get("password") or account.account_password,
            "platform": _platform(),
            "group_id": old_snapshot.get("group_id", ""),
            "group_name": old_snapshot.get("group_name", ""),
        },
        fingerprint=fingerprint,
        cookies=cookies,
    )

    # Прокси у нас в базе точнее, чем в ответе API: сохраняем её конфиг.
    proxy = account.proxy_record
    if proxy is not None:
        snapshot["proxy"] = proxy.to_config()
        snapshot["proxy_stats_url"] = proxy.stats_url
    elif not (snapshot.get("proxy") or {}).get("proxy_host"):
        snapshot["proxy"] = old_snapshot.get("proxy") or {}

    account.adspower_snapshot = json.dumps(snapshot, ensure_ascii=False)

    if cookies:
        account.cookies_text = json.dumps(cookies, ensure_ascii=False, indent=2)
        account.adspower_cookies_at = datetime.utcnow()
        mark_logged_in(account, reason="куки сохранены из профиля AdsPower")

    if profile_id:
        try:
            adspower.delete_profile(profile_id, owner_id)
        except adspower.AdsPowerError as error:
            raise ProfileError(f"Не удалось удалить профиль: {error}") from error

    account.adspower_profile_id = None
    account.adspower_deleted_at = datetime.utcnow()
    account.is_on_pc = False

    _log("adspower_profile_snapshotted", account,
         f"снапшот профиля {profile_id or '—'}; cookies: {len(cookies)}")
    db.session.commit()
    return snapshot


def replace_proxy(account, *, validate=None):
    """Меняет прокси аккаунта на новую из пула.

    Старую прокси не возвращаем в пул, даже если она отвечает: раз её
    меняют, с ней что-то не так. Помечаем ``dead`` с пометкой «заменена»,
    чтобы она больше никому не выдавалась. Профиль в AdsPower обновляем
    на месте: куки и отпечаток сохраняются.
    """
    owner_id = _owner(account)
    old = account.proxy_record

    if validate is None:
        validate = bool(current_app.config.get("PROXY_VALIDATE", True))

    # Старую прокси сразу снимаем с аккаунта и помечаем мёртвой: в пул она
    # не возвращается (её меняют, потому что с ней проблемы) и take_free её
    # больше не возьмёт. Если новую взять не удалось — откатываем обратно.
    if old is not None:
        old.status = "dead"
        db.session.commit()

    try:
        new = _take_profile_proxy(account, owner_id, validate)
    except Exception:
        if old is not None:
            old.status = "busy"
            db.session.commit()
        raise

    if new is None:
        # Откатываем: старую не тронули, а взять нечего.
        if old is not None:
            old.status = "busy"
            db.session.commit()
        raise ProfileError(
            "Свободных прокси в пуле нет. Загрузите новые на странице «Прокси»."
        )

    if old is not None:
        old.status = "dead"
        old.account_id = None
        old.assigned_at = None
        old.note = "заменена вручную: больше не используется"[:255]
        db.session.commit()

    profile_id = account.adspower_profile_id
    if profile_id:
        if not adspower.configured(owner_id):
            raise ProfileError(
                "Ads Browser недоступен: профиль не обновлён, но прокси в базе "
                "уже заменена. Запустите туннель и повторите."
            )
        try:
            adspower.update_profile_proxy(profile_id, new.to_config(), owner_id)
        except adspower.AdsPowerError as error:
            raise ProfileError(
                f"Ads Browser не принял новую прокси: {error}"
            ) from error

    # Снапшот тоже должен знать про новую прокси, иначе «Воссоздать»
    # вернёт старую.
    snapshot = account.adspower_snapshot_data or {}
    if snapshot:
        snapshot["proxy"] = new.to_config()
        snapshot["proxy_stats_url"] = new.stats_url
        account.adspower_snapshot = json.dumps(snapshot, ensure_ascii=False)

    _log("adspower_proxy_replaced", account,
         f"прокси {old.address if old else '—'} → {new.address}"
         f" (старая списана)")
    db.session.commit()
    return new, old


def _ensure_proxy(account, profile):
    """Заносит прокси ручного профиля в пул как занятую этим аккаунтом."""
    if account.proxy_record is not None:
        return
    config = profile.get("user_proxy_config") or {}
    host = (config.get("proxy_host") or "").strip()
    port = str(config.get("proxy_port") or "").strip()
    if not host or not port:
        return

    user = config.get("proxy_user") or None
    password = config.get("proxy_password") or None

    existing = Proxy.query.filter_by(
        host=host, port=port, username=user, password=password
    ).first()
    if existing is not None:
        if existing.status == "free" and existing.account_id is None:
            existing.status = "busy"
            existing.account_id = account.id
            existing.assigned_at = datetime.utcnow()
        return

    db.session.add(Proxy(
        raw=None,
        proxy_type=config.get("proxy_type") or "http",
        host=host,
        port=port,
        username=user,
        password=password,
        status="busy",
        account_id=account.id,
        assigned_at=datetime.utcnow(),
        note="из профиля AdsPower",
    ))


def _apply_link(account, profile):
    """Записывает в аккаунт id профиля и метаданные из AdsPower."""
    account.adspower_profile_id = str(profile.get("profile_id") or "")
    account.adspower_group_id = str(profile.get("group_id") or "")
    created = str(profile.get("created_time") or "")
    if created.isdigit():
        try:
            account.adspower_created_at = datetime.utcfromtimestamp(int(created))
        except (OverflowError, OSError, ValueError):
            pass
    account.is_on_pc = True
    account.adspower_deleted_at = None
    _ensure_proxy(account, profile)
    mark_logged_in(account, reason=f"профиль AdsPower {account.adspower_profile_id} привязан")


def link_account(account):
    """Ищет профиль по email и связывает его с аккаунтом.

    Возвращает профиль или None. Нужно для профилей, созданных вручную в
    интерфейсе AdsPower: у них нет записи в нашей базе.
    """
    if account.adspower_profile_id:
        return None
    profile = adspower.find_profile(account.email, _owner(account))
    _apply_link(account, profile)
    _log("adspower_profile_linked", account,
         f"профиль {account.adspower_profile_id} найден по email")
    db.session.commit()
    return profile


def forget_profile(account, *, actor=None):
    """Забывает профиль: его удалили руками в AdsPower.

    Аккаунт перестаёт считать себя «на ПК», кнопка «Создать профиль» снова
    становится доступна. Куки и снапшот не трогаем.
    """
    old_id = account.adspower_profile_id
    account.adspower_profile_id = None
    account.is_on_pc = False
    account.adspower_deleted_at = datetime.utcnow()
    _log("adspower_profile_forgotten", account,
         f"профиль {old_id} удалён в Ads Browser, запись очищена")
    db.session.commit()
    return old_id


def reconcile_profiles(owner_id=None):
    """Сверяет записи сайта с реальным списком профилей AdsPower.

    Для каждого аккаунта с profile_id:
      * профиль жив — ничего не делаем;
      * id сменился (пересоздали руками) — привязываем новый;
      * профиля нет — забываем, чтобы можно было создать заново.

    ``owner_id`` — ограничить аккаунтами одного владельца.
    Возвращает (обновлено id, забыто, проверено).
    """
    query = Account.query.filter(Account.adspower_profile_id.isnot(None))
    if owner_id is not None:
        query = query.filter(Account.created_by == owner_id)
    accounts = query.all()

    by_owner = {}
    for account in accounts:
        by_owner.setdefault(_owner(account), []).append(account)

    relinked, forgotten, checked = 0, 0, 0
    for owner_id, owner_accounts in by_owner.items():
        if not adspower.configured(owner_id):
            continue
        try:
            profiles = adspower.list_profiles(owner_id)
        except adspower.AdsPowerError:
            # Ads недоступен: лучше оставить записи как есть, чем потерять их.
            continue

        live_ids = {str(p.get("profile_id") or "").strip() for p in profiles}
        by_name = {}
        for profile in profiles:
            name = str(profile.get("name") or "").strip().casefold()
            if name:
                by_name.setdefault(name, []).append(profile)

        for account in owner_accounts:
            checked += 1
            pid = str(account.adspower_profile_id or "").strip()
            if pid in live_ids:
                continue

            matches = by_name.get((account.email or "").strip().casefold(), [])
            if len(matches) == 1:
                _apply_link(account, matches[0])
                _log("adspower_profile_relinked", account,
                     f"профиль {pid} заменён на {account.adspower_profile_id}")
                relinked += 1
            elif not matches:
                forget_profile(account)
                forgotten += 1
            # Несколько профилей с одним именем — не угадываем, оставим как есть.
        db.session.commit()

    return relinked, forgotten, checked


def sync_links(owner_id=None):
    """Связывает аккаунты без профиля с профилями AdsPower по email.

    У каждого владельца свой AdsPower, поэтому профили запрашиваем
    отдельно для каждого. ``owner_id`` — ограничить только его аккаунтами
    (для обычного пользователя, чтобы не трогать чужие).
    """
    linked, ambiguous = [], []
    total = 0

    query = Account.query.filter(Account.adspower_profile_id.is_(None))
    if owner_id is not None:
        query = query.filter(Account.created_by == owner_id)
    accounts = query.all()

    # Группируем по владельцу: у каждого свой AdsPower.
    by_owner = {}
    for account in accounts:
        by_owner.setdefault(_owner(account), []).append(account)

    for owner_id, owner_accounts in by_owner.items():
        if not adspower.configured(owner_id):
            continue
        try:
            index = adspower._profiles_by_name(owner_id)
        except adspower.AdsPowerError:
            continue
        total += len(index)

        for account in owner_accounts:
            matches = index.get((account.email or "").strip().casefold(), [])
            if not matches:
                continue
            if len(matches) > 1:
                ambiguous.append(account.email)
                continue
            _apply_link(account, matches[0])
            linked.append(account.email)

    if linked:
        db.session.add(Log(
            user_id=None,
            username="system",
            action="adspower_links_synced",
            target="accounts",
            details=f"связано профилей: {len(linked)}",
        ))
    db.session.commit()
    return linked, ambiguous, total


def recreate_for_account(account, actor=None):
    """Создаёт профиль заново по снапшоту: та же прокси, логин, cookies."""
    owner_id = _owner(account)

    if not adspower.configured(owner_id):
        raise ProfileError("Ads Browser не настроен")
    if account.adspower_profile_id:
        raise ProfileError("У аккаунта уже есть профиль")

    snapshot = account.adspower_snapshot_data
    if not snapshot:
        # Снапшота нет (профиль удалили до появления снапшотов), но у аккаунта
        # есть всё нужное: логин, пароль, куки и прокси в пуле.
        snapshot = {
            "username": account.email,
            "password": account.account_password or "",
            "fakey": "",
            "group_id": account.adspower_group_id or "",
            "platform": _platform(),
            "cookies": [],
        }
        if account.cookies_text:
            try:
                parsed = json.loads(account.cookies_text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                snapshot["cookies"] = [c for c in parsed if isinstance(c, dict)]

    try:
        adspower.find_profile(account.email, owner_id)
    except adspower.ProfileNotFound:
        pass
    else:
        raise ProfileError(
            f"В Ads Browser уже есть профиль с именем {account.email}"
        )

    config = None
    proxy = account.proxy_record
    if proxy is not None:
        config = proxy.to_config()
    if not config:
        config = _config_from_snapshot(snapshot)
    if not config:
        # Ни старой прокси, ни записи в пуле — берём свободную: сначала
        # мобильную регистрационную, потом обычную.
        fresh = _take_profile_proxy(account, owner_id, True)
        if fresh is None:
            raise ProfileError(
                "Нечем воссоздавать: в пуле не осталось свободных прокси. "
                "Загрузите новые на странице «Прокси»."
            )
        config = fresh.to_config()

    fingerprint = snapshot.get("fingerprint") or adspower.build_fingerprint()

    # Группу из снапшота берём, только если она ещё существует: иначе
    # AdsPower отвечает «группа удалена» и профиль не создаётся.
    group_id = _group(owner_id)
    snapshot_group = str(snapshot.get("group_id") or "").strip()
    if not group_id and snapshot_group \
            and adspower.group_exists(snapshot_group, owner_id):
        group_id = snapshot_group

    profile_id = adspower.create_profile(
        name=account.email,
        proxy_config=config,
        username=snapshot.get("username") or account.email,
        password=snapshot.get("password") or account.account_password,
        fakey=snapshot.get("fakey") or "",
        fingerprint=fingerprint,
        cookies=snapshot.get("cookies") or None,
        group_id=group_id,
        platform=snapshot.get("platform") or _platform(),
        tabs=[KLEINANZEIGEN_HOME],
        owner_id=owner_id,
    )

    account.adspower_profile_id = profile_id
    account.adspower_created_at = datetime.utcnow()
    account.adspower_deleted_at = None
    account.adspower_fingerprint = json.dumps(fingerprint, ensure_ascii=False)
    account.is_on_pc = True
    mark_logged_in(account, reason=f"профиль AdsPower {profile_id} воссоздан")

    _log("adspower_profile_recreated", account,
         f"новый профиль {profile_id} по снапшоту")
    db.session.commit()
    return profile_id


def pull_cookies(account, actor=None):
    """Обновляет cookies аккаунта из живого профиля."""
    pulled = adspower.pull_cookies(
        account.email, _owner(account),
        profile_id=account.adspower_profile_id,
    )
    account.cookies_text = pulled.text
    account.adspower_profile_id = pulled.profile_id
    account.adspower_cookies_at = datetime.utcnow()
    mark_logged_in(account, reason="куки получены из профиля AdsPower")
    _log("adspower_cookies", account,
         f"cookies: {pulled.count} из {pulled.total}")
    db.session.commit()
    return pulled