"""F-10: Unit of Work, clock, shared result and error types."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ActionLog, Category, NotionOutbox, Project, Task
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock, SystemClock
from app.services.errors import ConfirmationRequired, InvalidInput, NotFound, ServiceError
from app.services.results import Result
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
FIXED = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)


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
    finally:
        await engine.dispose()


async def make_user(factory: async_sessionmaker[AsyncSession], telegram_id: int) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=telegram_id)).id


async def category_id(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        found = await session.scalar(select(Category.id).order_by(Category.sort_order).limit(1))
    assert found is not None
    return found


async def count(factory: async_sessionmaker[AsyncSession], model: type[object]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int, int]:
    return (
        await count(factory, Task),
        await count(factory, ActionLog),
        await count(factory, NotionOutbox),
    )


async def create_task(uow: UnitOfWork, category: int, title: str = "Логотип") -> Task:
    task = Task(title=title, category_id=category)
    uow.tasks.add(task)
    await uow.record("create_task", task, before=None)
    return task


async def test_nothing_saved_without_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, user_id) as uow:
        await create_task(uow, category)

    assert await counts(session_factory) == (0, 0, 0)


async def test_commit_saves_change_log_and_outbox_together(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, user_id, origin="scheduler") as uow:
        task = await create_task(uow, category)
        log_id = await uow.record("update_task", task, before={"title": "old"})
        await uow.commit()
    task_id = task.id

    assert await counts(session_factory) == (1, 2, 2)
    async with session_factory() as session:
        saved = (await session.execute(select(Task))).scalar_one()
        assert saved.user_id == user_id
        assert saved.title == "Логотип"

        logs = (await session.execute(select(ActionLog).order_by(ActionLog.id))).scalars().all()
        assert [log.action for log in logs] == ["create_task", "update_task"]
        assert logs[1].id == log_id
        for log in logs:
            assert log.user_id == user_id
            assert log.entity_type == "task"
            assert log.entity_id == task_id
            assert log.origin == "scheduler"
            assert log.after is not None
            assert log.after["title"] == "Логотип"
            assert log.after["status"] == "todo"
            assert log.after["priority"] == "medium"
            assert "search_vector" not in log.after
        assert logs[0].before is None
        assert logs[1].before == {"title": "old"}

        outbox = (await session.execute(select(NotionOutbox))).scalars().all()
        for item in outbox:
            assert item.user_id == user_id
            assert item.entity_type == "task"
            assert item.entity_id == task_id
            assert item.operation == "upsert"


async def test_record_returns_action_log_id_before_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, user_id) as uow:
        task = Task(title="x", category_id=category)
        uow.tasks.add(task)
        log_id = await uow.record("create_task", task, before=None)
        assert isinstance(log_id, int)
        assert isinstance(task.id, int)


async def test_exception_rolls_back_everything(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    with pytest.raises(RuntimeError, match="boom"):
        async with UnitOfWork(session_factory, user_id) as uow:
            await create_task(uow, category)
            raise RuntimeError("boom")

    assert await counts(session_factory) == (0, 0, 0)


async def test_rollback_discards_uncommitted_work(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, user_id) as uow:
        await create_task(uow, category, title="first")
        await uow.commit()
        await create_task(uow, category, title="second")
        await uow.rollback()

    assert await counts(session_factory) == (1, 1, 1)


async def test_repositories_do_not_see_other_users_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, other) as uow:
        foreign_task = await create_task(uow, category)
        foreign_project = Project(name="Чужой")
        uow.projects.add(foreign_project)
        await uow.record("create_project", foreign_project, before=None)
        await uow.commit()

    async with UnitOfWork(session_factory, owner) as uow:
        assert await uow.tasks.get(foreign_task.id) is None
        assert await uow.projects.get(foreign_project.id) is None

        own_task = await create_task(uow, category)
        assert await uow.tasks.get(own_task.id) is own_task

    async with UnitOfWork(session_factory, other) as uow:
        found = await uow.tasks.get(foreign_task.id)
        assert found is not None
        assert found.user_id == other


async def test_repository_rejects_row_of_another_user(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, owner) as uow:
        with pytest.raises(ValueError):
            uow.tasks.add(Task(user_id=other, title="x", category_id=category))
        with pytest.raises(ValueError):
            uow.projects.add(Project(user_id=other, name="x"))


async def test_clock_can_be_fixed(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    category = await category_id(session_factory)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(FIXED)) as uow:
        assert uow.clock.now() == FIXED
        await create_task(uow, category)
        await uow.commit()

    async with session_factory() as session:
        log = (await session.execute(select(ActionLog))).scalar_one()
        item = (await session.execute(select(NotionOutbox))).scalar_one()
    assert log.created_at == FIXED
    assert item.created_at == FIXED
    assert item.next_attempt_at == FIXED


async def test_default_clock_is_utc_now(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    before = datetime.now(UTC)
    async with UnitOfWork(session_factory, user_id) as uow:
        now = uow.clock.now()
    assert isinstance(uow.clock, SystemClock)
    assert now.utcoffset() is not None
    assert before <= now <= datetime.now(UTC)


def test_fixed_clock_requires_timezone() -> None:
    with pytest.raises(ValueError):
        FixedClock(datetime(2026, 3, 1, 9, 30))


def test_result_defaults() -> None:
    result = Result(ok=True, message="Задача создана")
    assert result.entity_ids == []
    assert result.action_log_id is None


def test_errors_share_a_base() -> None:
    for error in (NotFound, InvalidInput, ConfirmationRequired):
        assert issubclass(error, ServiceError)
