"""Which messages of the chat may be deleted (F-38e). Telegram itself is not known here."""

from collections.abc import Collection
from datetime import timedelta

from app.config import TELEGRAM_DELETE_HOURS
from app.db.models import ChatMessage, ChatMessageKind
from app.services.uow import UnitOfWork


async def note_message(
    uow: UnitOfWork,
    message_id: int,
    *,
    kind: ChatMessageKind,
    turn: str,
    subject: str | None = None,
    replaces: str | None = None,
) -> None:
    """Remember a message; what waited for a press about `replaces` waits no more.

    A `replaces` that ends with ":" stands for every subject that begins with it.
    """
    if replaces is not None:
        await uow.chat.replace_subject(replaces)
    if kind == ChatMessageKind.MENU:
        await uow.chat.release_menus()
    await uow.chat.add(
        ChatMessage(
            message_id=message_id,
            kind=kind.value,
            turn=turn,
            subject=subject,
            sent_at=uow.clock.now(),
        )
    )


async def release_message(uow: UnitOfWork, message_id: int, *, but_turn: str = "") -> None:
    """The owner has reacted to it: it goes with the next message, and its other parts too.

    Not those sent in `but_turn`: they are the answer to the press, e.g. a changed plan.
    """
    message = await uow.chat.get(message_id)
    if message is not None and message.subject is not None:
        await uow.chat.release_subject(message.subject, but_turn=but_turn)


async def outdated_messages(uow: UnitOfWork, but_turns: Collection[str]) -> list[int]:
    """Messages to delete now. Those Telegram no longer deletes are forgotten."""
    await uow.chat.release_closed_tasks()
    await uow.chat.forget_shown(uow.clock.now() - timedelta(hours=TELEGRAM_DELETE_HOURS))
    return await uow.chat.shown(but_turns)


async def parts_of(uow: UnitOfWork, message_id: int) -> list[int]:
    """The message and the other parts of the same thing, e.g. of a long draft."""
    message = await uow.chat.get(message_id)
    if message is None or message.subject is None:
        return [message_id]
    return [part.message_id for part in await uow.chat.of_subject(message.subject)]
