"""Messages in the chat with the bot, always limited to one user."""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    Text,
    any_,
    cast,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, ChatMessageKind, Task
from app.services.tasks.repository import OPEN_STATUSES

# Followed by the IDs of the tasks: "task:5" is a reminder of one, "deadlines:5,7" of several.
TASK_SUBJECT = "task:"
DEADLINES_SUBJECT = "deadlines:"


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

    async def menu_turn(self) -> str | None:
        """The turn that brought the keyboard under the chat."""
        found: str | None = await self._session.scalar(
            select(ChatMessage.turn)
            .where(
                ChatMessage.user_id == self._user_id, ChatMessage.kind == ChatMessageKind.MENU.value
            )
            .order_by(ChatMessage.message_id.desc())
            .limit(1)
        )
        return found

    async def release_menus(self) -> None:
        await self._release(ChatMessage.kind == ChatMessageKind.MENU.value)

    async def release(self, message_id: int) -> None:
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value, ChatMessage.message_id == message_id
        )

    async def hold(self, message_id: int) -> None:
        """A message that waited for a press and was released waits again."""
        await self._session.execute(
            update(ChatMessage)
            .where(
                ChatMessage.user_id == self._user_id,
                ChatMessage.message_id == message_id,
                ChatMessage.kind == ChatMessageKind.SHOWN.value,
                ChatMessage.subject.is_not(None),
            )
            .values(kind=ChatMessageKind.WAITING.value)
            .execution_options(synchronize_session=False)
        )

    async def release_subject(self, subject: str, *, but_turn: str = "") -> None:
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value,
            ChatMessage.subject == subject,
            ChatMessage.turn != but_turn,
        )

    async def replace_subject(self, subject: str) -> None:
        """A newer message has come instead: these go even if they came together with it.

        A subject that ends with ":" stands for all that begin with it.
        """
        same = (
            ChatMessage.subject.startswith(subject, autoescape=True)
            if subject.endswith(":")
            else ChatMessage.subject == subject
        )
        await self._release(ChatMessage.kind == ChatMessageKind.WAITING.value, same, turn="")

    async def release_closed_tasks(self) -> None:
        """Reminders wait for nothing any more when all their tasks are done or deleted."""
        ids = func.string_to_array(func.split_part(ChatMessage.subject, ":", 2), ",")
        still_open = exists().where(
            Task.user_id == self._user_id,
            Task.status.in_(OPEN_STATUSES),
            Task.archived_at.is_(None),
            cast(Task.id, Text) == any_(ids),
        )
        await self._release(
            ChatMessage.kind == ChatMessageKind.WAITING.value,
            or_(
                ChatMessage.subject.startswith(TASK_SUBJECT),
                ChatMessage.subject.startswith(DEADLINES_SUBJECT),
            ),
            ~still_open,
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

    async def _release(self, *conditions: ColumnElement[bool], **also: str) -> None:
        await self._session.execute(
            update(ChatMessage)
            .where(ChatMessage.user_id == self._user_id, *conditions)
            .values(kind=ChatMessageKind.SHOWN.value, **also)
            .execution_options(synchronize_session=False)
        )
