"""F-23: context for the AI model — date, time zone, projects, categories, recipients, history."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import build_messages, render_context
from app.config import DIALOG_HISTORY_LIMIT, DIALOG_HISTORY_WINDOW_MINUTES
from app.db.models import (
    Category,
    DialogMessage,
    Project,
    ProjectStatus,
    Recipient,
    RecipientKind,
    Task,
    UserSettings,
)
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.context import (
    AIContext,
    CategoryContext,
    HistoryMessage,
    ProjectContext,
    RecipientContext,
    build_ai_context,
)
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
# Friday, 2026-03-06, 14:30 in Dushanbe (UTC+5).
NOW = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)
# Friday 2026-03-06, 23:00 in Moscow, but already Saturday 2026-03-07, 01:00 in Dushanbe.
LATE_NOW = datetime(2026, 3, 6, 20, 0, tzinfo=UTC)
FOREIGN_MARK = "ЧУЖОЕ"


# --- fixtures ---------------------------------------------------------------------------------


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
            await connection.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
            await connection.execute(text("DELETE FROM categories WHERE user_id IS NOT NULL"))
    finally:
        await engine.dispose()


async def make_user(
    factory: async_sessionmaker[AsyncSession], telegram_id: int, zone: str | None = None
) -> int:
    async with factory() as session:
        user = await get_or_create_user(session, telegram_id)
        if zone is not None:
            await session.execute(
                update(UserSettings).where(UserSettings.user_id == user.id).values(timezone=zone)
            )
            await session.commit()
        return user.id


def uow_for(
    factory: async_sessionmaker[AsyncSession], user_id: int, now: datetime = NOW
) -> UnitOfWork:
    return UnitOfWork(factory, user_id, clock=FixedClock(now))


async def context_for(
    factory: async_sessionmaker[AsyncSession], user_id: int, now: datetime = NOW
) -> AIContext:
    async with uow_for(factory, user_id, now) as uow:
        return await build_ai_context(uow)


async def add(factory: async_sessionmaker[AsyncSession], *rows: object) -> None:
    async with factory() as session:
        session.add_all(rows)
        await session.commit()


async def system_category_id(factory: async_sessionmaker[AsyncSession], name: str) -> int:
    async with factory() as session:
        found = await session.scalar(
            text("SELECT id FROM categories WHERE user_id IS NULL AND name = :name"),
            {"name": name},
        )
        assert found is not None
        return int(found)


async def seed_foreign_user(factory: async_sessionmaker[AsyncSession]) -> int:
    """Another user with a project, task, recipient, category and message, all marked."""
    other = await make_user(factory, 2002, "Europe/Moscow")
    teaching = await system_category_id(factory, "Teaching")
    await add(
        factory,
        Project(user_id=other, name=f"{FOREIGN_MARK} проект", aliases=[f"{FOREIGN_MARK} алиас"]),
        Category(user_id=other, name=f"{FOREIGN_MARK} категория", sort_order=99),
        Recipient(user_id=other, name=f"{FOREIGN_MARK} Анвар", kind=RecipientKind.PERSON),
        DialogMessage(
            user_id=other, role="user", content=f"{FOREIGN_MARK} сообщение", created_at=NOW
        ),
        Task(user_id=other, title=f"{FOREIGN_MARK} задача", category_id=teaching),
    )
    return other


# --- date and time zone -----------------------------------------------------------------------


async def test_context_has_local_date_weekday_and_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)

    context = await context_for(session_factory, user_id)

    assert context.timezone == "Asia/Dushanbe"
    assert context.now == NOW
    assert context.now.utcoffset() == timedelta(hours=5)
    assert (context.now.hour, context.now.minute) == (14, 30)

    rendered = render_context(context)
    assert "2026-03-06" in rendered
    assert "пятница" in rendered
    assert "14:30" in rendered
    assert "Asia/Dushanbe" in rendered
    assert "UTC+05:00" in rendered


@pytest.mark.parametrize(
    ("zone", "local_date", "weekday", "clock", "offset"),
    [
        ("Asia/Dushanbe", "2026-03-07", "суббота", "01:00", "UTC+05:00"),
        ("Europe/Moscow", "2026-03-06", "пятница", "23:00", "UTC+03:00"),
        ("America/New_York", "2026-03-06", "пятница", "15:00", "UTC-05:00"),
    ],
)
async def test_date_and_weekday_follow_user_timezone(
    session_factory: async_sessionmaker[AsyncSession],
    zone: str,
    local_date: str,
    weekday: str,
    clock: str,
    offset: str,
) -> None:
    user_id = await make_user(session_factory, 1001, zone)

    context = await context_for(session_factory, user_id, LATE_NOW)
    rendered = render_context(context)

    assert context.timezone == zone
    assert context.now.date().isoformat() == local_date
    for part in (local_date, weekday, clock, zone, offset):
        assert part in rendered


async def test_broken_timezone_falls_back_to_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001, "Mars/Olympus")

    context = await context_for(session_factory, user_id)

    assert context.timezone == "Asia/Dushanbe"
    assert "Mars/Olympus" not in render_context(context)


# --- projects, categories, recipients ---------------------------------------------------------


async def test_projects_with_aliases_and_default_category(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    development = await system_category_id(session_factory, "Development")
    await add(
        session_factory,
        Project(
            user_id=user_id,
            name="SoftClub Online",
            aliases=["Софтклаб", "Софт"],
            default_category_id=development,
        ),
        Project(user_id=user_id, name="Дом"),
        Project(user_id=user_id, name="Старый сайт", status=ProjectStatus.ARCHIVED),
    )

    context = await context_for(session_factory, user_id)

    # Active projects only, by name.
    assert context.projects == (
        ProjectContext(
            name="SoftClub Online", aliases=("Софтклаб", "Софт"), category="Development"
        ),
        ProjectContext(name="Дом", aliases=(), category=None),
    )
    rendered = render_context(context)
    for part in ("SoftClub Online", "Софтклаб", "Софт", "Development", "Дом"):
        assert part in rendered
    assert "Старый сайт" not in rendered


async def test_categories_in_order_with_descriptions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    await add(
        session_factory,
        Category(user_id=user_id, name="Музыка", description="Гитара", sort_order=50),
    )

    context = await context_for(session_factory, user_id)

    names = [category.name for category in context.categories]
    assert names[:3] == ["Teaching", "Team Management", "Development"]
    assert names[-1] == "Музыка"
    assert len(names) == 11
    assert CategoryContext(name="Family", description="Семья, жена, родители, домашние дела") in (
        context.categories
    )
    rendered = render_context(context)
    for part in ("Teaching", "Преподавание", "Музыка", "Гитара"):
        assert part in rendered


async def test_recipients_with_aliases(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    await add(
        session_factory,
        Recipient(
            user_id=user_id,
            name="Мадина",
            aliases=["жена"],
            kind=RecipientKind.PERSON,
            username="madina",
        ),
        Recipient(
            user_id=user_id,
            name="SoftClub Team",
            aliases=["команда SoftClub"],
            kind=RecipientKind.GROUP,
        ),
    )

    context = await context_for(session_factory, user_id)

    assert context.recipients == (
        RecipientContext(
            name="SoftClub Team",
            aliases=("команда SoftClub",),
            kind=RecipientKind.GROUP,
            username=None,
        ),
        RecipientContext(
            name="Мадина", aliases=("жена",), kind=RecipientKind.PERSON, username="madina"
        ),
    )
    rendered = render_context(context)
    for part in ("Мадина", "жена", "@madina", "SoftClub Team", "команда SoftClub"):
        assert part in rendered


async def test_empty_user_gets_complete_context(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)

    context = await context_for(session_factory, user_id)

    assert context.projects == ()
    assert context.recipients == ()
    assert context.history == ()
    assert len(context.categories) == 10
    rendered = render_context(context)
    assert "2026-03-06" in rendered


# --- history ----------------------------------------------------------------------------------


async def test_history_is_recent_messages_oldest_first(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    window = timedelta(minutes=DIALOG_HISTORY_WINDOW_MINUTES)
    await add(
        session_factory,
        DialogMessage(
            user_id=user_id,
            role="user",
            content="слишком старое",
            created_at=NOW - window - timedelta(seconds=1),
        ),
        DialogMessage(
            user_id=user_id, role="user", content="на границе окна", created_at=NOW - window
        ),
        DialogMessage(
            user_id=user_id,
            role="user",
            content="купить хлеб завтра",
            created_at=NOW - timedelta(minutes=2),
        ),
        DialogMessage(
            user_id=user_id,
            role="assistant",
            content="Создал задачу «Купить хлеб»",
            created_at=NOW - timedelta(minutes=1),
        ),
    )

    context = await context_for(session_factory, user_id)

    assert context.history == (
        HistoryMessage(role="user", content="на границе окна"),
        HistoryMessage(role="user", content="купить хлеб завтра"),
        HistoryMessage(role="assistant", content="Создал задачу «Купить хлеб»"),
    )


async def test_history_keeps_only_last_messages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    total = DIALOG_HISTORY_LIMIT + 3
    await add(
        session_factory,
        *(
            DialogMessage(
                user_id=user_id,
                role="user",
                content=f"сообщение {i}",
                created_at=NOW - timedelta(seconds=total - i),
            )
            for i in range(total)
        ),
    )

    context = await context_for(session_factory, user_id)

    assert DIALOG_HISTORY_LIMIT == 10
    assert [message.content for message in context.history] == [
        f"сообщение {i}" for i in range(3, total)
    ]


# --- other users ------------------------------------------------------------------------------


async def test_other_users_data_is_not_in_context(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    await seed_foreign_user(session_factory)

    context = await context_for(session_factory, user_id)

    assert context.timezone == "Asia/Dushanbe"
    assert context.projects == ()
    assert context.recipients == ()
    assert context.history == ()
    assert len(context.categories) == 10
    messages = build_messages(context, "какие задачи на сегодня?")
    assert all(FOREIGN_MARK not in message["content"] for message in messages)


async def test_foreign_user_sees_own_data_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    await add(session_factory, Project(user_id=user_id, name="Мой проект"))
    other = await seed_foreign_user(session_factory)

    context = await context_for(session_factory, other)

    assert context.timezone == "Europe/Moscow"
    assert [project.name for project in context.projects] == [f"{FOREIGN_MARK} проект"]
    assert "Мой проект" not in render_context(context)
    # Tasks are not part of the context at all, not even the user's own.
    assert all(f"{FOREIGN_MARK} задача" not in m["content"] for m in build_messages(context, "?"))


# --- prompt and messages (pure) ---------------------------------------------------------------


def sample_context() -> AIContext:
    return AIContext(
        now=datetime(2026, 3, 6, 14, 30, tzinfo=UTC),
        timezone="UTC",
        projects=(ProjectContext(name="SoftClub Online", aliases=("Софтклаб",), category=None),),
        categories=(CategoryContext(name="Teaching", description="Преподавание"),),
        recipients=(),
        history=(
            HistoryMessage(role="user", content="купить хлеб"),
            HistoryMessage(role="assistant", content="Создал задачу"),
            HistoryMessage(role="tool", content="task_id=7"),
        ),
    )


def test_build_messages_order() -> None:
    messages = build_messages(sample_context(), "перенеси её на завтра")

    assert messages[0]["role"] == "system"
    assert render_context(sample_context()) in messages[0]["content"]
    assert [m["role"] for m in messages[1:3]] == ["user", "assistant"]
    assert messages[1]["content"] == "купить хлеб"
    # A tool result has no tool_call_id here, so it goes in as an assistant message.
    assert messages[3]["role"] == "assistant"
    assert "task_id=7" in messages[3]["content"]
    assert messages[-1] == {"role": "user", "content": "перенеси её на завтра"}
    assert len(messages) == 5
    assert all(set(message) == {"role", "content"} for message in messages)


def test_system_prompt_explains_date_format_in_russian() -> None:
    system = build_messages(sample_context(), "привет")[0]["content"]

    assert "YYYY-MM-DD" in system
    assert "YYYY-MM-DDTHH:MM" in system
    assert "пересланн" in system.lower()


def test_render_empty_context() -> None:
    context = AIContext(
        now=NOW,
        timezone="UTC",
        projects=(),
        categories=(),
        recipients=(),
        history=(),
    )

    rendered = render_context(context)

    assert "2026-03-06" in rendered
    assert "пятница" in rendered
    assert "UTC+00:00" in rendered
