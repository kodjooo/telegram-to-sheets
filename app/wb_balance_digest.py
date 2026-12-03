import re
from datetime import datetime, timedelta, timezone


WB_BALANCE_MARKER = '[wb-balance]'
SUCCESS_PREFIXES = ('Баланс WB API в норме:', '⚠️ Нужно пополнить баланс WB API',
                    '🔴 Нужно пополнить баланс WB API')
FAILURE_PREFIX = 'Проверка баланса WB API не прошла'


def wb_balance_digest_line(rows, *, now):
    """Формирует строку дайджеста по последней проверке из окна в 24 часа."""
    cutoff = now - timedelta(hours=24)
    latest = None
    for row in rows:
        if len(row) < 3 or WB_BALANCE_MARKER not in row[2]:
            continue
        try:
            date = datetime.strptime(row[1], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            message_id = int(row[0])
        except (TypeError, ValueError):
            continue
        if not cutoff <= date <= now:
            continue

        message = row[2].partition(WB_BALANCE_MARKER)[2].strip()
        if message.startswith(SUCCESS_PREFIXES):
            summary = re.split(r'\s+\{"status"\s*:', message, maxsplit=1)[0].strip()
        elif message.startswith(FAILURE_PREFIX):
            summary = 'Проверка баланса WB API не прошла. Баланс неизвестен, проверьте его в кабинете WB.'
        else:
            continue
        if latest is None or (date, message_id) > latest[:2]:
            latest = (date, message_id, summary)
    return f'💳 {latest[2]}' if latest else ''
