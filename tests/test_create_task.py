"""F-11: create_task service, called directly without AI."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import func, select, text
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
    TaskSource,
    TaskStatus,
)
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


async def test_saves_all_fields(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[2]
    project = await make_project(session_factory, user_id, "Сайт")
    due = NOW + timedelta(days=3)

    result = await run(
        session_factory,
        user_id,
        CreateTaskData(
            title="Созвон по логотипу",
            description="Обсудить логотип",
            due_at=due,
            due_has_time=True,
            kind=TaskKind.MEETING,
            priority=TaskPriority.HIGH,
            category_id=category,
            project_ids=[project],
            recurrence_rule="FREQ=WEEKLY;BYDAY=MO",
            source=TaskSource.VOICE,
            source_ref="msg:42",
        ),
    )

    assert result.ok
    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
        links = (await session.execute(select(TaskProject))).scalars().all()
    assert result.entity_ids == [task.id]
    assert task.user_id == user_id
    assert task.title == "Созвон по логотипу"
    assert task.description == "Обсудить логотип"
    assert task.due_at == due
    assert task.due_has_time is True
    assert task.kind == TaskKind.MEETING
    assert task.priority == TaskPriority.HIGH
    assert task.status == TaskStatus.TODO
    assert task.category_id == category
    assert task.recurrence_rule == "FREQ=WEEKLY;BYDAY=MO"
    assert task.source == TaskSource.VOICE
    assert task.source_ref == "msg:42"
    assert task.archived_at is None
    assert task.completed_at is None
    assert [(link.task_id, link.project_id, link.user_id) for link in links] == [
        (task.id, project, user_id)
    ]


async def test_defaults(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    await run(session_factory, user_id, CreateTaskData(title="Логотип", category_id=category))

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
    assert task.priority == TaskPriority.MEDIUM
    assert task.status == TaskStatus.TODO
    assert task.kind == TaskKind.TASK
    assert task.source == TaskSource.TEXT
    assert task.due_at is None
    assert task.due_has_time is False
    assert task.description is None
    assert task.recurrence_rule is None


def test_title_is_stripped_and_required() -> None:
    assert CreateTaskData(title="  Логотип  ", category_id=1).title == "Логотип"
    for title in ("", "   "):
        with pytest.raises(ValidationError):
            CreateTaskData(title=title, category_id=1)


def test_meeting_without_time_is_rejected() -> None:
    with pytest.raises(ValidationError):
        CreateTaskData(title="Встреча", kind=TaskKind.MEETING, category_id=1)
    with pytest.raises(ValidationError):
        CreateTaskData(
            title="Встреча",
            kind=TaskKind.MEETING,
            due_at=NOW + timedelta(days=1),
            due_has_time=False,
            category_id=1,
        )


def test_time_flag_without_date_is_rejected() -> None:
    with pytest.raises(ValidationError):
        CreateTaskData(title="x", due_has_time=True, category_id=1)


def test_naive_due_is_rejected() -> None:
    with pytest.raises(ValidationError):
        CreateTaskData(title="x", due_at=datetime(2026, 3, 2, 10, 0), category_id=1)


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        CreateTaskData.model_validate({"title": "x", "category_id": 1, "user_id": 2})


async def test_due_is_stored_in_utc(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]
    dushanbe = timezone(timedelta(hours=5))
    due = datetime(2026, 3, 2, 15, 0, tzinfo=dushanbe)

    await run(
        session_factory,
        user_id,
        CreateTaskData(title="x", due_at=due, due_has_time=True, category_id=category),
    )

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
    assert task.due_at == datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    assert task.due_at is not None and task.due_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "due",
    [
        NOW - timedelta(days=366),
        NOW + timedelta(days=5 * 366),
    ],
)
async def test_due_out_of_range_is_rejected(
    session_factory: async_sessionmaker[AsyncSession], due: datetime
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    with pytest.raises(InvalidInput):
        await run(
            session_factory, user_id, CreateTaskData(title="x", due_at=due, category_id=category)
        )

    assert await counts(session_factory) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    "due",
    [
        NOW - timedelta(days=364),
        NOW + timedelta(days=5 * 365 - 1),
    ],
)
async def test_due_inside_range_is_accepted(
    session_factory: async_sessionmaker[AsyncSession], due: datetime
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    result = await run(
        session_factory, user_id, CreateTaskData(title="x", due_at=due, category_id=category)
    )

    assert result.ok


async def test_category_comes_from_project(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    categories = await system_categories(session_factory)
    without_default = await make_project(session_factory, user_id, "Без категории")
    with_default = await make_project(session_factory, user_id, "Школа", categories[4])
    other_default = await make_project(session_factory, user_id, "Финансы", categories[6])

    await run(
        session_factory,
        user_id,
        CreateTaskData(title="x", project_ids=[without_default, with_default, other_default]),
    )

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
    assert task.category_id == categories[4]


async def test_explicit_category_wins_over_project(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    categories = await system_categories(session_factory)
    project = await make_project(session_factory, user_id, "Школа", categories[4])

    await run(
        session_factory,
        user_id,
        CreateTaskData(title="x", category_id=categories[1], project_ids=[project]),
    )

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
    assert task.category_id == categories[1]


async def test_no_category_anywhere_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    project = await make_project(session_factory, user_id, "Без категории")

    for data in (CreateTaskData(title="x"), CreateTaskData(title="x", project_ids=[project])):
        with pytest.raises(InvalidInput):
            await run(session_factory, user_id, data)

    assert await counts(session_factory) == (0, 0, 0, 0)


async def test_unknown_category_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(InvalidInput):
        await run(session_factory, user_id, CreateTaskData(title="x", category_id=999_999))

    assert await counts(session_factory) == (0, 0, 0, 0)


async def test_category_of_another_user_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    foreign = await make_user_category(session_factory, other, "Чужая")
    own = await make_user_category(session_factory, owner, "Своя")

    with pytest.raises(InvalidInput):
        await run(session_factory, owner, CreateTaskData(title="x", category_id=foreign))
    assert await counts(session_factory) == (0, 0, 0, 0)

    result = await run(session_factory, owner, CreateTaskData(title="x", category_id=own))
    assert result.ok


async def test_unknown_or_foreign_project_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    category = (await system_categories(session_factory))[0]
    foreign = await make_project(session_factory, other, "Чужой", category)

    for project_ids in ([foreign], [999_999]):
        with pytest.raises(InvalidInput):
            await run(
                session_factory,
                owner,
                CreateTaskData(title="x", category_id=category, project_ids=project_ids),
            )

    assert await counts(session_factory) == (0, 0, 0, 0)


async def test_duplicate_project_ids_are_linked_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]
    project = await make_project(session_factory, user_id, "Сайт")

    await run(
        session_factory,
        user_id,
        CreateTaskData(title="x", category_id=category, project_ids=[project, project]),
    )

    assert await counts(session_factory) == (1, 1, 1, 1)


async def test_writes_action_log_and_outbox(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    await run(session_factory, user_id, CreateTaskData(title="Логотип", category_id=category))

    async with session_factory() as session:
        task = (await session.execute(select(Task))).scalar_one()
        log = (await session.execute(select(ActionLog))).scalar_one()
        outbox = (await session.execute(select(NotionOutbox))).scalar_one()
    assert log.user_id == user_id
    assert log.action == "create_task"
    assert log.entity_type == "task"
    assert log.entity_id == task.id
    assert log.before is None
    assert log.after is not None
    assert log.after["title"] == "Логотип"
    assert log.created_at == NOW
    assert outbox.user_id == user_id
    assert outbox.entity_type == "task"
    assert outbox.entity_id == task.id
    assert outbox.operation == "upsert"


async def test_returns_result_with_action_log_id(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    result = await run(
        session_factory, user_id, CreateTaskData(title="Логотип", category_id=category)
    )

    async with session_factory() as session:
        log_id = await session.scalar(select(ActionLog.id))
        task_id = await session.scalar(select(Task.id))
    assert isinstance(result, Result)
    assert result.ok is True
    assert result.message
    assert result.entity_ids == [task_id]
    assert result.action_log_id == log_id


async def test_nothing_saved_without_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[0]

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(NOW)) as uow:
        await create_task(uow, CreateTaskData(title="x", category_id=category))

    assert await counts(session_factory) == (0, 0, 0, 0)
