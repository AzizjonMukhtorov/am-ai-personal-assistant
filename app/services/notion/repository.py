"""The queue of outgoing changes and what the sync needs to know, limited to one user.

`due_entities` and `connected_users` alone look across users: the worker starts there.
"""

from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ActionLog, NotionOutbox, Project, Task, TaskProject, UserSettings
from app.services.clock import Clock

ENTITIES: dict[str, type[Task] | type[Project]] = {"task": Task, "project": Project}
# `operation` of a row that stands for no edit: the links of the task are to be written anew.
RELINK = "relink"
# `operation` of a row that stands for no edit either: the property after the colon is to be
# written again, its field in Notion may be empty (F-53). With a moment after `STALE` the
# field may hold old or foreign values: only what was edited after the moment counts.
REFILL = "refill:"
STALE = "|"
NEVER = datetime.max.replace(tzinfo=UTC)  # as the moment: nothing the page shows counts
# Key of a logged `after` of a deletion: Notion has said that the page is in its trash.
TRASHED = "trashed"
# Key of a logged `after`: property -> IDs of the logged changes of it that were still to be
# sent when the page was moved to the trash. The change that returns the task sends them.
UNSENT = "unsent"


async def connected_users(session: AsyncSession) -> list[int]:
    """Users whose Notion is connected."""
    result = await session.scalars(
        select(UserSettings.user_id)
        .where(
            UserSettings.notion_enabled,
            UserSettings.notion_tasks_db_id.is_not(None),
            UserSettings.notion_projects_db_id.is_not(None),
        )
        .order_by(UserSettings.user_id)
    )
    return list(result)


async def due_entities(session: AsyncSession, now: datetime) -> list[tuple[int, str, int]]:
    """User, type and ID of every record that has a due change, the longest due first.

    Only of users whose Notion is connected. The value of a deleted task that is to be
    written again waits for the task to return.
    """
    waits = (
        select(Task.id)
        .where(
            NotionOutbox.entity_type == "task",
            NotionOutbox.operation.startswith(REFILL),
            Task.id == NotionOutbox.entity_id,
            Task.archived_at.is_not(None),
        )
        .exists()
    )
    since = func.min(NotionOutbox.next_attempt_at)
    rows = await session.execute(
        select(NotionOutbox.user_id, NotionOutbox.entity_type, NotionOutbox.entity_id)
        .join(UserSettings, UserSettings.user_id == NotionOutbox.user_id)
        .where(
            UserSettings.notion_enabled,
            UserSettings.notion_tasks_db_id.is_not(None),
            UserSettings.notion_projects_db_id.is_not(None),
            NotionOutbox.entity_type.in_(ENTITIES),
            NotionOutbox.next_attempt_at <= now,
            ~waits,
        )
        .group_by(NotionOutbox.user_id, NotionOutbox.entity_type, NotionOutbox.entity_id)
        .order_by(since, func.min(NotionOutbox.id))
    )
    return [(user_id, entity_type, entity_id) for user_id, entity_type, entity_id in rows]


class OutboxRepository:
    def __init__(self, session: AsyncSession, user_id: int, clock: Clock) -> None:
        self._session = session
        self._user_id = user_id
        self._clock = clock

    async def rows(self, entity_type: str, entity_id: int) -> list[NotionOutbox]:
        """Queued changes of one record, oldest first."""
        result = await self._session.scalars(
            select(NotionOutbox)
            .where(
                NotionOutbox.user_id == self._user_id,
                NotionOutbox.entity_type == entity_type,
                NotionOutbox.entity_id == entity_id,
            )
            .order_by(NotionOutbox.id)
        )
        return list(result)

    async def failed_rows(self) -> list[NotionOutbox]:
        """Queued changes whose last attempt failed, oldest first."""
        result = await self._session.scalars(
            select(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.last_error.is_not(None))
            .order_by(NotionOutbox.id)
        )
        return list(result)

    async def note_attempt(
        self, ids: Sequence[int], *, next_attempt_at: datetime | None = None
    ) -> None:
        """Count an attempt before it is made; without a new time the rows stay due."""
        values: dict[str, Any] = {"attempts": NotionOutbox.attempts + 1}
        if next_attempt_at is not None:
            values["next_attempt_at"] = next_attempt_at
        await self._session.execute(
            update(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.id.in_(ids))
            .values(values)
            .execution_options(synchronize_session=False)
        )

    async def postpone(self, row_id: int, next_attempt_at: datetime, *, error: str) -> None:
        await self._session.execute(
            update(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.id == row_id)
            .values(next_attempt_at=next_attempt_at, last_error=error)
        )

    async def take_back_attempt(
        self, ids: Sequence[int], *, next_attempt_at: datetime | None = None
    ) -> None:
        """Nothing was sent after all: the attempt `note_attempt` counted does not count."""
        values: dict[str, Any] = {"attempts": func.greatest(NotionOutbox.attempts - 1, 0)}
        if next_attempt_at is not None:
            values["next_attempt_at"] = next_attempt_at
        await self._session.execute(
            update(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.id.in_(ids))
            .values(values)
            .execution_options(synchronize_session=False)
        )

    async def try_afresh(self, ids: Sequence[int]) -> None:
        """Make the rows due now, as if they were never tried."""
        await self._session.execute(
            update(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.id.in_(ids))
            .values(attempts=0, last_error=None, next_attempt_at=self._clock.now())
            .execution_options(synchronize_session=False)
        )

    async def hurry(self, moment: datetime) -> None:
        """Try every queued change at `moment` or earlier, however long it was put off."""
        await self._session.execute(
            update(NotionOutbox)
            .where(NotionOutbox.user_id == self._user_id, NotionOutbox.next_attempt_at > moment)
            .values(next_attempt_at=moment)
        )

    async def delete(self, ids: Sequence[int]) -> None:
        await self._session.execute(
            delete(NotionOutbox).where(
                NotionOutbox.user_id == self._user_id, NotionOutbox.id.in_(ids)
            )
        )

    async def logged(self, entity_type: str, entity_id: int) -> list[ActionLog]:
        """Every logged change of the record."""
        result = await self._session.scalars(
            select(ActionLog)
            .where(
                ActionLog.user_id == self._user_id,
                ActionLog.entity_type == entity_type,
                ActionLog.entity_id == entity_id,
            )
            .order_by(ActionLog.id)
        )
        return list(result)

    async def note_trashed(self, log_id: int) -> None:
        """Note at the logged deletion that the page has come to the trash."""
        log = await self._session.scalar(
            select(ActionLog)
            .where(ActionLog.id == log_id, ActionLog.user_id == self._user_id)
            .with_for_update()
        )
        if log is not None:
            log.after = {**(log.after or {}), TRASHED: True}

    async def note_unsent(
        self, entity_type: str, entity_id: int, unsent: dict[str, list[int]]
    ) -> ActionLog:
        """Note at the last logged change of the record what is still to be sent."""
        log = (await self.logged(entity_type, entity_id))[-1]
        log.after = {**(log.after or {}), UNSENT: unsent}
        return log

    async def queue(self, log: ActionLog) -> None:
        """Queue the logged change of a record."""
        assert log.entity_type is not None and log.entity_id is not None
        self._add(log.entity_type, [log.entity_id], "upsert", log.created_at)
        await self._session.flush()

    async def project_page_may_exist(self) -> bool:
        """Whether a page was asked for a project of the user and the project has none yet."""
        found = await self._session.scalar(
            select(NotionOutbox.id)
            .join(Project, Project.id == NotionOutbox.entity_id)
            .where(
                NotionOutbox.user_id == self._user_id,
                NotionOutbox.entity_type == "project",
                NotionOutbox.attempts > 0,
                Project.user_id == self._user_id,
                Project.notion_page_id.is_(None),
            )
            .limit(1)
        )
        return found is not None

    async def project_pages(self) -> dict[int, str]:
        """Project ID -> page ID of every project of the user that has a page."""
        rows = await self._session.execute(
            select(Project.id, Project.notion_page_id).where(
                Project.user_id == self._user_id, Project.notion_page_id.is_not(None)
            )
        )
        return {project_id: page for project_id, page in rows if page is not None}

    async def taken_pages(self, entity_type: str) -> set[str]:
        """Pages that already belong to a record of this type."""
        model = ENTITIES[entity_type]
        result = await self._session.scalars(
            select(model.notion_page_id).where(
                model.user_id == self._user_id, model.notion_page_id.is_not(None)
            )
        )
        return {page for page in result if page is not None}

    async def record_of_page(self, entity_type: str, page_id: str) -> int | None:
        """ID of the user's record this page belongs to."""
        model = ENTITIES[entity_type]
        return await self._session.scalar(
            select(model.id).where(model.user_id == self._user_id, model.notion_page_id == page_id)
        )

    async def task_pages(self, *, archived: bool = False) -> dict[int, str]:
        """Task ID -> page ID of every task of the user that has a page.

        Of those that are not deleted, or with `archived` of the deleted ones.
        """
        deleted = Task.archived_at.is_not(None)
        rows = await self._session.execute(
            select(Task.id, Task.notion_page_id)
            .where(
                Task.user_id == self._user_id,
                Task.notion_page_id.is_not(None),
                deleted if archived else ~deleted,
            )
            .order_by(Task.id)
        )
        return {task_id: page for task_id, page in rows if page is not None}

    async def set_page(self, entity_type: str, entity_id: int, page_id: str | None) -> None:
        """Remember the page of a record, or forget it; `updated_at` stays, it is no user edit."""
        model = ENTITIES[entity_type]
        await self._session.execute(
            update(model)
            .where(model.id == entity_id, model.user_id == self._user_id)
            .values(notion_page_id=page_id, updated_at=model.updated_at)
            .execution_options(synchronize_session=False)
        )

    async def start_over(self, entity_type: str) -> None:
        """Forget the pages of all records of this type and queue every one that needs a page.

        For a new, empty database. The rows queued before are dropped: a new page gets
        everything. A deleted task needs no page.
        """
        model = ENTITIES[entity_type]
        await self._session.execute(
            delete(NotionOutbox).where(
                NotionOutbox.user_id == self._user_id, NotionOutbox.entity_type == entity_type
            )
        )
        await self._session.execute(
            update(model)
            .where(model.user_id == self._user_id, model.notion_page_id.is_not(None))
            .values(notion_page_id=None, updated_at=model.updated_at)
            .execution_options(synchronize_session=False)
        )
        needed = select(model.id).where(model.user_id == self._user_id).order_by(model.id)
        if model is Task:
            needed = needed.where(Task.archived_at.is_(None))
        self._add(entity_type, await self._session.scalars(needed), "upsert")

    async def relink_tasks(self) -> None:
        """Queue the links of every task that has projects: the projects have new pages."""
        linked = await self._session.scalars(
            select(TaskProject.task_id)
            .where(TaskProject.user_id == self._user_id)
            .distinct()
            .order_by(TaskProject.task_id)
        )
        self._add("task", linked, RELINK)

    async def refill(
        self,
        entity_type: str,
        names: Iterable[str],
        *,
        only: Collection[int] | None = None,
        stale_since: datetime | None = None,
    ) -> None:
        """Queue the values of these properties of every record that has a page, or of `only`.

        Of a deleted task too: its page is as empty when the task returns. With `stale_since`
        the fields are not empty but hold values that are not the owner's edits.
        """
        model = ENTITIES[entity_type]
        wanted = select(model.id).where(
            model.user_id == self._user_id, model.notion_page_id.is_not(None)
        )
        if only is not None:
            wanted = wanted.where(model.id.in_(only))
        ids = list(await self._session.scalars(wanted.order_by(model.id)))
        for name in names:
            operation = REFILL + name
            before = delete(NotionOutbox).where(  # those of the field that was there before
                NotionOutbox.user_id == self._user_id,
                NotionOutbox.entity_type == entity_type,
                or_(
                    NotionOutbox.operation == operation,
                    NotionOutbox.operation.startswith(operation + STALE, autoescape=True),
                ),
            )
            if only is not None:
                before = before.where(NotionOutbox.entity_id.in_(only))
            await self._session.execute(before)
            if stale_since is not None:
                operation += STALE + stale_since.isoformat()
            self._add(entity_type, ids, operation)
        await self._session.flush()

    def _add(
        self,
        entity_type: str,
        ids: Iterable[int],
        operation: str,
        created_at: datetime | None = None,
    ) -> None:
        now = created_at or self._clock.now()
        self._session.add_all(
            NotionOutbox(
                user_id=self._user_id,
                entity_type=entity_type,
                entity_id=entity_id,
                operation=operation,
                next_attempt_at=now,
                created_at=now,
            )
            for entity_id in ids
        )
