"""Rendering of tasks as Telegram messages (HTML parse mode)."""

from collections.abc import Sequence
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app.bot import texts
from app.db.models import Task, TaskKind, TaskPriority, TaskStatus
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
OVERDUE = "⚠️ просрочено"
# Longest title in a list: TASK_LIST_LIMIT of them fit one message.
LIST_TITLE_MAX = 100


def format_due(due_at: datetime, *, has_time: bool, timezone: str) -> str:
    """Like `пятница, 18 декабря 2026, 15:00`; the time is omitted for date-only deadlines."""
    local = due_at.astimezone(ZoneInfo(timezone))
    text = f"{WEEKDAYS[local.weekday()]}, {local.day} {MONTHS[local.month - 1]} {local.year}"
    if has_time:
        text += f", {local:%H:%M}"
    return text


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
