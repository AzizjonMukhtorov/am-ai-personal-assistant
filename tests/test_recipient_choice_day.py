"""F-56, F-38e: the question who a draft is for waits a day (the owner's decision, 2027-01-02).

The question stays in the chat till it is answered, so its buttons must not stop working after
the 15 minutes that the other questions have.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import PENDING_TTL_MINUTES
from app.services.assistant import execute_calls
from app.services.clock import FixedClock
from app.services.errors import PendingExpired
from app.services.messages.draft import pick_recipient
from app.services.pending.service import create_pending
from app.services.results import Draft, RecipientChoice
from app.services.uow import UnitOfWork
from tests.test_drafts import add, draft
from tests.test_text_message import call, migrated, owner_id, session_factory

__all__ = ["migrated", "session_factory"]

Factory = async_sessionmaker[AsyncSession]

ASKED = datetime(2027, 1, 2, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)


async def unit(factory: Factory, moment: datetime) -> UnitOfWork:
    return UnitOfWork(factory, await owner_id(factory), clock=FixedClock(moment))


async def asked(factory: Factory) -> RecipientChoice:
    await add(factory, name="Азиза", username="aziza")
    async with await unit(factory, ASKED) as uow:
        [outcome] = await execute_calls(uow, [draft("Азиз")])
        await uow.commit()
    assert isinstance(outcome.result, RecipientChoice)
    return outcome.result


async def another_message(factory: Factory, moment: datetime) -> None:
    """Every message of the owner drops the texts that are out of time."""
    async with await unit(factory, moment) as uow:
        await execute_calls(uow, [call("create_task", title="Купить хлеб")])
        await uow.commit()


async def test_a_recipient_is_chosen_within_a_day(session_factory: Factory) -> None:
    choice = await asked(session_factory)
    await another_message(session_factory, ASKED + DAY - 2 * SECOND)

    async with await unit(session_factory, ASKED + DAY - SECOND) as uow:
        found = await pick_recipient(uow, choice.pending_id, choice.candidates[0].id)

    assert isinstance(found, Draft)
    assert found.text == "Опоздаю"


async def test_after_a_day_the_choice_is_over_and_the_text_is_dropped(
    session_factory: Factory,
) -> None:
    choice = await asked(session_factory)

    async with await unit(session_factory, ASKED + DAY) as uow:
        with pytest.raises(PendingExpired):
            await pick_recipient(uow, choice.pending_id, choice.candidates[0].id)
    await another_message(session_factory, ASKED + DAY)

    async with await unit(session_factory, ASKED + DAY) as uow:
        row = await uow.pending.get(choice.pending_id)
        assert row is not None and "text" not in row.arguments


async def test_other_questions_keep_their_time(session_factory: Factory) -> None:
    async with await unit(session_factory, ASKED) as uow:
        question = await create_pending(uow, "delete_task", {"task_id": 1}, summary="Удалить?")

    assert question.expires_at == ASKED + timedelta(minutes=PENDING_TTL_MINUTES)
