"""Unit of Work: one transaction per user action. See ADR-011.

Only the entry point calls `commit()`; leaving the block without it, or with
an exception, rolls everything back.
"""

from datetime import date, datetime, time
from enum import Enum
from types import TracebackType
from typing import Any, Literal, Self
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ActionLog, NotionOutbox, Project, Task
from app.services.categories.repository import CategoryRepository
from app.services.chat.repository import ChatRepository
from app.services.clock import Clock, SystemClock
from app.services.dialog.repository import DialogRepository
from app.services.messages.events import ScheduledEventRepository
from app.services.messages.repository import RecipientRepository
from app.services.notion import queued
from app.services.notion.repository import OutboxRepository
from app.services.pending.repository import PendingRepository
from app.services.prayer.marks_repository import PrayerMarkRepository
from app.services.prayer.preferences_repository import PrayerSettingsRepository
from app.services.prayer.reminders_repository import PrayerReminderRepository
from app.services.prayer.repository import PrayerTableRepository
from app.services.projects.repository import ProjectRepository
from app.services.reminders.repository import ReminderRepository
from app.services.settings.repository import SettingsRepository
from app.services.tasks.repository import TaskRepository
from app.services.undo.repository import ActionLogRepository

Origin = Literal["telegram", "notion", "scheduler"]
OutboxOperation = Literal["upsert", "archive"]

ENTITY_TYPES: dict[type[Task | Project], str] = {Task: "task", Project: "project"}
# Derived columns that cannot be restored by undo.
SNAPSHOT_SKIP = {"search_vector"}
# Key of a logged change of the owner's reminders: the moments, which are not task columns.
REMINDERS_KEY = "reminders"


class UnitOfWork:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        user_id: int,
        *,
        origin: Origin = "telegram",
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.user_id = user_id
        self.origin = origin
        self.clock: Clock = clock or SystemClock()
        # (entity type, ID) -> columns being set to what its Notion page says (F-51). The ID
        # is None for a record being created from its page.
        self.from_page: dict[tuple[str, int | None], set[str]] = {}

    async def __aenter__(self) -> Self:
        self.session = self._session_factory()
        self.tasks = TaskRepository(self.session, self.user_id)
        self.projects = ProjectRepository(self.session, self.user_id)
        self.categories = CategoryRepository(self.session, self.user_id)
        self.pending = PendingRepository(self.session, self.user_id)
        self.action_log = ActionLogRepository(self.session, self.user_id)
        self.recipients = RecipientRepository(self.session, self.user_id)
        self.events = ScheduledEventRepository(self.session, self.user_id)
        self.chat = ChatRepository(self.session, self.user_id)
        self.dialog = DialogRepository(self.session, self.user_id)
        self.reminders = ReminderRepository(self.session, self.user_id)
        self.settings = SettingsRepository(self.session, self.user_id)
        self.prayer_table = PrayerTableRepository(self.session)
        self.prayer = PrayerSettingsRepository(self.session, self.user_id)
        self.prayer_marks = PrayerMarkRepository(self.session, self.user_id)
        self.prayer_reminders = PrayerReminderRepository(self.session, self.user_id)
        self.outbox = OutboxRepository(self.session, self.user_id, self.clock)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.session.rollback()
        finally:
            await self.session.close()

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()

    async def record(
        self,
        action: str,
        entity: Task | Project,
        *,
        before: dict[str, Any] | None,
        operation: OutboxOperation = "upsert",
        extra: dict[str, Any] | None = None,
    ) -> int:
        """Log a change and queue it for Notion in the current transaction.

        A change read from Notion is queued only if it did more than the page says.

        `extra` is added to the logged `after`: what changed outside the entity's columns.
        Flushes pending changes so the entity has its ID and server defaults.
        Returns the action_log ID for the undo button.
        """
        entity_type = ENTITY_TYPES[type(entity)]
        after = {**await self.snapshot(entity), **(extra or {})}
        from_page = self.from_page.get((entity_type, None if before is None else entity.id))
        if from_page is not None:
            after[queued.FROM_NOTION] = sorted(from_page)
        now = self.clock.now()
        log = ActionLog(
            user_id=self.user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity.id,
            before=before,
            after=after,
            origin=self.origin,
            created_at=now,
        )
        self.session.add(log)
        # Nothing is queued for a change that the page shows already.
        if from_page is None or queued.changed([log], queued.NAMES[entity_type]):
            self.session.add(
                NotionOutbox(
                    user_id=self.user_id,
                    entity_type=entity_type,
                    entity_id=entity.id,
                    operation=operation,
                    next_attempt_at=now,
                    created_at=now,
                )
            )
        await self.session.flush()
        return log.id

    async def log(
        self,
        action: str,
        entity_type: str,
        entity_id: int,
        before: dict[str, Any] | None,
        after: dict[str, Any],
    ) -> None:
        """Log a change of a record that does not go to Notion and cannot be undone."""
        self.session.add(
            ActionLog(
                user_id=self.user_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                before=before,
                after=after,
                origin=self.origin,
                created_at=self.clock.now(),
            )
        )
        await self.session.flush()

    async def snapshot(self, entity: Task | Project) -> dict[str, Any]:
        """The entity as stored, for action_log; a task also carries its project IDs.

        Flushes pending changes first so the entity has its ID and server defaults.
        """
        await self.session.flush()
        await self.session.refresh(entity)
        data = snapshot(entity)
        if isinstance(entity, Task):
            data["project_ids"] = await self.tasks.project_ids(entity.id)
        return data


def snapshot(entity: Task | Project) -> dict[str, Any]:
    """Column values as JSON-compatible data, for action_log."""
    return {
        column.key: _to_json(getattr(entity, column.key))
        for column in entity.__mapper__.column_attrs
        if column.key not in SNAPSHOT_SKIP
    }


def _to_json(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, list):
        return [_to_json(item) for item in value]
    return value
