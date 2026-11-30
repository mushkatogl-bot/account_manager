import re
from collections import Counter, defaultdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import db
from app.models import Account


CUTOFF = date(2026, 11, 10)
EMAIL = re.compile(r'\b[^\s<>@,;:]+@[^\s<>@,;:]+\.[a-z]{2,}\b', re.I)
PHONE = re.compile(r'(?<!\w)\+?\d(?:[ ().-]*\d){8,}(?!\w)')
LINK = re.compile(r'https?://\S+', re.I)
SECRET_LINE = re.compile(r'(?im)^.*\b(?:парол\w*|passwort|password|cookies?|куки|token|токен)\s*[:=].*$')


def clean_text(value, account):
    value = (value or '').strip()
    if not value:
        return 'не записано'
    value = SECRET_LINE.sub('[скрыты данные входа]', value)
    secrets = (account.email_password, account.account_password, account.cookies_text)
    for secret in sorted(filter(None, (s.strip() for s in secrets if s)), key=len, reverse=True):
        value = value.replace(secret, '[скрыто]')
    for item in sorted(filter(None, (account.email, account.phone, account.nick)), key=len, reverse=True):
        value = re.sub(r'(?<!\w)' + re.escape(item) + r'(?!\w)', '[скрыто]', value, flags=re.I)
    value = EMAIL.sub('[email]', value)
    value = LINK.sub('[ссылка]', value)
    return PHONE.sub('[номер]', value)


def _outcome(account, tickets):
    sources = []
    unlocked = any(t.outcome == 'unlocked' for t in tickets) or account.is_unlocked
    blocked = any(t.outcome == 'all_gesperrt' for t in tickets) or account.is_all_gesperrt or account.status == 'ALL gesperrt'
    if unlocked:
        sources.append('UNLOCK в карточке или тикете')
    if account.is_work:
        sources.append('WORK')
    if account.sold or account.status == 'SALE':
        sources.append('продан')
    if blocked:
        sources.append('ALL Gesperrt')
    if sources:
        success = unlocked or account.is_work or account.sold or account.status == 'SALE'
        outcome = 'оба исхода' if blocked and success else 'разблокирован' if success else 'навсегда'
        return outcome, ', '.join(sources)
    return 'неизвестно', 'нет подтверждённого исхода'


def build_anamnesis(user_id):
    accounts = db.session.scalars(
        select(Account).where(Account.created_by == user_id)
        .options(selectinload(Account.support_tickets), selectinload(Account.status_history))
        .order_by(Account.id)
    ).all()
    counts = defaultdict(Counter)
    details = []
    for account in accounts:
        tickets = sorted(account.support_tickets, key=lambda t: (t.sent_date or date.max, t.letter_number))
        letters = [(t.sent_date, t.text, 'да' if t.screens_sent else 'нет', t.outcome, t.resolved_date) for t in tickets]
        if account.support_date or account.support_text:
            if not any(t.sent_date == account.support_date and (t.text or '').strip() == (account.support_text or '').strip() for t in tickets):
                letters.append((account.support_date, account.support_text, 'неизвестно', None, None))
        letters.sort(key=lambda item: item[0] or date.max)
        first = letters[0][0] if letters else None
        lag = (first - account.reg_date).days if first and account.reg_date else None
        period = 'с 10.11.2026' if first and first >= CUTOFF else 'до 10.11.2026' if first else 'без даты письма'
        band = 'неизвестно' if lag is None or lag < 0 else '0–2 дня' if lag <= 2 else '3–7 дней' if lag <= 7 else '8+ дней'
        outcome, source = _outcome(account, tickets)
        if letters:
            counts[(period, band)][outcome] += 1
        elif outcome == 'неизвестно':
            continue

        details.append(f'\n=== Аккаунт #{account.id} ===')
        details.append(f'Регистрация: {account.reg_date or "неизвестно"} | Первое письмо по записанным датам: {first or "неизвестно"}')
        details.append(f'От регистрации до первого письма: {lag if lag is not None and lag >= 0 else "неизвестно"} | Период: {period}')
        details.append(f'Исход: {outcome} ({source})')
        if account.support_action_date and (account.is_unlocked or account.is_all_gesperrt):
            details.append(f'Дата решения в старой карточке: {account.support_action_date}')
        prior = [h for h in account.status_history if first and h.changed_at and h.changed_at.date() <= first]
        prior.sort(key=lambda h: h.changed_at)
        if prior:
            details.append('История до/в день первого письма (ручные отметки, не доказательство):')
            for h in prior:
                details.append(f'  {h.changed_at.date()}: {clean_text(h.new_status, account)}')
        details.append(f'Комментарий к аккаунту (время записи неизвестно): {clean_text(account.comment, account)}')
        details.append(f'Комментарий к ответу ТП: {clean_text(account.support_action_comment, account)}')
        for i, (sent, body, screens, decision, resolved) in enumerate(letters, 1):
            details.append(f'Письмо {i}: {sent or "дата неизвестна"} | скрины: {screens} | исход: {decision or "не записан"} | дата ответа: {resolved or "не записана"}')
            details.append(clean_text(body, account))
        if not letters:
            details.append('Писем нет в базе; этот аккаунт не участвует в сравнении по срокам.')

    summary = [
        'АНАМНЕЗ ОБРАЩЕНИЙ — свои аккаунты',
        'WORK и продажа подтверждают разблокировку, но не её дату. Если есть оба исхода, случай вынесен отдельно.',
        'Даты взяты из карточек: период до 10.11.2026 выделен, более поздние даты автоматически не считаются подтверждёнными.',
        'Нет комментария — действия неизвестны. Текущая отметка ПК не используется.',
        'Перед передачей файла проверьте свободный текст: автоматическое скрытие личных данных не гарантирует полной анонимности.',
        '',
        'Срок от регистрации до первого письма | разблокирован / навсегда / оба исхода / неизвестно',
    ]
    for (period, band), outcomes in sorted(counts.items()):
        result = ' / '.join(str(outcomes[k]) for k in ('разблокирован', 'навсегда', 'оба исхода', 'неизвестно'))
        summary.append(f'{period}, {band}: {result}')
    return '\n'.join(summary + details) + '\n'
