"""Rendering of tasks as Telegram messages (HTML parse mode)."""

from collections.abc import Sequence
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app.db.models import Task, TaskKind, TaskPriority, TaskStatus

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
