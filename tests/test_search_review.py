"""F-27 review: query and limit bounds, result order, any task status.

The query comes from the model in F-28, so `search_text` checks it itself:
a NUL character or a query longer than `SEARCH_MAX_QUERY_LENGTH` is
`InvalidInput`, not a database error. `limit` must be 1 … `SEARCH_LIMIT`.
"""

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import SEARCH_LIMIT, SEARCH_MAX_QUERY_LENGTH
from app.db.models import Task, TaskStatus
from app.services.errors import InvalidInput
from tests.test_search import add_task, search
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    category_id,
    migrated,
    owner_id,
    session_factory,
)


async def test_nul_character_is_invalid_input(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Подготовить отчёт")

    with pytest.raises(InvalidInput):
        await search(session_factory, "отчёт\x00")


async def test_too_long_query_is_invalid_input(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task = await add_task(session_factory, "Подготовить отчёт")
    longest = "отчёт" + " " * (SEARCH_MAX_QUERY_LENGTH - len("отчёт"))

    assert await search(session_factory, longest) == [task]
    with pytest.raises(InvalidInput):
        await search(session_factory, longest + "x")


@pytest.mark.parametrize("limit", [0, -1, SEARCH_LIMIT + 1, 10**6])
async def test_limit_out_of_bounds_is_invalid_input(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    limit: int,
) -> None:
    await add_task(session_factory, "Подготовить отчёт")

    with pytest.raises(InvalidInput):
        await search(session_factory, "отчёт", limit=limit)


async def test_limit_bounds_are_allowed(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task = await add_task(session_factory, "Подготовить отчёт")

    assert await search(session_factory, "отчёт", limit=1) == [task]
    assert await search(session_factory, "отчёт", limit=SEARCH_LIMIT) == [task]


async def test_better_match_comes_first(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    weak = await add_task(session_factory, "Отчёт", description="Купить молоко и хлеб")
    strong = await add_task(session_factory, "Отчёт", description="Отчёт по отчётам за квартал")

    assert await search(session_factory, "отчёт") == [strong, weak]


async def test_equal_matches_newest_first(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    older = await add_task(session_factory, "Подготовить отчёт")
    newer = await add_task(session_factory, "Подготовить отчёт")

    assert await search(session_factory, "отчёт") == [newer, older]


@pytest.mark.parametrize("status", list(TaskStatus))
async def test_tasks_of_any_status_are_found(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    status: TaskStatus,
) -> None:
    task = await add_task(session_factory, "Подготовить отчёт")
    async with session_factory() as session:
        await session.execute(update(Task).where(Task.id == task).values(status=status))
        await session.commit()

    assert await search(session_factory, "отчёт") == [task]
