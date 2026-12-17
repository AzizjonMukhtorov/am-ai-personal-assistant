"""F-09: task schema — tasks, projects, reminders, action log, pending actions, outbox."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.models import Category, Task
from app.db.session import create_engine, create_session_factory
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent

NEW_TABLES = {
    "tasks",
    "projects",
    "task_projects",
    "reminders",
    "action_log",
    "pending_actions",
    "notion_outbox",
}
NEW_ENUMS = {"task_status", "task_priority", "task_kind", "task_source", "project_status"}


def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


def schema_of(database_url: str) -> tuple[set[str], set[str]]:
    """Table names and enum type names in the public schema."""

    def read_sync(connection: Connection) -> tuple[set[str], set[str]]:
        tables = set(inspect(connection).get_table_names())
        enums = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT t.typname FROM pg_type t "
                    "JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE t.typtype = 'e' AND n.nspname = 'public'"
                )
            )
        }
        return tables, enums

    async def read() -> tuple[set[str], set[str]]:
        engine = create_async_engine(database_url)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(read_sync)
        finally:
            await engine.dispose()

    return asyncio.run(read())


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    command.upgrade(alembic_config(database_url), "head")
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


async def owner_and_category(session: AsyncSession) -> tuple[int, int]:
    user = await get_or_create_user(session, telegram_id=424242)
    category_id = await session.scalar(select(Category.id).order_by(Category.sort_order).limit(1))
    assert category_id is not None
    return user.id, category_id


def test_migration_creates_and_drops_task_schema(database_url: str) -> None:
    config = alembic_config(database_url)

    command.upgrade(config, "head")
    tables, enums = schema_of(database_url)
    assert tables >= NEW_TABLES
    assert enums >= NEW_ENUMS

    command.downgrade(config, "0002")
    tables, enums = schema_of(database_url)
    assert not NEW_TABLES & tables
    assert not NEW_ENUMS & enums
    assert {"users", "user_settings", "categories"} <= tables

    command.upgrade(config, "head")
    tables, _ = schema_of(database_url)
    assert tables >= NEW_TABLES


async def test_every_new_table_except_link_has_required_user_id(session: AsyncSession) -> None:
    rows = await session.execute(
        text(
            "SELECT table_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'user_id'"
        )
    )
    nullable_by_table = {table: nullable for table, nullable in rows.all()}
    for table in NEW_TABLES - {"task_projects"}:
        assert nullable_by_table.get(table) == "NO", f"{table}.user_id must be NOT NULL"


async def test_task_is_saved_with_user_id_and_defaults(session: AsyncSession) -> None:
    user_id, category_id = await owner_and_category(session)

    session.add(Task(user_id=user_id, title="Подготовить отчёт", category_id=category_id))
    await session.commit()
    session.expunge_all()

    task = (await session.execute(select(Task))).scalar_one()
    assert task.user_id == user_id
    assert task.title == "Подготовить отчёт"
    assert task.category_id == category_id
    assert task.status == "todo"
    assert task.priority == "medium"
    assert task.kind == "task"
    assert task.source == "text"
    assert task.due_has_time is False
    assert task.due_at is None
    assert task.created_at is not None
    assert task.created_at.tzinfo is not None
    assert task.completed_at is None
    assert task.archived_at is None


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("tasks", "status"),
        ("tasks", "priority"),
        ("tasks", "kind"),
        ("tasks", "source"),
        ("projects", "status"),
    ],
)
async def test_database_rejects_invalid_enum_value(
    session: AsyncSession, table: str, column: str
) -> None:
    user_id, category_id = await owner_and_category(session)
    if table == "tasks":
        statement = text(
            f"INSERT INTO tasks (user_id, title, category_id, {column}) "
            "VALUES (:user_id, 'x', :category_id, 'bogus')"
        )
    else:
        statement = text(
            f"INSERT INTO projects (user_id, name, {column}) VALUES (:user_id, 'x', 'bogus')"
        )

    with pytest.raises(DBAPIError):
        await session.execute(statement, {"user_id": user_id, "category_id": category_id})
    await session.rollback()


async def test_task_requires_existing_user(session: AsyncSession) -> None:
    _, category_id = await owner_and_category(session)
    session.add(Task(user_id=999_999, title="x", category_id=category_id))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_meeting_requires_exact_time(session: AsyncSession) -> None:
    user_id, category_id = await owner_and_category(session)
    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO tasks (user_id, title, category_id, kind, due_has_time) "
                "VALUES (:user_id, 'Встреча', :category_id, 'meeting', false)"
            ),
            {"user_id": user_id, "category_id": category_id},
        )
    await session.rollback()


async def test_search_vector_matches_russian_word_forms(session: AsyncSession) -> None:
    user_id, category_id = await owner_and_category(session)
    session.add(
        Task(
            user_id=user_id,
            title="Подготовить отчёты",
            description="для команды SoftClub",
            category_id=category_id,
        )
    )
    await session.commit()

    found = await session.scalar(
        text("SELECT count(*) FROM tasks WHERE search_vector @@ plainto_tsquery('russian', :q)"),
        {"q": "отчёт команда"},
    )
    assert found == 1


async def test_project_name_unique_per_user_ignoring_case(session: AsyncSession) -> None:
    user_id, _ = await owner_and_category(session)
    other = await get_or_create_user(session, telegram_id=7)
    insert = text("INSERT INTO projects (user_id, name) VALUES (:user_id, :name)")

    await session.execute(insert, {"user_id": user_id, "name": "SoftClub Online"})
    await session.execute(insert, {"user_id": other.id, "name": "SoftClub Online"})
    await session.commit()

    with pytest.raises(IntegrityError):
        await session.execute(insert, {"user_id": user_id, "name": "softclub online"})
    await session.rollback()


async def test_deleting_task_removes_its_links_and_reminders(session: AsyncSession) -> None:
    user_id, category_id = await owner_and_category(session)
    params = {"user_id": user_id, "category_id": category_id}
    task_id = await session.scalar(
        text(
            "INSERT INTO tasks (user_id, title, category_id) "
            "VALUES (:user_id, 'x', :category_id) RETURNING id"
        ),
        params,
    )
    project_id = await session.scalar(
        text("INSERT INTO projects (user_id, name) VALUES (:user_id, 'P') RETURNING id"), params
    )
    await session.execute(
        text("INSERT INTO task_projects (task_id, project_id) VALUES (:t, :p)"),
        {"t": task_id, "p": project_id},
    )
    await session.execute(
        text(
            "INSERT INTO reminders (user_id, task_id, remind_at) "
            "VALUES (:user_id, :t, now() + interval '1 hour')"
        ),
        {"user_id": user_id, "t": task_id},
    )
    await session.commit()

    await session.execute(text("DELETE FROM tasks WHERE id = :t"), {"t": task_id})
    await session.commit()

    assert await session.scalar(text("SELECT count(*) FROM task_projects")) == 0
    assert await session.scalar(text("SELECT count(*) FROM reminders")) == 0
    assert await session.scalar(text("SELECT count(*) FROM projects")) == 1


async def test_pending_action_gets_generated_uuid(session: AsyncSession) -> None:
    user_id, _ = await owner_and_category(session)
    action_id = await session.scalar(
        text(
            "INSERT INTO pending_actions (user_id, tool_name, arguments, expires_at) "
            "VALUES (:user_id, 'delete_task', '{\"task_id\": 1}', now() + interval '10 minutes') "
            "RETURNING id::text"
        ),
        {"user_id": user_id},
    )
    assert action_id is not None
    assert len(action_id) == 36
