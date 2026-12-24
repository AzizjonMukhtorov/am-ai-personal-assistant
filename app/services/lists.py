"""Ready-made task lists behind the bot's commands and scheduled messages, without the model."""

from datetime import datetime, time, timedelta
from enum import StrEnum

from app.config import TASK_LIST_LIMIT
from app.db.models import TaskKind
from app.services.assistant import CallOutcome, find_tasks, task_brief
from app.services.dates import user_timezone
from app.services.dialog.service import remember_results
from app.services.results import TaskList
from app.services.tasks.repository import OPEN_STATUSES, TaskFilter
from app.services.tools import Period, SearchStatus, SearchTasksArgs
from app.services.uow import UnitOfWork

WEEK_DAYS = 7


class ListName(StrEnum):
    TODAY = "today"
    WEEK = "week"  # today and the six days after it
    OVERDUE = "overdue"
    TASKS = "tasks"  # every open task


async def open_list(uow: UnitOfWork, name: ListName) -> TaskList:
    """The user's open tasks of the list, remembered in the dialog like a search result."""
    status: list[SearchStatus] = ["todo", "in_progress"]
    period = None
    if name is ListName.OVERDUE:
        status = ["overdue"]
    elif name in (ListName.TODAY, ListName.WEEK):
        today = uow.clock.now().astimezone(await user_timezone(uow)).date()
        last = today + timedelta(days=WEEK_DAYS - 1 if name is ListName.WEEK else 0)
        period = Period.model_validate({"from": today.isoformat(), "to": last.isoformat()})
    found = await find_tasks(uow, SearchTasksArgs(status=status, period=period))
    await remember_results(uow, [CallOutcome(tool="search_tasks", result=found)])
    return found


async def deadlines_tomorrow(uow: UnitOfWork) -> TaskList:
    """Open tasks due on the user's next local day, remembered in the dialog if any.

    Meetings have their own reminder; so do tasks with one the owner asked for, and that
    wish is stronger than this rule.
    """
    zone = await user_timezone(uow)
    tomorrow = uow.clock.now().astimezone(zone).date() + timedelta(days=1)
    tasks = await uow.tasks.find(
        TaskFilter(
            due_from=datetime.combine(tomorrow, time.min, tzinfo=zone),
            due_before=datetime.combine(tomorrow + timedelta(days=1), time.min, tzinfo=zone),
            statuses=OPEN_STATUSES,
            kind=TaskKind.TASK,
            without_explicit_reminders=True,
        ),
        TASK_LIST_LIMIT + 1,
    )
    found = TaskList(
        tasks=[task_brief(uow, task) for task in tasks[:TASK_LIST_LIMIT]],
        timezone=zone.key,
        has_more=len(tasks) > TASK_LIST_LIMIT,
    )
    if found.tasks:
        await remember_results(uow, [CallOutcome(tool="search_tasks", result=found)])
    return found
