"""
Срочные уведомления по критичным логам.

Запускается каждые 5 минут и работает независимо от telegram_to_sheets.py:
  1. Читает новые сообщения Telegram с момента собственного курсора (alert_last_id.txt).
  2. Сразу пересылает [wb-balance] и [demo-keys] целиком в канал сводки.
  3. Сверяет их с критичными триггерами из вкладки Categories (непустой столбец "Алерт").
  4. Совпадения копит в alert_state.json.
  5. Шлёт ОДНО сводное уведомление в alert_chat_id, но не чаще раза в 30 минут,
     сколько бы логов ни падало. Накопленное за период уходит одним сообщением.

Курсор продвигается каждый запуск, поэтому одно событие учитывается один раз.

Защита от перегрузки Telegram/прокси (иначе мешает сбору telegram_to_sheets.py):
  • flock-lock (alert_watcher.lock) не даёт прогонам накладываться друг на друга;
  • своя tmp-копия сессии на каждый процесс (по PID), обратно не копируется.
"""

import os
import json
import asyncio
import logging
import shutil
import sqlite3
import random
import fcntl
import hashlib
from datetime import datetime, timedelta

import gspread
from oauth2client.service_account import ServiceAccountCredentials
from telethon import TelegramClient
from telethon.errors import RandomIdDuplicateError
from telethon.tl.functions.messages import ForwardMessagesRequest

from telegram_proxy import get_telegram_proxy
from telegram_to_sheets import prepare_session_paths, CATEGORY_SHEET_TITLE, WB_BALANCE_MARKER
from demo_keys_digest import DEMO_KEYS_MARKER

# ===== Константы =====
BASE_DIR = '/app'
LOG_PATH = os.path.join(BASE_DIR, 'logs/alert_watcher.log')
CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
CREDENTIALS_FILE = os.path.join(BASE_DIR, 'google-credentials.json')
WB_BALANCE_LAST_ID_FILE = os.path.join(BASE_DIR, 'logs/wb_balance_last_id.txt')
DEMO_KEYS_LAST_ID_FILE = os.path.join(BASE_DIR, 'logs/demo_keys_last_id.txt')
ALERT_LAST_ID_FILE = os.path.join(BASE_DIR, 'alert_last_id.txt')
ALERT_STATE_FILE = os.path.join(BASE_DIR, 'alert_state.json')
LOCK_PATH = os.path.join(BASE_DIR, 'alert_watcher.lock')
TMP_DIR = '/tmp'

# Не чаще одного уведомления в этот интервал, сколько бы логов ни падало.
ALERT_INTERVAL_MIN = 30
# Сколько строк показывать в одном уведомлении (остаток — счётчиком).
MAX_LINES_PER_MESSAGE = 25
# Ограничение на размер накопленного буфера, чтобы не рос бесконечно.
MAX_PENDING = 500
# Сколько последних сообщений тянуть за запуск (страховка от пропусков).
FETCH_LIMIT = 300
TELEGRAM_CONNECT_RETRIES = 4
TELEGRAM_RETRY_DELAYS_SEC = [10, 30, 60]

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)


# ===== Состояние =====

def read_last_id():
    if os.path.exists(ALERT_LAST_ID_FILE):
        try:
            with open(ALERT_LAST_ID_FILE, 'r') as f:
                return int(f.read().strip())
        except Exception as e:
            logging.error("Ошибка чтения alert_last_id.txt: %s", e)
    return 0


def save_last_id(last_id):
    try:
        with open(ALERT_LAST_ID_FILE, 'w') as f:
            f.write(str(last_id))
    except Exception as e:
        logging.error("Ошибка записи alert_last_id.txt: %s", e)


def read_state():
    """{'last_sent': iso|None, 'pending': [{'trigger': str, 'text': str}, ...]}"""
    if os.path.exists(ALERT_STATE_FILE):
        try:
            with open(ALERT_STATE_FILE, 'r', encoding='utf-8') as f:
                state = json.load(f)
            state.setdefault('last_sent', None)
            state.setdefault('pending', [])
            return state
        except Exception as e:
            logging.error("Ошибка чтения alert_state.json: %s", e)
    return {'last_sent': None, 'pending': []}


def save_state(state):
    try:
        with open(ALERT_STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False)
    except Exception as e:
        logging.error("Ошибка записи alert_state.json: %s", e)


def can_send(last_sent_iso, now):
    if not last_sent_iso:
        return True
    try:
        last_sent = datetime.fromisoformat(last_sent_iso)
    except Exception:
        return True
    return now - last_sent >= timedelta(minutes=ALERT_INTERVAL_MIN)


# ===== Триггеры =====

def load_alert_triggers(config):
    """Читает критичные триггеры из вкладки Categories: строки с непустым столбцом C ('Алерт').
    Возвращает список пар (trigger, category) в порядке листа."""
    scope = ['https://spreadsheets.google.com/feeds', 'https://www.googleapis.com/auth/drive']
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scope)
    client_gs = gspread.authorize(creds)
    spreadsheet = client_gs.open_by_key(config['google_sheet_id'])
    sheet = spreadsheet.worksheet(CATEGORY_SHEET_TITLE)
    rows = sheet.get_all_values()
    triggers = []
    seen = set()
    for row in rows[1:]:
        if len(row) < 3:
            continue
        category = row[0].strip()
        trigger = row[1].strip().lower()
        is_alert = row[2].strip()
        if trigger and is_alert and trigger not in seen:
            seen.add(trigger)
            triggers.append((trigger, category or trigger))

    # Алерты идут ТОЛЬКО по ручным триггерам из Categories (решение
    # пользователя 2026-07-28): вердикты триажа алертов не поднимают,
    # их место — в ежедневном дайджесте.
    return triggers


async def forward_report_signal(client, source_id, report_channel_id, messages, *, cursor_path, key_prefix):
    if not report_channel_id or int(report_channel_id) == source_id:
        raise ValueError("Для пересылки сигнала нужен отдельный report_channel_id.")

    try:
        with open(cursor_path) as cursor:
            last_forwarded_id = int(cursor.read())
    except FileNotFoundError:
        last_forwarded_id = 0

    source = await client.get_input_entity(source_id)
    destination = await client.get_input_entity(int(report_channel_id))
    for message in sorted(messages, key=lambda message: message.id):
        if message.id <= last_forwarded_id:
            continue

        key = f"{key_prefix}:{source_id}:{report_channel_id}:{message.id}"
        random_id = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], 'big', signed=True)
        try:
            await client(ForwardMessagesRequest(
                from_peer=source, id=[message.id], to_peer=destination, random_id=[random_id],
            ))
        except RandomIdDuplicateError:
            logging.info("Сигнал %s уже переслан, исходный ID %s.", key_prefix, message.id)
        else:
            logging.info("Сигнал %s переслан в канал сводки, исходный ID %s.", key_prefix, message.id)

        cursor_tmp = cursor_path + '.tmp'
        with open(cursor_tmp, 'w') as cursor:
            cursor.write(str(message.id))
        os.replace(cursor_tmp, cursor_path)


async def forward_wb_balance(client, source_id, report_channel_id, messages):
    await forward_report_signal(client, source_id, report_channel_id, messages,
                                cursor_path=WB_BALANCE_LAST_ID_FILE, key_prefix='wb-balance')


async def forward_demo_keys(client, source_id, report_channel_id, messages):
    await forward_report_signal(client, source_id, report_channel_id, messages,
                                cursor_path=DEMO_KEYS_LAST_ID_FILE, key_prefix='demo-keys')


def find_matches(messages, triggers):
    """Список совпадений {category} для сообщений, попавших под критичные
    триггеры из вкладки Categories."""
    matches = []
    for m in messages:
        text = (m.message or '').strip()
        if not text:
            continue
        text_lower = text.lower()
        for trigger, category in triggers:
            if trigger in text_lower:
                matches.append({'category': category})
                break
    return matches


def build_alert_text(pending):
    # Уникальные категории в порядке первого появления.
    categories = []
    for item in pending:
        cat = item.get('category') or '(без категории)'
        if cat not in categories:
            categories.append(cat)
    shown = categories[:MAX_LINES_PER_MESSAGE]
    lines = [
        "🤖 Сообщение от бота мониторинга логов",
        "",
        "🚨 Появились критичные логи:",
        "",
    ]
    lines.extend(shown)
    if len(categories) > len(shown):
        lines.append("")
        lines.append(f"…и ещё {len(categories) - len(shown)}")
    return '\n'.join(lines)


# ===== Основная логика =====

async def main():
    client = None
    tmp_session_file = None
    try:
        os.chdir(BASE_DIR)

        with open(CONFIG_PATH, 'r') as f:
            config = json.load(f)

        alert_chat_id = config.get('alert_chat_id')
        session_host_path, tmp_session_name, tmp_session_file = prepare_session_paths(
            config.get('session_name', 'session')
        )
        # Отдельный tmp-файл, уникальный для процесса, чтобы не пересекаться ни с
        # telegram_to_sheets.py, ни с другим прогоном alert_watcher (telethon на
        # disconnect пишет состояние в сессию — общий файл давал "readonly database").
        stem = os.path.splitext(os.path.basename(tmp_session_file))[0]
        tmp_session_name = os.path.join(TMP_DIR, f"alert_{stem}_{os.getpid()}")
        tmp_session_file = f"{tmp_session_name}.session"
        if not os.path.exists(session_host_path):
            logging.error("Файл Telegram-сессии %s не найден.", session_host_path)
            return
        shutil.copy2(session_host_path, tmp_session_file)
        os.chmod(tmp_session_file, 0o644)  # своя копия должна быть записываемой

        telegram_proxy = get_telegram_proxy(config)
        last_connect_error = None
        for attempt in range(1, TELEGRAM_CONNECT_RETRIES + 1):
            # Свежий клиент на каждой попытке → другой upstream из прокси-пула,
            # иначе ретраи залипают на одном мёртвом прокси.
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            client = TelegramClient(
                tmp_session_name,
                config['api_id'],
                config['api_hash'],
                proxy=telegram_proxy,
            )
            try:
                for _ in range(5):
                    try:
                        await client.connect()
                        last_connect_error = None
                        break
                    except sqlite3.OperationalError as e:
                        if 'database is locked' in str(e):
                            await asyncio.sleep(3)
                        else:
                            raise
                else:
                    raise RuntimeError("SQLite-сессия заблокирована.")
                break
            except Exception as e:
                last_connect_error = e
                if attempt == TELEGRAM_CONNECT_RETRIES:
                    break
                delay = TELEGRAM_RETRY_DELAYS_SEC[min(attempt - 1, len(TELEGRAM_RETRY_DELAYS_SEC) - 1)]
                delay += random.uniform(0, 5)
                logging.warning("Не удалось подключиться (попытка %s): %s. Повтор через %.1f с.",
                                attempt, e, delay)
                await asyncio.sleep(delay)
        if last_connect_error is not None:
            logging.error("Не удалось подключиться к Telegram: %s", last_connect_error)
            return
        if not await client.is_user_authorized():
            logging.error("Telegram-сессия не авторизована.")
            return

        last_id = read_last_id()
        source_id = int(config['chat_id'])
        new_messages = [
            message async for message in client.iter_messages(
                source_id, min_id=last_id, limit=FETCH_LIMIT, reverse=True,
            )
        ]
        signal_ids = set()
        for marker, forward in ((WB_BALANCE_MARKER, forward_wb_balance),
                                (DEMO_KEYS_MARKER, forward_demo_keys)):
            messages = [message for message in new_messages
                        if marker in (message.message or '') and message.id not in signal_ids]
            if messages:
                await forward(client, source_id, config.get('report_channel_id'), messages)
                signal_ids.update(message.id for message in messages)

        if not alert_chat_id:
            if new_messages:
                save_last_id(new_messages[-1].id)
            return
        triggers = load_alert_triggers(config)

        state = read_state()
        now = datetime.now()

        if new_messages:
            matches = find_matches([m for m in new_messages if m.id not in signal_ids], triggers)
            if matches:
                state['pending'].extend(matches)
                # Защита от бесконечного роста: храним самые свежие.
                if len(state['pending']) > MAX_PENDING:
                    state['pending'] = state['pending'][-MAX_PENDING:]
                logging.info("Найдено критичных: %s (в буфере: %s)", len(matches), len(state['pending']))
            # Курсор двигаем всегда — каждое событие учитываем один раз.
            save_last_id(new_messages[-1].id)

        # Шлём накопленное, но не чаще раза в ALERT_INTERVAL_MIN.
        if state['pending'] and can_send(state.get('last_sent'), now):
            try:
                await client.send_message(int(alert_chat_id), build_alert_text(state['pending']))
                logging.info("Отправлено уведомление: %s логов.", len(state['pending']))
                state['pending'] = []
                state['last_sent'] = now.isoformat()
            except Exception as e:
                # Не очищаем буфер — попробуем в следующий раз.
                logging.error("Не удалось отправить уведомление: %s", e)

        save_state(state)

    except Exception as e:
        logging.error("Ошибка в alert_watcher: %s", e, exc_info=True)
    finally:
        if client is not None:
            await client.disconnect()
        # Сессию НЕ копируем обратно (режим только-чтение).
        if tmp_session_file and os.path.exists(tmp_session_file):
            try:
                os.remove(tmp_session_file)
            except Exception:
                pass


if __name__ == '__main__':
    # Защита от наложения: если предыдущий прогон ещё работает — сразу выходим,
    # чтобы не плодить параллельные подключения с одного Telegram-аккаунта.
    lock_file = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.info("Предыдущий прогон alert_watcher ещё работает — пропускаем запуск.")
        raise SystemExit(0)
    try:
        asyncio.run(main())
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()
