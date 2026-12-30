"""Task queries, always limited to one user."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import SIMILAR_SCAN
from app.db.models import Reminder, Task, TaskKind, TaskProject, TaskStatus
from app.services.reminders.conditions import in_force

OPEN_STATUSES = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)


@dataclass(frozen=True)
class TaskFilter:
    """Conditions of `TaskRepository.find`; empty ones do not filter."""

    due_from: datetime | None = None  # inclusive
    due_before: datetime | None = None  # exclusive
    completed_from: datetime | None = None  # inclusive
    completed_before: datetime | None = None  # exclusive
    statuses: Sequence[TaskStatus] = ()
    # Open tasks due before this moment, in addition to `statuses`.
    overdue_at: datetime | None = None
    project_ids: Sequence[int] = ()
    category_ids: Sequence[int] = ()
    keywords: str | None = None
    kind: TaskKind | None = None
    # Leave out tasks with a reminder the owner asked for that is in force at this moment.
    not_reminded_at: datetime | None = None
    # Highest priority first, then by due date; without keywords only.
    by_priority: bool = False


def _title_matches(tsquery: ColumnElement[Any]) -> ColumnElement[bool]:
    return func.to_tsvector("russian", Task.title).bool_op("@@")(tsquery)


class TaskRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, task: Task) -> None:
        if task.user_id is None:
            task.user_id = self._user_id
        elif task.user_id != self._user_id:
            raise ValueError("task belongs to another user")
        self._session.add(task)

    async def get(self, task_id: int) -> Task | None:
        """The user's task, archived ones included; None if missing or foreign."""
        result = await self._session.execute(
            select(Task).where(Task.id == task_id, Task.user_id == self._user_id)
        )
        return result.scalar_one_or_none()

    async def get_active(self, task_id: int) -> Task | None:
        """The user's task unless it is archived; locked until the transaction ends."""
        result = await self._session.execute(
            select(Task)
            .where(Task.id == task_id, Task.user_id == self._user_id, Task.archived_at.is_(None))
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_for_update(self, task_id: int) -> Task | None:
        """The user's task, archived ones included; locked until the transaction ends."""
        result = await self._session.execute(
            select(Task).where(Task.id == task_id, Task.user_id == self._user_id).with_for_update()
        )
        return result.scalar_one_or_none()

    async def created_in_minute(self, moment: datetime) -> bool:
        """Whether a task of the user, archived ones included, was created in this minute."""
        start = moment.replace(second=0, microsecond=0)
        found = await self._session.scalar(
            select(Task.id)
            .where(
                Task.user_id == self._user_id,
                Task.created_at >= start,
                Task.created_at < start + timedelta(minutes=1),
            )
            .limit(1)
        )
        return found is not None

    async def next_instance(self, task_id: int) -> Task | None:
        """The task made when this recurring one was completed, unless archived; locked."""
        result = await self._session.scalars(
            select(Task)
            .where(
                Task.recurrence_parent_id == task_id,
                Task.user_id == self._user_id,
                Task.archived_at.is_(None),
            )
            .order_by(Task.id)
            .limit(1)
            .with_for_update()
        )
        return result.first()

    async def lock_days(self) -> list[tuple[int, datetime]]:
        """ID and due date of every task due on a day without a time, archived ones too; locked."""
        rows = await self._session.execute(
            select(Task.id, Task.due_at)
            .where(
                Task.user_id == self._user_id,
                Task.due_at.is_not(None),
                Task.due_has_time.is_(False),
            )
            .order_by(Task.id)
            .with_for_update()
        )
        return [(task_id, due_at) for task_id, due_at in rows if due_at is not None]

    async def set_day(self, task_ids: Sequence[int], due_at: datetime) -> None:
        """Store another moment for the same date; `updated_at` stays, it is no user edit."""
        await self._session.execute(
            update(Task)
            .where(Task.id.in_(task_ids), Task.user_id == self._user_id)
            .values(due_at=due_at, updated_at=Task.updated_at)
            .execution_options(synchronize_session="fetch")
        )

    async def mark_due_asked(self, task_id: int, at: datetime) -> None:
        """Note that the bot asked for the due date; `updated_at` stays, it is no user edit."""
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id, Task.user_id == self._user_id)
            .values(due_asked_at=at, updated_at=Task.updated_at)
            .execution_options(synchronize_session="fetch")
        )

    async def close_due_question(self, task_id: int, at: datetime) -> None:
        """Note that the due date question is closed; `updated_at` stays, as when asking."""
        await self._session.execute(
            update(Task)
            .where(
                Task.id == task_id,
                Task.user_id == self._user_id,
                Task.due_question_closed_at.is_(None),
            )
            .values(due_question_closed_at=at, updated_at=Task.updated_at)
            .execution_options(synchronize_session="fetch")
        )

    async def awaiting_due(self, since: datetime) -> Task | None:
        """The latest open task asked about since `since`, not closed, still without a due date."""
        result = await self._session.execute(
            select(Task)
            .where(
                Task.user_id == self._user_id,
                Task.due_asked_at >= since,
                Task.due_question_closed_at.is_(None),
                Task.due_at.is_(None),
                Task.archived_at.is_(None),
                Task.status.in_(OPEN_STATUSES),
            )
            .order_by(Task.due_asked_at.desc(), Task.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def search(self, query: str, limit: int, *, title_only: bool = False) -> list[Task]:
        """Active tasks whose title or description match every word of `query`, best first.

        With `title_only` the title alone must match.
        """
        tsquery = func.plainto_tsquery("russian", query)
        in_title = [_title_matches(tsquery)] if title_only else []
        result = await self._session.scalars(
            select(Task)
            .where(
                Task.user_id == self._user_id,
                Task.archived_at.is_(None),
                Task.search_vector.bool_op("@@")(tsquery),
                *in_title,
            )
            .order_by(func.ts_rank(Task.search_vector, tsquery).desc(), Task.id.desc())
            .limit(limit)
        )
        return list(result)

    async def titles(self, statuses: Sequence[TaskStatus] = ()) -> list[tuple[int, str]]:
        """ID and title of the active tasks, newest first; only of these statuses if given."""
        query = select(Task.id, Task.title).where(
            Task.user_id == self._user_id, Task.archived_at.is_(None)
        )
        if statuses:
            query = query.where(Task.status.in_(statuses))
        rows = await self._session.execute(query.order_by(Task.id.desc()).limit(SIMILAR_SCAN))
        return [(task_id, title) for task_id, title in rows]

    async def find(self, criteria: TaskFilter, limit: int) -> list[Task]:
        """Active tasks matching all `criteria`, soonest due date first.

        With keywords: title matches first, then the best match.
        """
        query = self._filtered(select(Task), criteria)
        if criteria.keywords is not None:
            tsquery = func.plainto_tsquery("russian", criteria.keywords)
            query = query.order_by(
                _title_matches(tsquery).desc(),
                func.ts_rank(Task.search_vector, tsquery).desc(),
                Task.id.desc(),
            )
        else:
            if criteria.by_priority:  # the enum is declared from high to low
                query = query.order_by(Task.priority)
            query = query.order_by(Task.due_at.asc().nulls_last(), Task.id)
        return list(await self._session.scalars(query.limit(limit)))

    async def count(self, criteria: TaskFilter) -> int:
        """How many active tasks match all `criteria`."""
        query = self._filtered(select(func.count()).select_from(Task), criteria)
        return await self._session.scalar(query) or 0

    async def count_by_category(self, criteria: TaskFilter) -> dict[int, int]:
        """Matching active tasks per category ID."""
        query = self._filtered(select(Task.category_id, func.count()), criteria)
        rows = await self._session.execute(query.group_by(Task.category_id))
        return {category_id: count for category_id, count in rows}

    async def count_by_project(self, criteria: TaskFilter) -> dict[int, int]:
        """Matching active tasks per project ID; a task counts in each of its projects."""
        query = select(TaskProject.project_id, func.count()).join(
            Task, and_(Task.id == TaskProject.task_id, Task.user_id == TaskProject.user_id)
        )
        query = self._filtered(query, criteria).group_by(TaskProject.project_id)
        return {project_id: count for project_id, count in await self._session.execute(query)}

    async def oldest_open(self, limit: int) -> list[Task]:
        """Open active tasks, the longest waiting first."""
        query = self._filtered(select(Task), TaskFilter(statuses=OPEN_STATUSES))
        return list(
            await self._session.scalars(query.order_by(Task.created_at, Task.id).limit(limit))
        )

    def _filtered[Query: Select[*tuple[Any, ...]]](
        self, query: Query, criteria: TaskFilter
    ) -> Query:
        """`query` limited to the user's active tasks matching all `criteria`."""
        query = query.where(Task.user_id == self._user_id, Task.archived_at.is_(None))
        if criteria.due_from is not None:
            query = query.where(Task.due_at >= criteria.due_from)
        if criteria.due_before is not None:
            query = query.where(Task.due_at < criteria.due_before)
        if criteria.completed_from is not None:
            query = query.where(Task.completed_at >= criteria.completed_from)
        if criteria.completed_before is not None:
            query = query.where(Task.completed_at < criteria.completed_before)
        statuses: list[ColumnElement[bool]] = []
        if criteria.statuses:
            statuses.append(Task.status.in_(criteria.statuses))
        if criteria.overdue_at is not None:
            statuses.append(and_(Task.due_at < criteria.overdue_at, Task.status.in_(OPEN_STATUSES)))
        if statuses:
            query = query.where(or_(*statuses))
        if criteria.project_ids:
            linked = select(TaskProject.task_id).where(
                TaskProject.user_id == self._user_id,
                TaskProject.project_id.in_(criteria.project_ids),
            )
            query = query.where(Task.id.in_(linked))
        if criteria.category_ids:
            query = query.where(Task.category_id.in_(criteria.category_ids))
        if criteria.kind is not None:
            query = query.where(Task.kind == criteria.kind)
        if criteria.not_reminded_at is not None:
            reminded = select(Reminder.task_id).where(
                Reminder.user_id == self._user_id, in_force(criteria.not_reminded_at)
            )
            query = query.where(Task.id.not_in(reminded))
        if criteria.keywords is not None:
            tsquery = func.plainto_tsquery("russian", criteria.keywords)
            query = query.where(Task.search_vector.bool_op("@@")(tsquery))
        return query

    async def project_ids(self, task_id: int) -> list[int]:
        """IDs of the task's projects, ascending."""
        result = await self._session.scalars(
            select(TaskProject.project_id)
            .where(TaskProject.task_id == task_id, TaskProject.user_id == self._user_id)
            .order_by(TaskProject.project_id)
        )
        return list(result)

    async def replace_projects(self, task: Task, project_ids: list[int]) -> None:
        """Replace all project links of the user's task."""
        await self._session.execute(
            delete(TaskProject).where(
                TaskProject.task_id == task.id, TaskProject.user_id == self._user_id
            )
        )
        await self.link_projects(task, project_ids)

    async def link_projects(self, task: Task, project_ids: list[int]) -> None:
        """Link an added task to the user's projects; flushes to get the task ID."""
        if not project_ids:
            return
        await self._session.flush()
        self._session.add_all(
            TaskProject(task_id=task.id, project_id=project_id, user_id=self._user_id)
            for project_id in project_ids
        )
