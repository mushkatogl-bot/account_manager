import argparse
from collections import Counter, defaultdict
from statistics import median
import re

from sqlalchemy import Date, DateTime, create_engine, text
from config import Config


DAYS = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')
DECISIONS = {'unlocked', 'all_gesperrt'}
TAGS = {
    'PC': r'\b(?:pc|пк|комп\w*|computer)\b',
    'Loshung': r'loshung|löschung|loeschung|loschung|удален|удалён',
    'Gesperrt': r'gesperrt|блокир|заблок',
    'скрины': r'скрин|screenshot',
    'повторное письмо': r'повтор|второе письмо|erneut|follow.up',
    'разблокировка': r'разблок|unlock|entsperr',
}


def report(conn, username, emit=print):
    params = {'username': username}
    scope = 'FROM accounts a JOIN users u ON u.id = a.created_by'
    condition = 'WHERE u.username = :username'
    accounts = conn.execute(text(f'''
        SELECT a.id, a.reg_date, a.is_on_pc, a.status, a.is_work, a.sold,
               a.comment, a.support_action_comment
        {scope} {condition}
    ''').columns(reg_date=Date), params).mappings().all()
    tickets = defaultdict(list)
    for t in conn.execute(text(f'''
        SELECT t.id, t.account_id, t.sent_date, t.resolved_date, t.outcome,
               t.screens_sent, t.text
        {scope} JOIN support_tickets t ON t.account_id = a.id {condition}
        ORDER BY t.sent_date, t.id
    ''').columns(sent_date=Date, resolved_date=Date), params).mappings():
        tickets[t['account_id']].append(t)
    history = defaultdict(list)
    for h in conn.execute(text(f'''
        SELECT h.account_id, h.changed_at, h.new_status
        {scope} JOIN status_history h ON h.account_id = a.id {condition}
        ORDER BY h.changed_at, h.id
    ''').columns(changed_at=DateTime), params).mappings():
        history[h['account_id']].append(h)

    groups = {'Все': accounts, 'TOP online': [a for a in accounts if a['status'] == 'TOP online'],
              'WORK': [a for a in accounts if a['is_work']],
              'Проданы': [a for a in accounts if a['sold'] or a['status'] == 'SALE']}
    emit('Отчёт по всем своим аккаунтам, без фильтров главной. Группы могут пересекаться.')
    emit('Даты ответов — по тикетам. Один аккаунт считается один раз на дату и исход.')
    emit('«ПК сейчас» — текущая отметка, не состояние на момент письма. Упоминание в тексте не доказывает влияние на исход.')
    for name, group in groups.items():
        by_day = defaultdict(lambda: defaultdict(set))
        by_weekday = Counter()
        lags = []
        features = defaultdict(Counter)
        for a in group:
            aid = a['id']
            ts = tickets[aid]
            sent = next((t['sent_date'] for t in ts if t['sent_date']), None)
            dated = [t for t in ts if t['outcome'] in DECISIONS and t['resolved_date']]
            for t in dated:
                by_day[t['resolved_date']][t['outcome']].add(aid)
            # First dated decision per account for feature comparisons.
            first = min(dated, key=lambda t: (t['resolved_date'], t['id']), default=None)
            outcome = first['outcome'] if first else 'no_dated_decision'
            tags = set()
            if a['reg_date']:
                tags.add('день регистрации: ' + DAYS[a['reg_date'].weekday()])
            if sent:
                tags.add('день первого письма: ' + DAYS[sent.weekday()])
                if a['reg_date'] and sent >= a['reg_date']:
                    gap = (sent - a['reg_date']).days
                    tags.add('регистрация → письмо: ' + ('0–2 дня' if gap <= 2 else '3–7 дней' if gap <= 7 else '8+ дней'))
                prior = [h['new_status'] for h in history[aid] if h['changed_at'] and h['changed_at'].date() < sent]
                if prior:
                    tags.add('последний известный статус до дня первого письма: ' + prior[-1])
                else:
                    tags.add('нет истории до дня первого письма')
            tags.add('ПК сейчас: ' + ('да' if a['is_on_pc'] else 'нет'))
            before = [t for t in ts if first and t['sent_date'] and t['sent_date'] <= first['resolved_date']]
            if first:
                tags.add('писем к первому решению: ' + ('2+' if len(before) >= 2 else str(len(before))))
                tags.add('скрины в тикетах к решению: ' + ('да' if any(t['screens_sent'] for t in before) else 'нет'))
                if first['outcome'] == 'unlocked' and first['sent_date'] and first['sent_date'] <= first['resolved_date']:
                    lags.append((first['resolved_date'] - first['sent_date']).days)
            else:
                before = ts
            for source, content in [('комментарий (текущий)', ' '.join((a['comment'] or '', a['support_action_comment'] or ''))),
                                    ('письма', ' '.join(t['text'] or '' for t in before))]:
                for label, pattern in TAGS.items():
                    if re.search(pattern, content, re.I):
                        tags.add(f'{source}: {label}')
            for tag in tags:
                features[tag][outcome] += 1
        emit(f'\n=== {name}: {len(group)} аккаунтов ===')
        for day, results in sorted(by_day.items()):
            unlocked, blocked = len(results['unlocked']), len(results['all_gesperrt'])
            by_weekday[day.weekday()] += unlocked
            emit(f'{day} {DAYS[day.weekday()]}: разблок {unlocked}, навсегда {blocked}')
        n = sum(by_weekday.values())
        emit('Разблокировки по дням недели:', ', '.join(f'{d} {by_weekday[i]}' for i, d in enumerate(DAYS)),
              f'| четверг: {by_weekday[3]}/{n}' if n else '')
        if lags:
            emit(f'Письмо → разблокировка: медиана {median(lags):g} дн. (n={len(lags)}, первое решение — разблокировка)')
        emit('Признак | первые решения: разблок / навсегда | без решения с датой')
        for tag, counts in sorted(features.items()):
            emit(f'{tag}: {counts["unlocked"]} / {counts["all_gesperrt"]} | {counts["no_dated_decision"]}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--user', default='admin')
    args = parser.parse_args()
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
    with engine.connect() as conn:
        if engine.dialect.name == 'postgresql':
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        elif engine.dialect.name == 'sqlite':
            conn.execute(text('PRAGMA query_only = ON'))
        else:
            raise SystemExit('Unsupported database')
        report(conn, args.user)
