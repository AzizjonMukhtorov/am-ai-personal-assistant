# База данных

PostgreSQL. Все таблицы содержат `user_id` (кроме `users` и справочника `categories`, где он допускает `NULL` для системных записей). Время хранится как `timestamptz` в UTC. Схема управляется миграциями Alembic.

> Статус: таблицы `users`, `user_settings`, `categories` (миграция `0002`) и схема задач (`0003`: `tasks`, `projects`, `task_projects`, `reminders`, `action_log`, `pending_actions`, `notion_outbox`; `0004`: проверки сроков и связи в пределах одного пользователя), `recipients` и `dialog_messages` (`0005`), `tasks.due_asked_at` (`0006`), `tasks.due_question_closed_at` (`0007`), `dialog_messages.forwarded` (`0008`) созданы. `scheduled_events` — проект. После изменения схемы этот файл обновляется.
> `scheduled_events` и тип `event_kind` — миграция `0009` (F-57).
>
> Во всех таблицах схемы задач `user_id` — `bigint NOT NULL FK → users ON DELETE CASCADE`. Перечисления — нативные типы PostgreSQL, в коде — `StrEnum` в `app/db/models.py`.

## ER-диаграмма

```mermaid
erDiagram
    users ||--|| user_settings : has
    users ||--o{ prayer_places : owns
    users ||--o{ prayer_jamaat : sets
    users ||--o{ prayer_corrections : sets
    users ||--o{ prayer_pauses : sets
    users ||--o{ prayer_marks : marks
    users ||--o{ prayer_reminders : gets
    users ||--o{ tasks : owns
    users ||--o{ projects : owns
    users ||--o{ recipients : owns
    users ||--o{ scheduled_events : owns
    users ||--o{ dialog_messages : owns
    users ||--o{ chat_messages : sees
    users ||--o{ action_log : owns
    users ||--o{ pending_actions : owns
    users ||--o{ notion_outbox : owns
    categories ||--o{ tasks : classifies
    categories ||--o{ projects : "default for"
    tasks ||--o{ task_projects : ""
    projects ||--o{ task_projects : ""
    tasks ||--o{ reminders : has
    tasks ||--o| tasks : "recurs from"
```

## Перечисления

| Тип | Значения | В интерфейсе |
| --- | --- | --- |
| `task_status` | `todo`, `in_progress`, `done`, `cancelled` | К выполнению, В работе, Выполнено, Отменено |
| `task_priority` | `high`, `medium`, `low` | Высокий, Средний, Низкий |
| `task_kind` | `task`, `meeting` | Задача, Встреча |
| `task_source` | `text`, `voice`, `forwarded` | Текст, Голос, Пересланное |
| `project_status` | `active`, `archived` | Активен, В архиве |
| `recipient_kind` | `person`, `group` | Человек, Группа |
| `event_kind` | `reminder`, `briefing_morning`, `briefing_evening`, `report_weekly`, `report_monthly`, `delayed_message` | — |

## Таблицы

### users

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `telegram_id` | `bigint` UNIQUE NOT NULL | Белый список в MVP — только владелец |
| `created_at` | `timestamptz` NOT NULL default `now()` | |

### user_settings

| Колонка | Тип | По умолчанию |
| --- | --- | --- |
| `user_id` | `bigint` PK FK → users | |
| `timezone` | `text` | `Asia/Dushanbe` |
| `storage_language` | `text` | `ru` |
| `morning_briefing_enabled` | `boolean` | `true` |
| `morning_briefing_time` | `time` | `08:00` |
| `evening_briefing_enabled` | `boolean` | `true` |
| `evening_briefing_time` | `time` | `20:00` |
| `weekly_report_enabled` | `boolean` | `true` |
| `weekly_report_weekday` | `smallint` | `7` (ISO, воскресенье) |
| `weekly_report_time` | `time` | `19:00` |
| `monthly_report_enabled` | `boolean` | `true` |
| `monthly_report_day` | `smallint` | `1` (от 1 до 28) |
| `monthly_report_time` | `time` | `09:00` |
| `default_reminder_minutes` | `int` | `30` |
| `notion_enabled` | `boolean` | `false` |
| `notion_tasks_db_id` | `text` | |
| `notion_projects_db_id` | `text` | |
| `notion_reports_page_id` | `text` | |
| `notion_last_sync_at` | `timestamptz` | |
| `prayer_enabled` | `boolean` | `false` |
| `prayer_enabled_at` | `timestamptz` | когда включили в последний раз |
| `prayer_counted_from` | `date` NULL | первый день счёта: день после идущего в момент включения (F-63); пуст у включивших раньше до первого изменения настроек намаза или отметки |
| `prayer_place` | `text` | `dushanbe`; ключ из `PLACES` или `geo<id>` из `prayer_places` |
| `prayer_muted` | `text[]` | `{}` — намазы без напоминаний |

`notion_enabled` и ID баз ставит `connect_notion` (F-49): ID — это базы, а не её источника данных ([ADR-028](DECISIONS.md#adr-028-подключение-notion-по-кнопке-без-вторых-баз)).

`notion_reports_page_id` — страница «Отчёты», ставит воркер при первом отчёте (F-54).

`notion_last_sync_at` ставит опрос (F-51) — время начала последнего опроса, обработавшего все страницы.

Меняет `update_settings` (F-47). `evening_briefing_time` раньше 05:00 сервис не принимает; ограничения в самой базе нет.

### categories

Засеваются миграцией `0002` как системные (`user_id = NULL`): Teaching, Team Management, Development, Education Projects, Startup & Business, Family, Finance, Health & Fitness, Self-development, Personal.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `serial` PK | |
| `user_id` | `bigint` NULL | `NULL` = системная категория MVP. Внешнего ключа пока нет, чтобы удаление пользователей не задевало системные категории; появится вместе со своими категориями (SaaS) |
| `name` | `text` NOT NULL | Английское название |
| `description` | `text` | Русское описание, передаётся модели |
| `sort_order` | `int` | |

### projects

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL FK | |
| `name` | `text` NOT NULL | |
| `aliases` | `text[]` default `'{}'` | «Софтклаб» для «SoftClub Online» |
| `default_category_id` | `int` FK → categories | |
| `status` | `project_status` default `active` | |
| `description` | `text` | |
| `notion_page_id` | `text` | |
| `created_at`, `updated_at` | `timestamptz` | |

Уникальность: `(user_id, lower(name))` — индекс `uq_projects_user_lower_name`; `(id, user_id)` — цель составных внешних ключей.

### tasks

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL FK | |
| `title` | `text` NOT NULL | |
| `description` | `text` | Исходный текст или расшифровка |
| `status` | `task_status` default `todo` | |
| `priority` | `task_priority` default `medium` | |
| `kind` | `task_kind` default `task` | `meeting` требует `due_at` и `due_has_time = true` (CHECK `meeting_has_time`) |
| `due_at` | `timestamptz` | Для даты без времени — конец дня (23:59:59) в TZ пользователя; при смене TZ пересчитывается, дата остаётся прежней ([ADR-029](DECISIONS.md#adr-029-смена-пояса-сохраняет-дату-задач-без-времени)) |
| `due_has_time` | `boolean` default `false` | Отличает «до конца дня» от точного времени; `true` только при заданном `due_at` (CHECK `due_time_needs_date`) |
| `due_asked_at` | `timestamptz` | Когда бот спросил «к какому сроку?» (F-25); задано — больше не спрашивать. Миграция `0006` |
| `due_question_closed_at` | `timestamptz` | Когда следующее сообщение закрыло этот вопрос, с ответом или без ([ADR-020](DECISIONS.md#adr-020-вопрос-о-сроке-открыт-только-для-следующего-сообщения)). «Отменить» его не восстанавливает. Миграция `0007` |
| `category_id` | `int` NOT NULL FK → categories | Ровно одна |
| `recurrence_rule` | `text` | RRULE (RFC 5545): `FREQ=DAILY`, `FREQ=WEEKLY;BYDAY=MO,WE`, `FREQ=MONTHLY;BYMONTHDAY=15` |
| `recurrence_parent_id` | `bigint`, FK `(recurrence_parent_id, user_id)` → tasks `(id, user_id)` ON DELETE SET NULL (`recurrence_parent_id`) | Предыдущий экземпляр повтора того же пользователя |
| `source` | `task_source` default `text` | |
| `source_ref` | `text` | Ссылка/описание источника пересылки |
| `created_at` | `timestamptz` default `now()` | |
| `completed_at` | `timestamptz` | |
| `updated_at` | `timestamptz` NOT NULL default `now()` | Для разрешения конфликтов с Notion |
| `archived_at` | `timestamptz` | Мягкое удаление |
| `notion_page_id` | `text` | |
| `search_vector` | `tsvector` GENERATED | `to_tsvector('russian', title || ' ' || coalesce(description,''))` |

Индексы:

- `UNIQUE (id, user_id)` — цель составных внешних ключей ([ADR-012](DECISIONS.md#adr-012-связи-между-записями-только-в-пределах-одного-пользователя))
- `GIN (search_vector)`
- `(user_id, status, due_at) WHERE archived_at IS NULL`
- `(user_id, updated_at)` — для синхронизации
- `UNIQUE (notion_page_id) WHERE notion_page_id IS NOT NULL`

«Просрочено» вычисляется: `due_at < now() AND status NOT IN ('done','cancelled') AND archived_at IS NULL`.

### task_projects

| Колонка | Тип |
| --- | --- |
| `task_id` | `bigint`, FK `(task_id, user_id)` → tasks `(id, user_id)` ON DELETE CASCADE |
| `project_id` | `bigint`, FK `(project_id, user_id)` → projects `(id, user_id)` ON DELETE CASCADE |
| `user_id` | `bigint` NOT NULL; если не передан, заполняется триггером `task_projects_fill_user_id` из задачи |

PK: `(task_id, project_id)`. Составные ключи не дают связать задачу с проектом другого пользователя.

### reminders

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `task_id` | `bigint` NOT NULL, FK `(task_id, user_id)` → tasks `(id, user_id)` ON DELETE CASCADE | Пользователь напоминания совпадает с пользователем задачи |
| `remind_at` | `timestamptz` NOT NULL | |
| `is_explicit` | `boolean` default `false` | `true` — пользователь сказал «напомни…», перекрывает правила |
| `sent_at` | `timestamptz` | Последняя отправка. При переносе задачи не стирается: `sent_at < remind_at` — напоминание снова ждёт отправки |

Индекс: `(remind_at) WHERE sent_at IS NULL`.

### recipients

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `name` | `text` NOT NULL | |
| `aliases` | `text[]` NOT NULL default `'{}'` | «жена», «команда SoftClub» |
| `kind` | `recipient_kind` NOT NULL default `person` | |
| `username` | `text` | Без `@` |
| `link` | `text` | Ссылка на чат, если есть |

Хранятся только эти поля — никаких сообщений и контактов из чатов.

Уникальность имени, псевдонима и `username` у одного пользователя проверяет сервис под `pg_advisory_xact_lock` (ADR-035), ограничения в базе нет. Удаления нет.

### prayer_times

Миграция `0010`. Официальная таблица времён намаза по Душанбе (F-60, [ADR-044](DECISIONS.md#adr-044-таблица-намазов--общие-строки-по-дням-загрузка-отдельной-фоновой-задачей)). Общая для всех: `user_id` всегда `NULL`.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `day` | `date` PK | Дата в Душанбе |
| `user_id` | `bigint` NULL | `NULL` — общие данные |
| `fajr`, `sunrise`, `zuhr`, `asr` | `time` NOT NULL | Местное время |
| `makruh`, `sunset` | `time` NOT NULL | Начало и конец нежелательного времени перед закатом |
| `maghrib`, `maghrib_end`, `isha` | `time` NOT NULL | Местное время |
| `loaded_at` | `timestamptz` NOT NULL default `now()` | Когда взято с сайта |

Месяц записывается целиком или не записывается.

### prayer_places, prayer_jamaat, prayer_corrections, prayer_pauses

Миграция `0011` (F-62, [ADR-046](DECISIONS.md#adr-046-настройки-намаза--кнопки-под-settings-пояс-точки-и-пауза-днями)). У всех `user_id` FK → users, `ON DELETE CASCADE`.

| Таблица | Колонки | Примечание |
| --- | --- | --- |
| `prayer_places` | `id` PK, `latitude`, `longitude` (`double precision`), `timezone` `text` NULL, `created_at` | Точки из геолокации. Координаты есть только здесь. `timezone` — выбранный владельцем, `NULL` — берётся его пояс |
| `prayer_jamaat` | PK (`user_id`, `place`, `prayer`); `offset_minutes` `int` NULL, `at_time` `time` NULL | `prayer`: `fajr`, `zuhr`, `juma`, `asr`, `maghrib`, `isha`. Зухр и Джума — `at_time` (часы места; у точки без пояса — часы владельца, при смене пояса пересчитывается), остальные — отступ; не оба сразу. Оба `NULL` — джамаат убран. Начальные значения Душанбе — в коде (`PRAYER_DEFAULT_JAMAAT`), строка их заменяет |
| `prayer_corrections` | PK (`user_id`, `place`, `prayer`); `minutes` `int` | Поправка начала намаза, −30…30 |
| `prayer_pauses` | `id` PK, `from_day`, `to_day` `date` | Дни паузы, `from_day <= to_day`; прошедшие остаются для счёта |

### prayer_marks

Миграция `0012` (F-63, [ADR-048](DECISIONS.md#adr-048-отметки-намаза--только-сами-отметки-и-первый-день-счёта)). Прочитанные намазы; счёт и серия вычисляются из них.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `user_id` | `bigint` NOT NULL | FK → users, `ON DELETE CASCADE` |
| `day` | `date` NOT NULL | День намазов: дата его Фаджра в месте владельца |
| `prayer` | `text` NOT NULL | `fajr`, `zuhr` (в пятницу — Джума), `asr`, `maghrib`, `isha` (CHECK `prayer_marks_prayer`) |
| `status` | `text` NOT NULL | `on_time`, `qaza` (CHECK `prayer_marks_status`) |
| `marked_at` | `timestamptz` NOT NULL | Когда отмечен |

PK (`user_id`, `day`, `prayer`).

### prayer_reminders

Миграция `0013` (F-64, [ADR-049](DECISIONS.md#adr-049-первое-напоминание--проверка-раз-в-минуту-и-запас-для-предварительного-времени)), `second_sent_at` — `0014` (F-65, [ADR-050](DECISIONS.md#adr-050-второе-напоминание--одно-сообщение-когда-пора-обоим)). Отправленные напоминания: первое и второе о намазе дня не повторяются.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `user_id` | `bigint` NOT NULL | FK → users, `ON DELETE CASCADE` |
| `day` | `date` NOT NULL | День намазов, как в `prayer_marks` |
| `prayer` | `text` NOT NULL | `fajr`, `zuhr` (в пятницу — Джума), `asr`, `maghrib`, `isha` (CHECK `prayer_reminders_prayer`) |
| `sent_at` | `timestamptz` NOT NULL | Когда отправлено первое |
| `message_id` | `bigint` NULL | Сообщение первого напоминания: второе убирает у него кнопки |
| `second_sent_at` | `timestamptz` NULL | Когда отправлено второе; равно `sent_at`, если одно сообщение заменило оба |

PK (`user_id`, `day`, `prayer`).

### scheduled_events

Миграция `0009`. Пока используется только для отложенных сообщений (F-57, [ADR-037](DECISIONS.md#adr-037-отложенное-сообщение--строка-scheduled_events-и-одно-ежеминутное-задание)); напоминания живут в `reminders`, брифинги и отчёты — в заданиях APScheduler.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `kind` | `event_kind` NOT NULL | Сейчас только `delayed_message` |
| `run_at` | `timestamptz` NOT NULL | Когда прислать владельцу |
| `payload` | `jsonb` NOT NULL | `{text, recipient_id, name, verbatim, reworded}`; `recipient_id` — `null`, пока не выбран; `text` удаляется после отправки или отмены. После первой попытки добавляются `tries` (число попыток), `try_at` (раньше этого времени не повторять) и `sent` (сколько частей ушло) |
| `status` | `text` NOT NULL default `scheduled` | `scheduled`, `done`, `cancelled` (CHECK `scheduled_events_status`) |

Индекс: `(run_at)` где `status = 'scheduled'`.

Сами задания APScheduler хранятся в его таблице `apscheduler_jobs`.

### dialog_messages

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `role` | `text` NOT NULL | `user` / `assistant` / `tool` (CHECK `dialog_messages_role`) |
| `content` | `text` NOT NULL | |
| `forwarded` | `boolean` NOT NULL default `false` | Пересланный текст: модель получает его как данные (миграция `0008`) |
| `created_at` | `timestamptz` NOT NULL default `now()` | |

Индекс: `(user_id, created_at)`. В контекст модели попадают не больше 10 последних сообщений за 30 минут (`DIALOG_HISTORY_LIMIT`, `DIALOG_HISTORY_WINDOW_MINUTES`). Пишет `remember_turn` (F-29); при каждой записи сообщения пользователя старше окна и сверх последних 10 удаляются, так что в таблице у пользователя не больше 10 строк.

### chat_messages

Миграция `0015` (F-38e, [ADR-053](DECISIONS.md#adr-053-чистый-чат--новое-сообщение-занимает-место-предыдущих)). Сообщения, которые сейчас в чате с ботом, в том числе от владельца: по ним бот удаляет устаревшие. Текста здесь нет. Строка удаляется вместе с сообщением.

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `user_id` | `bigint` NOT NULL | FK → users, `ON DELETE CASCADE` |
| `message_id` | `bigint` NOT NULL | ID сообщения в Telegram |
| `kind` | `text` NOT NULL | `shown` — уйдёт со следующим, `waiting` — ждёт нажатия, `menu` — держит кнопки внизу чата (CHECK `chat_messages_kind`) |
| `turn` | `text` NOT NULL | Общий у ответов на одно сообщение и у сообщений заданий, пришедших почти одновременно |
| `subject` | `text` NULL | О чём ждущее сообщение: `task:<id>`, `deadlines:<id>,<id>…`, `prayer:<день>:<намаз>`, `draft:<hex>`, `plan:<event_id>`, `whom:<pending_id>`, `send:<event_id>`, `question:<pending_id>`; общий у частей |
| `sent_at` | `timestamptz` NOT NULL | Старше 48 часов Telegram не удаляет: такие `shown` просто забываются |

PK (`user_id`, `message_id`).

### action_log

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `action` | `text` | `create_task`, `update_task`, … |
| `entity_type` | `text` | `task`, `project`, `settings`, … |
| `entity_id` | `bigint` | |
| `before` | `jsonb` | Снимок для отмены. Снимок задачи — все колонки, кроме `search_vector`, плюс `project_ids` (по возрастанию) |
| `after` | `jsonb` | У правки из Notion — ещё `from_notion`: колонки, значения которых взяты со страницы и обратно не отправляются (F-51). У удаления (F-52, [ADR-032](DECISIONS.md#adr-032-конфликты-и-удаление-позднее-изменение-и-корзина-notion)): `trashed` — Notion подтвердил, что страница в корзине; `unsent` — какие поля не успели уйти в Notion и в каких записях журнала они менялись (есть и у записи о возврате задачи). У `create_recipient` — `forwarded: true`, если получателя добавила пересылка (F-55) |
| `origin` | `text` | `telegram`, `notion`, `scheduler` |
| `undone_at` | `timestamptz` | |
| `created_at` | `timestamptz` | |

Индекс: `(user_id, created_at)`.

### pending_actions

Действия, ожидающие подтверждения кнопкой (удаление, массовые изменения > 5 задач, создание проекта) или выбора задачи (`pick_task`: `{tool, arguments, candidates}` — вызов ИИ, текстовая ссылка которого подошла к нескольким задачам) или получателя черновика (`pick_recipient`: `{text, verbatim, later, past, reworded, candidates}`, F-56; `text` удаляется после выбора или истечения срока; для отложенного (F-57) — `{event, candidates}`, срок — не раньше времени сообщения). Строка `notion_read_all_pages` — не вопрос, а отметка: все страницы Notion перечитаны, новые среди них стали задачами и проектами; создание проекта из страницы её удаляет, чтобы связи задач с ним прочитались ([ADR-031](DECISIONS.md#adr-031-опрос-notion-сравнивает-страницу-с-записью-неотправленное-бот-не-уступает)); удалить её — опрос перечитает всё ещё раз. `archive_trashed` — вопрос о задачах, чьи страницы в корзине Notion ([ADR-032](DECISIONS.md#adr-032-конфликты-и-удаление-позднее-изменение-и-корзина-notion)): `{database, pages: {задача: страница}, asked, declined, done}`; после отказа строка остаётся, чтобы не спрашивать снова. Строки `notion_report` — не вопросы: отчёты для Notion (F-54, [ADR-034](DECISIONS.md#adr-034-отчёты-в-notion-задание-записывает-воркер-создаёт-страницу)), одна на период: `{kind, first_day, last_day, attempts, report, conclusion}`; `expires_at` — когда пробовать, `resolved_at` — когда страница создана, тогда вместо содержимого остаётся `page_id`. Строка `notion_schema` — тоже не вопрос: что нашла последняя проверка полей баз Notion (по ID базы: ID правильных полей, какому полю принадлежал каждый ID, расхождения, поля другого типа) и о каких нынешних расхождениях уже сказано владельцу (F-53, [ADR-033](DECISIONS.md#adr-033-изменённые-поля-баз-notion-приостанавливают-синхронизацию)). Строки `notion_sent` — что отправлено после последней проверки полей: `{database, entity, id, fields}`, без значений; следующая проверка их удаляет (F-54). Строки `recipient_name_taken` — тоже не вопросы: какая подсказка о занятом имени уже дана, `{recipient, username}` (F-55, [ADR-035](DECISIONS.md#adr-035-справочник-получателей--пересылка-только-добавляет-меняет-только-владелец)).

| Колонка | Тип |
| --- | --- |
| `id` | `uuid` PK default `gen_random_uuid()` |
| `user_id` | `bigint` NOT NULL |
| `tool_name` | `text` |
| `arguments` | `jsonb` |
| `expires_at` | `timestamptz` |
| `resolved_at` | `timestamptz` |

### notion_outbox

| Колонка | Тип | Примечание |
| --- | --- | --- |
| `id` | `bigserial` PK | |
| `user_id` | `bigint` NOT NULL | |
| `entity_type` | `text` | `task`, `project`, `report` |
| `entity_id` | `bigint` | |
| `operation` | `text` | `upsert`, `archive`, `relink`, `refill:<поле>` — записать поле заново, после того как его завели в Notion заново (F-53); `refill:<поле>\|<момент>` — в поле старые или чужие значения, учитывается только вписанное после момента (F-54) |
| `attempts` | `int` default 0 | |
| `next_attempt_at` | `timestamptz` NOT NULL default `now()` | Экспоненциальная задержка (до 10 минут, при отказе Notion по значению — до суток); индекс |
| `last_error` | `text` | JSON: причина последней неудачи (`error`), с какого времени Notion не принимает поля (`refused`), когда отказал последний раз (`at`) и о чём сказано владельцу (`told`); `moved` — когда просили перенести страницу в корзину, а ответ потерялся. Без текста задачи. Строки до 2026-12-26 — просто причина |
| `created_at` | `timestamptz` | Тот же момент, что у записи `action_log`: по нему очередь находит, что менялось |

Строка значит «запись изменилась»; отправляет очередь текущее состояние записи и после этого удаляет строки (F-50, [ADR-030](DECISIONS.md#adr-030-очередь-notion-отправляет-запись-как-она-есть-изменённые-поля-берёт-из-журнала)). Пока Notion не подключён, строки копятся. `attempts` больше нуля у записи без `notion_page_id` значит «страница могла быть создана — сначала искать», и не раньше `next_attempt_at`. Если Notion принял только часть полей, остаются строки с непринятыми. `operation` = `archive` пока никто не пишет: удаление и его отмену очередь узнаёт по `archived_at` в `action_log` и переносит страницу в корзину Notion или обратно (F-52). Задача, удалённая в Notion, получает запись `delete_task` с `origin = notion`, а её строки очереди удаляются; `relink` — отправить только связи задачи с проектами после замены базы «Проекты», записи в `action_log` у такой строки нет ([ADR-028](DECISIONS.md#adr-028-подключение-notion-по-кнопке-без-вторых-баз)).

`tasks.notion_page_id` и `projects.notion_page_id` заполняет очередь (у задачи из страницы Notion — опрос), а сбрасывает замена пропавшей базы; `updated_at` при этом не меняется.

## Соответствие полей Notion

| Поле в Notion (база «Задачи») | Тип в Notion | Колонка |
| --- | --- | --- |
| Название | Title | `title` |
| Описание | Rich text | `description` |
| Статус | Select | `status` |
| Приоритет | Select | `priority` |
| Тип | Select | `kind` |
| Категория | Select | `category_id` → `categories.name` |
| Проекты | Relation → «Проекты» | `task_projects` |
| Дедлайн | Date | `due_at`, `due_has_time` |
| Источник | Select | `source` |
| Создана | Date | `created_at` (только из базы в Notion) |
| Выполнена | Date | `completed_at` |

База «Проекты»: Название (Title), Псевдонимы (Rich text), Категория (Select), Статус (Select), Описание (Rich text), Задачи (Relation).

Базы с этими полями создаёт `app/notion/connect.py` (F-49); названия полей и вариантов он берёт из `mapping.py`.

Преобразование — `app/notion/mapping.py` (F-48, [ADR-027](DECISIONS.md#adr-027-преобразование-для-notion-ничего-не-теряется-молча)):

- Варианты полей выбора — названия из колонки «В интерфейсе» в [Перечислениях](#перечисления); категория — `categories.name`.
- «Дедлайн» без времени — дата `YYYY-MM-DD` (местный день в TZ пользователя), при чтении — 23:59:59 этого дня; со временем — момент со смещением. У диапазона читается только начало: конец в базе не хранится. Он остаётся в Notion, пока срок не меняется, а при переносе срока ботом стирается (решение владельца, F-50). Дата за пределами календаря — `MappingError`. Дата «Выполнена» без времени читается так же — как конец дня.
- «Создана» только записывается: бот ставит туда `tasks.created_at`, правка поля в Notion не читается. Когда создана сама страница, видно из `TaskPage.created_at`.
- «Описание» читается с адресами ссылок: ссылка на слове «договор» становится текстом `договор (https://…)`; уже видимый адрес не повторяется. Оформление (жирный, цвет) не сохраняется. В названиях и псевдонимах читается только видимый текст, без адреса.
- «Проекты»: связь со страницей, которая не проект бота, возвращается отдельно (`unknown_project_pages`). При смене проектов такие связи сохраняются: очередь перед записью перечитывает страницу и отправляет их вместе с проектами бота (решение владельца).
- Пустое поле записывается явно (`[]`, `null`), чтобы очищалось и в Notion.
- Длинный текст делится на части по 2000 знаков (не более 100 частей).
- Псевдонимы — через запятую; псевдоним с запятой берётся в кавычки, как в CSV. Читаются и разделённые переносом строки. Кавычки особые, только если закрыты и окружают псевдоним целиком; иначе это обычные знаки названия.
- Колонки, которых нет в таблице (`recurrence_rule`, `source_ref` и т. п.), в Notion не попадают.
- Обратно (F-51) читается всё, кроме «Создана» и «Источник»; «Выполнена» — только у выполненной задачи. Пустые название, статус, приоритет, тип и категория задачи не стирают значение ([ADR-031](DECISIONS.md#adr-031-опрос-notion-сравнивает-страницу-с-записью-неотправленное-бот-не-уступает)).

## Бэкапы

Ежедневный `pg_dump` в формате custom всей базы (включая `alembic_version` и `apscheduler_jobs`), шифрование `gpg` AES256, хранение 14 дней (после перерыва дольше, не больше 22 копий): `scripts/backup.sh`, восстановление — `scripts/restore.sh` ([ADR-038](DECISIONS.md#adr-038-бэкап-и-восстановление--два-shell-скрипта-замена-данных-через-соседнюю-базу)). Каждую копию бот присылает владельцу в Telegram — это копия вне сервера ([ADR-041](DECISIONS.md#adr-041-копию-базы-в-telegram-отправляет-отдельный-процесс-в-контейнере-бота)). Процедура — [SETUP.md](SETUP.md#бэкапы-и-восстановление).

После `restore.sh --replace` прежние данные остаются в базе `assistant_before_<ГГГГММДДччммсс, UTC>`, пока владелец её не удалит.
