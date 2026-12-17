"""F-11 review: ID bounds, empty strings, clock timestamps, mixed project ownership."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ActionLog, Category, NotionOutbox, Project, Task, TaskProject
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import InvalidInput
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
INT32_MAX = 2**31 - 1
INT64_MAX = 2**63 - 1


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


async def first_category(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        found = await session.scalar(
            select(Category.id).where(Category.user_id.is_(None)).order_by(Category.sort_order)
        )
    assert found is not None
    return found


async def make_project(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    name: str,
    default_category_id: int | None = None,
) -> int:
    async with factory() as session:
        project = Project(user_id=user_id, name=name, default_category_id=default_category_id)
        session.add(project)
        await session.commit()
        return project.id


async def make_user_category(
    factory: async_sessionmaker[AsyncSession], user_id: int, name: str
) -> int:
    async with factory() as session:
        category = Category(user_id=user_id, name=name)
        session.add(category)
        await session.commit()
        return category.id


async def run(
    factory: async_sessionmaker[AsyncSession], user_id: int, data: CreateTaskData
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(NOW)) as uow:
        result = await create_task(uow, data)
        await uow.commit()
    return result


async def counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int, int, int]:
    async with factory() as session:
        values = []
        for model in (Task, TaskProject, ActionLog, NotionOutbox):
            values.append(await session.scalar(select(func.count()).select_from(model)) or 0)
    return values[0], values[1], values[2], values[3]


@pytest.mark.parametrize("category_id", [0, -1, INT32_MAX + 1, 2**40])
def test_category_id_out_of_range_is_rejected_by_schema(category_id: int) -> None:
    with pytest.raises(ValidationError):
        CreateTaskData(title="x", category_id=category_id)


@pytest.mark.parametrize("project_id", [0, -1, INT64_MAX + 1, 2**70])
def test_project_id_out_of_range_is_rejected_by_schema(project_id: int) -> None:
    with pytest.raises(ValidationError):
        CreateTaskData(title="x", category_id=1, project_ids=[project_id])


async def test_largest_valid_ids_give_invalid_input(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await first_category(session_factory)

    for data in (
        CreateTaskData(title="x", category_id=INT32_MAX),
        CreateTaskData(title="x", category_id=category, project_ids=[INT64_MAX]),
    ):
        with pytest.raises(InvalidInput):
            await run(session_factory, user_id, data)

    assert await counts(session_factory) == (0, 0, 0, 0)


@pytest.mark.parametrize("field", ["description", "recurrence_rule", "source_ref"])
@pytest.mark.parametrize("value", ["", "   "])
def test_blank_optional_strings_become_none(field: str, value: str) -> None:
    data = CreateTaskData.model_validate({"title": "x", "category_id": 1, field: value})
    assert getattr(data, field) is None


async def test_task_timestamps_come_from_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = await first_category(session_factory)

    await run(session_factory, user_id, CreateTaskData(title="x", category_id=category))

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
        log = (await session.execute(select(ActionLog))).scalar_one()
    assert task.created_at == NOW
    assert task.updated_at == NOW
    assert log.after is not None
    assert log.after["created_at"] == NOW.isoformat()


async def test_foreign_default_category_of_own_project_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    foreign = await make_user_category(session_factory, other, "Чужая")
    project = await make_project(session_factory, owner, "Сайт", foreign)

    with pytest.raises(InvalidInput):
        await run(session_factory, owner, CreateTaskData(title="x", project_ids=[project]))

    assert await counts(session_factory) == (0, 0, 0, 0)


async def test_own_and_foreign_project_together_save_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    category = await first_category(session_factory)
    own = await make_project(session_factory, owner, "Свой", category)
    foreign = await make_project(session_factory, other, "Чужой", category)

    for project_ids in ([own, foreign], [foreign, own]):
        with pytest.raises(InvalidInput):
            await run(
                session_factory,
                owner,
                CreateTaskData(title="x", category_id=category, project_ids=project_ids),
            )

    assert await counts(session_factory) == (0, 0, 0, 0)


async def test_projects_keep_given_order_for_default_category(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    async with session_factory() as session:
        categories = list(
            await session.scalars(
                select(Category.id).where(Category.user_id.is_(None)).order_by(Category.id)
            )
        )
    # Created first, so it has the lower ID; listed second, so it must not win.
    later = await make_project(session_factory, user_id, "Первый", categories[0])
    earlier = await make_project(session_factory, user_id, "Второй", categories[1])

    await run(session_factory, user_id, CreateTaskData(title="x", project_ids=[earlier, later]))

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
    assert task.category_id == categories[1]
