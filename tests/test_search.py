"""F-27: full-text search over task titles and descriptions (PostgreSQL, `russian`).

`search_text(uow, query)` finds the user's tasks by word forms: «отчёт» finds
«отчёта». A word without «ё» finds it with «ё». All words of the query
must match. Archived tasks and tasks of other users are never found.
"""

from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import SEARCH_LIMIT
from app.db.models import Task
from app.services.search.service import search_text
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    category_id,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import STRANGER_ID


async def add_task(
    factory: async_sessionmaker[AsyncSession],
    title: str,
    *,
    description: str | None = None,
    user_id: int | None = None,
) -> int:
    user = user_id if user_id is not None else await owner_id(factory)
    personal = await category_id(factory, "Personal")
    async with UnitOfWork(factory, user) as uow:
        created = await create_task(
            uow, CreateTaskData(title=title, description=description, category_id=personal)
        )
        await uow.commit()
    return created.entity_ids[0]


async def stranger_id(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        user = await get_or_create_user(session, telegram_id=STRANGER_ID)
        await session.commit()
        return user.id


async def search(factory: async_sessionmaker[AsyncSession], query: str, **kwargs: int) -> list[int]:
    user_id = await owner_id(factory)
    async with UnitOfWork(factory, user_id) as uow:
        return [task.id for task in await search_text(uow, query, **kwargs)]


async def test_finds_by_word_form(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    report = await add_task(session_factory, "Подготовить отчёт")
    await add_task(session_factory, "Купить молоко")

    assert await search(session_factory, "отчёта") == [report]
    assert await search(session_factory, "отчёты") == [report]


async def test_yo_and_ye_are_the_same_letter(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    with_yo = await add_task(session_factory, "Подготовить отчёт")
    without_yo = await add_task(session_factory, "Сдать отчет Анвару")

    assert sorted(await search(session_factory, "отчет")) == [with_yo, without_yo]
    assert sorted(await search(session_factory, "ОТЧЁТА")) == [with_yo, without_yo]


async def test_finds_by_description(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task = await add_task(session_factory, "Позвонить", description="Обсудить договор для SoftClub")

    assert await search(session_factory, "договора") == [task]
    assert await search(session_factory, "softclub") == [task]


async def test_all_words_of_the_query_must_match(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    anvar = await add_task(session_factory, "Отчёт для Анвара")
    await add_task(session_factory, "Отчёт для Ивана")

    assert await search(session_factory, "отчёт Анвару") == [anvar]


async def test_archived_tasks_are_not_found(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    active = await add_task(session_factory, "Подготовить отчёт")
    archived = await add_task(session_factory, "Старый отчёт")
    async with session_factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == archived)
            .values(archived_at=datetime(2026, 3, 1, tzinfo=UTC))
        )
        await session.commit()

    assert await search(session_factory, "отчёт") == [active]


async def test_tasks_of_other_users_are_not_found(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    mine = await add_task(session_factory, "Подготовить отчёт")
    await add_task(session_factory, "Чужой отчёт", user_id=await stranger_id(session_factory))

    assert await search(session_factory, "отчёт") == [mine]


async def test_results_are_limited(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    for number in range(SEARCH_LIMIT + 2):
        await add_task(session_factory, f"Отчёт номер {number}")

    assert len(await search(session_factory, "отчёт")) == SEARCH_LIMIT
    assert len(await search(session_factory, "отчёт", limit=3)) == 3


async def test_nothing_found_returns_empty_list(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Подготовить отчёт")

    assert await search(session_factory, "молоко") == []


async def test_blank_or_stop_word_query_finds_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Подготовить отчёт и презентацию")

    assert await search(session_factory, "") == []
    assert await search(session_factory, "   ") == []
    assert await search(session_factory, "и") == []


async def test_query_syntax_characters_are_plain_text(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task = await add_task(session_factory, "Подготовить отчёт")

    assert await search(session_factory, "отчёт & | ! ( ) : * '") == [task]
    assert await search(session_factory, "!!!") == []
