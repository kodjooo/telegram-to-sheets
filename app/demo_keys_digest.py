"""Preserve the latest human demo-key signal for the rolling daily digest."""

import json
from datetime import datetime, timedelta, timezone

DEMO_KEYS_MARKER = '[demo-keys]'


def _human_text(message):
    # A service tail can contain several whitespace-separated JSON values.
    # Strip only complete objects/arrays through the end, preserving prose.
    decoder = json.JSONDecoder()
    for index, character in enumerate(message):
        if character not in '[{' or (index and not message[index - 1].isspace()):
            continue
        position = index
        while position < len(message):
            try:
                value, end = decoder.raw_decode(message, position)
            except ValueError:
                break
            if not isinstance(value, (dict, list)):
                break
            if end == len(message) or not message[end:].strip():
                return message[:index].strip()
            if not message[end].isspace():
                break
            position = end
            while position < len(message) and message[position].isspace():
                position += 1
    return message.strip()


def demo_keys_digest_line(rows, *, now):
    """Return the latest (UTC date, numeric ID) signal in inclusive 24 hours."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(hours=24)
    latest = None
    for row in rows:
        if len(row) < 3 or not isinstance(row[2], str) or DEMO_KEYS_MARKER not in row[2]:
            continue
        try:
            date = datetime.strptime(row[1], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            message_id = int(row[0])
        except (TypeError, ValueError):
            continue
        if not cutoff <= date <= now:
            continue
        payload = row[2].partition(DEMO_KEYS_MARKER)[2].strip()
        # Без текстового префикса JSON — сам сигнал, а не служебный хвост.
        summary = _human_text(payload) or payload
        if not summary:
            continue
        if latest is None or (date, message_id) > latest[:2]:
            latest = (date, message_id, summary)
    return f'🔑 {DEMO_KEYS_MARKER} {latest[2]}' if latest else ''
