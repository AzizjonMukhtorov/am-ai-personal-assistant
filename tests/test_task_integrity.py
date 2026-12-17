"""F-09 review: due-time consistency and no cross-user links between rows."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category
from app.db.session import create_engine, create_session_factory
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session(migrated: str) -> AsyncIterator[AsyncSession]:
    engine = create_engine(migrated)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            yield session
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE users, tasks, projects, task_projects, reminders, action_log, "
                    "pending_actions, notion_outbox RESTART IDENTITY CASCADE"
                )
            )
    finally:
        await engine.dispose()


async def category_id(session: AsyncSession) -> int:
    found = await session.scalar(select(Category.id).order_by(Category.sort_order).limit(1))
    assert found is not None
    return found


async def two_users(session: AsyncSession) -> tuple[int, int]:
    owner = await get_or_create_user(session, telegram_id=1)
    other = await get_or_create_user(session, telegram_id=2)
    return owner.id, other.id


async def add_task(
    session: AsyncSession,
    user_id: int,
    *,
    kind: str = "task",
    due_at: datetime | None = None,
    due_has_time: bool = False,
) -> int:
    task_id = await session.scalar(
        text(
            "INSERT INTO tasks (user_id, title, category_id, kind, due_at, due_has_time) "
            "VALUES (:user_id, 'x', :category_id, CAST(:kind AS task_kind), "
            "CAST(:due_at AS timestamptz), :due_has_time) RETURNING id"
        ),
        {
            "user_id": user_id,
            "category_id": await category_id(session),
            "kind": kind,
            "due_at": due_at,
            "due_has_time": due_has_time,
        },
    )
    assert task_id is not None
    return int(task_id)


async def add_project(session: AsyncSession, user_id: int, name: str = "P") -> int:
    project_id = await session.scalar(
        text("INSERT INTO projects (user_id, name) VALUES (:user_id, :name) RETURNING id"),
        {"user_id": user_id, "name": name},
    )
    assert project_id is not None
    return int(project_id)


# --- due time consistency ---------------------------------------------------


async def test_meeting_with_time_flag_but_no_date_is_rejected(session: AsyncSession) -> None:
    owner, _ = await two_users(session)
    with pytest.raises(IntegrityError):
        await add_task(session, owner, kind="meeting", due_has_time=True)
    await session.rollback()


async def test_task_with_time_flag_but_no_date_is_rejected(session: AsyncSession) -> None:
    owner, _ = await two_users(session)
    with pytest.raises(IntegrityError):
        await add_task(session, owner, due_has_time=True)
    await session.rollback()


async def test_meeting_with_exact_time_is_accepted(session: AsyncSession) -> None:
    owner, _ = await two_users(session)
    await add_task(
        session,
        owner,
        kind="meeting",
        due_at=datetime(2027, 1, 10, 9, tzinfo=UTC),
        due_has_time=True,
    )
    await session.commit()


# --- task_projects ------------------------------------------------------------


async def test_link_takes_user_id_from_task(session: AsyncSession) -> None:
    owner, _ = await two_users(session)
    task_id = await add_task(session, owner)
    project_id = await add_project(session, owner)

    await session.execute(
        text("INSERT INTO task_projects (task_id, project_id) VALUES (:t, :p)"),
        {"t": task_id, "p": project_id},
    )
    await session.commit()

    assert await session.scalar(text("SELECT user_id FROM task_projects")) == owner


async def test_task_cannot_link_to_other_users_project(session: AsyncSession) -> None:
    owner, other = await two_users(session)
    task_id = await add_task(session, owner)
    foreign_project = await add_project(session, other)
    await session.commit()

    with pytest.raises(IntegrityError):
        await session.execute(
            text("INSERT INTO task_projects (task_id, project_id) VALUES (:t, :p)"),
            {"t": task_id, "p": foreign_project},
        )
    await session.rollback()


async def test_link_with_wrong_user_id_is_rejected(session: AsyncSession) -> None:
    owner, other = await two_users(session)
    task_id = await add_task(session, owner)
    project_id = await add_project(session, owner)
    await session.commit()

    with pytest.raises(IntegrityError):
        await session.execute(
            text("INSERT INTO task_projects (user_id, task_id, project_id) VALUES (:u, :t, :p)"),
            {"u": other, "t": task_id, "p": project_id},
        )
    await session.rollback()


async def test_task_projects_user_id_is_required(session: AsyncSession) -> None:
    nullable = await session.scalar(
        text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'task_projects' "
            "AND column_name = 'user_id'"
        )
    )
    assert nullable == "NO"


# --- reminders and recurrence -------------------------------------------------


async def test_reminder_user_must_match_task_user(session: AsyncSession) -> None:
    owner, other = await two_users(session)
    task_id = await add_task(session, owner)
    await session.commit()

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO reminders (user_id, task_id, remind_at) "
                "VALUES (:u, :t, now() + interval '1 hour')"
            ),
            {"u": other, "t": task_id},
        )
    await session.rollback()


async def test_recurrence_parent_must_belong_to_same_user(session: AsyncSession) -> None:
    owner, other = await two_users(session)
    foreign_task = await add_task(session, other)
    own_task = await add_task(session, owner)
    await session.commit()

    with pytest.raises(IntegrityError):
        await session.execute(
            text("UPDATE tasks SET recurrence_parent_id = :p WHERE id = :t"),
            {"p": foreign_task, "t": own_task},
        )
    await session.rollback()


async def test_deleting_recurrence_parent_keeps_child(session: AsyncSession) -> None:
    owner, _ = await two_users(session)
    parent = await add_task(session, owner)
    child = await add_task(session, owner)
    await session.execute(
        text("UPDATE tasks SET recurrence_parent_id = :p WHERE id = :c"), {"p": parent, "c": child}
    )
    await session.commit()

    await session.execute(text("DELETE FROM tasks WHERE id = :p"), {"p": parent})
    await session.commit()

    row = (
        await session.execute(
            text("SELECT user_id, recurrence_parent_id FROM tasks WHERE id = :c"), {"c": child}
        )
    ).one()
    assert row.user_id == owner
    assert row.recurrence_parent_id is None
