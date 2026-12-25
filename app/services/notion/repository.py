"""The queue of outgoing changes and what it needs to know, limited to one user.

`due_entities` alone looks across users: it is where the worker starts.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ActionLog, NotionOutbox, Project, Task, UserSettings

ENTITIES: dict[str, type[Task] | type[Project]] = {"task": Task, "project": Project}


async def due_entities(session: AsyncSession, now: datetime) -> list[tuple[int, str, int]]:
    """User, type and ID of every record that has a due change, the longest due first.

    Only of users whose Notion is connected.
    """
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
        )
        .group_by(NotionOutbox.user_id, NotionOutbox.entity_type, NotionOutbox.entity_id)
        .order_by(since, func.min(NotionOutbox.id))
    )
    return [(user_id, entity_type, entity_id) for user_id, entity_type, entity_id in rows]


class OutboxRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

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

    async def note_attempt(
        self, ids: Sequence[int], *, next_attempt_at: datetime | None = None
    ) -> None:
        """Count an attempt before it is made; without a new time the rows stay due."""
        values: dict[str, Any] = {"attempts": NotionOutbox.attempts + 1, "last_error": None}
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

    async def set_page(self, entity_type: str, entity_id: int, page_id: str) -> None:
        """Remember the page of a record; `updated_at` stays, it is no user edit."""
        model = ENTITIES[entity_type]
        await self._session.execute(
            update(model)
            .where(model.id == entity_id, model.user_id == self._user_id)
            .values(notion_page_id=page_id, updated_at=model.updated_at)
            .execution_options(synchronize_session=False)
        )
