"""Ready-made task lists behind the bot's commands; the AI model is not involved."""

from datetime import timedelta
from enum import StrEnum

from app.services.assistant import CallOutcome, find_tasks
from app.services.dates import user_timezone
from app.services.dialog.service import remember_results
from app.services.results import TaskList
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
