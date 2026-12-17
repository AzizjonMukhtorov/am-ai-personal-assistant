"""F-13: complete_task by ID, called directly without AI."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    ActionLog,
    Category,
    NotionOutbox,
    Project,
    Task,
    TaskKind,
    TaskPriority,
    TaskProject,
    TaskStatus,
)
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import NotFound
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, update_task
from app.services.uow import UnitOfWork, snapshot
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)
EVEN_LATER = NOW + timedelta(days=1)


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


async def run(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    task_id: int,
    at: datetime = LATER,
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await complete_task(uow, task_id)
        await uow.commit()
    return result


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


async def complete_logs(factory: async_sessionmaker[AsyncSession]) -> list[ActionLog]:
    async with factory() as session:
        result = await session.scalars(
            select(ActionLog).where(ActionLog.action == "complete_task").order_by(ActionLog.id)
        )
        return list(result)


async def outbox_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(NotionOutbox)) or 0


async def test_marks_done_and_sets_completed_at(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")

    result = await run(session_factory, user_id, task_id)

    assert result.ok
    assert result.entity_ids == [task_id]
    after = await load(session_factory, task_id)
    assert after["status"] == "done"
    assert after["completed_at"] == LATER.isoformat()
    assert after["updated_at"] == LATER.isoformat()


async def test_other_fields_stay(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    project = await make_project(session_factory, user_id, "Сайт")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Отчёт",
        due_at=NOW + timedelta(days=1),
        priority=TaskPriority.HIGH,
        project_ids=[project],
        category_id=(await system_categories(session_factory))[1],
    )
    before = await load(session_factory, task_id)

    await run(session_factory, user_id, task_id)

    after = await load(session_factory, task_id)
    changed = {"status", "completed_at", "updated_at"}
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed
    }


async def test_repeat_does_not_change_completed_at(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    await run(session_factory, user_id, task_id, at=LATER)
    before = await load(session_factory, task_id)

    result = await run(session_factory, user_id, task_id, at=EVEN_LATER)

    assert result.ok
    assert result.entity_ids == [task_id]
    assert await load(session_factory, task_id) == before


async def test_repeat_writes_no_second_log_or_outbox(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    await run(session_factory, user_id, task_id, at=LATER)
    outbox = await outbox_count(session_factory)

    result = await run(session_factory, user_id, task_id, at=EVEN_LATER)

    assert result.action_log_id is None
    assert len(await complete_logs(session_factory)) == 1
    assert await outbox_count(session_factory) == outbox


async def test_writes_action_log_and_outbox(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    outbox = await outbox_count(session_factory)

    result = await run(session_factory, user_id, task_id)

    logs = await complete_logs(session_factory)
    assert len(logs) == 1
    assert result.action_log_id == logs[0].id
    assert logs[0].user_id == user_id
    assert logs[0].entity_id == task_id
    assert logs[0].before is not None
    assert logs[0].before["status"] == "todo"
    assert logs[0].before["completed_at"] is None
    assert logs[0].after is not None
    assert logs[0].after["status"] == "done"
    assert await outbox_count(session_factory) == outbox + 1


async def test_reopened_task_can_be_completed_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    await run(session_factory, user_id, task_id, at=LATER)
    async with UnitOfWork(session_factory, user_id, clock=FixedClock(LATER)) as uow:
        await update_task(uow, task_id, UpdateTaskData(status=TaskStatus.TODO))
        await uow.commit()

    await run(session_factory, user_id, task_id, at=EVEN_LATER)

    after = await load(session_factory, task_id)
    assert after["status"] == "done"
    assert after["completed_at"] == EVEN_LATER.isoformat()


@pytest.mark.parametrize("task_id", [0, -1, 999_999, 2**63, 2**80])
async def test_unknown_task_is_not_found(
    session_factory: async_sessionmaker[AsyncSession], task_id: int
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(NotFound):
        await run(session_factory, user_id, task_id)

    assert await complete_logs(session_factory) == []


async def test_other_users_task_is_not_found_and_untouched(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    stranger = await make_user(session_factory, 2)
    task_id = await make_task(session_factory, owner, title="Отчёт")
    before = await load(session_factory, task_id)

    with pytest.raises(NotFound):
        await run(session_factory, stranger, task_id)

    assert await load(session_factory, task_id) == before
    assert await complete_logs(session_factory) == []


async def test_archived_task_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Отчёт")
    async with session_factory() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(archived_at=NOW))
        await session.commit()

    with pytest.raises(NotFound):
        await run(session_factory, user_id, task_id)

    assert (await load(session_factory, task_id))["status"] == "todo"


async def test_meeting_can_be_completed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(
        session_factory,
        user_id,
        title="Созвон",
        kind=TaskKind.MEETING,
        due_at=NOW + timedelta(days=1),
        due_has_time=True,
    )

    result = await run(session_factory, user_id, task_id)

    assert (await load(session_factory, task_id))["status"] == "done"
    assert result.message
