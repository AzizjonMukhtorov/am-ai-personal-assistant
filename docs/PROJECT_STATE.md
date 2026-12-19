# Состояние проекта

Актуальная память проекта. Обновляется в конце каждой рабочей сессии: что сделано, что в работе, что блокирует.

**Последнее обновление:** 2026-12-19

## Кратко

| | |
| --- | --- |
| Этап | MVP — M1 закрыт (11 / 11); M2 «ИИ» начат, 6 / 15 |
| Код | Каркас `app/`, инструменты, конфигурация, БД и миграции, Docker, пользователи и категории, JSON-логи, HTTP `/health` и webhook, белый список, тест границы слоя функций, схема задач, Unit of Work, `create_task`, `update_task`, `complete_task`, подтверждения, `delete_task`, `update_tasks`, `undo`, карточка задачи, обработка кнопок, ИИ-клиент с несколькими ключами, сборка приложения, реестр функций для ИИ, нормализация дат, контекст и промпт для ИИ (F-01 – F-23) |
| Документация | Создана (спецификация, архитектура, схема БД, API, решения, задачи) |
| Репозиторий | [github.com/AzizjonMukhtorov/am-ai-personal-assistant](https://github.com/AzizjonMukhtorov/am-ai-personal-assistant), ветка `main` |
| Развёртывание | Локально: `docker compose up -d --build`, бот в режиме polling |
| Следующий шаг | F-24 — см. [PLAN.md](PLAN.md) |

## Что сделано

- 2026-12-15 — Утверждена спецификация MVP.
- 2026-12-15 — Создан комплект документации в `docs/` и `AGENTS.md`.
- 2026-12-15 — Принято правило TDD (ADR-010).
- 2026-12-15 — Составлен план по функциям F-01 – F-57 ([PLAN.md](PLAN.md)).
- 2026-12-15 — Инициализирован git-репозиторий, добавлен `.gitignore` (исключает `.env`, бэкапы, голосовые).
- 2026-12-16 — Репозиторий подключён к GitHub, `main` запушен.
- 2026-12-16 — F-01: `pyproject.toml` (ruff, `mypy --strict`, pytest), пустые пакеты `app/`, pre-commit с ruff и detect-secrets. Смоук-тест проходит.
- 2026-12-16 — F-02: `app/config.py` (pydantic-settings, секреты в `SecretStr`, Notion необязателен), `.env.example`.
- 2026-12-16 — F-03: `app/db/session.py` (async SQLAlchemy), Alembic с пустой базовой миграцией `0001`, `Dockerfile`, `docker-compose.yml` (порт PostgreSQL наружу не открыт). Тесты БД поднимают PostgreSQL через testcontainers.
- 2026-12-16 — F-04: таблицы `users`, `user_settings`, `categories` (миграция `0002`, 10 системных категорий), сервис `get_or_create_user` и `list_categories`. Недельный отчёт по умолчанию — воскресенье 19:00 (меняется в настройках).
- 2026-12-16 — Принята архитектура слоя сервисов: Unit of Work, репозитории с `user_id`, модули по предметным областям ([ADR-011](DECISIONS.md#adr-011-слой-сервисов--unit-of-work-репозитории-с-user_id-модули-по-предметным-областям)). В план добавлена F-10 «Unit of Work», функции начиная с прежней F-10 сдвинуты на один номер (всего 58).
- 2026-12-16 — F-05: `app/log.py` — JSON-логи (по строке на запись) с полями `user_id`, `action`, `duration_ms`; все секреты из настроек заменяются на `***`, в том числе в тексте исключений.
- 2026-12-16 — F-06: `app/web.py` — `GET /health` (503 при недоступной БД, без данных пользователя) и `POST /telegram/webhook` (секретный заголовок, сравнение за постоянное время, 403 без обработки). Подключение к aiogram — в F-07.
- 2026-12-16 — Хук pre-commit не был установлен с F-01; установлен. Фальшивые тестовые секреты занесены в `.secrets.baseline`.
- 2026-12-16 — С согласия владельца `tests/test_web.py` отформатирован ruff (одна строка, логика теста не менялась). Все проверки, включая `ruff format --check .`, проходят.
- 2026-12-17 — F-07: `app/bot/dispatcher.py` и `middlewares.py` — чужим ответ «Бот закрыт.» без обращения к БД, апдейты без отправителя игнорируются, владельцу в хендлер передаётся `user` из БД.
- 2026-12-17 — Полное ревью кода F-01 – F-07. Исправлено: пустой `TELEGRAM_WEBHOOK_SECRET` открывал вебхук для всех. Секреты проверяются при старте (тесты — `tests/test_secret_validation.py`). Остальные находки — в «Открытых вопросах».
- 2026-12-17 — Владелец оставил минимальную длину секрета вебхука 16 символов (рекомендуемый `openssl rand -hex 32` даёт 64).
- 2026-12-17 — F-08: архитектурный тест `tests/test_layer_boundary.py`. Проверяет импорты в `app/services` по AST (включая вложенные в функции) и в чистом интерпретаторе — что импорт сервисов не подтягивает `aiogram`, `fastapi`, `starlette`, `app.bot`, `app.web`. Код уже соответствовал правилу, поэтому отдельного `feat`-коммита нет. Этап M0 закрыт.

- 2026-12-17 — F-09: миграция `0003` и модели схемы задач (`tasks`, `projects`, `task_projects`, `reminders`, `action_log`, `pending_actions`, `notion_outbox`). Перечисления — нативные enum PostgreSQL и `StrEnum` в `app/db/models.py`. `user_id` во всех новых таблицах — FK на `users` с `ON DELETE CASCADE`. В базе есть CHECK «встреча только с точным временем» и генерируемый `search_vector` на русской морфологии. Тесты — `tests/test_task_schema.py`. Ручная сверка autogenerate: модели и миграции совпадают.

- 2026-12-17 — Ревью F-09, миграция `0004`: CHECK «нет времени без даты» и «встреча только с датой и временем»; составные внешние ключи `(id, user_id)` для `task_projects`, `reminders`, `recurrence_parent_id` — связь с записью чужого пользователя отклоняет база ([ADR-012](DECISIONS.md#adr-012-связи-между-записями-только-в-пределах-одного-пользователя)). В `task_projects` добавлен `user_id`, триггер заполняет его из задачи. Тесты — `tests/test_task_integrity.py`.

- 2026-12-17 — F-10: `app/services/uow.py`, `clock.py`, `results.py`, `errors.py`, репозитории `services/tasks/repository.py` и `services/projects/repository.py`. `UnitOfWork(session_factory, user_id, origin=..., clock=...)` — асинхронный контекстный менеджер; при выходе всё незафиксированное откатывается. `uow.record(action, entity, before=...)` делает flush, пишет `action_log` (снимок «после» без `search_vector`) и `notion_outbox` с временем из `clock`, возвращает ID записи журнала. Репозиторий отказывает в `add` записи с чужим `user_id`. Тесты — `tests/test_uow.py`.

- 2026-12-17 — F-11: `create_task(uow, CreateTaskData)` в `app/services/tasks/service.py`, схема входа — `tasks/schemas.py`. Вход — ID и aware-даты (разбор имён и строк — M2). Форма проверяется схемой (`extra="forbid"`, встреча только с датой и временем, naive-дата отклоняется), контекст — сервисом (`InvalidInput`: дата вне окна «год назад — 5 лет вперёд», чужая или несуществующая категория/проект, нет категории ни в аргументах, ни у проектов). Категория по умолчанию — первого проекта, у которого она задана. Новое: `uow.categories` (`services/categories/repository.py`), `TaskRepository.link_projects`, константы `DUE_MAX_PAST_DAYS`/`DUE_MAX_FUTURE_DAYS` в `config.py`. Тесты — `tests/test_create_task.py`.

- 2026-12-17 — Ревью F-11 (отдельная сессия). Исправлено без изменения старых тестов (новые — `tests/test_create_task_review.py`): границы ID в схеме вместо `DataError` из базы, пустые необязательные строки → `None`, `created_at`/`updated_at` задачи из `uow.clock`, проекты одним запросом с сохранением порядка. Закреплены тестами: чужая категория по умолчанию у своего проекта, свой и чужой проект в одном вызове. Остальное ждёт решения владельца — см. «Открытые вопросы».

- 2026-12-17 — Владелец решил: проекты задачи — в снимке `action_log` (`project_ids`), `update_task` заменяет их целиком ([ADR-013](DECISIONS.md#adr-013-проекты-задачи-в-снимке-action_log)); `status = done` через `update_task` ставит `completed_at`, уход из `done` — очищает.

- 2026-12-17 — F-12: `update_task(uow, task_id, UpdateTaskData)`. Меняются только переданные поля (`model_fields_set`), `null` очищает необязательные, у обязательных запрещён схемой. Итог проверяется вместе с текущими значениями задачи (встреча только с датой и временем); очистка `due_at` сбрасывает `due_has_time`. Чужая, несуществующая, архивная задача и ID вне `BIGINT` → `NotFound`. `updated_at` — из `uow.clock`. Новое: `uow.snapshot()` (снимок с `project_ids`, им же пользуется `record`), `TaskRepository.get_active` (`SELECT … FOR UPDATE`), `project_ids`, `replace_projects`. Тесты — `tests/test_update_task.py`.

- 2026-12-17 — F-13: `complete_task(uow, task_id)` — `status = done`, `completed_at` и `updated_at` из `uow.clock`, запись в `action_log` и `notion_outbox`. Повторное выполнение ничего не меняет: `Result(ok=True)` «уже выполнена», без записи в журнал (`action_log_id=None`) и без новой отправки в Notion. Чужая, несуществующая, архивная задача и ID вне `BIGINT` → `NotFound`. Повторы по RRULE — F-38. Тесты — `tests/test_complete_task.py`.

- 2026-12-17 — F-14: `app/services/pending/` — `create_pending(uow, tool_name, arguments, summary=...)`, `confirm_pending(uow, pending_id)`, `reject_pending(uow, pending_id)`. Реестр исполнителей `EXECUTORS` / `register_tool(name, fn)`: `fn(uow, arguments) -> Result` (F-15 и F-16 регистрируют свои). TTL — `PENDING_TTL_MINUTES = 15` в `config.py`. Подтверждение выполняет действие в той же транзакции и ставит `resolved_at`; повторное — `Result(ok=True, "Действие уже выполнено")` без запуска; просроченное — `PendingExpired`; чужое, несуществующее или отклонённое — `NotFound`; сбой исполнителя оставляет запись неразрешённой. Отклонение удаляет строку (уже выполненную не трогает). `summary` в таблице не хранится — он нужен только при показе кнопки. Строка блокируется `FOR UPDATE`. Тесты — `tests/test_pending.py`. Схема БД не менялась.

- 2026-12-17 — F-15: `delete_task(uow, task_id) -> PendingAction` — только запрос подтверждения, задача не трогается; чужая, несуществующая или архивная задача → `NotFound`. Исполнитель `delete_task` регистрируется в `EXECUTORS` при импорте `app/services/tasks/service.py`: при подтверждении заново проверяет задачу, ставит `archived_at` и `updated_at` из `uow.clock`, пишет `action_log` и `notion_outbox`; задача, архивированная между запросом и подтверждением → `NotFound`. Разбор `{query}` вместо `{id}` — в M2. Тесты — `tests/test_delete_task.py`.

- 2026-12-17 — F-16: `update_tasks(uow, task_ids, UpdateTaskData) -> Result | PendingAction`. Дубли ID схлопываются. До `BULK_CONFIRM_THRESHOLD = 5` (в `config.py`) задач включительно — сразу, через `update_task` на каждую (по записи в `action_log`); больше — все задачи сначала проверяются (чужая/архивная → `NotFound`, ничего не создаётся), затем `PendingAction` с исполнителем `update_tasks` (аргументы `task_ids` + `changes`, при подтверждении проверяются заново; ошибка на любой задаче откатывает всё). Пустой список → `InvalidInput`. `Result.action_log_id` у массового результата `None`: у каждой задачи своя запись журнала, отмена пачки — вопрос к F-17. Тесты — `tests/test_bulk_update.py`. Схема БД не менялась.

- 2026-12-17 — F-17: `undo(uow, action_log_id) -> Result` (`app/services/undo/`). Запись журнала блокируется `FOR UPDATE`; повторная отмена — `Result(ok=True, "Действие уже отменено")` без изменений. Создание → задача архивируется; иначе из снимка `before` восстанавливаются все колонки (кроме `id`, `user_id`, `search_vector`) и `project_ids`; `updated_at` ставится из `uow.clock` (чтобы Notion увидел правку). Ставит `undone_at`, пишет `action_log` с действием `undo` (у результата `action_log_id=None` — отмены отмены нет) и `notion_outbox`. Отмена пачки `update_tasks` — по записи на задачу. Поддержаны только задачи; для других сущностей — `InvalidInput`. Отмена устаревшего действия просто возвращает снимок `before`, более поздние правки затираются. Владелец разрешил поправить подготовку данных в одном тесте. Схема БД не менялась.

- 2026-12-17 — F-18: `app/bot/render.py` и `keyboards.py`. `render_task_card(task, category=, timezone=, projects=())` — HTML-текст карточки: заголовок (задача/встреча), срок по-русски в часовом поясе пользователя («пятница, 18 декабря 2026, 15:00»; без времени — только дата; нет срока — «без срока»), категория, проекты, приоритет, статус (если не «к выполнению»); пользовательский текст экранируется — отправлять с `parse_mode=HTML`. `task_card_keyboard(task_id=, action_log_id=)` — «Отменить» (`undo:<action_log_id>`, только если есть что отменять) и «Изменить» (`edit:<task_id>`). Тесты — `tests/test_task_card.py`. Схема БД не менялась.

- 2026-12-17 — F-19: `app/bot/handlers/callbacks.py`. Кнопки `undo:`, `done:`, `confirm:`, `reject:` вызывают `undo`, `complete_task`, `confirm_pending`, `reject_pending` в одном `UnitOfWork` (`origin="telegram"`, `user.id` из middleware) и коммитят после успеха. `NotFound` / `PendingExpired` и неверные данные кнопки — ответ на callback без вызова сервиса; префиксы `edit:`, `pick:`, `move:` и прочие игнорируются (их делают F-36 и дальше); после успеха кнопки под сообщением убираются. Роутер создаётся `create_router()` (aiogram подключает роутер только к одному родителю) — приложение при сборке должно сделать `dispatcher.include_router(create_router())`; `session_factory` берётся из `workflow_data` диспетчера. С согласия владельца в закоммиченном тесте заменено `callbacks.router` на `callbacks.create_router()`. Тесты — `tests/test_callbacks.py`. Схема БД не менялась.
- 2026-12-17 — F-20: `app/ai/client.py` — `AIClient(groq_api_key=, gemini_api_key=, llm_model=, fallback_model=, http=httpx.AsyncClient, clock=)`, `await complete(messages, tools) -> AIReply(ok, provider, text, tool_calls[ToolCall(name, arguments)], error)`. Формат OpenAI-совместимый, одинаков для Groq и Gemini ([ADR-014](DECISIONS.md#adr-014-ии-клиент-httpx-к-openai-совместимым-эндпоинтам)). Fallback на ошибку, таймаут, не-200 и кривой ответ; обе модели недоступны — `ok=False`, без исключений; лимит 30/мин (скользящее окно, fallback не считается дважды). `httpx` — основная зависимость; модели по умолчанию в `config.py`: `llama-3.3-70b-versatile` и `gemini-2.5-flash`. Тесты — `tests/test_ai_client.py`. Клиент пока нигде не собирается (создание `httpx.AsyncClient` и `AIClient` из `Settings` — при сборке приложения / F-24).

- 2026-12-18 — F-20a (по просьбе владельца): `GROQ_API_KEY` и `GEMINI_API_KEY` принимают несколько ключей через запятую ([ADR-015](DECISIONS.md#adr-015-несколько-ключей-groq-и-gemini-с-переключением)). Ключ, отвергнутый провайдером (401/403/429), заменяется следующим ключом того же провайдера и остаётся текущим; таймаут и 5xx — сразу Gemini. `Settings.groq_api_keys` / `gemini_api_keys`, каждый ключ маскируется в логах отдельно. `AIClient` принимает строку с запятыми или список. Тесты — `tests/test_ai_key_rotation.py`.
- 2026-12-18 — Владелец: пока проект тестируется и запускается только локально (long polling, без домена); на вебхук перейдём, когда появится хостинг.
- 2026-12-18 — Владелец заполнил `.env` (по 3 ключа Groq и Gemini, Telegram, Notion; пароль локальной базы сгенерирован). Все ключи проверены живыми запросами. `llama-3.3-70b-versatile` у Groq больше нет — модель по умолчанию сменена на `qwen/qwen3.8-27b` (сравнение — в ADR-014). Создана интеграция Notion «AM AI Personal Assistant» с доступом к одноимённой странице (`NOTION_PARENT_PAGE_ID`).
- 2026-12-18 — F-20b: `app/main.py` собирает приложение ([ADR-016](DECISIONS.md#adr-016-сборка-приложения-polling-локально-и-webhook-на-сервере)). `--polling` — локально, `--webhook` — на сервере; в Compose контейнер `app` применяет миграции и запускает бота, режим — `BOT_MODE` в `.env`. Первый локальный запуск: миграции 0001–0004 применены, бот `@am_personal_ai_assistant_bot` опрашивает Telegram. На текстовые сообщения бот пока не отвечает — это F-24. Тесты — `tests/test_main.py`. Docker Hub снова доступен.
- 2026-12-18 — F-21: `app/services/tools.py` — реестр `TOOLS` (8 функций из API.md), `tool_definitions()`, `parse_call()` (форма; `UnknownTool`/`InvalidInput`, `user_id` от модели отбрасывается), `check_call(uow, call)` (своя активная задача по ID, известные категории). Новое: `CategoryRepository.names()`. Живая проверка: Groq (`qwen/qwen3.8-27b`) и Gemini принимают схемы, их вызовы проходят `parse_call`. Тесты — `tests/test_tools.py`.
- 2026-12-18 — Найдено при F-21: с F-20b падал `test_env_example_lists_every_setting` — в `.env.example` был `BOT_MODE`, которого нет в `Settings`. Убран из шаблона (переменную читает Compose), описан в SETUP.
- 2026-12-19 — Ревью F-21 (тесты — `tests/test_tools_review.py`): ошибка обрезает каждую часть пути и показывает не больше трёх ошибок; `null` в `update_task.changes` — только для `description`/`due`/`recurrence`, в `update_settings` — нигде (механизм `_null_clears` в `_Args`); `tool_definitions()` раскрывает `$ref`, убирает `title` и `null`-варианты, `const` → `enum`, у всех полей описания. Живая проверка на 5 фразах: Gemini — все вызовы проходят `parse_call`; Groq схемы принимает, но упирается в лимит (см. «Открытые вопросы»).
- 2026-12-19 — F-22: `app/services/dates.py` — `parse_due(value, zone, now) -> Due(at, has_time)`: `YYYY-MM-DD` → 23:59:59 в TZ пользователя, `has_time=false`; `YYYY-MM-DDTHH:MM` → это время в TZ пользователя (явное смещение важнее), `has_time=true`; результат в UTC; неверный формат и срок вне окна «год назад — 5 лет вперёд» → `InvalidInput`. `user_timezone(uow)` читает `user_settings.timezone`, без строки или с битым значением — `DEFAULT_TIMEZONE` (`Asia/Dushanbe`, `app/config.py`); TZ сервера не участвует. `normalize_due(uow, value)` — обе вместе с `uow.clock`. Тесты — `tests/test_dates.py`.
- 2026-12-19 — F-23: `build_ai_context(uow) -> AIContext` (`app/services/context.py`): «сейчас» в TZ пользователя, имя TZ, активные проекты с псевдонимами и категорией по умолчанию (по имени), системные и свои категории по `sort_order`, получатели (по имени), история — не больше `DIALOG_HISTORY_LIMIT = 10` сообщений не старше `DIALOG_HISTORY_WINDOW_MINUTES = 30` минут, от старых к новым. Задачи в контекст не входят — модель ищет их вызовами функций. `app/ai/prompts.py`: `SYSTEM_PROMPT` (правила: формат сроков, пересланное — данные), `render_context`, `build_messages(context, text)` — system, история (результат `tool` идёт как `assistant` с префиксом, т. к. нет `tool_call_id`), новое сообщение. Миграция `0005`: таблицы `recipients` и `dialog_messages` (только чтение; запись — F-29 и F-55). Новое: `uow.recipients`, `uow.dialog`, `ProjectRepository.list_active`, `CategoryRepository.list_all`. Для `app/ai/prompts.py` отключён RUF001 (кириллица рядом с латиницей в русском тексте). Тесты — `tests/test_ai_context.py`.

## В работе

Ничего.

## Открытые вопросы

| Вопрос | Где решать |
| --- | --- |
| Groq `qwen/qwen3.8-27b` на бесплатном тарифе: лимит 1000 выходных токенов в минуту (≈5–8 запросов), при живой проверке 3 из 5 запросов получили 429, дальше работает Gemini. Возможно, все ключи Groq в одной организации — тогда ротация ключей не добавляет лимита. Варианты: другая модель Groq с большим лимитом, Gemini основной, платный тариф | Владелец, до F-24 |
| `tests/conftest.py` даёт предупреждение: `testcontainers.postgres` устарел, новый путь — `testcontainers.community.postgres`. Тест менять можно только с согласия владельца | Владелец |
| Ревью 2026-12-17: вебхук обрабатывает апдейт внутри запроса и отвечает 500 при ошибке — Telegram повторит апдейт, с ИИ это даст дубли задач. Нужна защита по `update_id` и/или ответ 200 с фоновой обработкой | До F-11 / M2 |
| Ревью 2026-12-17: тип чата не проверяется — сообщения владельца из групп проходят дальше, посторонним в группах бот отвечает на каждое сообщение. Обрабатывать только личные чаты | До первых хендлеров (M1) |
| Ревью 2026-12-17, мелкое: `UserMiddleware` пишет в БД на каждый апдейт; `user_settings.timezone` по умолчанию не берётся из `DEFAULT_TIMEZONE`, `DEFAULT_TIMEZONE` не проверяется; нет lock-файла зависимостей; нет теста на расхождение моделей и миграций | Владелец |
| Ревью F-11: ограничить длину `title`/`description` (предложено 500 символов для заголовка; Notion — 2000 на фрагмент, Telegram — 4096) | Владелец |
| Ревью F-11: можно ли привязывать задачу к архивному проекту | Владелец |
| Ревью F-11: `CreateTaskData` принимает ID и aware-даты, а ИИ присылает имена и строки — нужна вторая схема для ИИ; уточнить формулировку ADR-011 о «едином источнике» | До F-21 |
| Ревью F-11: усилить закоммиченные тесты `tests/test_create_task.py` — точные границы окна дат, текст `Result.message`, полный снимок `action_log.after`, `outbox.next_attempt_at`. Нужно согласие владельца | Владелец |
| Проверить, что модели по умолчанию (ADR-014) доступны на бесплатных тарифах Groq и Gemini: на вопрос о моделях владелец ответил «Да», названия выбраны мной | Владелец, перед первым запуском |
| Библиотека разбора русских дат (свои правила + `dateparser`?) | При старте M2 |
| Caddy или Nginx для HTTPS | При старте M7 |
| Куда копировать зашифрованные бэкапы вне сервера | При старте M7 |
| Недельный отчёт по умолчанию поставлен на воскресенье 19:00, чтобы не совпадать с вечерним брифингом в 20:00. Подтвердить или поменять | Владелец, до M5 |
| Что бот предлагает при несовпадении схемы Notion | До M6 |

## Известные ограничения

- Тесты с БД изредка зависали на первом прогоне после простоя. Причина найдена (стек `faulthandler`, 2026-12-17): Docker Desktop после простоя на мгновение отвечает, что образа `postgres:16-alpine` нет; testcontainers начинает скачивать его из Docker Hub, а Docker Hub из Docker Desktop недоступен («no route to host»), и скачивание висит. Решено 2026-12-17: тесты идут на постоянной базе `db-test` (профиль `test` в `docker-compose.yml`, `TEST_DATABASE_URL`), Docker Hub в прогоне не участвует; полный прогон — 1,6 с. Настройка — в SETUP.md.

- Бесплатные модели: провайдеры могут использовать тексты для обучения (принято владельцем).
- Только русский язык.
- Один пользователь.

## Заметки для следующей сессии

- Дальше — [PLAN.md](PLAN.md), первая неотмеченная функция F-24. Сообщения для модели собирать так: `build_messages(await build_ai_context(uow), text)`; сохранение сообщений в `dialog_messages` — F-29. Строки `due` из вызовов ИИ переводить через `normalize_due(uow, value)` → `CreateTaskData(due_at=due.at, due_has_time=due.has_time)` (в F-24); `reminders` и `send_at` пока не разбираются. Роутер кнопок подключать через `create_router()`. Карточку рисовать так: `render_task_card(...)` + `task_card_keyboard(...)`, `parse_mode=HTML`; название категории и проектов хендлер берёт из БД, часовой пояс — из `user_settings`. Повторы по RRULE для `complete_task` — F-38. `updated_at` при изменениях ставить явно из `uow.clock` (иначе сработает `onupdate=func.now()` базы). Сценарии пишутся как `create_task(uow, data)` поверх `UnitOfWork`; новые методы репозиториев добавлять по мере надобности. Явные напоминания при создании задачи (`reminders` в API) пока не реализованы — решить, в какой функции (M4/M5). До первых хендлеров M1 решить вопрос о типе чата (см. «Открытые вопросы»).
- Все правила разработки — в [AGENTS.md](../AGENTS.md) и [CONVENTIONS.md](CONVENTIONS.md).
