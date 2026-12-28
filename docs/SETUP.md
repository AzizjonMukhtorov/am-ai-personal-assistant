# Запуск и настройка

## Что понадобится

| Что | Где взять |
| --- | --- |
| Токен бота | [@BotFather](https://t.me/BotFather) → `/newbot` |
| Ваш Telegram ID | Например, [@userinfobot](https://t.me/userinfobot) |
| Ключ Groq | [console.groq.com](https://console.groq.com) |
| Ключ Gemini | [aistudio.google.com](https://aistudio.google.com) |
| Токен Notion | [app.notion.com/developers/connections](https://app.notion.com/developers/connections) → внутреннее подключение; пошагово — в разделе [Notion](#4-notion) |
| Для продакшена | VPS (около $4–6/мес). Домен нужен только для webhook |

## Переменные окружения

Файл `.env` в корне (права `600`, в Git не попадает). Шаблон — `.env.example`.

Пустое значение (`NAME=`) считается незаданным: обязательная переменная с пустым значением остановит запуск с ошибкой, необязательная получит значение по умолчанию. Пустые секреты не принимаются, значения отклонённых секретов в тексте ошибки не показываются.

| Переменная | Обязательна | Описание |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | да | Токен бота |
| `TELEGRAM_WEBHOOK_SECRET` | да | Случайная строка для заголовка `X-Telegram-Bot-Api-Secret-Token`: 16–256 символов `A-Z`, `a-z`, `0-9`, `_`, `-` (проверяется при старте). Рекомендуется `openssl rand -hex 32` — 64 символа |
| `TELEGRAM_WEBHOOK_URL` | для webhook | `https://<домен>/telegram/webhook` |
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
docker compose up -d            # после правки .env (restart новые значения не подхватит)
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

На сервере бот работает через long polling, как и локально: домен, HTTPS и открытые порты, кроме SSH, не нужны. Вебхук — [необязательный вариант](#3-webhook-необязательно).

С одним токеном работает только один бот. Второй запуск (например, `docker compose up` на ПК) даёт ошибку `Conflict: terminated by other getUpdates`. Для разработки заведите отдельного тестового бота.

### 1. Подготовка сервера

Проверено на Ubuntu 26.04, 1 ядро, 1,6 ГБ памяти. Команды — от `root`. До последнего шага убедитесь, что вход по SSH-ключу работает, и не закрывайте открытую сессию.

```bash
apt update && apt upgrade -y
apt install -y fail2ban ufw git gnupg rsync cron docker.io docker-compose-v2 docker-buildx
adduser --disabled-password --gecos "" deploy
usermod -aG docker deploy
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
install -m 600 -o deploy -g deploy /root/.ssh/authorized_keys /home/deploy/.ssh/authorized_keys
ufw allow 22/tcp && ufw enable
```

Запретить вход по паролю:

```bash
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-hardening.conf
sshd -t && systemctl reload ssh
```

`root` входит только по ключу: у `deploy` нет пароля, а значит, и `sudo`. Группа `docker` по правам равна `root`, поэтому ключ `deploy` берегите так же.

### 2. Развёртывание

Команды — от `deploy`.

```bash
git clone https://github.com/AzizjonMukhtorov/am-ai-personal-assistant.git ~/assistant
cd ~/assistant
cp .env.example .env
chmod 600 .env                  # заполнить значения; BOT_MODE=--polling
docker compose up -d --build    # база + миграции + бот
docker compose logs -f app      # должно быть «Run polling for bot @…»
```

PostgreSQL слушает только внутреннюю сеть Docker — порт наружу не публикуется.

**Перенос существующего бота.** Вместо заполнения `.env` скопируйте его со старой машины вместе с базой: в ней задачи, настройки, расписание и связь с Notion.

```bash
# на старой машине: сначала остановить бота
docker compose stop app
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > assistant.dump
```

```bash
# на сервере, до первого запуска app
docker compose up -d --wait db
docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --exit-on-error' < assistant.dump
docker compose up -d --build
```

Файл `assistant.dump` не зашифрован: после проверки удалите его.

### 3. Webhook (необязательно)

Нужны домен, указывающий на сервер, и HTTPS-прокси, например Caddy; в проекте прокси нет, вариант на сервере не проверялся. В `.env` — `BOT_MODE=--webhook` и `TELEGRAM_WEBHOOK_URL`. Приложение регистрирует webhook при старте с `TELEGRAM_WEBHOOK_URL` и `TELEGRAM_WEBHOOK_SECRET` и слушает порт 8000 внутри сети Docker. Без `TELEGRAM_WEBHOOK_URL` запуск в этом режиме останавливается с понятной ошибкой. В файрволе откройте 80 и 443. Проверить:

```bash
curl -s https://<домен>/health
```

В режиме polling адреса `/health` нет.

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
docker compose ps
docker compose logs --tail 100 app
```

Напишите боту «завтра в 10 проверить бота» — должна прийти карточка задачи.

## Обновление

На сервере, от `deploy`. Миграции применяются сами при старте.

Первый раз, пока на сервере нет `~/restore.sh`, — сначала [переход на скрипты из репозитория](#переход-со-своего-backupsh).

Вставьте блок целиком. Это одна команда: на первой ошибке она останавливается, и дальше ничего не выполняется.

<!-- update -->

```bash
cd ~/assistant &&
~/backup.sh &&
cp ~/backups/assistant-$(date +%F).dump.gpg \
  ~/backups/before-update-$(date +%F-%H%M)-$(git rev-parse --short HEAD).dump.gpg &&
git checkout main &&
git pull --ff-only &&
install -m 700 scripts/backup.sh scripts/restore.sh ~/ &&
docker compose up -d --build
```

Затем проверьте, что бот запустился: `docker compose logs --tail 50 app` — в конце «Run polling for bot @…».

- `FAILED` или другая ошибка до последней строки — бот работает на прежней версии. Устраните причину и вставьте блок снова.
- Ошибка на последней строке (сборка, связь) — повторите только её: `docker compose up -d --build`. Иначе новая копия получит в имени уже новый коммит.
- Бот не запускается или работает неверно — [откат](#откат-обновления).

`git pull` отдельно от этого блока не запускайте: коммит в имени копии берётся из папки `~/assistant` и должен быть тем, на котором бот работал.

Копия `before-update-<дата>-<время>-<коммит>.dump.gpg` нужна для отката: в имени — версия кода, к которой она подходит. Дневная копия для этого не годится: вечерний запуск по cron заменит её своей. Скрипт файлы `before-update-…` не удаляет, поэтому каждое обновление добавляет один. Когда новая версия поработает неделю, лишние можно удалить; эта команда оставит три последних:

```bash
ls ~/backups/before-update-*.dump.gpg | head -n -3 | xargs -r rm --
```

### Откат обновления

Старый код не запускается на новой базе, а новый код снова применит миграции к старой. Поэтому назад возвращаются и данные, и код.

Всё, что записано в бота после обновления, в восстановленную базу не попадёт (прежняя база сохраняется рядом). Отложенные сообщения, которые уже пришли после копии, могут прийти ещё раз.

Сначала выберите копию — команда берёт последнюю и показывает её и коммит:

<!-- rollback-choice -->

```bash
copy=$(ls ~/backups/before-update-*-*.dump.gpg | tail -n 1)
commit=${copy##*-}; commit=${commit%.dump.gpg}
echo "$copy → $commit"
```

Если после неудачного обновления блок обновления запускали ещё раз, последняя копия уже с испорченными данными. Посмотрите список (`ls ~/backups/before-update-*`), впишите нужную (`copy=~/backups/before-update-….dump.gpg`) и повторите вторую и третью строки.

Затем в том же окне — блок целиком:

<!-- rollback -->

```bash
cd ~/assistant &&
~/restore.sh --check "$copy" &&
docker compose stop app &&
~/restore.sh --replace "$copy" &&
git checkout "$commit" &&
docker compose up -d --build
```

- Если блок остановился после `docker compose stop app`, бот выключен, а данные прежние. Включить: `docker compose up -d`.
- `git checkout` напишет «detached HEAD» — так и должно быть: папка стоит на старом коммите, а не на ветке `main`.
- Копии продолжаются: cron запускает `~/backup.sh`, который лежит вне репозитория и от коммита не зависит. На следующий день проверьте `tail ~/backup.log`.

Когда выйдет исправленная версия, вернитесь на `main` обычным блоком [обновления](#обновление): он сам делает `git checkout main`. До этого его не запускайте — поставится та же неисправная версия.

### Система

Регулярно обновляйте систему (`apt upgrade`) и базовые образы Docker.

## Бэкапы и восстановление

Ежедневный зашифрованный бэкап по cron, хранение 14 дней: `scripts/backup.sh` и `scripts/restore.sh`. Команды — от `deploy`.

Скрипты копируются в домашнюю папку и работают оттуда: так копии не прекращаются, если в `~/assistant` стоит старый коммит без `scripts/`. Блок [обновления](#обновление) обновляет их сам.

Первая настройка. Последняя строка создаёт пароль шифрования, если его ещё нет; сохраните его в менеджере паролей: без него копии не открыть. Для переноса на новый сервер — не этот блок, а [«Новый сервер»](#новый-сервер).

```bash
mkdir -m 700 -p ~/backups
install -m 700 ~/assistant/scripts/backup.sh ~/assistant/scripts/restore.sh ~/
[ -e ~/.backup-pass ] || (umask 077; openssl rand -hex 32 > ~/.backup-pass)
```

Строка в `crontab -e` (время сервера — UTC, 22:00 = 03:00 в Душанбе):

```
0 22 * * * $HOME/backup.sh >> $HOME/backup.log 2>&1
```

### Что делает `backup.sh`

- Дамп делает `pg_dump` внутри контейнера `db` и передаёт прямо в `gpg` (AES256): незашифрованной копии на диске нет.
- Новая копия читается обратно: расшифровывается, проходит `pg_restore --list` и читается целиком. Только после этого она получает имя `~/backups/assistant-ГГГГ-ММ-ДД.dump.gpg` (права `600`). Дата — по часам сервера.
- Повторный запуск в тот же день заменяет копию этого дня — тоже только проверенной.
- Затем удаляются свои копии старше 14 дней по дате в имени (копия, которой ровно 14 дней, остаётся), но только пока среди оставшихся есть копия хотя бы недельной давности. Если копий долго не было или часы сервера ушли вперёд, старые копии остаются, пока новые не накопятся за неделю; в журнале — `kept … copies`. При `BACKUP_KEEP_DAYS` меньше 7 учитывается только возраст. Другие файлы, папки и ссылки не трогаются.
- При любой ошибке — код не 0, строка `FAILED: …` в `~/backup.log`, старые копии не удаляются. Сообщений в Telegram об этом нет: заглядывайте в журнал (`tail ~/backup.log`).
- База без таблиц бота (пустая или не та) считается ошибкой, чтобы такие копии не вытеснили настоящие.

Настройки — переменные окружения, по умолчанию как выше: `BACKUP_DIR`, `BACKUP_PASS_FILE`, `BACKUP_KEEP_DAYS`, `ASSISTANT_DIR` (папка с `docker-compose.yml`, по умолчанию репозиторий скрипта, а для скрипта вне репозитория — `~/assistant`).

### Переход со своего `~/backup.sh`

Один раз, если на сервере ещё работает самодельный `~/backup.sh` из прежней версии этой инструкции: имена, папка, пароль и шифрование те же, старые копии подходят. Бот не останавливается, код в `~/assistant` не меняется.

```bash
[ -e ~/backup-old.sh ] || cp ~/backup.sh ~/backup-old.sh
```

```bash
cd ~/assistant && git fetch &&
git show origin/main:scripts/backup.sh > ~/backup.sh &&
git show origin/main:scripts/restore.sh > ~/restore.sh &&
chmod 700 ~/backup.sh ~/restore.sh &&
~/backup.sh &&
~/restore.sh --check ~/backups/assistant-$(date +%F).dump.gpg
```

Должны появиться две строки `ok`. Если нет, верните прежний скрипт: `cp ~/backup-old.sh ~/backup.sh`.

Проверьте `crontab -l`: в строке должно быть `$HOME/backup.sh`, как выше. Если там `$HOME/assistant/scripts/backup.sh`, исправьте в `crontab -e`. Когда в `~/backup.log` появится `ok` от запуска по cron, удалите прежний скрипт: `rm ~/backup-old.sh`. Отличие от него: удаляются только файлы `assistant-ГГГГ-ММ-ДД.dump.gpg`, а не все `*.dump.gpg`, и возраст считается по дате в имени.

### Копия вне сервера

Пока забирается вручную, с ПК:

```bash
rsync -av deploy@<IP сервера>:backups/ ~/assistant-backups/
```

### Восстановление

Проверить копию, ничего не меняя (делайте это хотя бы раз в месяц; бот может работать):

```bash
~/restore.sh --check ~/backups/assistant-ГГГГ-ММ-ДД.dump.gpg
```

Копия восстанавливается во временную базу, скрипт печатает версию схемы и число задач и проектов и удаляет временную базу.

Вернуть данные из копии, не меняя код (отменить обновление — [откат](#откат-обновления)):

```bash
cd ~/assistant && docker compose stop app &&
~/restore.sh --replace ~/backups/assistant-ГГГГ-ММ-ДД.dump.gpg
docker compose up -d
```

Копия сначала целиком восстанавливается в новую базу; только после этого базы меняются именами. При ошибке на любом шаге рабочие данные остаются как были. Прежние данные сохраняются в базе `assistant_before_<дата и время>`; скрипт печатает команду, которой её удалить, когда она не нужна.

Если сервер выключился или скрипт убит (`kill -9`) во время восстановления, может остаться временная база `restore_<время>_<номер>`. Боту она не мешает, только занимает место. Когда `restore.sh` не запущен, её можно удалить:

```bash
cd ~/assistant
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d postgres -l'      # список баз
docker compose exec db sh -c 'dropdb -U "$POSTGRES_USER" restore_<время>_<номер>'
```

### Новый сервер

Кроме копии базы нужны две вещи, которых в ней нет:

- `.env` со старого сервера. Если его нет, заполните заново; `POSTGRES_USER` должен быть прежним, иначе восстановление остановится с ошибкой «role … does not exist». `POSTGRES_PASSWORD` может быть новым.
- пароль копий из менеджера паролей. Новый пароль старую копию не откроет.

Порядок:

1. [Подготовка сервера](#1-подготовка-сервера), затем `git clone … ~/assistant` и `.env` из шага 2. `docker compose up` пока не выполнять.
2. Положите копию в `~/backups` (`mkdir -m 700 -p ~/backups`), например с ПК: `rsync -av <копия> deploy@<IP сервера>:backups/`.
3. Впишите сохранённый пароль (при вводе он не виден):

   ```bash
   read -rsp 'Пароль копий: ' P; (umask 077; printf '%s\n' "$P" > ~/.backup-pass); unset P
   ```

4. Если старый сервер жив, остановите на нём бота: два бота с одним токеном мешают друг другу. Восстановите базу. Без ключей скрипт пишет только в пустую:

   ```bash
   cd ~/assistant && docker compose up -d --wait db &&
   install -m 700 scripts/backup.sh scripts/restore.sh ~/ &&
   ~/restore.sh ~/backups/assistant-ГГГГ-ММ-ДД.dump.gpg &&
   docker compose up -d --build
   ```

5. Добавьте строку в `crontab -e` ([выше](#бэкапы-и-восстановление)).

Неверный пароль и повреждённый файл обнаруживаются до изменений, восстановление идёт одной транзакцией.

## Если секрет утёк

1. Токен бота — `/revoke` в BotFather, новый токен в `.env`, перезапуск.
2. Ключи Groq / Gemini / Notion — отозвать в консоли провайдера, выпустить новые.
3. Сменить `TELEGRAM_WEBHOOK_SECRET`.
4. `docker compose up -d` для применения.
