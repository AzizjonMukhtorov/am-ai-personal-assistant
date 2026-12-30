"""User-facing bot texts (Russian)."""

BOT_CLOSED = "Бот закрыт."

HELP = """Пишите обычными словами, текстом или голосом. Например:
• купить хлеб завтра
• в пятницу в 15:00 встреча с Алишером
• каждый день в 9 утра пить витамины
• купил хлеб, готово
• перенеси отчёт на понедельник
• что по проекту Школа до пятницы?
• напиши Алишеру, что опоздаю на час

Списки задач и проекты открывают кнопки внизу чата.

Команды:
{commands}"""
UNKNOWN_COMMAND = "Не знаю такую команду. Список команд — /help, а задачу можно написать словами."
UNSUPPORTED_MESSAGE = "Пока понимаю только текст и голосовые. Опишите задачу словами."

# Titles and empty answers of the list commands (`app.services.lists.ListName`).
LIST_TITLES = {
    "today": "Сегодня",
    "week": "Ближайшие 7 дней",
    "overdue": "Просрочено",
    "tasks": "Все открытые задачи",
}
# Labels of the keyboard under the chat. A press sends the label as a message; the emoji keeps
# it apart from the word «сегодня», which may answer «к какому сроку?».
MENU_BUTTONS = {
    "today": "📅 Сегодня",
    "week": "🗓 Неделя",
    "overdue": "⏰ Просрочено",
    "tasks": "📋 Все задачи",
}
MENU_PROJECTS = "📁 Проекты"
LIST_EMPTY = {
    "today": "На сегодня задач нет.",
    "week": "На ближайшие 7 дней задач нет.",
    "overdue": "Просроченных задач нет.",
    "tasks": "Открытых задач нет.",
}
PROJECTS_TITLE = "Проекты"
PROJECTS_MORE = "… и ещё {count}"
NO_PROJECTS = "Проектов пока нет. Чтобы завести, напишите: «создай проект Школа»."

BUTTON_UNDO = "Отменить"
BUTTON_EDIT = "Изменить"

BUTTON_DELETE = "Удалить"
BUTTON_DUE = "Срок"
BUTTON_PRIORITY = "Приоритет"
BUTTON_CATEGORY = "Категория"
BUTTON_PROJECT = "Проект"
BUTTON_BACK = "Назад"
# Days from today -> label of a due date button.
DUE_SHORTCUTS = {0: "Сегодня", 1: "Завтра", 7: "Через неделю"}
BUTTON_OTHER_DATE = "Другая дата"
BUTTON_NO_DUE = "Без срока"
BUTTON_PREVIOUS = "‹"
BUTTON_NEXT = "›"
CHOSEN = "✓ {name}"
TASK_GONE = "Задача не найдена: она удалена или недоступна."
NO_PROJECTS_YET = "Проектов пока нет. Напишите: «создай проект …»."

BUTTON_BAD_DATA = "Кнопка не распознана."
BUTTON_NOT_FOUND = "Действие не найдено или уже устарело."
ALREADY_DONE = "Действие уже выполнено."
BUTTON_EXPIRED = "Время подтверждения истекло. Повторите команду."
BUTTON_CONFIRM = "Подтвердить"
BUTTON_REJECT = "Не надо"

REMINDER = "⏰ <b>Напоминание</b>"
# Under the card when the owner has just changed the reminders of a task.
REMIND_AT = "⏰ Напомню: {when}"
REMINDERS_OFF = "🔕 Напоминания отменены"
DEADLINE_EVE = "⏳ <b>Завтра дедлайн</b>"
DEADLINE_TODAY = "⏳ <b>Сегодня дедлайн</b>"  # the evening message sent after midnight
MORNING_BRIEFING = "☀️ <b>План на сегодня</b>"
MORNING_FREE = "☀️ Доброе утро! На сегодня задач нет."
PLAN_OVERDUE = "⚠️ <b>Просрочено</b>"
PLAN_TODAY = "📌 <b>Дедлайны сегодня</b>"
PLAN_MEETINGS = "🤝 <b>Встречи</b>"
PLAN_MORE = "Показаны первые {count}, есть ещё."
EVENING_BRIEFING = "🌙 <b>Итоги дня</b>"
EVENING_BRIEFING_LATE = "🌙 <b>Итоги вчерашнего дня</b>"  # sent after midnight
EVENING_EMPTY = "Выполненных и незакрытых задач нет."
REVIEW_DONE = "✅ <b>Сделано</b>"
REVIEW_LEFT = "⏳ <b>Не сделано</b>"
REVIEW_MORE_DONE = "Среди непоказанных есть сделанные."
WEEKLY_REPORT = "📊 <b>Итоги недели</b>"
WEEKLY_EMPTY = "За неделю ничего не сделано, и открытых задач нет."
MONTHLY_REPORT = "📊 <b>Итоги месяца</b>"
MONTHLY_EMPTY = "За месяц ничего не сделано, и открытых задач нет."
REPORT_DONE = "✅ <b>Сделано: {count}</b>"
REPORT_CATEGORIES = "<b>По категориям</b>"
REPORT_PROJECTS = "<b>По проектам</b>"
REPORT_GROUPS_MORE = "… и ещё {count}"
REPORT_OVERDUE = "⚠️ <b>Просрочено: {count}</b>"
REPORT_WAITING = "⏳ <b>Висят дольше всего</b>"
REPORT_CONCLUSION = "💡 <b>Вывод</b>"
BUTTON_PICK_DATE = "Выбрать дату"
VOICE_HEARD = "🎙 {text}"
NOTHING_SAVED = "Ничего не записал: не понял, что сделать. Скажите ещё раз одним сообщением."
NOTHING_TO_DO = "Не понял, что сделать. Опишите задачу одним сообщением."
UNKNOWN_PROJECT = "Проект «{name}» не найден, задача сохранена без него. Что сделать?"
BUTTON_CREATE_PROJECT = "Создать проект «{name}»"
BUTTON_PICK_PROJECT = "Выбрать из существующих"
BUTTON_NO_PROJECT = "Без проекта"
NO_PROJECTS_TO_PICK = "Других проектов пока нет."
PROJECT_ARCHIVED = "Такой проект уже есть в архиве. Выберите другой или оставьте без проекта."
BUTTON_FAILED = "Не получилось выполнить действие."
# Longest project name shown on a button.
BUTTON_NAME_MAX = 30
AMBIGUOUS_TASK = "Под «{query}» подходят несколько задач. Какую?"
SIMILAR_TASK = "Не нашёл точно «{query}». Похоже на задачу ниже. Если это она, нажмите."
BUTTON_DONE = "Выполнено"
BUTTON_TOMORROW = "На завтра"
NEXT_TASK = "Следующая: {due}"
NOTHING_FOUND = "Ничего не нашлось."
TASKS_FOUND = "Нашлось задач: {count}"
TASKS_FOUND_MORE = "Показаны первые {count}, есть ещё. Уточните запрос, чтобы увидеть остальные."
ASK_DUE = "«{title}» — к какому сроку?"
CALLS_FAILED = "⚠️ Не получилось:"

TOOL_LABELS = {
    "create_task": "создать задачу",
    "update_task": "изменить задачу",
    "complete_task": "закрыть задачу",
    "delete_task": "удалить задачу",
    "search_tasks": "найти задачи",
    "create_project": "создать проект",
    "add_recipient": "добавить получателя",
    "draft_message": "подготовить сообщение",
    "update_settings": "изменить настройки",
}
TOOL_UNKNOWN_LABEL = "действие"

REASON_UNKNOWN_TOOL = "неизвестное действие"
REASON_NOT_SUPPORTED = "пока не умею"
REASON_UNKNOWN_RECIPIENT = (
    "такого получателя нет. Перешлите мне его сообщение или напишите: «добавь Анвара, @anvar»"
)
REASON_NOT_VERBATIM = (
    "не смог отделить ваши слова, чтобы не изменить их. Напишите одним сообщением: "
    "«напиши Анвару дословно: ваш текст». Если в сообщении есть и другие дела, возьмите "
    "текст в кавычки"
)
REASON_DRAFT_TOO_LONG = (
    "текст длиннее 4096 знаков, в одно сообщение Telegram он не поместится. Разделите его на части"
)
REASON_FORWARDED_ONLY = "из пересланного сообщения можно только создать задачу"
REASON_NO_MATCH = "не нашёл такую задачу"
REASON_BAD_USERNAME = "неверный @username: латинские буквы, цифры и «_», от 4 до 32 знаков"
REASON_RECIPIENT_EXISTS = "такое имя или псевдоним уже у другого получателя"
REASON_PROJECT_EXISTS = "проект с таким названием или псевдонимом уже есть"
REASON_PROJECT_ARCHIVED = "такой проект уже есть в архиве"
REASON_UNKNOWN_PROJECT = "не знаю такой проект"
REASON_TASK_CLOSED = "задача уже закрыта, напоминание не придёт. Сначала верните её в работу"
REASON_NOT_FOUND = "задача не найдена"
REASON_INVALID = "неверные данные"
REASON_OTHER = "ошибка"

# A draft of a message (F-56): the owner sends it, the bot never does.
DRAFT_HEADER = "✉️ Черновик для {who} — отправьте сами:"
DRAFT_HEADER_VERBATIM = "✉️ Черновик для {who}, дословно — отправьте сами:"
DRAFT_LATER = (
    "⚠️ Не смог разобрать, когда прислать, поэтому вот черновик сейчас. Чтобы отложить, "
    "назовите день и время: «завтра в 9 напиши …»."
)
DRAFT_PAST = "⚠️ Это время уже прошло, поэтому вот черновик сейчас."
# A delayed message (F-57): the draft comes to the owner at its time.
SCHEDULED = "⏳ Пришлю вам черновик: {when}. Для {who}. Отправите сами."
SCHEDULED_VERBATIM = "⏳ Пришлю вам черновик: {when}. Для {who}, дословно. Отправите сами."
DELAYED_WHOM = (
    "⏳ Пришлю вам черновик: {when}.\n"
    "Кому написать: «{query}»? Выберите получателя. Если не выберете, текст всё равно "
    "придёт, а чат выберете в Telegram."
)
DELAYED_NOW = "⏰ Отложенное сообщение: {when}."
DELAYED_LATE = "⏰ Должно было прийти {when}: прислать вовремя не получилось."
DELAYED_NOT_CHOSEN = "Получателя вы не выбрали, поэтому кнопка открывает выбор чата."
DELAYED_GONE = "Этого получателя в списке больше нет, поэтому кнопка открывает выбор чата."
BUTTON_CANCEL_SEND = "Отменить отправку"
DRAFT_REWORDED = (
    "⚠️ Текст составил я: не понял, что передать дословно. Нужны ваши слова — напишите: "
    "«напиши Анвару дословно: ваш текст»."
)
DRAFT_TOO_LONG = "Текст слишком длинный для кнопки: скопируйте его из следующего сообщения."
DRAFT_BUTTON_REFUSED = "Telegram не принял кнопку со ссылкой: скопируйте текст."
DRAFT_WHOM = "Кому написать: «{query}»? Выберите получателя."
DRAFT_WHOM_MORE = "Подходят и другие, показаны не все: если нужного нет, напишите имя полнее."
DRAFT_NOT_SHOWN = "Не получилось показать черновик. Нажмите ещё раз."
BUTTON_SEND_TO_CHAT = "✉️ Открыть чат с текстом"
BUTTON_SEND_CHOOSE = "✉️ Выбрать чат"
BUTTON_OPEN_CHAT = "Открыть чат"

RECIPIENT_NOT_UNDERSTOOD = (
    "👤 Получателя не записал: не понял имя или @username. "
    "Напишите ещё раз: «добавь Анвара, @anvar»."
)
# About the author of a forwarded message.
RECIPIENT_ADDED = "👤 Добавил в получатели: {who}."
RECIPIENT_NO_USERNAME = "{name} (без @username)"
RECIPIENT_NAME_TAKEN = (
    "👤 В получателях уже есть «{name}» {known}. Пересылка его не меняет. Если это тот же "
    "человек, напишите: «добавь {name}, @{username}». Другого добавьте под другим именем."
)
RECIPIENT_KNOWN_AS = "с ником @{username}"
RECIPIENT_WITHOUT_USERNAME = "без @username"

SETTINGS_TITLE = "⚙️ <b>Настройки</b>"
SETTINGS_SAVED = "Настройки сохранены."
# Field prefix -> (name in the list, name on the button).
SETTINGS_MESSAGES = {
    "morning_briefing": ("☀️ Утренний брифинг", "Утренний"),
    "evening_briefing": ("🌙 Вечерний брифинг", "Вечерний"),
    "weekly_report": ("📊 Недельный отчёт", "Недельный"),
    "monthly_report": ("📈 Месячный отчёт", "Месячный"),
}
SETTINGS_OFF = "выключен (время {at})"
SETTINGS_WEEKLY = "по {weekday}, {at}"
SETTINGS_MONTHLY = "{day}-го числа, {at}"
# ISO weekday 1 ... 7.
SETTINGS_WEEKDAYS = (
    "понедельникам",
    "вторникам",
    "средам",
    "четвергам",
    "пятницам",
    "субботам",
    "воскресеньям",
)
SETTINGS_ZONE = "🕒 Часовой пояс: {zone}"
SETTINGS_LANGUAGE = "Язык хранения задач: русский"
SETTINGS_HINT = "Другое время или пояс можно написать словами: «перенеси утренний брифинг на 7:30»."
SETTINGS_NOTION_ON = "Notion: подключён"
SETTINGS_NOTION_PAUSED = (
    "Notion: подключён, но синхронизация приостановлена из-за изменённых полей:"
)
SETTINGS_NOTION_NOT_YET = "Notion: не подключён"
SETTINGS_NOTION_OFF = "Notion: выключен (не настроен в .env)"
BUTTON_NOTION_CONNECT = "Подключить Notion"
BUTTON_NOTION_CHECK = "Проверить Notion"
BUTTON_NOTION_RECREATE = "Создать базы заново"
NOTION_CONNECTING = "Обращаюсь к Notion…"
# A button answer takes at most 200 characters.
NOTION_NOT_CONFIGURED = (
    "Впишите NOTION_TOKEN и NOTION_PARENT_PAGE_ID в файл .env и перезапустите бота. "
    "Как их получить — docs/SETUP.md. Без них бот работает без Notion."
)
NOTION_CREATED = "Notion подключён. Созданы базы: {bases}."
NOTION_FOUND = "Notion подключён: базы «Задачи» и «Проекты» найдены на странице."
NOTION_ALREADY = "Notion уже подключён, обе базы на месте."
# The name is from before F-50, a committed test refers to it.
NOTION_NOT_SENT_YET = "Задачи и проекты переносятся в них сами."
# A database that is not in the trash either.
NOTION_GONE = (
    "Не вижу в Notion: {bases}. Либо удалено навсегда, либо у интеграции забрали доступ. "
    "Если база цела, верните доступ: откройте её → ••• → «Подключения» — и нажмите "
    "«Проверить Notion». Если удалена, нажмите «Создать базы заново» в /settings."
)
NOTION_RECREATE_QUESTION = (
    "Создать заново: {bases}? Заполню из базы бота: все задачи и проекты, кроме удалённых "
    "в боте.\n\n"
    "Notion не отличает удалённую базу от базы, к которой у интеграции забрали доступ. "
    "Если база цела, не подтверждайте, а верните доступ: иначе в Notion останутся две, "
    "и бот будет вести только новую.\n\n"
    "То, что было записано только в Notion, в новую базу не попадёт."
)
NOTION_RECREATED = (
    "Созданы заново: {bases}. Задачи и проекты появятся в Notion сами, на каждую сотню уходит "
    "около минуты."
)
NOTION_NOTHING_TO_RECREATE = "Обе базы Notion на месте, создавать нечего."
NOTION_DELETION = (
    "🗑 В корзине Notion оказались страницы ваших задач: {count}. Удалить эти задачи и в боте?"
)
NOTION_DELETION_TASK = "• {name}"
NOTION_DELETION_HINT = (
    "Пока вы не ответите, задачи остаются в боте. «Не надо» — оставить их, об этих страницах "
    "больше не спрошу. Вернуть страницы можно из корзины в самом Notion."
)
NOTION_REFUSED = (
    "⚠️ Notion больше суток не принимает изменения. В боте они сохранены, в Notion их нет:"
)
NOTION_REFUSED_TASK = "• Задача «{name}» — {what}"
NOTION_REFUSED_PROJECT = "• Проект «{name}» — {what}"
NOTION_REFUSED_PAGE = "страница не создаётся"
NOTION_MISSING_PAGE = "страница или база в Notion не найдена"
NOTION_REFUSED_MORE = "…и ещё {count}"
NOTION_REFUSED_HINT = (
    "Измените значение в боте, и оно уйдёт в Notion само. Если страница или база не найдена, "
    "нажмите «Проверить Notion» в /settings. Об этом же ещё раз не напишу."
)
NOTION_PAUSED = "⚠️ Синхронизация с Notion приостановлена: в базах изменены поля."
NOTION_FIELD_MISSING = "• База «{base}», поле «{field}» — такого поля нет"
NOTION_FIELD_RENAMED = "• База «{base}», поле «{field}» — переименовано в «{renamed}»"
NOTION_FIELD_TYPE = "• База «{base}», поле «{field}» — тип «{found}», а нужен «{expected}»"
NOTION_FIELD_TARGET = "• База «{base}», поле «{field}» — связь ведёт не в базу «Проекты»"
NOTION_FIELD_OTHER = "• База «{base}», поле «{field}» — это бывшее «{was}»: названия перепутаны"
NOTION_PAUSED_HINT = (
    "Верните названия и типы полей — дальше продолжу сам, нажимать ничего не нужно. "
    "Бот работает как обычно: мои изменения уйдут в Notion после этого, а ваши правки "
    "в Notion я тогда заберу."
)
NOTION_CHECKED_PAUSED = "Обе базы Notion на месте, но синхронизация приостановлена: изменены поля."
NOTION_PAUSED_CHECK_HINT = (
    "Верните названия и типы полей — дальше продолжу сам в течение нескольких минут, "
    "и остановка здесь пропадёт."
)
# Keys are Notion's names of types; another one is shown as it is.
NOTION_FIELD_TYPES = {
    "title": "Название",
    "rich_text": "Текст",
    "select": "Выбор",
    "multi_select": "Мультивыбор",
    "status": "Статус",
    "date": "Дата",
    "relation": "Связь",
    "number": "Число",
    "checkbox": "Флажок",
}
# Keys are `NotionProblem` values.
NOTION_PROBLEMS = {
    "bad_page_id": (
        "Не похоже на страницу: в NOTION_PARENT_PAGE_ID нужна ссылка на страницу Notion "
        "или её ID из 32 знаков. Исправьте .env и перезапустите бота."
    ),
    "unauthorized": ("Notion не принял токен. Проверьте NOTION_TOKEN в .env и перезапустите бота."),
    "forbidden": (
        "У интеграции не хватает прав. В настройках интеграции Notion разрешите читать, "
        "добавлять и изменять содержимое и нажмите кнопку ещё раз."
    ),
    "page_not_found": (
        "Не вижу страницу из NOTION_PARENT_PAGE_ID. Откройте её в Notion → ••• → "
        "«Подключения» и добавьте свою интеграцию, затем нажмите кнопку ещё раз."
    ),
    "base_missing": (
        "Не вижу базу «{base}». Восстановите её из корзины Notion или верните интеграции "
        "доступ и нажмите кнопку ещё раз. Новую базу вместо неё я не создаю."
    ),
    "unavailable": (
        "Notion сейчас не отвечает. Попробуйте позже: вторые базы не появятся. "
        "Бот работает как обычно."
    ),
    "rejected": (
        "Notion отклонил запрос. Проверьте, что NOTION_PARENT_PAGE_ID указывает на обычную "
        "страницу, а не на базу. Бот работает как обычно."
    ),
}
BUTTON_SWITCH_ON = "{name}: включить"
BUTTON_SWITCH_OFF = "{name}: выключить"
BUTTON_TIME = "Время"
BUTTON_TIMEZONE = "Часовой пояс"
NIGHT_EVENING = (
    "вечерний брифинг нельзя ставить с 00:00 до 05:00: он рассказал бы о только что "
    "начавшемся дне. Назовите другое время, с 05:00."
)
SCHEDULE_FAILED = "Настройки сохранены, но расписание обновится только после перезапуска бота."
