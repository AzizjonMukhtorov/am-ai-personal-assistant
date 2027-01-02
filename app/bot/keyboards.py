"""Inline keyboards and the menu under the chat. Callback prefixes are listed in docs/API.md."""

import re
from calendar import Calendar
from collections.abc import Sequence
from datetime import date
from uuid import UUID

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.bot import texts
from app.bot.render import PRIORITY_LABELS, WEEKDAYS_SHORT, recipient_label
from app.db.models import Category, MarkStatus, Project, TaskPriority, TaskStatus
from app.services.prayer.marks import DaySummary
from app.services.prayer.places import PLACES
from app.services.prayer.preferences import JAMAAT_KEYS, PrayerView
from app.services.prayer.today import PrayerToday
from app.services.results import (
    Draft,
    MessageSchedule,
    RecipientBrief,
    SettingsView,
    TaskBrief,
)
from app.text import MONTH_NAMES

# Key in the callback data -> prefix of the setting fields.
SETTINGS_FIELDS = {
    "morning": "morning_briefing",
    "evening": "evening_briefing",
    "weekly": "weekly_report",
    "monthly": "monthly_report",
}
# Times offered by the buttons; any other one is set by a phrase.
SETTINGS_TIMES = {
    "morning": ("06:00", "07:00", "07:30", "08:00", "09:00", "10:00"),
    "evening": ("18:00", "19:00", "20:00", "21:00", "22:00", "23:00"),
    "weekly": ("10:00", "12:00", "17:00", "19:00", "20:00", "21:00"),
    "monthly": ("08:00", "09:00", "10:00", "12:00", "18:00", "20:00"),
}
SETTINGS_ZONES = (
    "Asia/Dushanbe",
    "Asia/Tashkent",
    "Asia/Almaty",
    "Asia/Dubai",
    "Europe/Moscow",
    "Europe/Istanbul",
    "Europe/Berlin",
    "Europe/London",
)


def menu_keyboard() -> ReplyKeyboardMarkup:
    """The persistent keyboard under the chat: the task lists, two per row, and the projects."""
    labels = [*texts.MENU_BUTTONS.values(), texts.MENU_PROJECTS]
    buttons = [KeyboardButton(text=label) for label in labels]
    return ReplyKeyboardMarkup(
        keyboard=[buttons[i : i + 2] for i in range(0, len(buttons), 2)],
        is_persistent=True,
        resize_keyboard=True,
    )


# How many months ahead the calendar goes.
CALENDAR_MONTHS = 24


def task_card_keyboard(
    *,
    task_id: int,
    action_log_id: int | None,
    can_complete: bool = False,
    can_delete: bool = False,
) -> InlineKeyboardMarkup:
    """Buttons under a task card: "Отменить" (if there is something to undo) and "Изменить",
    then «Выполнено» for an open task and «Удалить»."""
    row: list[InlineKeyboardButton] = []
    if action_log_id is not None:
        row.append(
            InlineKeyboardButton(text=texts.BUTTON_UNDO, callback_data=f"undo:{action_log_id}")
        )
    row.append(InlineKeyboardButton(text=texts.BUTTON_EDIT, callback_data=f"edit:{task_id}"))
    second = []
    if can_complete:
        second.append(_card_button(texts.BUTTON_DONE, task_id, "done"))
    if can_delete or can_complete:
        second.append(_card_button(texts.BUTTON_DELETE, task_id, "del"))
    return InlineKeyboardMarkup(inline_keyboard=[row, second] if second else [row])


def edit_menu_keyboard(task_id: int, *, undo_id: int | None = None) -> InlineKeyboardMarkup:
    """What to change in the task."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _card_button(texts.BUTTON_DUE, task_id, "due"),
                _card_button(texts.BUTTON_PRIORITY, task_id, "prio"),
            ],
            [
                _card_button(texts.BUTTON_CATEGORY, task_id, "cat"),
                _card_button(texts.BUTTON_PROJECT, task_id, "proj"),
            ],
            _back_row(task_id, undo_id),
        ]
    )


def due_keyboard(
    task_id: int, *, can_clear: bool, undo_id: int | None = None
) -> InlineKeyboardMarkup:
    """Close days, the calendar and, if the date can be cleared, «Без срока»."""
    days = [
        _card_button(label, task_id, f"due:{offset}")
        for offset, label in texts.DUE_SHORTCUTS.items()
    ]
    other = [_card_button(texts.BUTTON_OTHER_DATE, task_id, "cal")]
    if can_clear:
        other.append(_card_button(texts.BUTTON_NO_DUE, task_id, "due:none"))
    return InlineKeyboardMarkup(inline_keyboard=[days, other, _back_row(task_id, undo_id)])


def calendar_keyboard(
    task_id: int, month: date, today: date, *, undo_id: int | None = None
) -> InlineKeyboardMarkup:
    """A month as a grid from Monday; days before `today` are blank."""
    first = _month_number(today)
    shown = min(max(_month_number(month), first), first + CALENDAR_MONTHS)
    year, index = divmod(shown, 12)
    header = [_card_button(f"{MONTH_NAMES[index]} {year}", task_id, "nop")]
    if shown > first:
        header.insert(0, _month_button(texts.BUTTON_PREVIOUS, task_id, shown - 1))
    if shown < first + CALENDAR_MONTHS:
        header.append(_month_button(texts.BUTTON_NEXT, task_id, shown + 1))
    rows = [header, [_card_button(name, task_id, "nop") for name in WEEKDAYS_SHORT]]
    for week in Calendar().monthdatescalendar(year, index + 1):
        days = [day if day.month == index + 1 and day >= today else None for day in week]
        if any(days):
            rows.append(
                [
                    _card_button(str(day.day), task_id, f"day:{day.isoformat()}")
                    if day is not None
                    else _card_button(" ", task_id, "nop")
                    for day in days
                ]
            )
    rows.append(_back_row(task_id, undo_id))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def priority_keyboard(
    task_id: int, current: TaskPriority, *, undo_id: int | None = None
) -> InlineKeyboardMarkup:
    row = [
        _card_button(_mark(label, priority == current), task_id, f"prio:{priority.value}")
        for priority, label in PRIORITY_LABELS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row, _back_row(task_id, undo_id)])


def category_keyboard(
    task_id: int, categories: Sequence[Category], current: int, *, undo_id: int | None = None
) -> InlineKeyboardMarkup:
    buttons = [
        _card_button(_mark(_short(c.name), c.id == current), task_id, f"cat:{c.id}")
        for c in categories
    ]
    return InlineKeyboardMarkup(inline_keyboard=[*_pairs(buttons), _back_row(task_id, undo_id)])


def project_keyboard(
    task_id: int,
    projects: Sequence[Project],
    linked: Sequence[int],
    *,
    undo_id: int | None = None,
) -> InlineKeyboardMarkup:
    """The projects, linked ones marked, and «Без проекта» if there are any."""
    buttons = [
        _card_button(_mark(_short(p.name), p.id in linked), task_id, f"proj:{p.id}")
        for p in projects
    ]
    rows = _pairs(buttons)
    if linked:
        rows.append([_card_button(texts.BUTTON_NO_PROJECT, task_id, "proj:0")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _back_row(task_id, undo_id)])


def undo_id_of(markup: InlineKeyboardMarkup | None) -> int | None:
    """The action the card's «Отменить» reverts, also while its menu is open."""
    for data in _data(markup):
        found = re.fullmatch(r"(?:undo|card:[0-9]+:back):([0-9]+)", data)
        if found is not None:
            return int(found[1])
    return None


def is_card(markup: InlineKeyboardMarkup, task_id: int) -> bool:
    """Whether the keyboard belongs to the task's card and not to a list."""
    return any(
        data == f"edit:{task_id}" or data.startswith(f"card:{task_id}:") for data in _data(markup)
    )


def without_task(markup: InlineKeyboardMarkup, task_id: int) -> InlineKeyboardMarkup | None:
    """The keyboard for a task that is gone: a card loses all buttons, a list the task's row."""
    if is_card(markup, task_id):
        return None
    rows = [
        row
        for row in markup.inline_keyboard
        if not any(
            (b.callback_data or "").split(":")[1:2] == [str(task_id)]
            and not (b.callback_data or "").startswith("undo:")  # the ID of an action
            for b in row
        )
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def confirm_keyboard(pending_id: UUID) -> InlineKeyboardMarkup:
    """Buttons under a pending action: confirm or reject it."""
    confirm = InlineKeyboardButton(text=texts.BUTTON_CONFIRM, callback_data=f"confirm:{pending_id}")
    reject = InlineKeyboardButton(text=texts.BUTTON_REJECT, callback_data=f"reject:{pending_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[confirm, reject]])


def unknown_project_keyboard(
    pending_id: UUID, name: str, *, can_create: bool = True
) -> InlineKeyboardMarkup:
    """«Создать проект X / Выбрать из существующих / Без проекта», one per row.

    The pending ID is sent as 32 hex digits so `proj:set:` with a project ID fits 64 bytes.
    Without `can_create` the first button is left out.
    """
    rows = [
        (texts.BUTTON_PICK_PROJECT, f"proj:pick:{pending_id.hex}"),
        (texts.BUTTON_NO_PROJECT, f"proj:none:{pending_id.hex}"),
    ]
    if can_create:
        create = texts.BUTTON_CREATE_PROJECT.format(name=_short(name))
        rows.insert(0, (create, f"proj:new:{pending_id.hex}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows]
    )


def project_choice_keyboard(pending_id: UUID, projects: Sequence[Project]) -> InlineKeyboardMarkup:
    """One button per project, then «Без проекта»."""
    rows = [
        [
            InlineKeyboardButton(
                text=_short(project.name), callback_data=f"proj:set:{pending_id.hex}:{project.id}"
            )
        ]
        for project in projects
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.BUTTON_NO_PROJECT, callback_data=f"proj:none:{pending_id.hex}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def task_pick_keyboard(pending_id: UUID, candidates: Sequence[TaskBrief]) -> InlineKeyboardMarkup:
    """One button per candidate task, `pick:<pending hex>:<task_id>` (fits 64 bytes)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(task.title), callback_data=f"pick:{pending_id.hex}:{task.id}"
                )
            ]
            for task in candidates
        ]
    )


def task_list_keyboard(
    tasks: Sequence[TaskBrief], *, due_tomorrow: bool = False
) -> InlineKeyboardMarkup | None:
    """Buttons «done» and «to tomorrow» per open task, with its number in the list.

    Tasks already due tomorrow get a choice of the date instead.
    """
    label = texts.BUTTON_OTHER_DATE if due_tomorrow else texts.BUTTON_TOMORROW
    action = "pick" if due_tomorrow else "tomorrow"
    rows = [
        [
            InlineKeyboardButton(
                text=f"{number}. {texts.BUTTON_DONE}", callback_data=f"done:{task.id}"
            ),
            InlineKeyboardButton(
                text=f"{number}. {label}", callback_data=f"move:{task.id}:{action}"
            ),
        ]
        for number, task in enumerate(tasks, start=1)
        if task.status in (TaskStatus.TODO, TaskStatus.IN_PROGRESS)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def done_tasks_keyboard(
    tasks: Sequence[tuple[int, int | None]], *, first: int = 1
) -> InlineKeyboardMarkup:
    """«Отменить» and «Изменить» per (task, action to undo), with its number in the message."""
    rows = []
    for number, (task_id, undo_id) in enumerate(tasks, start=first):
        buttons = [(texts.BUTTON_EDIT, f"task:{task_id}")]
        if undo_id is not None:
            buttons.insert(0, (texts.BUTTON_UNDO, f"undo:{undo_id}"))
        rows.append(
            [
                InlineKeyboardButton(text=f"{number}. {label}", callback_data=data)
                for label, data in buttons
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def evening_keyboard(
    tasks: Sequence[TaskBrief], *, late: bool = False
) -> InlineKeyboardMarkup | None:
    """«To tomorrow» and «choose a date» per task left, with its number in the message.

    A briefing sent after midnight has only the choice of a date: «to tomorrow» counts from
    the press and would skip a day.
    """
    actions = [(texts.BUTTON_PICK_DATE, "pick")]
    if not late:
        actions.insert(0, (texts.BUTTON_TOMORROW, "tomorrow"))
    rows = [
        [
            InlineKeyboardButton(
                text=f"{number}. {label}", callback_data=f"move:{task.id}:{action}"
            )
            for label, action in actions
        ]
        for number, task in enumerate(tasks, start=1)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def after_press(
    markup: InlineKeyboardMarkup | None, data: str, undo_id: int | None
) -> InlineKeyboardMarkup | None:
    """The keyboard without the pressed button's row; the other rows stay.

    A numbered row of a task list turns into «N. Отменить» if there is something to undo.
    """
    rows = []
    for row in markup.inline_keyboard if markup is not None else []:
        pressed = next((button for button in row if button.callback_data == data), None)
        if pressed is None:
            rows.append(row)
            continue
        number, dot, _ = pressed.text.partition(". ")
        if undo_id is not None and dot and number.isdigit():
            text = f"{number}. {texts.BUTTON_UNDO}"
            rows.append([InlineKeyboardButton(text=text, callback_data=f"undo:{undo_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _card_button(text: str, task_id: int, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"card:{task_id}:{action}")


def _back_row(task_id: int, undo_id: int | None) -> list[InlineKeyboardButton]:
    action = "back" if undo_id is None else f"back:{undo_id}"
    return [_card_button(texts.BUTTON_BACK, task_id, action)]


def _month_number(day: date) -> int:
    return day.year * 12 + day.month - 1


def _month_button(text: str, task_id: int, number: int) -> InlineKeyboardButton:
    year, index = divmod(number, 12)
    return _card_button(text, task_id, f"cal:{year}-{index + 1:02}")


def _pairs(buttons: Sequence[InlineKeyboardButton]) -> list[list[InlineKeyboardButton]]:
    return [list(buttons[i : i + 2]) for i in range(0, len(buttons), 2)]


def _mark(name: str, chosen: bool) -> str:
    return texts.CHOSEN.format(name=name) if chosen else name


def _data(markup: InlineKeyboardMarkup | None) -> list[str]:
    rows = markup.inline_keyboard if markup is not None else []
    return [button.callback_data or "" for row in rows for button in row]


def _short(name: str) -> str:
    if len(name) <= texts.BUTTON_NAME_MAX:
        return name
    return name[: texts.BUTTON_NAME_MAX - 1] + "…"


def settings_keyboard(view: SettingsView, *, notion_gone: bool = False) -> InlineKeyboardMarkup:
    """A row per briefing and report: switch it on or off, choose its time.

    `notion_gone`: the last check has not found a database, a new one is offered.
    """
    rows = []
    for key, field in SETTINGS_FIELDS.items():
        message: MessageSchedule = getattr(view, field)
        label = texts.BUTTON_SWITCH_OFF if message.enabled else texts.BUTTON_SWITCH_ON
        rows.append(
            [
                InlineKeyboardButton(
                    text=label.format(name=texts.SETTINGS_MESSAGES[field][1]),
                    callback_data=f"set:on:{key}:{int(not message.enabled)}",
                ),
                InlineKeyboardButton(text=texts.BUTTON_TIME, callback_data=f"set:times:{key}"),
            ]
        )
    rows.append([InlineKeyboardButton(text=texts.BUTTON_TIMEZONE, callback_data="set:tz")])
    rows.append([InlineKeyboardButton(text=texts.BUTTON_PRAYER, callback_data="nmz:home")])
    notion = texts.BUTTON_NOTION_CHECK if view.notion_connected else texts.BUTTON_NOTION_CONNECT
    rows.append([InlineKeyboardButton(text=notion, callback_data="set:notion")])
    if notion_gone:
        rows.append(
            [InlineKeyboardButton(text=texts.BUTTON_NOTION_RECREATE, callback_data="set:rebase")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def recreate_keyboard(pending_id: UUID) -> InlineKeyboardMarkup:
    """Under the question whether to make the databases of Notion anew."""
    confirm = InlineKeyboardButton(
        text=texts.BUTTON_NOTION_RECREATE, callback_data=f"set:rebase:{pending_id.hex}"
    )
    reject = InlineKeyboardButton(text=texts.BUTTON_REJECT, callback_data=f"reject:{pending_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[confirm], [reject]])


def settings_times_keyboard(key: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=at, callback_data=f"set:at:{key}:{at.replace(':', '')}")
        for at in SETTINGS_TIMES[key]
    ]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton(text=texts.BUTTON_BACK, callback_data="set:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_zones_keyboard(current: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=_mark(zone, zone == current), callback_data=f"set:zone:{zone}")
        for zone in SETTINGS_ZONES
    ]
    rows = _pairs(buttons)
    rows.append([InlineKeyboardButton(text=texts.BUTTON_BACK, callback_data="set:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Steps the buttons move a jamaat and a correction by, in minutes.
JAMAAT_STEPS = ((-15, -5, -1), (1, 5, 15))
CORRECTION_STEPS = (-5, -1, 1, 5)


def prayer_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    """The settings of the prayers; `nmz:` buttons."""
    switch = texts.BUTTON_PRAYER_OFF if view.enabled else texts.BUTTON_PRAYER_ON
    rows = [
        [_button(switch, f"nmz:on:{int(not view.enabled)}")],
        [
            _button(texts.BUTTON_PRAYER_PLACE, "nmz:places"),
            _button(texts.BUTTON_PRAYER_JAMAAT, "nmz:jamaat"),
        ],
        [
            _button(texts.BUTTON_PRAYER_FIX, "nmz:fix"),
            _button(texts.BUTTON_PRAYER_REMINDERS, "nmz:rem"),
        ],
        [_button(texts.BUTTON_PRAYER_PAUSE, "nmz:pause")],
    ]
    if view.place_timezone is None:
        place_id = view.place_key.removeprefix("geo")
        rows.append([_button(texts.BUTTON_PRAYER_PICK_ZONE, f"nmz:gz:{place_id}")])
    elif view.zone_to_offer is not None:
        label = texts.BUTTON_PRAYER_ZONE.format(zone=view.zone_to_offer)
        rows.append([_button(label, f"nmz:tz:{view.zone_to_offer}")])
    rows.append([_button(texts.BUTTON_BACK, "set:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prayer_places_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    buttons = [
        _button(_mark(place.name, place.key == view.place_key), f"nmz:city:{place.key}")
        for place in PLACES.values()
    ]
    return InlineKeyboardMarkup(inline_keyboard=[*_pairs(buttons), _prayer_back()])


def point_zones_keyboard(place_id: int, current: str | None) -> InlineKeyboardMarkup:
    """The list of zones of `/settings`, for a point given by a geolocation."""
    buttons = [
        _button(_mark(zone, zone == current), f"nmz:gz:{place_id}:{zone}")
        for zone in SETTINGS_ZONES
    ]
    last = [_button(texts.BUTTON_PRAYER_SETTINGS, "nmz:home")]
    return InlineKeyboardMarkup(inline_keyboard=[*_pairs(buttons), last])


def jamaat_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    """One button per prayer."""
    buttons = [
        _button(texts.PRAYER_NAMES[key], f"nmz:j:{view.place_key}:{key}") for key in JAMAAT_KEYS
    ]
    return InlineKeyboardMarkup(inline_keyboard=[*_pairs(buttons), _prayer_back()])


def jamaat_prayer_keyboard(view: PrayerView, key: str) -> InlineKeyboardMarkup:
    data = f"nmz:j:{view.place_key}:{key}"
    rows = [
        [_button(f"{step:+} мин", f"{data}:{step:+}") for step in steps] for steps in JAMAAT_STEPS
    ]
    rows.append([_button(texts.BUTTON_PRAYER_AT_START, f"{data}:start")])
    if view.jamaat[key] is not None:
        rows.append([_button(texts.BUTTON_PRAYER_NO_JAMAAT, f"{data}:off")])
    rows.append([_button(texts.BUTTON_BACK, "nmz:jamaat")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def corrections_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    rows = []
    for prayer in view.corrections:
        name = texts.PRAYER_NAMES[prayer]
        rows.append(
            [
                _button(
                    f"{name} {step:+}" if abs(step) == 1 else f"{step:+}",
                    f"nmz:c:{view.place_key}:{prayer}:{step:+}",
                )
                for step in CORRECTION_STEPS
            ]
        )
    rows.append(_prayer_back())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prayer_reminders_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    buttons = []
    for prayer in view.corrections:
        muted = prayer in view.muted
        label = texts.BUTTON_PRAYER_UNMUTE if muted else texts.BUTTON_PRAYER_MUTE
        name = texts.PRAYER_NAMES[prayer]
        buttons.append(_button(label.format(name=name), f"nmz:rem:{prayer}:{int(muted)}"))
    return InlineKeyboardMarkup(inline_keyboard=[*([button] for button in buttons), _prayer_back()])


def prayer_pause_keyboard(view: PrayerView) -> InlineKeyboardMarkup:
    rows = [
        [_button(label, f"nmz:pause:{days}") for days, label in texts.PRAYER_PAUSE_BUTTONS.items()]
    ]
    if view.paused_until is not None:
        rows.append([_button(texts.BUTTON_PRAYER_RESUME, "nmz:pause:0")])
    rows.append(_prayer_back())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prayer_reminder_keyboard(day: date, prayer: str) -> InlineKeyboardMarkup:
    """«Прочитал» under a reminder; `pray:` buttons name the day of the prayers."""
    data = f"pray:m:{day.isoformat()}:{prayer}"
    return InlineKeyboardMarkup(inline_keyboard=[[_button(texts.BUTTON_PRAYER_READ, data)]])


def prayer_marked_keyboard(day: date, prayer: str, name: str, count: int) -> InlineKeyboardMarkup:
    """The count of the day and «Отменить» in place of «Прочитал»."""
    row = _count_row("pray", f"{day.isoformat()}:{prayer}", name, count)
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _count_row(prefix: str, of: str, name: str, count: int) -> list[InlineKeyboardButton]:
    marked = texts.BUTTON_PRAYER_MARKED.format(name=name, count=count)
    return [_button(marked, f"{prefix}:s:{of}"), _button(texts.BUTTON_UNDO, f"{prefix}:u:{of}")]


def morning_keyboard(
    tasks: Sequence[TaskBrief], yesterday: DaySummary | None
) -> InlineKeyboardMarkup | None:
    """The tasks of the day, then the prayers of yesterday that are not marked."""
    markup = task_list_keyboard(tasks)
    rows = [] if markup is None else markup.inline_keyboard
    if yesterday is not None:
        rows = [*rows, *_yesterday_rows(yesterday, yesterday.missed)]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def with_yesterday(
    markup: InlineKeyboardMarkup | None, yesterday: DaySummary
) -> InlineKeyboardMarkup | None:
    """The keyboard of a briefing with its prayers as they are now; the other rows stay."""
    rows: list[list[InlineKeyboardButton]] = []
    prayers: list[str] = []
    for row in markup.inline_keyboard if markup is not None else []:
        prefix, _, rest = (row[0].callback_data or "").partition(":")
        if prefix == "yday":
            prayers.append(rest.rpartition(":")[2])
        else:
            rows.append(row)
    rows += _yesterday_rows(yesterday, prayers)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _yesterday_rows(day: DaySummary, prayers: Sequence[str]) -> list[list[InlineKeyboardButton]]:
    """A row for each of the prayers; `yday:` buttons name the day they are of."""
    rows = []
    for prayer in prayers:
        name = texts.PRAYER_NAMES[day.key(prayer)]
        of = f"{day.on.isoformat()}:{prayer}"
        if day.marks[prayer] is not None:
            rows.append(_count_row("yday", of, name, day.count))
            continue
        in_time, made_up = texts.BUTTON_PRAYER_READ_IN_TIME, texts.BUTTON_PRAYER_MADE_UP
        if len(prayers) > 1:
            in_time = texts.BUTTON_PRAYER_DAY_ON_TIME.format(name=name)
            made_up = texts.BUTTON_PRAYER_MADE_UP_NAMED.format(name=name)
        rows.append([_button(in_time, f"yday:o:{of}"), _button(made_up, f"yday:q:{of}")])
    return rows


def prayers_today_keyboard(today: PrayerToday) -> InlineKeyboardMarkup | None:
    """A row for every prayer that has begun; `namaz:` buttons name the day they are of."""
    rows = []
    for line in today.lines:
        name = texts.PRAYER_NAMES[line.key]
        of = f"{today.summary.on.isoformat()}:{line.prayer}"
        if line.status is not None:
            rows.append(_marked_row(name, of, line.status))
        elif line.begun:
            rows.append([_button(texts.BUTTON_PRAYER_DAY_READ.format(name=name), f"namaz:m:{of}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _marked_row(name: str, of: str, status: MarkStatus) -> list[InlineKeyboardButton]:
    row = [_button(texts.BUTTON_PRAYER_DAY_UNDO.format(name=name), f"namaz:u:{of}")]
    if status == MarkStatus.QAZA:
        row.append(_button(texts.BUTTON_PRAYER_DAY_ON_TIME.format(name=name), f"namaz:t:{of}"))
    return row


def prayer_said_keyboard(
    day: date, prayer: str, name: str, status: MarkStatus
) -> InlineKeyboardMarkup:
    """Under a mark made by a phrase; a press turns the message into the day of `/namaz`."""
    row = _marked_row(name, f"{day.isoformat()}:{prayer}", status)
    return InlineKeyboardMarkup(inline_keyboard=[row])


def prayers_off_keyboard() -> InlineKeyboardMarkup:
    """«Включить» opens the settings of the prayers, switched on."""
    return InlineKeyboardMarkup(inline_keyboard=[[_button(texts.BUTTON_PRAYER_ON, "nmz:on:1")]])


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _prayer_back() -> list[InlineKeyboardButton]:
    return [_button(texts.BUTTON_BACK, "nmz:home")]


def draft_keyboard(draft: Draft) -> InlineKeyboardMarkup | None:
    """The link that carries the text, or else the chat of the recipient if there is one."""
    if draft.url is not None:
        label = texts.BUTTON_SEND_TO_CHAT if draft.username else texts.BUTTON_SEND_CHOOSE
        url = draft.url
    elif draft.chat_url is not None:
        label, url = texts.BUTTON_OPEN_CHAT, draft.chat_url
    else:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, url=url)]])


def recipient_pick_keyboard(
    pending_id: UUID, candidates: Sequence[RecipientBrief], *, event_id: int | None = None
) -> InlineKeyboardMarkup:
    """One button per recipient: `to:<pending>:<recipient>`.

    A delayed message (`event_id`) may also be cancelled here.
    """
    rows = [
        [
            InlineKeyboardButton(
                text=recipient_label(candidate.name, candidate.username),
                callback_data=f"to:{pending_id.hex}:{candidate.id}",
            )
        ]
        for candidate in candidates
    ]
    if event_id is not None:
        rows.append([_cancel_send(event_id)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_send_keyboard(event_id: int) -> InlineKeyboardMarkup:
    """`unsched:<event>` under a delayed message."""
    return InlineKeyboardMarkup(inline_keyboard=[[_cancel_send(event_id)]])


def _cancel_send(event_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=texts.BUTTON_CANCEL_SEND, callback_data=f"unsched:{event_id}")
