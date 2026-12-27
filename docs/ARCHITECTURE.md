# Архитектура

Один Python-сервис в Docker на VPS. Три входа — Telegram-бот, планировщик и синхронизация Notion — обращаются к общему слою функций, который работает с PostgreSQL и ИИ.

## Схема компонентов

```mermaid
flowchart TB
    TG[Telegram<br/>webhook + секретный токен] <--> BOT
    NOTION[Notion API<br/>Задачи, Проекты, отчёты] <--> SYNC

    subgraph app [Контейнер app]
        BOT[Бот: aiogram + FastAPI<br/>белый список ID владельца]
        SCHED[Планировщик<br/>APScheduler, задания в БД]
        SYNC[Синхронизация Notion<br/>очередь + опрос]
        SVC[[Слой функций<br/>не знает о Telegram]]
        AI[AI-клиент<br/>Groq → Gemini fallback]
        BOT --> SVC
        SCHED --> SVC
        SYNC --> SVC
        SVC <--> AI
    end

    SVC <--> DB[(PostgreSQL<br/>источник правды)]
    AI <--> GROQ[Groq: Whisper + LLM]
    AI <-.-> GEMINI[Gemini]
    CADDY[Caddy / Nginx<br/>HTTPS :443] --> BOT
```

## Компоненты

| Компонент | Ответственность | Не делает |
| --- | --- | --- |
| **HTTP (FastAPI)** | Принимает webhook Telegram, проверяет `X-Telegram-Bot-Api-Secret-Token`, отдаёт `/health` | Бизнес-логику |
| **Бот (aiogram)** | Middleware белого списка, разбор апдейтов (текст, голос, пересылка, callback-кнопки), рендер карточек и клавиатур | Не обращается к БД напрямую |
| **Слой функций (`services`)** | Вся бизнес-логика: задачи, проекты, поиск, черновики, настройки, валидация аргументов, журнал действий | Не импортирует aiogram |
| **AI-клиент (`ai`)** | Распознавание голоса, function calling, fallback Groq → Gemini, лимит 30 запросов/мин | Не выполняет действия сам |
| **Планировщик (`scheduler`)** | Напоминания, брифинги, отчёты, отложенные сообщения; задания в PostgreSQL | — |
| **Синхронизация (`notion`)** | Очередь исходящих изменений (≈3 запроса/с), опрос входящих каждые 2–3 мин, проверка схемы | Не является источником правды |
| **PostgreSQL** | Хранение всех данных, полнотекстовый поиск (`russian`) | Не открыт наружу |

## Обработка входящего сообщения

```mermaid
sequenceDiagram
    participant U as Владелец
    participant T as Telegram
    participant B as Бот (aiogram)
    participant A as AI-клиент
    participant S as Слой функций
    participant D as PostgreSQL
    participant Q as Очередь Notion

    U->>T: текст / голос / пересылка
    T->>B: webhook (секретный токен)
    B->>B: middleware: ID в белом списке?
    alt голосовое
        B->>A: transcribe(audio)
        A-->>B: текст (файл удалён)
    end
    B->>S: build_context(user_id)
    S->>D: проекты, категории, получатели, история
    B->>A: parse(текст, контекст, tools)
    A-->>B: tool_calls[]
    loop для каждого вызова
        B->>S: execute(tool_call)
        S->>S: валидация аргументов
        S->>D: запись + action_log
        S->>Q: enqueue(изменение)
    end
    S-->>B: результаты
    B->>T: карточка + кнопки «Отменить / Изменить»
```

## Устройство слоя сервисов

Решение и альтернативы — [ADR-011](DECISIONS.md#adr-011-слой-сервисов--unit-of-work-репозитории-с-user_id-модули-по-предметным-областям).

```mermaid
flowchart LR
    IN[Точка входа<br/>бот / планировщик / MCP] -->|user_id| UOW[Unit of Work]
    IN -->|Pydantic-вход| SVC[create_task и др.]
    UOW --> SVC
    SVC --> REPO[Репозитории<br/>фильтр по user_id]
    SVC -->|uow.record| LOG[action_log + notion_outbox]
    REPO --> DB[(PostgreSQL)]
    LOG --> DB
    IN -->|uow.commit| DB
```

```python
# Точка входа — одинаково для бота, планировщика и MCP
async with uow_factory(user_id) as uow:
    result = await create_task(uow, CreateTaskInput.model_validate(args))
    await uow.commit()


# Сценарий — чистая логика, без Telegram и без commit
async def create_task(uow: UnitOfWork, data: CreateTaskInput) -> Result:
    task = Task(user_id=uow.user_id, title=data.title, due_at=data.due)
    uow.tasks.add(task)
    log_id = await uow.record("create_task", task, before=None)
    return Result(ok=True, message="Задача создана", entity_ids=[task.id], action_log_id=log_id)
```

Правила:

- **Подпапка на предметную область:** `schemas.py` — входы и выходы (Pydantic), `repository.py` — запросы к БД, `service.py` — функции сценариев.
- **`user_id` задаётся один раз** при создании UoW. Репозитории `uow.tasks`, `uow.projects` и другие фильтруют по нему сами; в сценариях фильтр не пишется.
- **Изменение + журнал + outbox — одна транзакция.** Любое изменение данных сопровождается `uow.record(...)`.
- **Коммитит только точка входа.** Сценарии не вызывают `commit()`; если точка входа его не вызвала, не сохраняется ничего.
- **Схемы входа — единый источник** для проверки аргументов, описаний функций для ИИ и инструментов MCP.
- **Время — только из `uow.clock`.**
- **Ошибки — типизированные исключения** из `errors.py`; текст для пользователя пишет бот.
- **Исключение:** `get_or_create_user` вызывается до появления `user_id`, принимает сессию и коммитит сам.

## Ключевые потоки

### Голос

Файл скачивается во временную папку → Groq Whisper large-v3 → файл удаляется → текст идёт тем же путём, что и обычное сообщение. Голосовые длиннее 5 минут отклоняются с просьбой разбить.

### Fallback ИИ

Запрос к Groq; при ошибке, таймауте или 429 — повтор в Gemini с тем же набором функций. Названия моделей — в конфиге (`LLM_MODEL`, `FALLBACK_MODEL`, `STT_MODEL`).

### Подтверждения

Действия, требующие нажатия (удаление, массовые > 5 задач, создание проекта), не выполняются сразу: сервис возвращает `PendingAction`, бот рисует кнопку с callback-данными `confirm:<action_id>`. Ожидающие действия хранятся в БД с TTL.

### Отмена

Каждое изменение пишется в `action_log` со снимком «до». Кнопка «Отменить» восстанавливает снимок и ставит синхронизацию в очередь.

### Синхронизация с Notion

- **Исходящая:** после каждого изменения — запись в `notion_outbox` в той же транзакции; воркер (задача `asyncio` в процессе бота) забирает её с лимитом ≈3 запроса/с, при недоступности Notion повторяет с экспоненциальной задержкой ([ADR-030](DECISIONS.md#adr-030-очередь-notion-отправляет-запись-как-она-есть-изменённые-поля-берёт-из-журнала)).
- **Входящая:** тот же воркер каждые 150 секунд запрашивает записи с `last_edited_time` новее `notion_last_sync_at` (с запасом в 5 минут) и применяет отличия через слой функций ([ADR-031](DECISIONS.md#adr-031-опрос-notion-сравнивает-страницу-с-записью-неотправленное-бот-не-уступает)).
- **Конфликт:** из двух изменений одного поля побеждает более позднее: время записи в `action_log` против `last_edited_time` страницы. Залежавшуюся правку бот отправляет, только перечитав страницу ([ADR-032](DECISIONS.md#adr-032-конфликты-и-удаление-позднее-изменение-и-корзина-notion)).
- **Удаление:** страница в корзине Notion — задача в архиве; задача удалена в боте — страница в корзине, «Отменить» возвращает её. Страница, возвращённая из корзины в Notion, возвращает задачу. Страницы больше 5 задач разом — сначала вопрос владельцу.
- **Проверка схемы (F-53):** перед каждым опросом (значит, и при старте), перед применением правок страницы и при первом отказе очереди; при расхождении синхронизация приостанавливается, бот один раз сообщает владельцу, что не так, и продолжает сам, когда поле вернули ([ADR-033](DECISIONS.md#adr-033-изменённые-поля-баз-notion-приостанавливают-синхронизацию)).

### Планировщик

APScheduler с `SQLAlchemyJobStore` в той же базе. Задания:

| Задание | Расписание |
| --- | --- |
| Напоминание о задаче | Раз в минуту по `reminders.remind_at` (по умолчанию за 30 мин), ADR-025 |
| Напоминание накануне дедлайна | Ежедневно в `evening_briefing_time` (по умолчанию 20:00), одно сообщение о задачах на завтра |
| Утренний брифинг | Ежедневно в `morning_briefing_time` (по умолчанию 08:00), если включён |
| Вечерний брифинг | Ежедневно в `evening_briefing_time` (по умолчанию 20:00), если включён |
| Недельный отчёт | Воскресенье вечером |
| Месячный отчёт | 1-е число, 09:00 |
| Отложенное сообщение | По времени из запроса |
| Опрос Notion | Каждые 2–3 минуты |
| Очистка истории диалога | Периодически (старше 30 минут) |

Все времена считаются в часовом поясе пользователя.

## Структура репозитория (предлагаемая)

```
.
├── AGENTS.md
├── README.md
├── docs/
├── app/
│   ├── main.py              # FastAPI + запуск бота и планировщика
│   ├── config.py            # pydantic-settings, чтение .env
│   ├── bot/
│   │   ├── middlewares.py   # белый список, логирование
│   │   ├── handlers/        # text, voice, forward, callbacks, settings
│   │   ├── keyboards.py
│   │   └── render.py        # карточки задач, списки, брифинги
│   ├── services/            # слой функций (без aiogram), см. «Устройство слоя сервисов»
│   │   ├── uow.py           # Unit of Work: транзакция, репозитории, журнал, outbox
│   │   ├── results.py       # Result, PendingAction, Ambiguous
│   │   ├── errors.py        # NotFound, InvalidInput, ConfirmationRequired
│   │   ├── clock.py         # «сейчас», подменяется в тестах
│   │   ├── tools.py         # реестр функций для function calling и MCP
│   │   ├── users.py         # get_or_create_user, list_categories (до появления user_id)
│   │   ├── tasks/           # schemas.py, repository.py, service.py
│   │   ├── projects/
│   │   ├── search/
│   │   ├── messages/        # черновики, получатели
│   │   ├── settings/
│   │   ├── reports/
│   │   └── undo/
│   ├── ai/
│   │   ├── client.py        # Groq + fallback Gemini
│   │   ├── stt.py           # Whisper
│   │   └── prompts.py
│   ├── scheduler/
│   ├── notion/
│   │   ├── mapping.py       # задача и проект <-> свойства Notion
│   │   ├── client.py        # запросы к API: версия, таймауты, повторы
│   │   ├── connect.py       # создание баз «Задачи» и «Проекты»
│   │   ├── pages.py         # страницы: создать, изменить, найти, прочитать связи
│   │   └── schema.py        # сравнение полей баз с нужными (F-53)
│   └── db/
│       ├── models.py
│       ├── session.py
│       └── migrations/      # Alembic
├── tests/
├── docker-compose.yml
├── Dockerfile
├── .env.example
└── pyproject.toml
```

## Расширение

- **MCP-сервер (этап 2):** тонкая обёртка над `services/tools.py`, без изменений бизнес-логики.
- **Веб-кабинет (SaaS):** эндпоинты FastAPI поверх того же слоя функций.
- **Мультипользовательность:** `user_id` уже есть во всех таблицах и запросах; добавляется регистрация и OAuth Notion.
