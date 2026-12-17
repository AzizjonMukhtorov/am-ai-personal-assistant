"""F-12: update_task by ID, called directly without AI."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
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
    TaskSource,
    TaskStatus,
)
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, NotFound
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import create_task, update_task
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


async def make_user_category(
    factory: async_sessionmaker[AsyncSession], user_id: int, name: str
) -> int:
    async with factory() as session:
        category = Category(user_id=user_id, name=name)
        session.add(category)
        await session.commit()
        return category.id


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
    changes: UpdateTaskData,
    at: datetime = LATER,
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await update_task(uow, task_id, changes)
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


async def update_logs(factory: async_sessionmaker[AsyncSession]) -> list[ActionLog]:
    async with factory() as session:
        result = await session.scalars(
            select(ActionLog).where(ActionLog.action == "update_task").order_by(ActionLog.id)
        )
        return list(result)


async def outbox_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(NotionOutbox)) or 0


async def test_changes_only_given_fields(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    category = (await system_categories(session_factory))[2]
    project = await make_project(session_factory, user_id, "Сайт")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Созвон по логотипу",
        description="Обсудить логотип",
        due_at=NOW + timedelta(days=3),
        due_has_time=True,
        kind=TaskKind.MEETING,
        priority=TaskPriority.HIGH,
        category_id=category,
        project_ids=[project],
        recurrence_rule="FREQ=WEEKLY;BYDAY=MO",
        source=TaskSource.VOICE,
        source_ref="msg:42",
    )
    before = await load(session_factory, task_id)

    result = await run(session_factory, user_id, task_id, UpdateTaskData(title="Созвон"))

    assert result.ok
    after = await load(session_factory, task_id)
    assert after["title"] == "Созвон"
    unchanged = {key for key in before if key not in {"title", "updated_at"}}
    assert {key: after[key] for key in unchanged} == {key: before[key] for key in unchanged}


async def test_every_field_can_be_changed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    categories = await system_categories(session_factory)
    old_project = await make_project(session_factory, user_id, "Сайт")
    new_project = await make_project(session_factory, user_id, "Школа")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Логотип",
        category_id=categories[0],
        project_ids=[old_project],
    )
    due = NOW + timedelta(days=2)

    await run(
        session_factory,
        user_id,
        task_id,
        UpdateTaskData(
            title="Встреча дизайнера",
            description="Принести эскизы",
            due_at=due,
            due_has_time=True,
            kind=TaskKind.MEETING,
            priority=TaskPriority.LOW,
            category_id=categories[3],
            project_ids=[new_project],
            recurrence_rule="FREQ=DAILY",
            status=TaskStatus.IN_PROGRESS,
        ),
    )

    after = await load(session_factory, task_id)
    assert after["title"] == "Встреча дизайнера"
    assert after["description"] == "Принести эскизы"
    assert after["due_at"] == due.isoformat()
    assert after["due_has_time"] is True
    assert after["kind"] == "meeting"
    assert after["priority"] == "low"
    assert after["category_id"] == categories[3]
    assert after["project_ids"] == [new_project]
    assert after["recurrence_rule"] == "FREQ=DAILY"
    assert after["status"] == "in_progress"


async def test_explicit_null_clears_optional_fields(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    project = await make_project(session_factory, user_id, "Сайт")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Логотип",
        description="Эскизы",
        due_at=NOW + timedelta(days=1),
        due_has_time=True,
        project_ids=[project],
        category_id=(await system_categories(session_factory))[0],
        recurrence_rule="FREQ=DAILY",
    )

    await run(
        session_factory,
        user_id,
        task_id,
        UpdateTaskData(description=None, due_at=None, recurrence_rule=None, project_ids=[]),
    )

    after = await load(session_factory, task_id)
    assert after["description"] is None
    assert after["due_at"] is None
    # A cleared date takes its time flag with it.
    assert after["due_has_time"] is False
    assert after["recurrence_rule"] is None
    assert after["project_ids"] == []


async def test_blank_optional_strings_clear_the_field(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x", description="Эскизы")

    await run(session_factory, user_id, task_id, UpdateTaskData(description="   "))

    assert (await load(session_factory, task_id))["description"] is None


async def test_action_log_keeps_before_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    first = await make_project(session_factory, user_id, "Сайт")
    second = await make_project(session_factory, user_id, "Школа")
    task_id = await make_task(
        session_factory,
        user_id,
        title="Логотип",
        priority=TaskPriority.HIGH,
        project_ids=[second, first],
        category_id=(await system_categories(session_factory))[0],
    )
    before = await load(session_factory, task_id)

    result = await run(
        session_factory,
        user_id,
        task_id,
        UpdateTaskData(title="Новый логотип", project_ids=[second]),
    )

    after = await load(session_factory, task_id)
    [log] = await update_logs(session_factory)
    assert log.user_id == user_id
    assert log.entity_type == "task"
    assert log.entity_id == task_id
    assert log.created_at == LATER
    assert log.before == before
    assert log.before["title"] == "Логотип"
    assert log.before["project_ids"] == [first, second]
    assert log.after == after
    assert log.after["title"] == "Новый логотип"
    assert log.after["project_ids"] == [second]
    assert result.action_log_id == log.id
    async with session_factory() as session:
        outbox = (
            await session.execute(select(NotionOutbox).order_by(NotionOutbox.id.desc()).limit(1))
        ).scalar_one()
    assert outbox.entity_type == "task"
    assert outbox.entity_id == task_id
    assert outbox.operation == "upsert"
    assert outbox.next_attempt_at == LATER
    assert await outbox_count(session_factory) == 2


async def test_create_task_snapshot_has_project_ids(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    first = await make_project(session_factory, user_id, "Сайт")
    second = await make_project(session_factory, user_id, "Школа")

    task_id = await make_task(
        session_factory,
        user_id,
        title="x",
        project_ids=[second, first],
        category_id=(await system_categories(session_factory))[0],
    )

    async with session_factory() as session:
        log = (await session.execute(select(ActionLog))).scalar_one()
    assert log.after == await load(session_factory, task_id)
    assert log.after is not None and log.after["project_ids"] == [first, second]


async def test_returns_result(session_factory: async_sessionmaker[AsyncSession]) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")

    result = await run(session_factory, user_id, task_id, UpdateTaskData(title="y"))

    assert isinstance(result, Result)
    assert result.ok is True
    assert result.message
    assert result.entity_ids == [task_id]
    assert result.action_log_id is not None


async def test_updated_at_comes_from_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")

    await run(session_factory, user_id, task_id, UpdateTaskData(title="y"))

    after = await load(session_factory, task_id)
    assert after["created_at"] == NOW.isoformat()
    assert after["updated_at"] == LATER.isoformat()


async def test_task_of_another_user_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    task_id = await make_task(session_factory, other, title="Чужая")
    before = await load(session_factory, task_id)

    with pytest.raises(NotFound):
        await run(session_factory, owner, task_id, UpdateTaskData(title="Взлом"))

    assert await load(session_factory, task_id) == before
    assert await update_logs(session_factory) == []
    assert await outbox_count(session_factory) == 1


@pytest.mark.parametrize("task_id", [999_999, 0, -1, 2**63])
async def test_missing_task_is_not_found(
    session_factory: async_sessionmaker[AsyncSession], task_id: int
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(NotFound):
        await run(session_factory, user_id, task_id, UpdateTaskData(title="y"))

    assert await update_logs(session_factory) == []


async def test_archived_task_is_not_changed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="Старая")
    async with session_factory() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(archived_at=NOW))
        await session.commit()
    before = await load(session_factory, task_id)

    with pytest.raises(NotFound):
        await run(session_factory, user_id, task_id, UpdateTaskData(title="Новая"))

    assert await load(session_factory, task_id) == before
    assert await update_logs(session_factory) == []


async def test_done_sets_completed_at_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")

    await run(session_factory, user_id, task_id, UpdateTaskData(status=TaskStatus.DONE))
    assert (await load(session_factory, task_id))["completed_at"] == LATER.isoformat()

    await run(
        session_factory,
        user_id,
        task_id,
        UpdateTaskData(status=TaskStatus.DONE),
        at=EVEN_LATER,
    )
    assert (await load(session_factory, task_id))["completed_at"] == LATER.isoformat()


async def test_leaving_done_clears_completed_at(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")
    await run(session_factory, user_id, task_id, UpdateTaskData(status=TaskStatus.DONE))

    await run(
        session_factory,
        user_id,
        task_id,
        UpdateTaskData(status=TaskStatus.TODO),
        at=EVEN_LATER,
    )

    after = await load(session_factory, task_id)
    assert after["status"] == "todo"
    assert after["completed_at"] is None


async def test_other_changes_keep_completed_at(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")
    await run(session_factory, user_id, task_id, UpdateTaskData(status=TaskStatus.DONE))

    await run(session_factory, user_id, task_id, UpdateTaskData(title="y"), at=EVEN_LATER)

    after = await load(session_factory, task_id)
    assert after["status"] == "done"
    assert after["completed_at"] == LATER.isoformat()


@pytest.mark.parametrize(
    "changes",
    [
        # The task has no date, so it cannot become a meeting.
        UpdateTaskData(kind=TaskKind.MEETING),
        # A date alone is not enough for a meeting.
        UpdateTaskData(kind=TaskKind.MEETING, due_at=NOW + timedelta(days=1)),
    ],
)
async def test_task_cannot_become_meeting_without_time(
    session_factory: async_sessionmaker[AsyncSession], changes: UpdateTaskData
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")
    before = await load(session_factory, task_id)

    with pytest.raises(InvalidInput):
        await run(session_factory, user_id, task_id, changes)

    assert await load(session_factory, task_id) == before
    assert await update_logs(session_factory) == []


@pytest.mark.parametrize(
    "changes",
    [
        UpdateTaskData(due_has_time=False),
        UpdateTaskData(due_at=None),
    ],
)
async def test_meeting_cannot_lose_its_time(
    session_factory: async_sessionmaker[AsyncSession], changes: UpdateTaskData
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
    before = await load(session_factory, task_id)

    with pytest.raises(InvalidInput):
        await run(session_factory, user_id, task_id, changes)

    assert await load(session_factory, task_id) == before


async def test_time_flag_without_date_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")

    with pytest.raises(InvalidInput):
        await run(session_factory, user_id, task_id, UpdateTaskData(due_has_time=True))


async def test_meeting_can_be_moved(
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
    moved = NOW + timedelta(days=2, hours=3)

    await run(session_factory, user_id, task_id, UpdateTaskData(due_at=moved))

    after = await load(session_factory, task_id)
    assert after["due_at"] == moved.isoformat()
    assert after["due_has_time"] is True


@pytest.mark.parametrize(
    "due",
    [
        LATER - timedelta(days=366),
        LATER + timedelta(days=5 * 366),
    ],
)
async def test_due_out_of_range_is_rejected(
    session_factory: async_sessionmaker[AsyncSession], due: datetime
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")
    before = await load(session_factory, task_id)

    with pytest.raises(InvalidInput):
        await run(session_factory, user_id, task_id, UpdateTaskData(due_at=due))

    assert await load(session_factory, task_id) == before


async def test_unknown_or_foreign_category_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    foreign = await make_user_category(session_factory, other, "Чужая")
    own = await make_user_category(session_factory, owner, "Своя")
    task_id = await make_task(session_factory, owner, title="x")
    before = await load(session_factory, task_id)

    for category_id in (foreign, 999_999):
        with pytest.raises(InvalidInput):
            await run(session_factory, owner, task_id, UpdateTaskData(category_id=category_id))
    assert await load(session_factory, task_id) == before

    await run(session_factory, owner, task_id, UpdateTaskData(category_id=own))
    assert (await load(session_factory, task_id))["category_id"] == own


async def test_unknown_or_foreign_project_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await make_user(session_factory, 1)
    other = await make_user(session_factory, 2)
    own = await make_project(session_factory, owner, "Свой")
    foreign = await make_project(session_factory, other, "Чужой")
    task_id = await make_task(
        session_factory,
        owner,
        title="x",
        project_ids=[own],
        category_id=(await system_categories(session_factory))[0],
    )
    before = await load(session_factory, task_id)

    for project_ids in ([foreign], [own, foreign], [999_999]):
        with pytest.raises(InvalidInput):
            await run(session_factory, owner, task_id, UpdateTaskData(project_ids=project_ids))

    assert await load(session_factory, task_id) == before


async def test_duplicate_project_ids_are_linked_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    project = await make_project(session_factory, user_id, "Сайт")
    task_id = await make_task(session_factory, user_id, title="x")

    await run(session_factory, user_id, task_id, UpdateTaskData(project_ids=[project, project]))

    assert (await load(session_factory, task_id))["project_ids"] == [project]


async def test_changing_projects_keeps_category(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    categories = await system_categories(session_factory)
    async with session_factory() as session:
        project = Project(user_id=user_id, name="Школа", default_category_id=categories[4])
        session.add(project)
        await session.commit()
        project_id = project.id
    task_id = await make_task(session_factory, user_id, title="x", category_id=categories[0])

    await run(session_factory, user_id, task_id, UpdateTaskData(project_ids=[project_id]))

    assert (await load(session_factory, task_id))["category_id"] == categories[0]


async def test_nothing_saved_without_commit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)
    task_id = await make_task(session_factory, user_id, title="x")
    before = await load(session_factory, task_id)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(LATER)) as uow:
        await update_task(uow, task_id, UpdateTaskData(title="y", project_ids=[]))

    assert await load(session_factory, task_id) == before
    assert await update_logs(session_factory) == []


def test_changes_must_not_be_empty() -> None:
    with pytest.raises(ValidationError):
        UpdateTaskData()


@pytest.mark.parametrize("field", ["user_id", "archived_at", "completed_at", "source", "id"])
def test_unknown_fields_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        UpdateTaskData.model_validate({"title": "x", field: 1})


@pytest.mark.parametrize(
    "field",
    ["title", "due_has_time", "kind", "priority", "category_id", "project_ids", "status"],
)
def test_required_fields_cannot_be_cleared(field: str) -> None:
    with pytest.raises(ValidationError):
        UpdateTaskData.model_validate({field: None})


def test_title_is_stripped_and_not_blank() -> None:
    assert UpdateTaskData(title="  Логотип  ").title == "Логотип"
    for title in ("", "   "):
        with pytest.raises(ValidationError):
            UpdateTaskData(title=title)


def test_naive_due_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UpdateTaskData(due_at=datetime(2026, 3, 2, 10, 0))


def test_due_is_converted_to_utc() -> None:
    dushanbe = timezone(timedelta(hours=5))
    changes = UpdateTaskData(due_at=datetime(2026, 3, 2, 15, 0, tzinfo=dushanbe))
    assert changes.due_at == datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    assert changes.due_at is not None and changes.due_at.utcoffset() == timedelta(0)


def test_time_flag_with_cleared_date_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UpdateTaskData(due_at=None, due_has_time=True)


@pytest.mark.parametrize("field", ["category_id", "project_ids"])
def test_id_bounds(field: str) -> None:
    value: Any = 2**63 if field == "project_ids" else 2**31
    if field == "project_ids":
        value = [value]
    with pytest.raises(ValidationError):
        UpdateTaskData.model_validate({field: value})
