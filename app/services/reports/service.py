"""The weekly and monthly reports: figures from the database and a short conclusion."""

import logging
from datetime import datetime, time, timedelta
from typing import Any

from app.ai.broken import is_error_text
from app.ai.client import AIClient
from app.ai.prompts import build_report_messages
from app.db.models import TaskStatus
from app.services.dates import user_timezone
from app.services.results import (
    GroupCount,
    MonthlyReport,
    PeriodReport,
    WaitingTask,
    WeeklyReport,
)
from app.services.tasks.repository import OPEN_STATUSES, TaskFilter
from app.services.uow import UnitOfWork

WEEK = timedelta(days=7)
# How many of the longest waiting tasks the report names.
WAITING_SHOWN = 3

logger = logging.getLogger(__name__)


async def weekly_report(uow: UnitOfWork, until: datetime) -> WeeklyReport:
    """The user's seven days that end at `until`.

    Done are the tasks completed from `until - 7 days` up to `until`, whatever their due
    date, so two reports in a row neither lose nor repeat one.
    """
    end = until.astimezone(await user_timezone(uow))
    start = end - WEEK
    return WeeklyReport(
        first_day=start.date(), last_day=end.date(), **await _figures(uow, start, end)
    )


async def monthly_report(uow: UnitOfWork, until: datetime) -> MonthlyReport:
    """The user's calendar month before the month of `until`."""
    zone = await user_timezone(uow)
    end = datetime.combine(until.astimezone(zone).date().replace(day=1), time(), tzinfo=zone)
    last_day = end.date() - timedelta(days=1)
    start = datetime.combine(last_day.replace(day=1), time(), tzinfo=zone)
    return MonthlyReport(
        first_day=start.date(), last_day=last_day, **await _figures(uow, start, end)
    )


async def _figures(uow: UnitOfWork, start: datetime, end: datetime) -> dict[str, Any]:
    """What was completed from `start` up to `end`, and what is open now.

    Overdue and waiting are the open tasks as they are now.
    """
    zone = await user_timezone(uow)
    now = uow.clock.now()
    completed = TaskFilter(completed_from=start, completed_before=end, statuses=(TaskStatus.DONE,))

    categories = {category.id: category.name for category in await uow.categories.list_all()}
    by_category = await uow.tasks.count_by_category(completed)
    by_project = await uow.tasks.count_by_project(completed)
    projects = {p.id: p.name for p in await uow.projects.get_many(list(by_project))}
    today = now.astimezone(zone).date()
    return {
        "done": await uow.tasks.count(completed),
        "by_category": _groups(categories, by_category),
        "by_project": _groups(projects, by_project),
        "overdue": await uow.tasks.count(TaskFilter(due_before=now, statuses=OPEN_STATUSES)),
        "waiting": [
            WaitingTask(
                title=task.title, days=(today - task.created_at.astimezone(zone).date()).days
            )
            for task in await uow.tasks.oldest_open(WAITING_SHOWN)
        ],
    }


async def conclusion(ai: AIClient, report: PeriodReport) -> str | None:
    """The model's few words about the period; None if it could not say anything."""
    try:
        reply = await ai.complete(build_report_messages(report), [])
    except Exception as exc:  # noqa: BLE001 - the report must come without it
        logger.warning("no conclusion for the report: %s", type(exc).__name__)
        return None
    if not reply.ok:
        return None
    if is_error_text(reply.text):
        logger.warning("no conclusion for the report: the model gave an error text")
        return None
    return (reply.text or "").strip() or None


def _groups(names: dict[int, str], counts: dict[int, int]) -> list[GroupCount]:
    """Named counts, the biggest first."""
    groups = [GroupCount(name=names.get(key, ""), count=count) for key, count in counts.items()]
    return sorted(groups, key=lambda group: (-group.count, group.name.casefold()))
