"""Scheduled event queries, always limited to one user."""

from datetime import datetime

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import EventKind, EventStatus, ScheduledEvent


class ScheduledEventRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, event: ScheduledEvent) -> None:
        if event.user_id != self._user_id:
            raise ValueError("scheduled event belongs to another user")
        self._session.add(event)

    async def lock(self, event_id: int) -> ScheduledEvent | None:
        """The user's event, locked: whoever is sending it is waited for."""
        query = self._messages().where(ScheduledEvent.id == event_id).with_for_update()
        result = await self._session.scalars(query.execution_options(populate_existing=True))
        return result.first()

    async def due_ids(self, now: datetime) -> list[int]:
        """Messages to send now, soonest first."""
        query = self._due(now).order_by(ScheduledEvent.run_at, ScheduledEvent.id)
        return [event.id for event in await self._session.scalars(query)]

    async def lock_due(self, event_id: int, now: datetime) -> ScheduledEvent | None:
        """The message if it is still to be sent now and no one else is sending it."""
        query = self._due(now).where(ScheduledEvent.id == event_id)
        result = await self._session.scalars(query.with_for_update(skip_locked=True))
        return result.first()

    async def lock_ahead(self, now: datetime) -> list[ScheduledEvent]:
        """Messages whose time has not come yet, locked."""
        query = self._messages().where(
            ScheduledEvent.status == EventStatus.SCHEDULED.value, ScheduledEvent.run_at > now
        )
        return list(await self._session.scalars(query.with_for_update()))

    def _due(self, now: datetime) -> Select[ScheduledEvent]:
        return self._messages().where(
            ScheduledEvent.status == EventStatus.SCHEDULED.value, ScheduledEvent.run_at <= now
        )

    def _messages(self) -> Select[ScheduledEvent]:
        return select(ScheduledEvent).where(
            ScheduledEvent.user_id == self._user_id,
            ScheduledEvent.kind == EventKind.DELAYED_MESSAGE,
        )
