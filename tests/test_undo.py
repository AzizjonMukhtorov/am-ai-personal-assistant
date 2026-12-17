"""F-17: undo restores the "before" snapshot of a logged action."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    ActionLog,
    Category,
    NotionOutbox,
    Project,
    Task,
    TaskPriority,
    TaskProject,
)
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import NotFound
from app.services.pending.service import confirm_pending
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, delete_task, update_task
from app.services.undo.service import undo
from app.services.uow import UnitOfWork, snapshot
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)
EVEN_LATER = NOW + timedelta(days=1)
UNDO_AT = NOW + timedelta(hours=5)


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


async def system_categories(factory: async_sessionmaker[AsyncSession]) -> list[int]:
    async with factory() as session:
        result = await session.scalars(
            select(Category.id).where(Category.user_id.is_(None)).order_by(Category.sort_order)
        )
        return list(result)


async def make_project(factory: async_sessionmaker[AsyncSession], user_id: int, name: str) -> int:
    async with factory() as session:
        project = Project(user_id=user_id, name=name)
        session.add(project)
        await session.commit()
        return project.id


async def make_task(factory: async_sessionmaker[AsyncSession], user_id: int, **fields: Any) -> int:
    if "category_id" not in fields and not fields.get("project_ids"):
        fields["category_id"] = (await system_categories(factory))[0]
    async with UnitOfWork(factory, user_id, clock=FixedClock(NOW)) as uow:
        result = await create_task(uow, CreateTaskData(**fields))
        await uow.commit()
    return result.entity_ids[0]


async def do_update(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    task_id: int,
    at: datetime,
    **fields: Any,
) -> int:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await update_task(uow, task_id, UpdateTaskData(**fields))
        await uow.commit()
    assert result.action_log_id is not None
    return result.action_log_id


async def do_complete(
    factory: async_sessionmaker[AsyncSession], user_id: int, task_id: int, at: datetime
) -> int:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await complete_task(uow, task_id)
        await uow.commit()
    assert result.action_log_id is not None
    return result.action_log_id


async def do_delete(
    factory: async_sessionmaker[AsyncSession], user_id: int, task_id: int, at: datetime
) -> int:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        pending = await delete_task(uow, task_id)
        await uow.commit()
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await confirm_pending(uow, pending.id)
        await uow.commit()
    assert result.action_log_id is not None
    return result.action_log_id


async def create_log_id(factory: async_sessionmaker[AsyncSession], task_id: int) -> int:
    async with factory() as session:
        log_id = await session.scalar(
            select(ActionLog.id).where(
                ActionLog.action == "create_task", ActionLog.entity_id == task_id
            )
        )
    assert log_id is not None
    return log_id


async def run(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    log_id: int,
    at: datetime = UNDO_AT,
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await undo(uow, log_id)
        await uow.commit()
    return result


async def outbox_rows(factory: async_sessionmaker[AsyncSession]) -> list[NotionOutbox]:
    async with factory() as session:
        result = await session.scalars(select(NotionOutbox).order_by(NotionOutbox.id))
        return list(result)


async def log_row(factory: async_sessionmaker[AsyncSession], log_id: int) -> ActionLog:
    async with factory() as session:
        return (await session.execute(select(ActionLog).where(ActionLog.id == log_id))).scalar_one()


async def load(factory: async_sessionmaker[AsyncSession], task_id: int) -> dict[str, Any]:
    """Column values of the task plus its project IDs, sorted."""
    async with factory() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
        project_ids = sorted(
            await session.scalars(
                select(TaskProject.project_id).where(TaskProject.task_id == task_id)
            )
        )
        return {**snapshot(task), "project_ids": project_ids}


def without_updated(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k != "updated_at"}


async def test_undo_create_archives_task(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")

    result = await run(session_factory, user_id, await create_log_id(session_factory, task_id))

    assert result.ok
    assert result.entity_ids == [task_id]
    after = await load(session_factory, task_id)
    assert after["archived_at"] == UNDO_AT.isoformat()
    assert after["updated_at"] == UNDO_AT.isoformat()
    assert after["title"] == "Отчёт"


async def test_undo_update_restores_before(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    old_project = await make_project(session_factory, user_id, "Сайт")
    new_project = await make_project(session_factory, user_id, "Дом")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Отчёт",
        description="Подробности",
        due_at=NOW + timedelta(days=1),
        priority=TaskPriority.HIGH,
        project_ids=[old_project],
        category_id=(await system_categories(session_factory))[0],
    )
    before = await load(session_factory, task_id)
    log_id = await do_update(
        session_factory,
        user_id,
        task_id,
        LATER,
        title="Другое",
        description=None,
        due_at=None,
        priority=TaskPriority.LOW,
        project_ids=[new_project],
    )
    assert (await load(session_factory, task_id))["title"] == "Другое"

    result = await run(session_factory, user_id, log_id)

    assert result.ok
    after = await load(session_factory, task_id)
    assert without_updated(after) == without_updated(before)
    assert after["updated_at"] == UNDO_AT.isoformat()
    assert after["project_ids"] == [old_project]


async def test_undo_complete_restores_status(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    before = await load(session_factory, task_id)
    log_id = await do_complete(session_factory, user_id, task_id, LATER)
    assert (await load(session_factory, task_id))["status"] == "done"

    await run(session_factory, user_id, log_id)

    after = await load(session_factory, task_id)
    assert after["status"] == "todo"
    assert after["completed_at"] is None
    assert without_updated(after) == without_updated(before)


async def test_undo_delete_restores_task(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    project = await make_project(session_factory, user_id, "Сайт")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Отчёт",
        project_ids=[project],
        category_id=(await system_categories(session_factory))[0],
    )
    before = await load(session_factory, task_id)
    log_id = await do_delete(session_factory, user_id, task_id, LATER)
    assert (await load(session_factory, task_id))["archived_at"] is not None

    await run(session_factory, user_id, log_id)

    after = await load(session_factory, task_id)
    assert after["archived_at"] is None
    assert without_updated(after) == without_updated(before)


async def test_undo_marks_log_and_queues_notion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    log_id = await do_complete(session_factory, user_id, task_id, LATER)
    outbox_before = len(await outbox_rows(session_factory))

    await run(session_factory, user_id, log_id)

    assert (await log_row(session_factory, log_id)).undone_at == UNDO_AT
    rows = await outbox_rows(session_factory)
    assert len(rows) == outbox_before + 1
    last = rows[-1]
    assert (last.user_id, last.entity_type, last.entity_id) == (user_id, "task", task_id)
    assert last.operation == "upsert"
    assert last.next_attempt_at == UNDO_AT


async def test_undo_of_create_queues_notion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    outbox_before = len(await outbox_rows(session_factory))

    await run(session_factory, user_id, await create_log_id(session_factory, task_id))

    rows = await outbox_rows(session_factory)
    assert len(rows) == outbox_before + 1
    assert rows[-1].entity_id == task_id


async def test_repeat_undo_does_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    log_id = await do_complete(session_factory, user_id, task_id, LATER)
    await run(session_factory, user_id, log_id)
    # A later edit must survive a second undo of the same action.
    await do_update(session_factory, user_id, task_id, EVEN_LATER, title="Новое")
    state = await load(session_factory, task_id)
    outbox = len(await outbox_rows(session_factory))
    log_undone_at = (await log_row(session_factory, log_id)).undone_at

    result = await run(session_factory, user_id, log_id, at=EVEN_LATER + timedelta(hours=1))

    assert result.ok
    assert result.action_log_id is None
    assert await load(session_factory, task_id) == state
    assert len(await outbox_rows(session_factory)) == outbox
    assert (await log_row(session_factory, log_id)).undone_at == log_undone_at


async def test_foreign_user_cannot_undo(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    stranger = await make_user(session_factory, 2)
    task_id = await make_task(session_factory, owner, title="Отчёт")
    log_id = await do_complete(session_factory, owner, task_id, LATER)
    state = await load(session_factory, task_id)
    outbox = len(await outbox_rows(session_factory))

    with pytest.raises(NotFound):
        await run(session_factory, stranger, log_id)

    assert await load(session_factory, task_id) == state
    assert (await log_row(session_factory, log_id)).undone_at is None
    assert len(await outbox_rows(session_factory)) == outbox


async def test_unknown_log_id_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)

    for log_id in (999, 0, -1, 2**63):
        with pytest.raises(NotFound):
            await run(session_factory, user_id, log_id)
