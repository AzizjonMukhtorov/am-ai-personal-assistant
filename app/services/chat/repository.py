"""Messages in the chat with the bot, always limited to one user."""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import ColumnElement, Text, cast, delete, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, ChatMessageKind, Task
from app.services.tasks.repository import OPEN_STATUSES

TASK_SUBJECT = "task:"


class ChatRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def add(self, message: ChatMessage) -> None:
        message.user_id = self._user_id
        # A message ID comes once, unless a copy of the database was restored.
        await self._session.merge(message)

    async def get(self, message_id: int) -> ChatMessage | None:
        return await self._session.get(ChatMessage, (self._user_id, message_id))

    async def has_menu(self) -> bool:
        found = await self._session.scalar(
            select(ChatMessage.message_id)
            .where(
                ChatMessage.user_id == self._user_id, ChatMessage.kind == ChatMessageKind.MENU.value
            )
            .limit(1)
        )
        return found is not None

    async def release_menus(self) -> None:
        await self._release(ChatMessage.kind == ChatMessageKind.MENU.value)

    async def release(self, message_id: int) -> None:
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value, ChatMessage.message_id == message_id
        )

    async def release_subject(self, subject: str, *, but_turn: str = "") -> None:
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value,
            ChatMessage.subject == subject,
            ChatMessage.turn != but_turn,
        )

    async def release_closed_tasks(self) -> None:
        """Reminders of tasks that are done or deleted wait for nothing any more."""
        closed = select(literal(TASK_SUBJECT) + cast(Task.id, Text)).where(
            Task.user_id == self._user_id,
            Task.status.not_in(OPEN_STATUSES) | Task.archived_at.is_not(None),
        )
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value, ChatMessage.subject.in_(closed)
        )

    async def of_subject(self, subject: str) -> list[ChatMessage]:
        found = await self._session.scalars(
            select(ChatMessage).where(
                ChatMessage.user_id == self._user_id, ChatMessage.subject == subject
            )
        )
        return list(found)

    async def shown(self, but_turns: Collection[str]) -> list[int]:
        """Messages that may go, except those of the turns given."""
        found = await self._session.scalars(
            select(ChatMessage.message_id)
            .where(
                ChatMessage.user_id == self._user_id,
                ChatMessage.kind == ChatMessageKind.SHOWN.value,
                ChatMessage.turn.not_in(but_turns),
            )
            .order_by(ChatMessage.message_id)
        )
        return list(found)

    async def forget(self, message_ids: Collection[int]) -> None:
        await self._session.execute(
            delete(ChatMessage).where(
                ChatMessage.user_id == self._user_id, ChatMessage.message_id.in_(message_ids)
            )
        )

    async def forget_shown(self, before: datetime) -> None:
        await self._session.execute(
            delete(ChatMessage).where(
                ChatMessage.user_id == self._user_id,
                ChatMessage.kind == ChatMessageKind.SHOWN.value,
                ChatMessage.sent_at < before,
            )
        )

    async def _release(self, *conditions: ColumnElement[bool]) -> None:
        await self._session.execute(
            update(ChatMessage)
            .where(ChatMessage.user_id == self._user_id, *conditions)
            .values(kind=ChatMessageKind.SHOWN.value)
            .execution_options(synchronize_session=False)
        )
