"""F-35: `search_tasks(uow, args)` finds the user's tasks by filters.

Every filter works alone and together with the others: values inside one filter
are alternatives, different filters must all match. Without a status filter tasks
of any status are found; `overdue` is an open task whose due date has passed.
Days are days of the user's time zone. Archived and foreign tasks are never
found. Unknown names and impossible periods are `InvalidInput`.
"""

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import SEARCH_MAX_QUERY_LENGTH
from app.db.models import Project, ProjectStatus, Task, TaskKind, TaskStatus, UserSettings
from app.services.clock import FixedClock
from app.services.dates import normalize_due
from app.services.errors import InvalidInput
from app.services.search.service import search_tasks
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task
from app.services.tools import SearchTasksArgs
from app.services.uow import UnitOfWork
from tests.test_search import stranger_id
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    category_id,
    make_project,
    migrated,
    owner_id,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]


async def add(
    factory: Factory,
    title: str,
    *,
    due: str | None = None,
    status: TaskStatus = TaskStatus.TODO,
    kind: TaskKind = TaskKind.TASK,
    category: str = "Personal",
    projects: list[int] | None = None,
    description: str | None = None,
    archived: bool = False,
    user_id: int | None = None,
) -> int:
    """A task as the bot would save it; `due` is in the user's time zone."""
    user = user_id if user_id is not None else await owner_id(factory)
    category_ref = await category_id(factory, category)
    async with UnitOfWork(factory, user, clock=FixedClock(NOW)) as uow:
        parsed = await normalize_due(uow, due) if due else None
        created = await create_task(
            uow,
            CreateTaskData(
                title=title,
                description=description,
                due_at=parsed.at if parsed else None,
                due_has_time=parsed.has_time if parsed else False,
                kind=kind,
                category_id=category_ref,
                project_ids=projects or [],
            ),
        )
        await uow.commit()
    task_id = created.entity_ids[0]
    async with factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status=status, archived_at=NOW if archived else None)
        )
        await session.commit()
    return task_id


async def find(factory: Factory, *, now: datetime = NOW, **filters: Any) -> list[int]:
    user_id = await owner_id(factory)
    async with UnitOfWork(factory, user_id, clock=FixedClock(now)) as uow:
        found = await search_tasks(uow, SearchTasksArgs.model_validate(filters))
        return [task.id for task in found]


# --- no filters -------------------------------------------------------------------------------


async def test_without_filters_all_active_tasks_soonest_first(
    session_factory: Factory,  # noqa: F811
) -> None:
    undated = await add(session_factory, "Без срока")
    late = await add(session_factory, "Позже", due="2026-03-12")
    done = await add(session_factory, "Готово", due="2026-03-05", status=TaskStatus.DONE)
    soon = await add(session_factory, "Раньше", due="2026-03-07T10:00")

    assert await find(session_factory) == [done, soon, late, undated]


async def test_archived_tasks_are_not_found(session_factory: Factory) -> None:  # noqa: F811
    active = await add(session_factory, "Отчёт", due="2026-03-05")
    await add(session_factory, "Отчёт", due="2026-03-05", archived=True)

    assert await find(session_factory) == [active]
    assert await find(session_factory, keywords="отчёт") == [active]
    assert await find(session_factory, status=["overdue"]) == [active]


async def test_tasks_of_other_users_are_not_found(
    session_factory: Factory,  # noqa: F811
) -> None:
    mine = await add(session_factory, "Отчёт", due="2026-03-05")
    stranger = await stranger_id(session_factory)
    await add(session_factory, "Отчёт", due="2026-03-05", user_id=stranger)

    assert await find(session_factory) == [mine]
    assert await find(session_factory, keywords="отчёт") == [mine]
    assert await find(session_factory, status=["overdue"]) == [mine]
    assert await find(session_factory, categories=["Personal"]) == [mine]


# --- period -----------------------------------------------------------------------------------


async def test_period_includes_both_days_of_the_users_time_zone(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Накануне", due="2026-03-08T23:59")
    first = await add(session_factory, "Начало первого дня", due="2026-03-09T00:00")
    timed = await add(session_factory, "Вечер последнего дня", due="2026-03-10T23:30")
    dated = await add(session_factory, "Последний день", due="2026-03-10")
    await add(session_factory, "Следующий день", due="2026-03-11T00:00")
    await add(session_factory, "Без срока")

    found = await find(session_factory, period={"from": "2026-03-09", "to": "2026-03-10"})

    assert found == [first, timed, dated]


async def test_period_uses_the_time_zone_from_settings(
    session_factory: Factory,  # noqa: F811
) -> None:
    # 20:00 UTC on the 9th: already the 10th in Dushanbe, still the 9th in London.
    task = await add(session_factory, "Созвон", due="2026-03-09T20:00Z")
    user_id = await owner_id(session_factory)
    day = {"from": "2026-03-09", "to": "2026-03-09"}
    assert await find(session_factory, period=day) == []

    async with session_factory() as session:
        await session.execute(
            update(UserSettings)
            .where(UserSettings.user_id == user_id)
            .values(timezone="Europe/London")
        )
        await session.commit()

    assert await find(session_factory, period=day) == [task]


async def test_period_may_be_open_on_either_side(
    session_factory: Factory,  # noqa: F811
) -> None:
    early = await add(session_factory, "Раньше", due="2026-03-09")
    late = await add(session_factory, "Позже", due="2026-03-11")
    undated = await add(session_factory, "Без срока")

    assert await find(session_factory, period={"from": "2026-03-10"}) == [late]
    assert await find(session_factory, period={"to": "2026-03-10"}) == [early]
    assert await find(session_factory, period={}) == [early, late, undated]


async def test_period_with_time_is_exact(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Утро", due="2026-03-09T09:00")
    start = await add(session_factory, "Полдень", due="2026-03-09T12:00")
    end = await add(session_factory, "Вечер", due="2026-03-09T18:00")
    await add(session_factory, "Ночь", due="2026-03-09T18:01")

    period = {"from": "2026-03-09T12:00", "to": "2026-03-09T18:00"}
    assert await find(session_factory, period=period) == [start, end]


async def test_period_may_be_far_from_today(session_factory: Factory) -> None:  # noqa: F811
    task = await add(session_factory, "Отчёт", due="2026-03-09")

    period = {"from": "2020-01-01", "to": "2040-12-31"}
    assert await find(session_factory, period=period) == [task]


@pytest.mark.parametrize(
    "period",
    [
        {"from": "2026-03-10", "to": "2026-03-09"},
        {"from": "2026-03-09T18:00", "to": "2026-03-09T12:00"},
        {"from": "0001-01-01"},
        {"to": "9999-12-31"},
    ],
)
async def test_impossible_period_is_invalid_input(
    session_factory: Factory,  # noqa: F811
    period: dict[str, str],
) -> None:
    with pytest.raises(InvalidInput):
        await find(session_factory, period=period)


# --- status -----------------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(TaskStatus))
async def test_status_filter(session_factory: Factory, status: TaskStatus) -> None:  # noqa: F811
    tasks = {item: await add(session_factory, f"Дело {item}", status=item) for item in TaskStatus}

    assert await find(session_factory, status=[status.value]) == [tasks[status]]


async def test_several_statuses_are_alternatives(
    session_factory: Factory,  # noqa: F811
) -> None:
    todo = await add(session_factory, "Новая", due="2026-03-09")
    started = await add(session_factory, "Начатая", due="2026-03-10", status=TaskStatus.IN_PROGRESS)
    await add(session_factory, "Готовая", due="2026-03-11", status=TaskStatus.DONE)

    assert await find(session_factory, status=["todo", "in_progress"]) == [todo, started]


async def test_overdue_is_an_open_task_past_its_due_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    todo = await add(session_factory, "Вчера", due="2026-03-05")
    started = await add(
        session_factory, "Час назад", due="2026-03-06T13:30", status=TaskStatus.IN_PROGRESS
    )
    await add(session_factory, "Сделано", due="2026-03-05", status=TaskStatus.DONE)
    await add(session_factory, "Отменено", due="2026-03-05", status=TaskStatus.CANCELLED)
    await add(session_factory, "Сегодня до конца дня", due="2026-03-06")
    await add(session_factory, "Прямо сейчас", due="2026-03-06T14:30")
    await add(session_factory, "Без срока")

    assert await find(session_factory, status=["overdue"]) == [todo, started]


async def test_overdue_joins_other_statuses(session_factory: Factory) -> None:  # noqa: F811
    overdue = await add(session_factory, "Просрочена", due="2026-03-05")
    done = await add(session_factory, "Сделана", due="2026-03-06", status=TaskStatus.DONE)
    await add(session_factory, "Впереди", due="2026-03-09")

    assert await find(session_factory, status=["overdue", "done"]) == [overdue, done]


# --- projects, categories, kind ---------------------------------------------------------------


async def test_projects_by_name_or_alias_ignoring_case(
    session_factory: Factory,  # noqa: F811
) -> None:
    softclub = await make_project(session_factory, "SoftClub", aliases=["софтклаб"])
    school = await make_project(session_factory, "Школа")
    first = await add(session_factory, "Логотип", due="2026-03-09", projects=[softclub])
    second = await add(session_factory, "Собрание", due="2026-03-10", projects=[school])
    both = await add(session_factory, "Сайт", due="2026-03-11", projects=[softclub, school])
    await add(session_factory, "Хлеб")

    assert await find(session_factory, projects=["softclub"]) == [first, both]
    assert await find(session_factory, projects=["СОФТКЛАБ"]) == [first, both]
    # A task in both projects is listed once.
    assert await find(session_factory, projects=["SoftClub", "Школа"]) == [first, second, both]


async def test_unknown_project_is_invalid_input(
    session_factory: Factory,  # noqa: F811
) -> None:
    await make_project(session_factory, "SoftClub")

    with pytest.raises(InvalidInput):
        await find(session_factory, projects=["SoftClub", "Юпитер"])


async def test_project_of_another_user_is_unknown(
    session_factory: Factory,  # noqa: F811
) -> None:
    stranger = await stranger_id(session_factory)
    async with session_factory() as session:
        session.add(Project(user_id=stranger, name="Чужой", status=ProjectStatus.ACTIVE))
        await session.commit()

    with pytest.raises(InvalidInput):
        await find(session_factory, projects=["Чужой"])


async def test_categories_ignoring_case(session_factory: Factory) -> None:  # noqa: F811
    personal = await add(session_factory, "Спорт", due="2026-03-09")
    family = await add(session_factory, "Ужин", due="2026-03-10", category="Family")

    assert await find(session_factory, categories=["family"]) == [family]
    assert await find(session_factory, categories=["Family", "Personal"]) == [personal, family]


@pytest.mark.parametrize("name", ["Космос", "Family\x00"])
async def test_unknown_category_is_invalid_input(
    session_factory: Factory,  # noqa: F811
    name: str,
) -> None:
    with pytest.raises(InvalidInput):
        await find(session_factory, categories=["Family", name])


async def test_kind_filter(session_factory: Factory) -> None:  # noqa: F811
    task = await add(session_factory, "Отчёт", due="2026-03-09")
    meeting = await add(session_factory, "Созвон", due="2026-03-09T15:00", kind=TaskKind.MEETING)

    assert await find(session_factory, kind="task") == [task]
    assert await find(session_factory, kind="meeting") == [meeting]


# --- keywords ---------------------------------------------------------------------------------


async def test_keywords_match_word_forms_best_first(
    session_factory: Factory,  # noqa: F811
) -> None:
    weak = await add(session_factory, "Отчёт", due="2026-03-07", description="Купить молоко и хлеб")
    strong = await add(session_factory, "Отчёт", description="Отчёт по отчётам за квартал")
    await add(session_factory, "Позвонить Анвару")

    assert await find(session_factory, keywords="отчёты") == [strong, weak]


async def test_stop_words_alone_find_nothing(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Отчёт и презентация")

    assert await find(session_factory, keywords="и") == []


@pytest.mark.parametrize("keywords", ["отчёт\x00", "x" * (SEARCH_MAX_QUERY_LENGTH + 1)])
async def test_bad_keywords_are_invalid_input(
    session_factory: Factory,  # noqa: F811
    keywords: str,
) -> None:
    with pytest.raises(InvalidInput):
        await find(session_factory, keywords=keywords)


# --- limit and all filters together -----------------------------------------------------------


async def test_limit_is_twenty_by_default(session_factory: Factory) -> None:  # noqa: F811
    tasks = [await add(session_factory, f"Отчёт {number}") for number in range(22)]

    assert await find(session_factory) == tasks[:20]
    assert await find(session_factory, limit=3) == tasks[:3]
    assert await find(session_factory, limit=100) == tasks
    assert len(await find(session_factory, keywords="отчёт")) == 20


async def test_all_filters_together(session_factory: Factory) -> None:  # noqa: F811
    project = await make_project(session_factory, "SoftClub")
    fits: dict[str, Any] = {
        "due": "2026-03-05T10:00",
        "kind": TaskKind.MEETING,
        "category": "Family",
        "projects": [project],
    }
    wanted = await add(session_factory, "Обсудить отчёт", **fits)
    await add(session_factory, "Обсудить договор", **fits)
    await add(session_factory, "Обсудить отчёт", **{**fits, "due": "2026-03-03T10:00"})
    await add(session_factory, "Обсудить отчёт", **{**fits, "kind": TaskKind.TASK})
    await add(session_factory, "Обсудить отчёт", **{**fits, "category": "Personal"})
    await add(session_factory, "Обсудить отчёт", **{**fits, "projects": []})
    await add(session_factory, "Обсудить отчёт", **fits, status=TaskStatus.DONE)
    await add(session_factory, "Обсудить отчёт", **fits, archived=True)

    found = await find(
        session_factory,
        period={"from": "2026-03-04", "to": "2026-03-06"},
        status=["overdue"],
        projects=["SoftClub"],
        categories=["Family"],
        keywords="отчёт",
        kind="meeting",
    )

    assert found == [wanted]
