"""Owner's decision after the review of F-43: past meetings stay out of the morning plan.

An open meeting of an earlier day can no longer be held, so it takes no room in the plan;
it is still found and closed through /overdue.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.clock import FixedClock
from app.services.lists import ListName, day_plan, open_list
from app.services.uow import UnitOfWork
from tests.test_morning_briefing import add
from tests.test_reminders import local
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]


async def saturday(factory: Factory) -> UnitOfWork:
    clock = FixedClock(local("2026-03-07T08:00"))
    return UnitOfWork(factory, await owner_id(factory), clock=clock)


async def test_past_meeting_is_not_in_the_plan(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Вчерашняя встреча", "2026-03-06T10:00", kind="meeting")
    await add(session_factory, "Долг", "2026-03-06")
    await add(session_factory, "Ранняя встреча", "2026-03-07T07:00", kind="meeting")

    async with await saturday(session_factory) as uow:
        plan = await day_plan(uow)

    assert [task.title for task in plan.overdue] == ["Долг"]
    assert [task.title for task in plan.meetings] == ["Ранняя встреча"]


async def test_day_with_only_a_past_meeting_is_free(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Вчерашняя встреча", "2026-03-06T10:00", kind="meeting")

    async with await saturday(session_factory) as uow:
        plan = await day_plan(uow)

    assert plan.tasks == []
    assert not plan.has_more


async def test_past_meeting_stays_in_the_overdue_list(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Вчерашняя встреча", "2026-03-06T10:00", kind="meeting")

    async with await saturday(session_factory) as uow:
        found = await open_list(uow, ListName.OVERDUE)

    assert [task.title for task in found.tasks] == ["Вчерашняя встреча"]
