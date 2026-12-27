# Запуск и настройка

> Код ещё не написан (см. [PROJECT_STATE.md](PROJECT_STATE.md)). Команды ниже описывают целевой процесс и уточняются по мере реализации этапа M0.

## Что понадобится

| Что | Где взять |
| --- | --- |
| Токен бота | [@BotFather](https://t.me/BotFather) → `/newbot` |
| Ваш Telegram ID | Например, [@userinfobot](https://t.me/userinfobot) |
| Ключ Groq | [console.groq.com](https://console.groq.com) |
| Ключ Gemini | [aistudio.google.com](https://aistudio.google.com) |
| Токен Notion | [app.notion.com/developers/connections](https://app.notion.com/developers/connections) → внутреннее подключение; пошагово — в разделе [Notion](#4-notion) |
| Для продакшена | VPS (около $4–6/мес), домен, указывающий на VPS |

## Переменные окружения

Файл `.env` в корне (права `600`, в Git не попадает). Шаблон — `.env.example`.

Пустое значение (`NAME=`) считается незаданным: обязательная переменная с пустым значением остановит запуск с ошибкой, необязательная получит значение по умолчанию. Пустые секреты не принимаются, значения отклонённых секретов в тексте ошибки не показываются.

| Переменная | Обязательна | Описание |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | да | Токен бота |
| `TELEGRAM_WEBHOOK_SECRET` | да | Случайная строка для заголовка `X-Telegram-Bot-Api-Secret-Token`: 16–256 символов `A-Z`, `a-z`, `0-9`, `_`, `-` (проверяется при старте). Рекомендуется `openssl rand -hex 32` — 64 символа |
| `TELEGRAM_WEBHOOK_URL` | прод | `https://<домен>/telegram/webhook` |
| `OWNER_TELEGRAM_ID` | да | Единственный разрешённый пользователь |
| `GROQ_API_KEY` | да | Whisper и основная LLM. Можно несколько ключей через запятую: отвергнутый ключ заменяется следующим |
| `GEMINI_API_KEY` | да | Запасная LLM. Можно несколько ключей через запятую |
| `LLM_MODEL` | нет | Модель Groq для разбора (по умолчанию `qwen/qwen3.8-27b`) |
| `FALLBACK_MODEL` | нет | Модель Gemini (по умолчанию `gemini-2.5-flash`) |
| `STT_MODEL` | нет | По умолчанию `whisper-large-v3` |
| `NOTION_TOKEN` | нет | Без него бот работает без Notion |
| `NOTION_PARENT_PAGE_ID` | нет | Страница, где бот создаст базы: ссылка или ID |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | да | Для контейнера PostgreSQL |
| `DATABASE_URL` | да | `postgresql+asyncpg://user:pass@db:5432/assistant` |
| `DEFAULT_TIMEZONE` | нет | Часовой пояс новых пользователей, название IANA (по умолчанию `Asia/Dushanbe`). Неизвестное значение — ошибка при старте. У существующих пользователей пояс не меняется: он хранится в `user_settings.timezone` |
| `LOG_LEVEL` | нет | `INFO` |

Сгенерировать секрет:

```bash
openssl rand -hex 32
```

## Локальная разработка

Локально бот работает через long polling — без домена и HTTPS. Режим задаёт `BOT_MODE` в `.env`: `--polling` (по умолчанию, если переменной нет) или `--webhook`. Эту переменную читает Docker Compose, а не `Settings`, поэтому в `.env.example` её нет. Бот и база запускаются в Docker: контейнер `app` сначала применяет миграции (`alembic upgrade head`), потом запускает `python -m app.main`. PostgreSQL наружу не открыт, поэтому бот вне Docker к базе `db` не подключится.

```bash
cp .env.example .env            # заполнить значения
docker compose up -d --build    # база + миграции + бот
docker compose logs -f app      # должно быть «Run polling for bot @…»
docker compose restart app      # после правки .env
docker compose up -d --build app  # после правки кода
```

Окружение для разработки (тесты, линтер):

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install              # хуки: ruff, проверка секретов
```

Тесты и проверки. Тестам с БД нужна PostgreSQL. Рекомендуемый способ — постоянная тестовая база `db-test` из `docker-compose.yml` (профиль `test`): данные в памяти, порт только на `127.0.0.1:5433`, образ не скачивается (`pull_policy: never`). Тесты очищают и откатывают эту базу, поэтому `TEST_DATABASE_URL` никогда не должен указывать на рабочую базу.

```bash
docker compose --profile test up -d --wait db-test   # один раз; переживает перезапуск Docker
export TEST_DATABASE_URL=postgresql+asyncpg://test:test@127.0.0.1:5433/test  # pragma: allowlist secret
```

`pytest` не читает `.env`, поэтому переменную нужно экспортировать в оболочке (или добавить строку `export` в `~/.bashrc`). Без `TEST_DATABASE_URL` тесты сами поднимают одноразовый контейнер через testcontainers — медленнее, и после простоя Docker Desktop прогон может зависнуть (см. PROJECT_STATE).

```bash
pytest
ruff check . && ruff format --check .
mypy app
```

## Продакшен на VPS

### 1. Подготовка сервера

- Создать пользователя с sudo, добавить SSH-ключ.
- В `/etc/ssh/sshd_config`: `PasswordAuthentication no`, `PermitRootLogin no`.
- Установить fail2ban.
- Firewall: открыть только 22 и 443 (и 80 — на время выпуска сертификата, если нужно для ACME).
- Установить Docker и Docker Compose.

### 2. Развёртывание

```bash
git clone <repo> assistant
cd assistant
cp .env.example .env
chmod 600 .env                  # заполнить значения
docker compose up -d --build
docker compose exec app alembic upgrade head
```

PostgreSQL слушает только внутреннюю сеть Docker — порт наружу не публикуется. HTTPS обеспечивает Caddy или Nginx + Let's Encrypt (выбор — открытый вопрос в [PROJECT_STATE.md](PROJECT_STATE.md)).

### 3. Webhook

В `.env` на сервере — `BOT_MODE=--webhook` и `TELEGRAM_WEBHOOK_URL`. Приложение регистрирует webhook при старте с `TELEGRAM_WEBHOOK_URL` и `TELEGRAM_WEBHOOK_SECRET` и слушает порт 8000 внутри сети Docker (снаружи — через Caddy/Nginx). Без `TELEGRAM_WEBHOOK_URL` запуск в режиме webhook останавливается с понятной ошибкой. Проверить:

```bash
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getWebhookInfo"
```

### 4. Notion

Нужно один раз; подходит и для локального запуска.

1. Откройте [app.notion.com/developers/connections](https://app.notion.com/developers/connections) → «New connection». Способ входа — «API token». Создать подключение может владелец рабочего пространства.
2. На вкладке «Configuration» разрешите читать, добавлять и изменять содержимое (Read / Insert / Update content) и скопируйте «API token».
3. Создайте в Notion обычную страницу (не базу), например «AM Assistant». На ней: ••• → «Connections» → «+ Add connection» → ваше подключение.
4. Скопируйте ссылку на страницу (••• → «Copy link»).
5. Впишите в `.env` две строки и перезапустите бота (`docker compose up -d --build`):

   ```
   NOTION_TOKEN=<токен из шага 2>
   NOTION_PARENT_PAGE_ID=<ссылка на страницу из шага 4 или её ID из 32 знаков>
   ```

6. В боте: `/settings` → «Подключить Notion». Бот создаст на странице базы «Задачи» и «Проекты».

После этого задачи и проекты переносятся туда сами, в том числе заведённые до подключения. Правки задач и проектов в самом Notion бот забирает примерно раз в 2–3 минуты. Если одно поле изменить и в боте, и в Notion, останется более позднее изменение. Страница, которую вы создали в базе «Задачи», тоже становится задачей, как только у неё появится название; страница в базе «Проекты» так же становится проектом, если такого названия или псевдонима у других проектов нет. Страница задачи, перенесённая в корзину Notion, отправляет задачу в архив; задача, удалённая в боте, переносит свою страницу в корзину, а «Отменить» возвращает её. Недельный и месячный отчёты появляются там же страницами внутри страницы «Отчёты», которую бот заводит сам. Поля, которые создал бот, не переименовывайте, не удаляйте и не меняйте их тип: синхронизация остановится, бот напишет, какое поле не так, и продолжит сам, когда вернёте. Свои поля и варианты выбора добавлять можно. Удалённое поле лучше восстановить отменой в Notion; если завести его заново, бот заполнит его из своей базы. Кнопка «Проверить Notion» убеждается, что обе базы на месте, и, как `/settings`, показывает, если синхронизация остановлена и из-за какого поля. Если базу удалили навсегда, после проверки в `/settings` появится кнопка «Создать базы заново»: бот создаст её и заполнит из своей базы. Базу из корзины восстановите в самом Notion.

### 5. Проверка

```bash
curl -s https://<домен>/health
docker compose logs -f app
```

Напишите боту «завтра в 10 проверить бота» — должна прийти карточка задачи.

## Обновление

```bash
git pull
docker compose up -d --build
docker compose exec app alembic upgrade head
```

Регулярно обновляйте систему (`apt upgrade`) и базовые образы Docker.

## Бэкапы и восстановление

Ежедневный бэкап по cron, хранение 14 дней, шифрование, копия вне сервера (место хранения — открытый вопрос).

```bash
# бэкап
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB" \
  | gpg --symmetric --cipher-algo AES256 -o "backup-$(date +%F).dump.gpg"
```

```bash
# восстановление
gpg -d backup-YYYY-MM-DD.dump.gpg \
  | docker compose exec -T db pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean
```

Проверяйте восстановление хотя бы раз в месяц.

## Если секрет утёк

1. Токен бота — `/revoke` в BotFather, новый токен в `.env`, перезапуск.
2. Ключи Groq / Gemini / Notion — отозвать в консоли провайдера, выпустить новые.
3. Сменить `TELEGRAM_WEBHOOK_SECRET`.
4. `docker compose up -d` для применения.
