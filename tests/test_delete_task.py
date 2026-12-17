"""F-15: delete_task always asks for confirmation; the task is archived, not removed."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ActionLog, Category, NotionOutbox, Task
from app.db.models import PendingAction as PendingRow
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import NotFound
from app.services.pending.service import confirm_pending
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, delete_task, update_task
from app.services.uow import UnitOfWork, snapshot
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)
EVEN_LATER = NOW + timedelta(minutes=10)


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


async def ask(
    factory: async_sessionmaker[AsyncSession], user_id: int, task_id: int, at: datetime = LATER
) -> PendingAction:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        pending = await delete_task(uow, task_id)
        await uow.commit()
    return pending


async def confirm(
    factory: async_sessionmaker[AsyncSession], user_id: int, pending: PendingAction, at: datetime
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await confirm_pending(uow, pending.id)
        await uow.commit()
    return result


async def load(factory: async_sessionmaker[AsyncSession], task_id: int) -> dict[str, Any]:
    async with factory() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
        return dict(snapshot(task))


async def count(factory: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def test_returns_pending_and_leaves_task_untouched(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, "Логотип")
    before = await load(session_factory, task_id)
    logs = await count(session_factory, ActionLog)
    outbox = await count(session_factory, NotionOutbox)

    pending = await ask(session_factory, user_id, task_id)

    assert isinstance(pending, PendingAction)
    assert pending.tool_name == "delete_task"
    assert "Логотип" in pending.summary
    assert pending.expires_at > LATER
    assert await load(session_factory, task_id) == before
    assert await count(session_factory, ActionLog) == logs
    assert await count(session_factory, NotionOutbox) == outbox


async def test_confirm_archives_without_physical_delete(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, "Логотип")
    pending = await ask(session_factory, user_id, task_id)

    result = await confirm(session_factory, user_id, pending, at=EVEN_LATER)

    assert result.ok
    assert result.entity_ids == [task_id]
    assert result.action_log_id is not None
    after = await load(session_factory, task_id)
    assert after["archived_at"] == EVEN_LATER.isoformat()
    assert after["title"] == "Логотип"
    assert await count(session_factory, Task) == 1


async def test_confirm_writes_log_and_outbox(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, "Логотип")
    outbox = await count(session_factory, NotionOutbox)
    pending = await ask(session_factory, user_id, task_id)

    result = await confirm(session_factory, user_id, pending, at=EVEN_LATER)

    async with session_factory() as session:
        log = (
            await session.scalars(select(ActionLog).where(ActionLog.action == "delete_task"))
        ).one()
    assert log.id == result.action_log_id
    assert log.before is not None
    assert log.before["archived_at"] is None
    assert log.after is not None
    assert log.after["archived_at"] == EVEN_LATER.isoformat()
    assert await count(session_factory, NotionOutbox) == outbox + 1


async def test_archived_task_is_not_found_by_regular_operations(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, "Логотип")
    pending = await ask(session_factory, user_id, task_id)
    await confirm(session_factory, user_id, pending, at=EVEN_LATER)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(EVEN_LATER)) as uow:
        assert await uow.tasks.get_active(task_id) is None
        with pytest.raises(NotFound):
            await complete_task(uow, task_id)
        with pytest.raises(NotFound):
            await update_task(uow, task_id, UpdateTaskData(title="Новое"))
        with pytest.raises(NotFound):
            await delete_task(uow, task_id)


@pytest.mark.parametrize("task_id", [999_999, 0, -1, 2**63])
async def test_missing_task_is_not_found(
    session_factory: async_sessionmaker[AsyncSession], task_id: int
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(NotFound):
        await ask(session_factory, user_id, task_id)
    assert await count(session_factory, PendingRow) == 0


async def test_foreign_task_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    stranger = await make_user(session_factory, 2)
    task_id = await make_task(session_factory, owner, "Логотип")

    with pytest.raises(NotFound):
        await ask(session_factory, stranger, task_id)
    assert await count(session_factory, PendingRow) == 0


async def test_task_archived_before_confirm_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, "Логотип")
    first = await ask(session_factory, user_id, task_id)
    second = await ask(session_factory, user_id, task_id)
    await confirm(session_factory, user_id, first, at=EVEN_LATER)

    with pytest.raises(NotFound):
        await confirm(session_factory, user_id, second, at=EVEN_LATER)
