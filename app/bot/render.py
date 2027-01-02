"""Rendering of tasks as Telegram messages (HTML parse mode)."""

import unicodedata
from collections.abc import Sequence
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.bot import texts
from app.config import TITLE_SHOWN_MAX
from app.db.models import MarkStatus, Task, TaskKind, TaskPriority, TaskStatus
from app.services.context import ProjectContext
from app.services.errors import InvalidInput
from app.services.prayer.marks import JUMA, MarkResult
from app.services.prayer.preferences import PrayerView
from app.services.prayer.reminders import PrayerReminder
from app.services.prayer.today import PrayerToday
from app.services.prayer.totals import PrayersYesterday, PrayerTotals
from app.services.prayer.wait import PrayerStart, PrayerWait
from app.services.recurrence import WEEKDAY_CODES, parse_rule
from app.services.results import (
    MISSING_PAGE,
    REFUSED_PAGE,
    DayPlan,
    DayReview,
    Draft,
    GroupCount,
    MessageSchedule,
    MonthlyReport,
    NotionDeletion,
    NotionField,
    NotionRefusal,
    NotionSchemaBreak,
    PeriodReport,
    RecipientChoice,
    Scheduled,
    SettingsView,
    TaskBrief,
    TaskList,
    WeeklyReport,
)
from app.text import MONTH_NAMES, MONTHS, shortened

WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
PRIORITY_LABELS = {
    TaskPriority.HIGH: "высокий",
    TaskPriority.MEDIUM: "средний",
    TaskPriority.LOW: "низкий",
}
STATUS_LABELS = {
    TaskStatus.TODO: "к выполнению",
    TaskStatus.IN_PROGRESS: "в работе",
    TaskStatus.DONE: "выполнена",
    TaskStatus.CANCELLED: "отменена",
}
NO_DUE = "без срока"
WEEKDAYS_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
FREQUENCIES = {
    "DAILY": ("каждый день", "дн."),
    "WEEKLY": ("каждую неделю", "нед."),
    "MONTHLY": ("каждый месяц", "мес."),
    "YEARLY": ("каждый год", "г."),
}
OVERDUE = "⚠️ просрочено"
# Longest title in a list: TASK_LIST_LIMIT of them fit one message.
LIST_TITLE_MAX = 100
# Records named in one message about what Notion refuses.
REFUSALS_SHOWN = 10
# Longest list of projects on a card: with the title and a heading it fits one message.
CARD_PROJECTS_MAX = 500
# Projects in one message and the longest line of one: together they fit Telegram.
PROJECTS_SHOWN = 20
PROJECT_LINE_MAX = 180
# The reports: groups of one kind, the longest name in it and the longest conclusion.
# Together they fit one message.
REPORT_GROUPS_SHOWN = 10
REPORT_NAME_MAX = 60
CONCLUSION_MAX = 1500


def format_due(due_at: datetime, *, has_time: bool, timezone: str) -> str:
    """Like `пятница, 18 декабря 2026, 15:00`; the time is omitted for date-only deadlines."""
    local = due_at.astimezone(ZoneInfo(timezone))
    text = f"{WEEKDAYS[local.weekday()]}, {local.day} {MONTHS[local.month - 1]} {local.year}"
    if has_time:
        text += f", {local:%H:%M}"
    return text


def describe_rule(rule: str) -> str:
    """The recurrence rule in words: `каждую неделю: пн, ср`."""
    try:
        parts = parse_rule(rule)
    except InvalidInput:
        return "повторяется"
    every, unit = FREQUENCIES[parts["FREQ"]]
    interval = parts.get("INTERVAL", "1")
    text = every if interval == "1" else f"раз в {interval} {unit}"
    text += _rule_days(parts)
    if until := parts.get("UNTIL"):
        text += f", до {until[6:8]}.{until[4:6]}.{until[:4]}"
    return text


def _rule_days(parts: dict[str, str]) -> str:
    """The days of the common rules; rare ones are only said to be special."""
    given = parts.keys() - {"FREQ", "INTERVAL", "UNTIL", "WKST"}
    days = parts.get("BYDAY", "").split(",")
    month_day = parts.get("BYMONTHDAY", "")
    if not given:
        return ""
    if given == {"BYDAY"} and all(day in WEEKDAY_CODES for day in days):
        return ": " + ", ".join(WEEKDAYS_SHORT[WEEKDAY_CODES.index(day)] for day in days)
    if given == {"BYMONTHDAY"} and month_day == "-1":
        return ": в последний день"
    if given == {"BYMONTHDAY"} and "-" not in month_day:
        return ": " + ", ".join(f"{day}-го" for day in month_day.split(","))
    if given == {"BYMONTH", "BYMONTHDAY"} and month_day.isdigit() and parts["BYMONTH"].isdigit():
        return f": {month_day} {MONTHS[int(parts['BYMONTH']) - 1]}"
    return ", по особому правилу"


def render_task_card(
    task: Task,
    *,
    category: str,
    timezone: str,
    projects: Sequence[str] = (),
) -> str:
    title = "🤝 Встреча" if task.kind == TaskKind.MEETING else "📌 Задача"
    due = (
        format_due(task.due_at, has_time=task.due_has_time, timezone=timezone)
        if task.due_at is not None
        else NO_DUE
    )
    name = escape(shortened(task.title, TITLE_SHOWN_MAX))
    lines = [f"{title}: <b>{name}</b>", f"📅 {due}", f"🏷 {escape(category)}"]
    if task.recurrence_rule:
        lines.append(f"🔁 {escape(describe_rule(task.recurrence_rule))}")
    if projects:
        lines.append("📁 " + escape(shortened(", ".join(projects), CARD_PROJECTS_MAX)))
    lines.append(f"⚡ Приоритет: {PRIORITY_LABELS[task.priority]}")
    if task.status != TaskStatus.TODO:
        lines.append(f"Статус: {STATUS_LABELS[task.status]}")
    return "\n".join(lines)


def render_task_list(found: TaskList) -> str:
    """Numbered tasks with due date and status; the numbers match the buttons."""
    if not found.tasks:
        return texts.NOTHING_FOUND
    count = len(found.tasks)
    header = texts.TASKS_FOUND_MORE if found.has_more else texts.TASKS_FOUND
    items = [_list_item(n, task, found.timezone) for n, task in enumerate(found.tasks, start=1)]
    return "\n\n".join([header.format(count=count), *items])


def render_done_tasks(
    items: Sequence[tuple[TaskBrief, Sequence[str]]], timezone: str, *, total: int, first: int = 1
) -> str:
    """Tasks made or changed by one message, each with its notes (HTML)."""
    lines = [
        "\n".join([_list_item(number, task, timezone), *notes])
        for number, (task, notes) in enumerate(items, start=first)
    ]
    header = [texts.TASKS_DONE.format(count=total)] if first == 1 else []
    return "\n\n".join([*header, *lines])


def render_day_plan(plan: DayPlan, prayers: PrayersYesterday | None = None) -> str:
    """The morning briefing; the numbers run through all groups and match the buttons."""
    text = _render_plan(plan)
    return text if prayers is None else f"{text}\n\n{_render_prayers_yesterday(prayers)}"


def _render_prayers_yesterday(prayers: PrayersYesterday) -> str:
    """«Вчера 4 из 5, нет Иши»."""
    summary = prayers.summary
    on = summary.on
    day = texts.PRAYER_YESTERDAY_DAY
    if not prayers.owners_yesterday:
        day = f"{on.day} {MONTHS[on.month - 1]}"
    line = texts.PRAYER_YESTERDAY.format(day=day, count=summary.count)
    names = [texts.PRAYER_NAMES_OF[summary.key(prayer)] for prayer in summary.missed]
    if not names:
        return line
    *most, last = names
    said = f"{', '.join(most)} и {last}" if most else last
    return line + texts.PRAYER_YESTERDAY_MISSED.format(names=said)


def _render_plan(plan: DayPlan) -> str:
    if not plan.tasks:
        return texts.MORNING_FREE
    parts = [texts.MORNING_BRIEFING]
    number = 1
    for title, tasks in (
        (texts.PLAN_OVERDUE, plan.overdue),
        (texts.PLAN_TODAY, plan.today),
        (texts.PLAN_MEETINGS, plan.meetings),
    ):
        if not tasks:
            continue
        lines = [title]
        for task in tasks:
            # Today's tasks need no date, and the overdue group no mark on every line.
            with_date = tasks is plan.overdue
            lines.append(_plan_item(number, task, plan.timezone, with_date=with_date))
            number += 1
        parts.append("\n".join(lines))
    if plan.has_more:
        parts.append(texts.PLAN_MORE.format(count=len(plan.tasks)))
    return "\n\n".join(parts)


def render_day_review(review: DayReview, *, late: bool = False) -> str:
    """The evening briefing; only what is left is numbered, as only it has buttons."""
    title = texts.EVENING_BRIEFING_LATE if late else texts.EVENING_BRIEFING
    if not review.tasks:
        return f"{title}\n{texts.EVENING_EMPTY}"
    parts = [title]
    if review.done:
        lines = [f"• {escape(_list_title(task))}" for task in review.done]
        parts.append("\n".join([texts.REVIEW_DONE, *lines]))
    if review.left:
        lines = [
            _plan_item(number, task, review.timezone, with_date=False)
            for number, task in enumerate(review.left, start=1)
        ]
        parts.append("\n".join([texts.REVIEW_LEFT, *lines]))
    if review.has_more:
        more = texts.PLAN_MORE.format(count=len(review.tasks))
        parts.append(f"{more} {texts.REVIEW_MORE_DONE}" if review.has_more_done else more)
    return "\n\n".join(parts)


def render_weekly_report(
    report: WeeklyReport, conclusion: str | None = None, prayers: PrayerTotals | None = None
) -> str:
    """The figures of the week and the model's conclusion, if there is one."""
    first, last = report.first_day, report.last_day
    title = (
        f"{texts.WEEKLY_REPORT}\n{first.day} {MONTHS[first.month - 1]} — "
        f"{last.day} {MONTHS[last.month - 1]}"
    )
    return _render_report(report, title, texts.WEEKLY_EMPTY, conclusion, prayers)


def render_monthly_report(
    report: MonthlyReport, conclusion: str | None = None, prayers: PrayerTotals | None = None
) -> str:
    """The figures of the month and the model's conclusion, if there is one."""
    month = report.first_day
    title = f"{texts.MONTHLY_REPORT}\n{MONTH_NAMES[month.month - 1].lower()} {month.year}"
    return _render_report(report, title, texts.MONTHLY_EMPTY, conclusion, prayers)


def _render_prayer_totals(prayers: PrayerTotals) -> str:
    """«31 из 35, вовремя 28, каза 3» and the streak; of a broken one nothing is said."""
    found = prayers.summary
    lines = [
        texts.PRAYER_TITLE,
        texts.PRAYER_TOTALS.format(
            count=found.count, total=found.total, on_time=found.on_time, qaza=found.qaza
        ),
    ]
    if prayers.streak:
        lines.append(texts.PRAYER_DAY_STREAK.format(days=days_in_words(prayers.streak)))
    return "\n".join(lines)


def _render_report(
    report: PeriodReport,
    title: str,
    empty: str,
    conclusion: str | None,
    prayers: PrayerTotals | None,
) -> str:
    totals = [] if prayers is None else [_render_prayer_totals(prayers)]
    if report.empty:
        return "\n\n".join([f"{title}\n{empty}", *totals])
    parts = [title, texts.REPORT_DONE.format(count=report.done)]
    for header, groups in (
        (texts.REPORT_CATEGORIES, report.by_category),
        (texts.REPORT_PROJECTS, report.by_project),
    ):
        if groups:
            parts.append(_report_groups(header, groups))
    parts.append(texts.REPORT_OVERDUE.format(count=report.overdue))
    if report.waiting:
        lines = [
            f"• {escape(shortened(task.title, REPORT_NAME_MAX))} — {task.days} дн."
            for task in report.waiting
        ]
        parts.append("\n".join([texts.REPORT_WAITING, *lines]))
    parts += totals
    if conclusion:
        text = escape(shortened(conclusion, CONCLUSION_MAX), quote=False)
        parts.append(f"{texts.REPORT_CONCLUSION}\n{text}")
    return "\n\n".join(parts)


def _report_groups(header: str, groups: Sequence[GroupCount]) -> str:
    lines = [header]
    for group in groups[:REPORT_GROUPS_SHOWN]:
        lines.append(f"• {escape(shortened(group.name, REPORT_NAME_MAX))} — {group.count}")
    if len(groups) > REPORT_GROUPS_SHOWN:
        lines.append(texts.REPORT_GROUPS_MORE.format(count=len(groups) - REPORT_GROUPS_SHOWN))
    return "\n".join(lines)


def render_projects(projects: Sequence[ProjectContext]) -> str:
    """Project names with their aliases and default category."""
    if not projects:
        return texts.NO_PROJECTS
    lines = [f"<b>{texts.PROJECTS_TITLE}</b>"]
    for project in projects[:PROJECTS_SHOWN]:
        line = project.name
        if project.category:
            line += f" · {project.category}"
        if project.aliases:
            line += f" · {', '.join(project.aliases)}"
        if len(line) > PROJECT_LINE_MAX:
            line = line[: PROJECT_LINE_MAX - 1] + "…"
        lines.append(f"📁 {escape(line)}")
    if len(projects) > PROJECTS_SHOWN:
        lines.append(texts.PROJECTS_MORE.format(count=len(projects) - PROJECTS_SHOWN))
    return "\n".join(lines)


def _plan_item(number: int, task: TaskBrief, timezone: str, *, with_date: bool) -> str:
    line = f"{number}. <b>{escape(_list_title(task))}</b>"
    if task.due_at is None:
        return line
    if with_date:
        return f"{line} · {format_due(task.due_at, has_time=task.due_has_time, timezone=timezone)}"
    if task.due_has_time:
        line += f" · {task.due_at.astimezone(ZoneInfo(timezone)):%H:%M}"
    return line


def _list_title(task: TaskBrief) -> str:
    return shortened(task.title, LIST_TITLE_MAX)


def _list_item(number: int, task: TaskBrief, timezone: str) -> str:
    details = [
        format_due(task.due_at, has_time=task.due_has_time, timezone=timezone)
        if task.due_at is not None
        else NO_DUE
    ]
    if task.overdue:
        details.append(OVERDUE)
    if task.status != TaskStatus.TODO:
        details.append(STATUS_LABELS[task.status])
    return f"{number}. <b>{escape(_list_title(task))}</b>\n📅 " + " · ".join(details)


def render_settings(view: SettingsView, *, notion_configured: bool | None = None) -> str:
    """The settings as `/settings` shows them (HTML).

    The Notion line needs to know whether the token is set; without that it is left out.
    """
    lines = [texts.SETTINGS_TITLE]
    for field, (label, _) in texts.SETTINGS_MESSAGES.items():
        message: MessageSchedule = getattr(view, field)
        at = f"{message.at:%H:%M}"
        if not message.enabled:
            value = texts.SETTINGS_OFF.format(at=at)
        elif field == "weekly_report":
            weekday = texts.SETTINGS_WEEKDAYS[view.weekly_report_weekday - 1]
            value = texts.SETTINGS_WEEKLY.format(weekday=weekday, at=at)
        elif field == "monthly_report":
            value = texts.SETTINGS_MONTHLY.format(day=view.monthly_report_day, at=at)
        else:
            value = at
        lines.append(f"{label}: {value}")
    lines.append(texts.SETTINGS_ZONE.format(zone=escape(view.timezone)))
    lines.append(texts.SETTINGS_LANGUAGE)
    if view.prayer_enabled:
        place = view.prayer_city or texts.PRAYER_POINT.lower()
        lines.append(texts.SETTINGS_PRAYER_ON.format(place=place))
    else:
        lines.append(texts.SETTINGS_PRAYER_OFF)
    if notion_configured is False:
        lines.append(texts.SETTINGS_NOTION_OFF)
    elif notion_configured and view.notion_broken:
        lines.append(texts.SETTINGS_NOTION_PAUSED)
        lines += [escape(_broken_field(each)) for each in view.notion_broken]
    elif notion_configured:
        connected = view.notion_connected
        lines.append(texts.SETTINGS_NOTION_ON if connected else texts.SETTINGS_NOTION_NOT_YET)
    lines.append(f"\n{texts.SETTINGS_HINT}")
    return "\n".join(lines)


def days_in_words(number: int) -> str:
    """«1 день», «2 дня», «5 дней»."""
    return _in_words(number, texts.DAY_FORMS)


def _in_words(number: int, forms: tuple[str, str, str]) -> str:
    one, few, many = forms
    if number % 100 in range(11, 15):
        return f"{number} {many}"
    last = number % 10
    return f"{number} {one if last == 1 else few if last in (2, 3, 4) else many}"


def render_prayer_reminder(reminder: PrayerReminder, timezone: str) -> str:
    """A reminder of a prayer (HTML), the times on the clocks of the owner.

    The first names the start and the jamaat, the second that the prayer is not marked and the
    streak; one that stands for both names the times and, if there is a streak, the second's line.
    """
    zone = ZoneInfo(timezone)
    name = texts.PRAYER_NAMES[reminder.key]
    lines = [texts.PRAYER_REMINDER_TITLE.format(name=name)]
    if reminder.first:
        start = f"{reminder.start.astimezone(zone):%H:%M}"
        lines.append(texts.PRAYER_REMINDER_START.format(time=start))
        if reminder.jamaat is not None:
            jamaat = f"{reminder.jamaat.astimezone(zone):%H:%M}"
            lines.append(texts.PRAYER_REMINDER_JAMAAT.format(time=jamaat))
    if reminder.second and (reminder.streak or not reminder.first):
        feminine = reminder.key in texts.FEMININE_PRAYERS
        line = texts.PRAYER_NOT_MARKED_FEMININE if feminine else texts.PRAYER_NOT_MARKED
        line = line.format(name=name)
        if reminder.streak:
            rest = line[0].lower() + line[1:]
            line = texts.PRAYER_STREAK.format(days=days_in_words(reminder.streak), rest=rest)
        lines.append(line)
    if reminder.preliminary:
        lines.append(texts.PRAYER_PRELIMINARY)
    return "\n".join(lines)


def render_prayers_today(today: PrayerToday) -> str:
    """The answer to `/namaz` (HTML), the times on the clocks of the owner."""
    zone = ZoneInfo(today.user_timezone)
    on = today.summary.on
    day = f"{WEEKDAYS[on.weekday()]}, {on.day} {MONTHS[on.month - 1]}"
    lines = [texts.PRAYER_DAY_TITLE.format(place=escape(today.place_name), day=day), ""]
    for prayer in today.lines:
        start = "—" if prayer.start is None else f"{prayer.start.astimezone(zone):%H:%M}"
        line = texts.PRAYER_DAY_LINE.format(
            icon=texts.PRAYER_DAY_ICONS[prayer.status],
            name=texts.PRAYER_NAMES[prayer.key],
            start=start,
        )
        if prayer.jamaat is not None:
            line += texts.PRAYER_DAY_JAMAAT.format(time=f"{prayer.jamaat.astimezone(zone):%H:%M}")
        if prayer.status == MarkStatus.QAZA:
            line += texts.PRAYER_DAY_QAZA
        lines.append(line)
    lines += [
        "",
        texts.PRAYER_DAY_COUNT.format(count=today.summary.count),
        texts.PRAYER_DAY_STREAK.format(days=days_in_words(today.streak)),
    ]
    if today.summary.paused:
        lines.append(texts.PRAYER_DAY_PAUSED)
    elif today.count_from is not None:
        if today.current and today.count_from == on + timedelta(days=1):
            begins = texts.PRAYER_COUNT_FROM_NEXT_FAJR
        else:  # from another day «the next Fajr» would be a wrong one
            first = today.count_from
            begins = texts.PRAYER_COUNT_FROM.format(day=f"{first.day} {MONTHS[first.month - 1]}")
        lines.append(texts.PRAYER_DAY_BEFORE_COUNT.format(begins=begins))
    if not today.has_times:
        lines.append(texts.PRAYER_DAY_NO_TIMES)
    else:
        if today.preliminary:
            lines.append(texts.PRAYER_PRELIMINARY)
        if today.place_timezone != today.user_timezone:
            lines.append(texts.PRAYER_ZONE_SHOWN.format(zone=escape(today.user_timezone)))
    return "\n".join(lines)


def prayer_key(result: MarkResult) -> str:
    """The name a marked prayer goes by: Juma for the Zuhr of a Friday."""
    return JUMA if result.day.juma and result.prayer == "zuhr" else result.prayer


def render_prayer_marked(result: MarkResult) -> str:
    """The answer to «прочитал аср» (HTML): the prayer, the count and the day it is of."""
    on = result.day.on
    name = texts.PRAYER_NAMES[prayer_key(result)]
    marked = texts.BUTTON_PRAYER_MARKED.format(name=name, count=result.day.count)
    if result.status == MarkStatus.QAZA:
        marked = texts.PRAYER_SAID_QAZA.format(marked=marked)
    return f"{marked}\n{WEEKDAYS[on.weekday()]}, {on.day} {MONTHS[on.month - 1]}"


def render_prayer_wait(wait: PrayerWait) -> str:
    """How long it is until a prayer (HTML), the times on the clocks of the owner."""
    begun, following = wait.begun, wait.following
    lines = []
    if begun is not None:
        feminine = begun.key in texts.FEMININE_PRAYERS
        line = texts.PRAYER_BEGUN_FEMININE if feminine else texts.PRAYER_BEGUN
        lines.append(line.format(name=texts.PRAYER_NAMES[begun.key], at=_start_at(begun, wait)))
    if following is not None and wait.minutes is not None:
        name = texts.PRAYER_NAMES_OF[following.key]
        if begun is not None and begun.key == following.key:
            feminine = following.key in texts.FEMININE_PRAYERS
            name = (texts.PRAYER_NEXT_FEMININE if feminine else texts.PRAYER_NEXT).format(name=name)
        left = _minutes_left(wait.minutes)
        lines.append(texts.PRAYER_LEFT.format(name=name, left=left, at=_start_at(following, wait)))
    else:
        line = texts.PRAYER_LEFT_NO_TIMES if begun is None else texts.PRAYER_LEFT_NO_NEXT
        lines.append(line.format(place=escape(wait.place_name)))
    shown = following or begun
    if shown is not None:
        if shown.preliminary:
            lines.append(texts.PRAYER_PRELIMINARY)
        if wait.place_timezone != wait.user_timezone:
            lines.append(texts.PRAYER_ZONE_SHOWN.format(zone=escape(wait.user_timezone)))
    return "\n".join(lines)


def _minutes_left(minutes: int) -> str:
    """«42 минуты», from an hour on «95 минут (1 ч 35 мин)» (the owner's decision)."""
    text = _in_words(minutes, texts.PRAYER_MINUTE_FORMS)
    hours, rest = divmod(minutes, 60)
    if not hours:
        return text
    return f"{text} ({hours} ч {rest} мин)" if rest else f"{text} ({hours} ч)"


def _start_at(start: PrayerStart, wait: PrayerWait) -> str:
    """«в 15:23», with the day if it is not today for the owner."""
    zone = ZoneInfo(wait.user_timezone)
    local = start.at.astimezone(zone)
    shift = (local.date() - wait.now.astimezone(zone).date()).days
    near = {0: texts.PRAYER_AT, 1: texts.PRAYER_AT_TOMORROW, -1: texts.PRAYER_AT_YESTERDAY}
    day = f"{local.day} {MONTHS[local.month - 1]}"
    return near.get(shift, texts.PRAYER_AT_DAY).format(time=f"{local:%H:%M}", day=day)


def _clock(moment: datetime | None, view: PrayerView) -> str:
    """A moment on the clocks of the owner."""
    if moment is None:
        return "—"
    return f"{moment.astimezone(ZoneInfo(view.user_timezone)):%H:%M}"


def _prayer_notes(view: PrayerView) -> list[str]:
    """What to know about the times shown."""
    if view.day is None:
        return [texts.PRAYER_NO_TIMES]
    notes = []
    if view.day.preliminary:
        notes.append(texts.PRAYER_PRELIMINARY)
    if view.zone_to_offer is not None:
        notes.append(texts.PRAYER_ZONE_SHOWN.format(zone=escape(view.user_timezone)))
    return notes


def render_prayer(view: PrayerView) -> str:
    """The settings of the prayers (HTML)."""
    lines = [
        texts.PRAYER_TITLE,
        texts.PRAYER_STATE_ON if view.enabled else texts.PRAYER_STATE_OFF,
        texts.PRAYER_PLACE.format(place=view.place_name),
    ]
    if not view.muted:
        lines.append(texts.PRAYER_REMINDERS_ALL)
    elif len(view.muted) == len(view.corrections):
        lines.append(texts.PRAYER_REMINDERS_NONE)
    else:
        names = ", ".join(texts.PRAYER_NAMES[prayer] for prayer in view.muted)
        lines.append(texts.PRAYER_REMINDERS_BUT.format(names=names))
    lines.append(render_prayer_pause(view))
    if view.place_timezone is None:
        lines.append(texts.PRAYER_ZONE_UNKNOWN)
    elif view.zone_to_offer is not None:
        lines.append(
            texts.PRAYER_ZONE_DIFFERS.format(
                place=escape(view.zone_to_offer), user=escape(view.user_timezone)
            )
        )
    return "\n".join(lines)


def render_prayer_pause(view: PrayerView) -> str:
    if view.paused_until is None:
        return texts.PRAYER_NOT_PAUSED
    return texts.PRAYER_PAUSED.format(day=f"{view.paused_until:%d.%m}")


def render_jamaat(view: PrayerView) -> str:
    """The jamaat of every prayer at the place (HTML)."""
    lines = [texts.PRAYER_JAMAAT_TITLE.format(place=view.place_name)]
    for key, moment in view.jamaat.items():
        lines.append(
            texts.PRAYER_JAMAAT_LINE.format(
                name=texts.PRAYER_NAMES[key],
                jamaat=texts.PRAYER_JAMAAT_NONE if moment is None else _clock(moment, view),
                start=_clock(view.starts[key], view),
            )
        )
    return "\n".join([*lines, texts.PRAYER_JUMA_NOTE, *_prayer_notes(view)])


def render_jamaat_card(view: PrayerView, key: str) -> str:
    """One prayer's jamaat with the bounds it must keep to (HTML)."""
    moment = view.jamaat[key]
    card = texts.PRAYER_JAMAAT_CARD.format(
        name=texts.PRAYER_NAMES[key],
        place=view.place_name,
        start=_clock(view.starts[key], view),
        end=_clock(view.ends[key], view),
        jamaat=texts.PRAYER_JAMAAT_NONE if moment is None else _clock(moment, view),
    )
    notes = [texts.PRAYER_JUMA_NOTE] if key == "juma" else []
    return "\n".join([card, *notes, *_prayer_notes(view)])


def render_corrections(view: PrayerView) -> str:
    lines = [texts.PRAYER_FIX_TITLE.format(place=view.place_name)]
    for prayer, minutes in view.corrections.items():
        lines.append(
            texts.PRAYER_FIX_LINE.format(
                name=texts.PRAYER_NAMES[prayer],
                start=_clock(view.starts[prayer], view),
                minutes=f"{minutes:+}" if minutes else "0",
            )
        )
    return "\n".join([*lines, *_prayer_notes(view)])


def render_prayer_reminders(view: PrayerView) -> str:
    lines = [texts.PRAYER_REM_TITLE]
    for prayer in view.corrections:
        name = texts.PRAYER_REM_ZUHR if prayer == "zuhr" else texts.PRAYER_NAMES[prayer]
        state = texts.PRAYER_REM_OFF if prayer in view.muted else texts.PRAYER_REM_ON
        lines.append(texts.PRAYER_REM_LINE.format(name=name, state=state))
    return "\n".join(lines)


def render_deletion(question: NotionDeletion) -> str:
    """Whether to delete the tasks whose pages are in the trash of Notion, as plain text."""
    titles = question.titles
    lines = [texts.NOTION_DELETION.format(count=len(titles))]
    for title in titles[:REFUSALS_SHOWN]:
        lines.append(texts.NOTION_DELETION_TASK.format(name=shortened(title, LIST_TITLE_MAX)))
    if len(titles) > REFUSALS_SHOWN:
        lines.append(texts.NOTION_REFUSED_MORE.format(count=len(titles) - REFUSALS_SHOWN))
    lines.append(f"\n{texts.NOTION_DELETION_HINT}")
    return "\n".join(lines)


def render_schema_break(found: NotionSchemaBreak) -> str:
    """Which fields stop the sync with Notion, as plain text."""
    return _paused(texts.NOTION_PAUSED, found.fields, texts.NOTION_PAUSED_HINT)


def render_paused_check(fields: Sequence[NotionField]) -> str:
    """The answer to a check of Notion while the sync is paused, as plain text."""
    return _paused(texts.NOTION_CHECKED_PAUSED, fields, texts.NOTION_PAUSED_CHECK_HINT)


def _paused(head: str, fields: Sequence[NotionField], hint: str) -> str:
    return "\n".join([head, *map(_broken_field, fields), f"\n{hint}"])


def _broken_field(each: NotionField) -> str:
    """One field as plain text."""
    types = texts.NOTION_FIELD_TYPES
    if each.problem == "type":
        line = texts.NOTION_FIELD_TYPE
    elif each.problem == "target":
        line = texts.NOTION_FIELD_TARGET
    elif each.problem == "other":
        line = texts.NOTION_FIELD_OTHER
    elif each.renamed:
        line = texts.NOTION_FIELD_RENAMED
    else:
        line = texts.NOTION_FIELD_MISSING
    return line.format(
        base=each.base,
        field=each.field,
        renamed=shortened(each.renamed or "", LIST_TITLE_MAX),
        was=each.was,
        found=types.get(each.found or "", each.found),
        expected=types.get(each.expected, each.expected),
    )


def render_refusals(refusals: Sequence[NotionRefusal]) -> str:
    """What Notion does not take, as plain text."""
    lines = [texts.NOTION_REFUSED]
    words = {REFUSED_PAGE: texts.NOTION_REFUSED_PAGE, MISSING_PAGE: texts.NOTION_MISSING_PAGE}
    for refusal in refusals[:REFUSALS_SHOWN]:
        is_task = refusal.entity_type == "task"
        line = texts.NOTION_REFUSED_TASK if is_task else texts.NOTION_REFUSED_PROJECT
        what = ", ".join(words.get(name, name) for name in refusal.what)
        lines.append(line.format(name=shortened(refusal.name, LIST_TITLE_MAX), what=what))
    if len(refusals) > REFUSALS_SHOWN:
        lines.append(texts.NOTION_REFUSED_MORE.format(count=len(refusals) - REFUSALS_SHOWN))
    lines.append(f"\n{texts.NOTION_REFUSED_HINT}")
    return "\n".join(lines)


def recipient_label(name: str, username: str | None) -> str:
    return f"{name} (@{username})" if username else name


def render_draft(draft: Draft, limit: int, *, apart: bool = False) -> list[str]:
    """One message with the draft, or a header and the text apart: nothing is cut.

    `limit` is Telegram's, which counts an emoji as two; a longer text takes more messages.
    `apart` keeps the header by itself even if there is room.

    A text without its link is preformatted, so that a tap copies it.
    """
    header = texts.DRAFT_HEADER_VERBATIM if draft.verbatim else texts.DRAFT_HEADER
    header = header.format(who=recipient_label(draft.recipient, draft.username))
    notes = []
    if draft.due is not None:
        due = format_due(draft.due, has_time=True, timezone=draft.timezone)
        note = texts.DELAYED_LATE if draft.late else texts.DELAYED_NOW
        notes.append(note.format(when=due))
    if draft.missing is not None:
        missing = texts.DELAYED_GONE if draft.missing == "gone" else texts.DELAYED_NOT_CHOSEN
        notes.append(missing)
    if draft.later:
        notes.append(texts.DRAFT_LATER)
    if draft.past:
        notes.append(texts.DRAFT_PAST)
    if draft.reworded:
        notes.insert(0, texts.DRAFT_REWORDED)
    header = "\n\n".join([*notes, header])
    if draft.url is None:
        copied = [f"<pre>{escape(part)}</pre>" for part in split_text(draft.text, limit)]
        return [escape(f"{header}\n{texts.DRAFT_TOO_LONG}"), *copied]
    return _with_text(header, draft.text, limit, apart=apart)


def render_scheduled(scheduled: Scheduled, limit: int) -> list[str]:
    """When the draft will come, for whom, and its text."""
    header = texts.SCHEDULED_VERBATIM if scheduled.verbatim else texts.SCHEDULED
    header = header.format(
        when=format_due(scheduled.run_at, has_time=True, timezone=scheduled.timezone),
        who=recipient_label(scheduled.recipient, scheduled.username),
    )
    if scheduled.reworded:
        header = f"{texts.DRAFT_REWORDED}\n\n{header}"
    return _with_text(header, scheduled.text, limit)


def render_delayed_whom(choice: RecipientChoice, query: str, limit: int) -> list[str]:
    """Who a delayed message is for; `query` is the name as it is to be shown."""
    assert choice.run_at is not None
    header = texts.DELAYED_WHOM.format(
        when=format_due(choice.run_at, has_time=True, timezone=choice.timezone), query=query
    )
    if choice.has_more:
        header += f"\n{texts.DRAFT_WHOM_MORE}"
    return _with_text(header, choice.text, limit)


def _with_text(header: str, text: str, limit: int, *, apart: bool = False) -> list[str]:
    if not apart and telegram_length(header) + 2 + telegram_length(text) <= limit:
        return [f"{escape(header)}\n\n{escape(text)}"]
    return [escape(header), *(escape(part) for part in split_text(text, limit))]


def telegram_length(text: str) -> int:
    """The length as Telegram counts it, in UTF-16 units: most emoji are two."""
    return len(text) + sum(char > "\uffff" for char in text)


def split_text(text: str, limit: int) -> list[str]:
    """Parts of at most `limit` as Telegram counts; joined, they are the text.

    Cut after a line, else after a word, else between characters. A part with nothing to
    see is dropped: Telegram takes no such message.
    """
    parts = []
    while telegram_length(text) > limit:
        end = size = 0
        while size + telegram_length(text[end]) <= limit:
            size += telegram_length(text[end])
            end += 1
        half = end // 2
        cut = max(text.rfind("\n", half, end), 0) or max(text.rfind(" ", half, end), 0)
        end = cut + 1 if cut else _between_characters(text, end)
        parts.append(text[:end])
        text = text[end:]
    return [part for part in [*parts, text] if part.strip()]


def _between_characters(text: str, end: int) -> int:
    """`end`, or a little before it so as not to break an emoji made of several signs."""
    for at in range(end, max(end - 20, 1), -1):
        joined = text[at - 1] == "\u200d" or text[at] == "\u200d"
        skin = "\U0001f3fb" <= text[at] <= "\U0001f3ff"
        if not joined and not skin and not unicodedata.category(text[at]).startswith("M"):
            return at
    return end
