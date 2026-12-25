"""The weekly report: figures from the database and a short conclusion of the model."""

import logging
from datetime import datetime, timedelta

from app.ai.client import AIClient
from app.ai.prompts import build_report_messages
from app.db.models import TaskStatus
from app.services.dates import user_timezone
from app.services.results import GroupCount, WaitingTask, WeeklyReport
from app.services.tasks.repository import OPEN_STATUSES, TaskFilter
from app.services.uow import UnitOfWork

WEEK = timedelta(days=7)
# How many of the longest waiting tasks the report names.
WAITING_SHOWN = 3

logger = logging.getLogger(__name__)


async def weekly_report(uow: UnitOfWork, until: datetime) -> WeeklyReport:
    """The user's seven days that end at `until`.

    Done are the tasks completed from `until - 7 days` up to `until`, whatever their due
    date, so two reports in a row neither lose nor repeat one. Overdue and waiting are the
    open tasks as they are now.
    """
    zone = await user_timezone(uow)
    now = uow.clock.now()
    end = until.astimezone(zone)
    start = end - WEEK
    completed = TaskFilter(completed_from=start, completed_before=end, statuses=(TaskStatus.DONE,))

    categories = {category.id: category.name for category in await uow.categories.list_all()}
    by_category = await uow.tasks.count_by_category(completed)
    by_project = await uow.tasks.count_by_project(completed)
    projects = {p.id: p.name for p in await uow.projects.get_many(list(by_project))}
    today = now.astimezone(zone).date()
    return WeeklyReport(
        first_day=start.date(),
        last_day=end.date(),
        done=await uow.tasks.count(completed),
        by_category=_groups(categories, by_category),
        by_project=_groups(projects, by_project),
        overdue=await uow.tasks.count(TaskFilter(due_before=now, statuses=OPEN_STATUSES)),
        waiting=[
            WaitingTask(
                title=task.title, days=(today - task.created_at.astimezone(zone).date()).days
            )
            for task in await uow.tasks.oldest_open(WAITING_SHOWN)
        ],
    )


async def conclusion(ai: AIClient, report: WeeklyReport) -> str | None:
    """The model's few words about the week; None if it could not say anything."""
    try:
        reply = await ai.complete(build_report_messages(report), [])
    except Exception as exc:  # noqa: BLE001 - the report must come without it
        logger.warning("no conclusion for the report: %s", type(exc).__name__)
        return None
    if not reply.ok:
        return None
    return (reply.text or "").strip() or None


def _groups(names: dict[int, str], counts: dict[int, int]) -> list[GroupCount]:
    """Named counts, the biggest first."""
    groups = [GroupCount(name=names.get(key, ""), count=count) for key, count in counts.items()]
    return sorted(groups, key=lambda group: (-group.count, group.name.casefold()))
