# Changelog

Все заметные изменения проекта. Формат — [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/), версии — [SemVer](https://semver.org/lang/ru/).

Разделы записи: `Added` (новое), `Changed` (изменено), `Fixed` (исправлено), `Removed` (удалено), `Security` (безопасность).

## [Unreleased]

### Added

- F-26: если задача называет несуществующий проект, бот сохраняет её без проекта и предлагает кнопки «Создать проект «X» / Выбрать из существующих / Без проекта». Проект создаётся только по кнопке.

### Security

- Пустой `TELEGRAM_WEBHOOK_SECRET` пропускал через вебхук любой запрос без заголовка. Теперь секрет вебхука проверяется при старте (16–256 символов `A-Za-z0-9_-`), обязательные секреты не могут быть пустыми, `create_app` отказывается работать с пустым секретом. Пустые переменные в `.env` считаются незаданными, ошибки конфигурации не показывают значения секретов.

### Fixed

- Ревью F-22: `DEFAULT_TIMEZONE` теперь задаёт часовой пояс новых пользователей (раньше переменная ни на что не влияла) и проверяется при старте; часовой пояс читается через `uow.settings`. `DATABASE.md` приведён к миграции `0005`.

- Ревью F-22/F-23: срок `20260306` или `2026-W10-5` больше не становится полуночью «со временем» — принимаются только `YYYY-MM-DD` и `YYYY-MM-DDTHH:MM`; для `reminders` и `send_at` есть `normalize_moment` (время обязательно, прошлое отклоняется); промпт перечисляет ближайшие 7 дней, чтобы «в пятницу» в пятницу означало следующую; имена проектов, категорий и получателей попадают в промпт одной строкой без управляющих символов, с ограничением длины и количества.

- Реестр функций (ревью F-21): текст ошибки больше не повторяет длинные имена лишних полей; `null` для полей, которые нельзя очистить (`title`, `status`, настройки), отклоняется до выполнения; схемы для модели без `$ref`/`$defs`, с описаниями полей.

- `BOT_MODE` убран из `.env.example`: его читает Docker Compose, а тест шаблона требует только поля `Settings` (тест падал с F-20b).

- Ревью F-11: слишком большие или неположительные ID категории и проектов отклоняются схемой, а не падают в базе с `DataError`; пустые `description`, `recurrence_rule`, `source_ref` сохраняются как `NULL`; `created_at`/`updated_at` новой задачи берутся из `uow.clock`; проекты загружаются одним запросом (`ProjectRepository.get_many`).
- Ревью F-09 (миграция `0004`): встреча или задача с `due_has_time = true` без `due_at` больше не сохраняется; задачу нельзя связать с проектом, напоминанием или предыдущим повтором другого пользователя — составные внешние ключи `(id, user_id)` ([ADR-012](DECISIONS.md#adr-012-связи-между-записями-только-в-пределах-одного-пользователя)).
- Тесты с БД зависали после простоя Docker Desktop: добавлена постоянная тестовая база `db-test` (профиль `test` в `docker-compose.yml`) для `TEST_DATABASE_URL`, без скачивания образов.
- Хук pre-commit не был установлен в репозиторий с F-01 — установлен; фальшивые тестовые секреты занесены в `.secrets.baseline`.

### Added

- F-25: задача без срока сохраняется сразу, и бот один раз спрашивает «к какому сроку?»; ответ записывается в эту задачу (вопрос передаётся модели в контексте), второй раз про ту же задачу бот не спрашивает. Если сообщение дало несколько задач без срока, вопроса нет. Миграция `0006`: `tasks.due_asked_at`.
- F-24: бот отвечает на текстовые сообщения — модель предлагает вызовы, `execute_calls` выполняет каждый в своём savepoint (плохой пропускается, владелец видит «Не получилось»), на каждую задачу — карточка с кнопками. `create_task` с категориями и проектами по имени, сроками в TZ пользователя; `update_task`, `complete_task`, `delete_task` (с подтверждением) по ID.

- F-23: контекст для ИИ — `build_ai_context` (дата с днём недели и время в TZ пользователя, TZ, активные проекты с псевдонимами, категории, получатели, последние 10 сообщений за 30 минут) и `app/ai/prompts.py` (системный промпт на русском, `build_messages`). Миграция `0005`: таблицы `recipients` и `dialog_messages`.

- Нормализация сроков от ИИ `app/services/dates.py`: дата без времени — конец дня (23:59:59) в часовом поясе пользователя, дата со временем — в UTC; часовой пояс берётся из настроек пользователя, не сервера; неверные и слишком далёкие даты отклоняются (F-22).

- Реестр функций для ИИ `app/services/tools.py`: схемы аргументов 8 функций из API.md, описания для модели, проверка формы и данных пользователя до выполнения; `user_id` от модели отбрасывается (F-21).

- Сборка приложения `app/main.py`: `python -m app.main --polling` для локального запуска, `--webhook` для сервера. В Docker Compose бот сначала применяет миграции; режим — `BOT_MODE` в `.env` (F-20b, ADR-016).

- Несколько ключей Groq и Gemini через запятую в `GROQ_API_KEY` / `GEMINI_API_KEY`: ключ, отвергнутый провайдером (401/403/429), заменяется следующим (F-20a, ADR-015).

- F-20: ИИ-клиент `app/ai/client.py` — `AIClient.complete(messages, tools) -> AIReply`: Groq, при ошибке, таймауте, 429 или кривом ответе — Gemini с теми же сообщениями и функциями; обе недоступны — `ok=False` с понятным текстом; лимит 30 запросов в минуту. `httpx` стал основной зависимостью, у `LLM_MODEL` и `FALLBACK_MODEL` появились значения по умолчанию ([ADR-014](DECISIONS.md#adr-014-ии-клиент-httpx-к-openai-совместимым-эндпоинтам)).
- F-19: обработчик кнопок `undo:<id>`, `done:<id>`, `confirm:<uuid>`, `reject:<uuid>` — `app/bot/handlers/callbacks.py` (`create_router()`). Один Unit of Work на нажатие, коммит после успеха; `NotFound` и `PendingExpired` превращаются в ответ на кнопку, неверные данные не доходят до сервиса, неизвестные префиксы игнорируются, после успеха кнопки убираются. `create_dispatcher` кладёт `session_factory` в `workflow_data`; в `pyproject.toml` добавлен `pythonpath = ["."]`.
- F-18: карточка задачи — `app/bot/render.py` (`render_task_card`, русские дата и день недели в часовом поясе пользователя, без времени для задач с датой без времени) и `app/bot/keyboards.py` (`task_card_keyboard`: «Отменить» `undo:<id>` и «Изменить» `edit:<id>`, callback-данные короче 64 байт).
- F-17: сервис `undo(uow, action_log_id)` в `app/services/undo/` — отмена создания архивирует задачу, отмена изменения, выполнения и удаления восстанавливает снимок `before` (поля и проекты), ставит `undone_at` и запись в `notion_outbox`. Повторная отмена ничего не делает, чужая или несуществующая запись — `NotFound`. Новое: `uow.action_log`, `ActionLogRepository`, `TaskRepository.get_for_update`.
- F-16: сервис `update_tasks(uow, task_ids, UpdateTaskData)` — одно изменение для нескольких задач: до 5 задач выполняется сразу, больше (`BULK_CONFIRM_THRESHOLD`) — возвращает `PendingAction`, исполнитель `update_tasks` применяет изменение ко всем в одной транзакции. Чужая или архивная задача отменяет всю пачку (`NotFound`).
- F-15: сервис `delete_task(uow, task_id)` — возвращает `PendingAction`, задачу не меняет; после подтверждения исполнитель `delete_task` мягко архивирует её (`archived_at`), пишет `action_log` и `notion_outbox`. Архивная задача не находится обычными операциями.
- F-14: сервис подтверждений `app/services/pending/` — `create_pending`, `confirm_pending`, `reject_pending`, реестр исполнителей `register_tool`. Действие выполняется один раз, просроченное (`PENDING_TTL_MINUTES = 15`) не выполняется (`PendingExpired`), отклонённое удаляется, чужое — `NotFound`. Новое: `uow.pending`, `PendingRepository`.
- F-13: сервис `complete_task(uow, task_id)` — ставит `done` и `completed_at`, пишет `action_log` и `notion_outbox`; повторный вызов ничего не меняет (без записи в журнал); чужая, несуществующая или архивная задача — `NotFound`.
- F-12: сервис `update_task(uow, task_id, UpdateTaskData)` — меняет только переданные поля, `null` очищает необязательные, `project_ids` заменяет связи; итог проверяется вместе с текущими значениями задачи; `status = done` ставит `completed_at` один раз, уход из `done` его очищает; чужая, несуществующая или архивная задача — `NotFound`. Новое: `uow.snapshot()`, `TaskRepository.get_active` (с блокировкой строки), `project_ids`, `replace_projects`.

### Changed

- Модель Groq по умолчанию — `qwen/qwen3.8-27b`: `llama-3.3-70b-versatile` у Groq больше нет (ADR-014).

- Снимки задачи в `action_log` (`before`/`after`) содержат `project_ids` — для отмены связей с проектами ([ADR-013](DECISIONS.md#adr-013-проекты-задачи-в-снимке-action_log)). Касается и `create_task`.

- F-11: сервис `create_task(uow, CreateTaskData)` (`app/services/tasks/service.py`, `schemas.py`) — задача или встреча с проектами; встреча без даты и времени и naive-даты отклоняются схемой, дата дальше года назад или пяти лет вперёд, чужие или несуществующие категории и проекты — `InvalidInput`; категория по умолчанию берётся из первого проекта, у которого она задана. Добавлены `uow.categories` (системные и свои категории) и `TaskRepository.link_projects`.
- F-10: слой сервисов — `UnitOfWork` (`app/services/uow.py`: одна транзакция на действие, репозитории `tasks`/`projects` с фильтром по `user_id`, `record()` пишет `action_log` и `notion_outbox` вместе с изменением), `clock.py` (`SystemClock`, `FixedClock`), `results.py` (`Result`, `PendingAction`, `Ambiguous`), `errors.py` (`NotFound`, `InvalidInput`, `ConfirmationRequired`).
- F-09: схема задач — миграция `0003` и модели `tasks`, `projects`, `task_projects`, `reminders`, `action_log`, `pending_actions`, `notion_outbox`; перечисления PostgreSQL, генерируемый `search_vector` (русский), проверка «встреча только со временем».
- F-08: архитектурный тест границы слоя функций (`tests/test_layer_boundary.py`) — `app/services` не импортирует `aiogram`, `fastapi`, `starlette`, `app.bot`, `app.web` ни напрямую, ни транзитивно.
- F-07: белый список владельца и загрузка пользователя из БД — middleware aiogram (`app/bot/middlewares.py`, `app/bot/dispatcher.py`).
- F-06: HTTP-эндпоинты `GET /health` и `POST /telegram/webhook` с проверкой секретного заголовка (`app/web.py`).
- F-05: структурированные JSON-логи (`app/log.py`) с маскировкой секретов, включая трассировки исключений.
- ADR-011: архитектура слоя сервисов (Unit of Work, репозитории с `user_id`, модули по предметным областям); раздел «Устройство слоя сервисов» в `ARCHITECTURE.md`; в `PLAN.md` — F-10 «Unit of Work и общие типы».
- F-04: пользователи, настройки по умолчанию и 10 системных категорий (миграция `0002`); `get_or_create_user`, `list_categories`.
- F-03: подключение к PostgreSQL (`app/db/session.py`), миграции Alembic, `Dockerfile` и `docker-compose.yml`; база доступна только внутри сети Docker.
- F-02: конфигурация из окружения (`app/config.py`) и шаблон `.env.example`; токены, ключи и `DATABASE_URL` скрыты в `SecretStr`.
- F-01: инструменты проекта — `pyproject.toml`, ruff, `mypy --strict`, pytest, pre-commit с проверкой секретов (detect-secrets), структура пакета `app/`.
- Комплект документации: `README.md`, `AGENTS.md`, `docs/SPECIFICATION.md`, `docs/PROJECT_STATE.md`, `docs/ARCHITECTURE.md`, `docs/DATABASE.md`, `docs/API.md`, `docs/DECISIONS.md`, `docs/TASKS.md`, `docs/CONVENTIONS.md`, `docs/SETUP.md`, `docs/CHANGELOG.md`.
- Правило разработки через тесты: сначала тесты (коммит и push), тесты не меняются, фича принята при прохождении всех тестов, каждая функция коммитится и пушится — `AGENTS.md`, `docs/CONVENTIONS.md`, ADR-010.
- `docs/PLAN.md` — план MVP по отдельным функциям (F-01 – F-57) с тестами и критериями приёмки.
