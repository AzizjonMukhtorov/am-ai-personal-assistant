"""Rendering of tasks as Telegram messages (HTML parse mode)."""

from collections.abc import Sequence
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app.bot import texts
from app.db.models import Task, TaskKind, TaskPriority, TaskStatus
from app.services.context import ProjectContext
from app.services.errors import InvalidInput
from app.services.recurrence import WEEKDAY_CODES, parse_rule
from app.services.results import TaskBrief, TaskList

WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
MONTH_NAMES = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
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
# Projects in one message and the longest line of one: together they fit Telegram.
PROJECTS_SHOWN = 20
PROJECT_LINE_MAX = 180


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
    lines = [f"{title}: <b>{escape(task.title)}</b>", f"📅 {due}", f"🏷 {escape(category)}"]
    if task.recurrence_rule:
        lines.append(f"🔁 {escape(describe_rule(task.recurrence_rule))}")
    if projects:
        lines.append("📁 " + ", ".join(escape(name) for name in projects))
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


def _list_item(number: int, task: TaskBrief, timezone: str) -> str:
    title = task.title
    if len(title) > LIST_TITLE_MAX:
        title = title[: LIST_TITLE_MAX - 1] + "…"
    details = [
        format_due(task.due_at, has_time=task.due_has_time, timezone=timezone)
        if task.due_at is not None
        else NO_DUE
    ]
    if task.overdue:
        details.append(OVERDUE)
    if task.status != TaskStatus.TODO:
        details.append(STATUS_LABELS[task.status])
    return f"{number}. <b>{escape(title)}</b>\n📅 " + " · ".join(details)
