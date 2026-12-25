"""Ready-made task lists behind the bot's commands and scheduled messages, without the model."""

from datetime import date, datetime, time, timedelta
from enum import StrEnum

from app.config import TASK_LIST_LIMIT
from app.db.models import TaskKind, TaskStatus
from app.services.assistant import CallOutcome, find_tasks, task_brief
from app.services.dates import user_timezone
from app.services.dialog.service import remember_results
from app.services.results import DayPlan, DayReview, TaskBrief, TaskList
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


async def deadlines_after(uow: UnitOfWork, evening: date) -> TaskList:
    """Open tasks due on the local day after `evening`, remembered in the dialog if any.

    Meetings have their own reminder; so do tasks with one the owner asked for, and that
    wish is stronger than this rule.
    """
    zone = await user_timezone(uow)
    day = evening + timedelta(days=1)
    tasks = await uow.tasks.find(
        TaskFilter(
            due_from=datetime.combine(day, time.min, tzinfo=zone),
            due_before=datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone),
            statuses=OPEN_STATUSES,
            kind=TaskKind.TASK,
            not_reminded_at=uow.clock.now(),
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


async def day_plan(uow: UnitOfWork) -> DayPlan:
    """The user's local day: overdue tasks, today's deadlines and meetings, if any remembered.

    Overdue is what was due before today, except meetings: a past one can no longer be held
    and stays only in the overdue list. Tasks go by priority, meetings by time. When there are
    more than TASK_LIST_LIMIT, today's are kept and overdue ones take the room left.
    """
    zone = await user_timezone(uow)
    today = uow.clock.now().astimezone(zone).date()
    start = datetime.combine(today, time.min, tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)

    room = TASK_LIST_LIMIT
    has_more = False

    async def take(criteria: TaskFilter) -> list[TaskBrief]:
        nonlocal room, has_more
        found = await uow.tasks.find(criteria, room + 1)
        has_more = has_more or len(found) > room
        shown = [task_brief(uow, task) for task in found[:room]]
        room -= len(shown)
        return shown

    meetings = await take(
        TaskFilter(due_from=start, due_before=end, statuses=OPEN_STATUSES, kind=TaskKind.MEETING)
    )
    due_today = await take(
        TaskFilter(
            due_from=start,
            due_before=end,
            statuses=OPEN_STATUSES,
            kind=TaskKind.TASK,
            by_priority=True,
        )
    )
    overdue = await take(
        TaskFilter(due_before=start, statuses=OPEN_STATUSES, kind=TaskKind.TASK, by_priority=True)
    )
    plan = DayPlan(
        overdue=overdue,
        today=due_today,
        meetings=meetings,
        timezone=zone.key,
        has_more=has_more,
    )
    if plan.tasks:
        shown = TaskList(tasks=plan.tasks, timezone=plan.timezone, has_more=has_more)
        await remember_results(uow, [CallOutcome(tool="search_tasks", result=shown)])
    return plan


async def day_review(uow: UnitOfWork, day: date) -> DayReview:
    """The user's local day `day` in the evening, remembered in the dialog if not empty.

    Left are the open tasks and meetings due that day, by priority; done are those completed
    during it, whatever their due date. When there are more than TASK_LIST_LIMIT, what is
    left is kept and the done ones take the room that remains.
    """
    zone = await user_timezone(uow)
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    left = await uow.tasks.find(
        TaskFilter(due_from=start, due_before=end, statuses=OPEN_STATUSES, by_priority=True),
        TASK_LIST_LIMIT + 1,
    )
    room = max(TASK_LIST_LIMIT - len(left), 0)
    done = await uow.tasks.find(
        TaskFilter(completed_from=start, completed_before=end, statuses=(TaskStatus.DONE,)),
        room + 1,
    )
    review = DayReview(
        left=[task_brief(uow, task) for task in left[:TASK_LIST_LIMIT]],
        done=[task_brief(uow, task) for task in done[:room]],
        timezone=zone.key,
        has_more=len(left) > TASK_LIST_LIMIT or len(done) > room,
        has_more_done=len(done) > room,
    )
    if review.tasks:
        shown = TaskList(tasks=review.tasks, timezone=zone.key, has_more=review.has_more)
        await remember_results(uow, [CallOutcome(tool="search_tasks", result=shown)])
    return review
