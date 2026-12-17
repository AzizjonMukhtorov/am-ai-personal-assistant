"""F-16: changing more than 5 tasks at once waits for confirmation; 5 or fewer run at once."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ActionLog, Category, Task, TaskPriority
from app.db.models import PendingAction as PendingRow
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, NotFound
from app.services.pending.service import confirm_pending
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import create_task, update_tasks
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)
EVEN_LATER = NOW + timedelta(minutes=10)
HIGH = UpdateTaskData(priority=TaskPriority.HIGH)


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session_factory(migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated)
    try:
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE users, tasks, projects, task_projects, reminders, action_log, "
                    "pending_actions, notion_outbox RESTART IDENTITY CASCADE"
                )
            )
            await connection.execute(text("DELETE FROM categories WHERE user_id IS NOT NULL"))
    finally:
        await engine.dispose()


async def make_user(factory: async_sessionmaker[AsyncSession], telegram_id: int) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=telegram_id)).id


async def make_task(factory: async_sessionmaker[AsyncSession], user_id: int, title: str) -> int:
    async with factory() as session:
        category_id = await session.scalar(
            select(Category.id).where(Category.user_id.is_(None)).order_by(Category.sort_order)
        )
    assert category_id is not None
    async with UnitOfWork(factory, user_id, clock=FixedClock(NOW)) as uow:
        result = await create_task(uow, CreateTaskData(title=title, category_id=category_id))
        await uow.commit()
    return result.entity_ids[0]


async def make_tasks(
    factory: async_sessionmaker[AsyncSession], user_id: int, count: int
) -> list[int]:
    return [await make_task(factory, user_id, f"Задача {i}") for i in range(count)]


async def change(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    task_ids: list[int],
    data: UpdateTaskData,
) -> Result | PendingAction:
    async with UnitOfWork(factory, user_id, clock=FixedClock(LATER)) as uow:
        outcome = await update_tasks(uow, task_ids, data)
        await uow.commit()
    return outcome


async def priorities(
    factory: async_sessionmaker[AsyncSession], ids: list[int]
) -> list[TaskPriority]:
    async with factory() as session:
        return list(await session.scalars(select(Task.priority).where(Task.id.in_(ids))))


async def count_rows(factory: async_sessionmaker[AsyncSession], model: type) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def count_update_logs(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return (
            await session.scalar(
                select(func.count()).select_from(ActionLog).where(ActionLog.action == "update_task")
            )
            or 0
        )


async def test_five_tasks_run_at_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    ids = await make_tasks(session_factory, user_id, 5)

    outcome = await change(session_factory, user_id, ids, HIGH)

    assert isinstance(outcome, Result)
    assert outcome.ok
    assert sorted(outcome.entity_ids) == sorted(ids)
    assert await priorities(session_factory, ids) == [TaskPriority.HIGH] * 5
    assert await count_update_logs(session_factory) == 5


async def test_six_tasks_wait_for_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    ids = await make_tasks(session_factory, user_id, 6)

    outcome = await change(session_factory, user_id, ids, HIGH)

    assert isinstance(outcome, PendingAction)
    assert outcome.expires_at == LATER + timedelta(minutes=15)
    assert await priorities(session_factory, ids) == [TaskPriority.MEDIUM] * 6
    assert await count_rows(session_factory, PendingRow) == 1
    assert await count_update_logs(session_factory) == 0


async def test_confirmed_bulk_change_applies_to_every_task(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    ids = await make_tasks(session_factory, user_id, 6)
    pending = await change(session_factory, user_id, ids, HIGH)
    assert isinstance(pending, PendingAction)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(EVEN_LATER)) as uow:
        result = await confirm_pending(uow, pending.id)
        await uow.commit()

    assert result.ok
    assert sorted(result.entity_ids) == sorted(ids)
    assert await priorities(session_factory, ids) == [TaskPriority.HIGH] * 6
    async with session_factory() as session:
        updated = set(await session.scalars(select(Task.updated_at).where(Task.id.in_(ids))))
    assert updated == {EVEN_LATER}
    assert await count_update_logs(session_factory) == 6


async def test_duplicate_ids_count_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    ids = await make_tasks(session_factory, user_id, 5)

    outcome = await change(session_factory, user_id, [*ids, *ids], HIGH)

    assert isinstance(outcome, Result)
    assert await priorities(session_factory, ids) == [TaskPriority.HIGH] * 5
    assert await count_update_logs(session_factory) == 5


async def test_foreign_task_is_not_found_and_nothing_changes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    other_id = await make_user(session_factory, 2)
    ids = await make_tasks(session_factory, user_id, 2)
    foreign = await make_task(session_factory, other_id, "Чужая")

    with pytest.raises(NotFound):
        await change(session_factory, user_id, [*ids, foreign], HIGH)

    assert await priorities(session_factory, [*ids, foreign]) == [TaskPriority.MEDIUM] * 3


async def test_foreign_task_in_big_batch_is_rejected_before_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    other_id = await make_user(session_factory, 2)
    ids = await make_tasks(session_factory, user_id, 6)
    foreign = await make_task(session_factory, other_id, "Чужая")

    with pytest.raises(NotFound):
        await change(session_factory, user_id, [*ids, foreign], HIGH)

    assert await count_rows(session_factory, PendingRow) == 0


async def test_task_archived_before_confirm_cancels_whole_batch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    ids = await make_tasks(session_factory, user_id, 6)
    pending = await change(session_factory, user_id, ids, HIGH)
    assert isinstance(pending, PendingAction)
    async with session_factory() as session:
        await session.execute(
            text("UPDATE tasks SET archived_at = now() WHERE id = :id"), {"id": ids[-1]}
        )
        await session.commit()

    with pytest.raises(NotFound):
        async with UnitOfWork(session_factory, user_id, clock=FixedClock(EVEN_LATER)) as uow:
            await confirm_pending(uow, pending.id)
            await uow.commit()

    assert await priorities(session_factory, ids) == [TaskPriority.MEDIUM] * 6


async def test_empty_list_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(InvalidInput):
        await change(session_factory, user_id, [], HIGH)
