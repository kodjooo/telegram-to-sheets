# Telegram to Google Sheets — Анализатор логов ошибок

Автоматизированная система для обработки логов ошибок из Telegram канала и их анализа с последующей записью в Google Sheets. Скрипты собирают и группируют логи (нормализация + склейка разрезанных сообщений), а анализ выполняет автономный агент (`triage_agent.py`, OpenAI API с tool use): он расследует ошибки с контекстом прод-сервера, проставляет вердикты по группам и пишет дайджест дня, который скрипт отправляет в Telegram.

## Быстрый старт

```bash
# Клонирование репозитория
git clone https://github.com/kodjooo/telegram-to-sheets.git
cd telegram-to-sheets

# Настройка конфигурации (создайте файлы с вашими данными)
# Поместите config.json и google-credentials.json в папку app/

# Запуск через Docker
docker-compose up -d --build

# Проверка логов
docker-compose logs -f
```

> **Важно:** Перед запуском убедитесь, что у вас настроены все необходимые API ключи в файле `config.json`.
>
> **Примечание:** В `docker-compose.yml` включен `network_mode: "host"`. Такой режим поддерживается на Linux. Если вы используете Docker Desktop (macOS/Windows), удалите эту строку или замените сеть на совместимую.
>
> **Логи:** Каталог `./logs` c хоста примонтирован внутрь контейнера как `/app/logs`, поэтому файлы логов сразу доступны вне контейнера.

## Функциональность

### Основные компоненты:

1. **telegram_to_sheets.py** — главный модуль (каждые 30 минут)
   - Читает сообщения из Telegram канала через API
   - Склеивает цепочки разрезанных сообщений и нормализует логи в шаблоны
     (`normalize.py`: маскирует ID/даты/JSON, сохраняет SQLSTATE-коды, классы,
     HTTP-статусы)
   - Пересобирает лист "Groups" целиком: стабильный порядок строк, колонка ID
     (хеш шаблона), вердикт-колонки триажа не затираются
   - Группы без появлений 90 дней переносит в лист "Archive"

2. **normalize.py** — общий модуль нормализации (используется коллектором и
   алертером; тесты в `app/tests/`)

3. **triage_agent.py** — автономный агент триажа (09:05 МСК, OpenAI API)
   - Разбирает новые/аномальные группы с контекстом прод-сервера
     (полные логи, код, read-only SELECT)
   - Пишет вердикты в колонки G–L листа "Groups"
   - Пишет дайджест дня в лист "Digest" (A1 — дата, A2 — текст)

4. **send_daily_summary.py** — отправка дайджеста (окна с 09:30 МСК)
   - Берёт готовый дайджест из листа "Digest" и шлёт в Telegram-канал
   - Без свежего дайджеста (дата ≠ сегодня) не отправляет ничего и пробует
     в следующее крон-окно

5. **unknown_transaction.py** — специализированный анализатор
   - Анализирует логи с "Unknown transaction type"
   - Группирует по платформам (Wildberries/Ozon)
   - Создает отдельный лист "Unknown tx" в таблице

6. **alert_watcher.py** — срочные уведомления по критичным логам
   - Запускается каждые 2 минуты независимо от основного пайплайна
   - Сверяет новые сообщения с критичными триггерами из листа "Categories" (непустая колонка "Алерт")
   - Шлёт сводное уведомление со списком категорий в `alert_chat_id`, но не чаще одного раза в 30 минут (накопленное за окно уходит одним сообщением)
   - В Google Sheets не пишет; сессию Telegram использует в режиме только чтение

## Требования

### API ключи и доступы:
- **Telegram API**: api_id, api_hash (получить на https://my.telegram.org)
- **Google Sheets API**: service account credentials

### Структура конфигурации (`config.json`):
```json
{
  "api_id": "ваш_telegram_api_id",
  "api_hash": "ваш_telegram_api_hash", 
  "session_name": "session",
  "chat_id": "id_канала_с_логами",
  "google_sheet_id": "id_google_таблицы",
  "report_channel_id": "id_канала_для_отчетов",
  "alert_chat_id": "id_группы_для_срочных_уведомлений",
  "telegram_proxy": "socks5://127.0.0.1:8080",
  "openai_api_key": "sk-... (для triage_agent.py)",
  "openai_model": "gpt-5.1",
  "prod_ssh": "app-dev@212.41.30.188"
}
```

> **`triage_agent.py`** дополнительно требует: SSH-ключ хоста, смонтированный в контейнер (`/root/.ssh`, см. `docker-compose.yml`), с доступом на прод-сервер под `prod_ssh` (строго read-only использование).

> **`alert_chat_id`** — группа/канал, куда `alert_watcher.py` шлёт срочные уведомления. Аккаунт сессии Telegram должен состоять в этой группе. Если ключ не задан — срочные уведомления отключены.
>
> ⚠️ **`telegram_proxy`** — если для доступа к Telegram нужен прокси, задавайте его **именно в `config.json`**, а не только через env-переменную `TELEGRAM_PROXY`. Скрипты запускаются по cron, а **cron не видит env-переменные контейнера** — без прокси в config задачи пойдут к Telegram напрямую и упадут по таймауту (при этом ручные запуски через `docker exec` будут работать, маскируя проблему). Форматы: `socks5://host:port`, `host:port@user:pass` и т.п. (см. `app/telegram_proxy.py`).

### Вкладка «Categories» (правила категоризации)

Лист `Categories` заполняется вручную, три колонки:

| Категория | Триггер | Алерт |
| --- | --- | --- |
| Дисковое пространство | disk space is critically low | 1 |
| Платежи | recurrent payment failed | |

- **Триггер** — подстрока (регистр не важен), по которой лог относится к категории.
- **Алерт** — любая непустая отметка делает триггер критичным: при появлении такого лога `alert_watcher.py` пришлёт срочное уведомление в `alert_chat_id`. Пустая ячейка — категория используется только для группировки.

## Развертывание

### Создание репозитория на GitHub

1. **Создайте новый репозиторий на GitHub:**
   - Перейдите на https://github.com/new
   - Назовите репозиторий `telegram-to-sheets`
   - Добавьте описание: "Анализатор логов ошибок из Telegram с записью в Google Sheets"
   - Оставьте репозиторий публичным или сделайте приватным по необходимости
   - Нажмите "Create repository"

2. **Загрузите код в репозиторий:**
   ```bash
   # Если у вас уже есть локальная копия проекта
   git remote add origin https://github.com/kodjooo/telegram-to-sheets.git
   git branch -M main
   git add .
   git commit -m "Initial commit: Telegram to Google Sheets analyzer"
   git push -u origin main
   ```

### Локальное развертывание

1. **Клонируйте репозиторий:**
   ```bash
   git clone https://github.com/kodjooo/telegram-to-sheets.git
   cd telegram-to-sheets
   ```
   
   > **Примечание:** Также можно использовать SSH для клонирования:
   > ```bash
   > git clone git@github.com:kodjooo/telegram-to-sheets.git
   > ```

2. **Настройте конфигурацию:**
   - Поместите ваш `config.json` в папку `app/`
   - Поместите `google-credentials.json` в папку `app/`
   - Если есть сессия Telegram, поместите `session.session` в папку `app/`

3. **Соберите и запустите Docker контейнер:**
   ```bash
   docker-compose up -d --build
   ```

4. **Проверьте статус:**
   ```bash
   docker-compose logs -f
   ```

> **💡 Для разработки:** Изменения в папке `app/` применяются автоматически без пересборки контейнера благодаря bind mount.

### Развертывание на удаленном сервере

1. **Подготовьте сервер:**
   ```bash
   # Установите Docker и Docker Compose
   curl -fsSL https://get.docker.com -o get-docker.sh
   sh get-docker.sh
   sudo curl -L "https://github.com/docker/compose/releases/download/v2.20.0/docker-compose-$(uname -s)-$(uname -m)" -o /usr/local/bin/docker-compose
   sudo chmod +x /usr/local/bin/docker-compose
   ```

2. **Клонируйте репозиторий на сервер:**
   ```bash
   ssh user@server
   git clone https://github.com/kodjooo/telegram-to-sheets.git
   cd telegram-to-sheets
   ```
   
   Или если проект уже существует локально:
   ```bash
   scp -r telegram-to-sheets/ user@server:/home/user/
   ```

3. **Запустите на сервере:**
   ```bash
   ssh user@server
   cd telegram-to-sheets
   docker-compose up -d --build
   ```

4. **Настройте автозапуск при перезагрузке сервера:**
   ```bash
   sudo crontab -e
   # Добавьте строку:
   @reboot cd /home/user/telegram-to-sheets && docker-compose up -d
   ```

## Расписание автоматических задач

Система использует cron для автоматического выполнения задач:

- **Каждые 30 минут**: Обработка новых сообщений из Telegram
- **Каждые 2 минуты**: Проверка критичных логов и срочные уведомления (`alert_watcher.py`)
- **06:00 ежедневно**: Загрузка контекста кода из Bitbucket  
- **06:10 ежедневно**: Обработка ошибок через GPT
- **06:19 ежедневно**: Анализ неизвестных транзакций
- **06:20 ежедневно**: Отправка ежедневного отчета

Все времена указаны в часовом поясе Europe/Moscow.

## Скрипты, расписание и ручной запуск

| Скрипт | Cron | Лог-файл (в `./logs`) | Назначение | Ручной запуск |
| --- | --- | --- | --- | --- |
| `telegram_to_sheets.py` | `*/30 * * * *` | `telegram_to_sheets.log` | Забирает новые сообщения из Telegram, обновляет листы `Original data` и `Groups`, чистит устаревшие записи | `docker exec telegram-to-sheets-app python telegram_to_sheets.py` |
| `alert_watcher.py` | `*/2 * * * *` | `alert_watcher.log` | Шлёт срочные уведомления по критичным логам в `alert_chat_id` (не чаще 1 раза в 30 мин) | `docker exec telegram-to-sheets-app python alert_watcher.py` |
| `fetch_code_from_bitbucket.py` | `0 6 * * *` | `fetch_code_cron.log` | Находит адреса ошибок и подтягивает фрагменты кода из Bitbucket | `docker exec telegram-to-sheets-app python fetch_code_from_bitbucket.py` |
| `process_unhandled_errors.py` | `10 6 * * *` | `gpt_process.log` | Отправляет необработанные ошибки и контекст в GPT, записывает ответ и меняет статус | `docker exec telegram-to-sheets-app python process_unhandled_errors.py` |
| `unknown_transaction.py` | `19 6 * * *` | `unknown_tx.log` | Формирует лист `Unknown tx` по логам «Unknown transaction type» | `docker exec telegram-to-sheets-app python unknown_transaction.py` |
| `send_daily_summary.py` | `20 6 * * *` | `daily_summary.log` | Считает статистику за сутки и отправляет отчет в Telegram | `docker exec telegram-to-sheets-app python send_daily_summary.py` |

> Любой скрипт можно запускать вне расписания теми же командами.

## Мониторинг и логи

### Где искать логи
- Все файлы находятся на хосте в каталоге `./logs` (он смонтирован в контейнер как `/app/logs`).
- `docker logs telegram-to-sheets-app` показывает поток из `telegram_to_sheets.log`, потому что `entrypoint.sh` делает `tail -f` именно по этому файлу.

### Просмотр из контейнера
```bash
# Все логи контейнера
docker-compose logs -f

# Основной сборщик ошибок из Telegram
docker exec telegram-to-sheets-app tail -f /app/logs/telegram_to_sheets.log

# Получение кода из Bitbucket
docker exec telegram-to-sheets-app tail -f /app/logs/fetch_code_cron.log

# Обработка ошибок через GPT
docker exec telegram-to-sheets-app tail -f /app/logs/gpt_process.log

# Анализ Unknown transaction type
docker exec telegram-to-sheets-app tail -f /app/logs/unknown_tx.log

# Отправка ежедневного отчета
docker exec telegram-to-sheets-app tail -f /app/logs/daily_summary.log
```

### Отладка:
```bash
# Войти в контейнер
docker exec -it telegram-to-sheets-app bash

# Проверить cron задания
crontab -l

# Ручной запуск скрипта
cd /app && python telegram_to_sheets.py

# По аналогии:
# cd /app && python fetch_code_from_bitbucket.py
# cd /app && python process_unhandled_errors.py
# cd /app && python unknown_transaction.py
# cd /app && python send_daily_summary.py
```

## Управление контейнером

```bash
# Запуск
docker-compose up -d

# Остановка
docker-compose down

# Перезапуск
docker-compose restart

# Пересборка после изменений
docker-compose up -d --build

# Обновление образа
docker-compose pull && docker-compose up -d
```

## Структура проекта

```
telegram-to-sheets/
├── app/                          # Функциональные файлы приложения (live-reload)
│   ├── telegram_to_sheets.py     # Основной модуль
│   ├── fetch_code_from_bitbucket.py
│   ├── process_unhandled_errors.py
│   ├── send_daily_summary.py
│   ├── unknown_transaction.py
│   ├── config.json               # Конфигурация (создать самостоятельно)
│   ├── google-credentials.json   # Ключи Google API (создать самостоятельно)
│   ├── session.session           # Сессия Telegram (создается автоматически)
│   └── last_message_id.txt       # Последний обработанный ID
├── logs/                         # Логи приложения (создается автоматически)
├── Dockerfile                    # Конфигурация Docker образа
├── docker-compose.yml            # Конфигурация Docker Compose
├── requirements.txt              # Python зависимости
├── crontab                       # Расписание cron задач
├── entrypoint.sh                 # Скрипт запуска контейнера
└── README.md                     # Данная документация
```

## Устранение неполадок

### Проблемы с Telegram API:
- Убедитесь, что session.session файл доступен для записи
- Проверьте правильность api_id и api_hash
- При первом запуске может потребоваться авторизация

### Проблемы с Google Sheets:
- Убедитесь, что service account имеет доступ к таблице
- Проверьте правильность google_sheet_id в конфигурации

### Проблемы с cron:
- Проверьте часовой пояс: `docker exec telegram-to-sheets-app date`
- Посмотрите активные задания: `docker exec telegram-to-sheets-app crontab -l`

### Общие проблемы:
- Проверьте доступность внешних API
- Убедитесь, что все файлы конфигурации на месте
- Проверьте логи на наличие ошибок

## Безопасность

- Все API ключи хранятся в конфигурационных файлах внутри контейнера
- Рекомендуется использовать Docker secrets в продакшене
- Логи не содержат чувствительной информации
- Регулярно обновляйте зависимости Python

## Поддержка

При возникновении проблем:
1. Проверьте логи контейнера
2. Убедитесь в правильности конфигурации
3. Проверьте доступность внешних сервисов
4. При необходимости пересоберите контейнер с флагом --no-cache

### Окно Unknown tx

Счётчики и ID во вкладке `Unknown tx` учитывают только последние 24 часа: даты `Original data` трактуются как UTC, будущие записи исключаются. Строка 💸 в новых дайджестах вычисляется кодом из тех же исходных логов, независимо от примеров агента. Вкладка обновляется при запуске `unknown_transaction.py` (по cron в 06:19 МСК); между запусками это снимок на момент расчёта.

При обновлении скопируйте также `app/unknown_tx_stats.py`: он используется обоими скриптами. Для пересчёта вкладки выполните `docker exec telegram-to-sheets-app python unknown_transaction.py`; пересборка контейнера для этих Python-файлов не требуется.

### Триаж: радиус, плановые синки и MONITORING (23.11.2026)

`triage_agent.py` использует серверный read-only шлюз (`prod_time`, `prod_version`, `prod_grep`, `prod_read`, `prod_sql`) и отдельный ключ `/root/.ssh-triage/id_ed25519`. Старый доступ через произвольные shell-команды не возвращается. SQL выполняется как `triage_ro@localhost`.

Радиус отказов извлекается из сериализованного PHP-свойства `accountId";i:...` через `REGEXP_SUBSTR`, а не поиск JSON-ключей. Для залпа 5xx/таймаутов в плановых `SyncOrdersJob`, `TransactionOnlineJob`, `SyncTransactionsJob`, `SyncProductsJob`, `SyncWarehousesJob` отчёт рекомендует наблюдение за штатными повторами планировщика; старые payload из `failed_jobs` не переотправляются. Восстановление проверяется по `account_sync_schedule.last_success_at` после последнего отказа.

Активные MONITORING-сигналы заново попадают в рабочий список независимо от старого статуса и величины всплеска. JSON в `Original data` сохраняется; `get_examples` выделяет `statistics_id`, `data_source`, `sendable`, `sent` до обрезки текста и показывает разные пары отдельно. Для понижения `[weekly-mail]` код проверяет все пары за последние 24 часа в production: полное покрытие, отсутствие незавершённых строк и число отправленных не меньше ранее отправленных плюс готовых писем. Ошибка доступа, неполный результат, неизвестный контекст или незавершённая рассылка запрещают понижение. Непроверенный MONITORING остаётся «действовать» с задачей проверки; это не утверждение подтверждённых потерь. Остальные виды MONITORING требуют отдельной проверки и автоматически не понижаются.

Блок `👀 Наблюдаем` формируется кодом из всех активных наблюдаемых групп (максимум три), с учётом новых вердиктов, количеством за сутки из Groups и ссылкой на строку. Нормализация и ID групп не меняются. Отчёт длиннее лимита отклоняется для сокращения, а не обрезается посреди обязательного блока.

Администраторам production: на 23.11.2026 подтверждён отказ SELECT на трёх таблицах. Следующие права нужны для проверки восстановления (выполняет администратор, бот их не выдаёт):

```sql
GRANT SELECT (account_id, data_type, last_success_at, last_error_at, consecutive_failures, next_sync_at)
ON appsellerdata.account_sync_schedule TO 'triage_ro'@'localhost';
GRANT SELECT (id, data_source, period_from, period_to, report_sent_at)
ON appsellerdata.account_report_statistics TO 'triage_ro'@'localhost';
GRANT SELECT (id, account_report_statistics_id, account_id, status, email_sent_at, send_attempts)
ON appsellerdata.account_report_statistics_data TO 'triage_ro'@'localhost';
```

При деплое установить вместе `triage_agent.py`, `triage_context.py`, `triage_monitoring.py`; Python-файлы примонтированы в контейнер, пересборка не нужна. Проверка без публикации: `TRIAGE_TEST=1` (пишет только тестовый дайджест и вердикты в файл; не отправляет Telegram-сообщений).

### Сигнал `[demo-keys]`

Обрабатывается так же, как `[wb-balance]`: watcher пересылает новое сообщение целиком в канал сводки на ближайшем штатном запуске (раз в 5 минут), отдельно от критичных алертов Categories. У каждого типа сигнала свой курсор и стабильный Telegram random_id для защиты от повторов. Курсор demo-keys хранится в `app/logs/demo_keys_last_id.txt`.

Сборщик сохраняет сообщение в `Original data`, исключая его из групп ошибок. В ежедневную сводку кодом добавляется `🔑 [demo-keys]` с текстом последнего сигнала за предыдущие 24 часа UTC, без завершающего служебного JSON. Если сигнала в этом окне не было, блок не добавляется.

При деплое обновить вместе `alert_watcher.py`, `telegram_to_sheets.py`, `triage_agent.py` и новый `demo_keys_digest.py`. Пересборка и перезапуск контейнера не нужны: `app` примонтирован как volume. Исторические сообщения напрямую задним числом не пересылаются; имеющиеся записи в Original data участвуют в суточном дайджесте.
