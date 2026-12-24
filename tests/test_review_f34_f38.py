"""Review of F-34 - F-38c: undo of one action only, references by title first,
long lists in the history, rare recurrence rules, «Отменить» on the card, unanswered messages.
"""

import time
from datetime import date
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import build_messages
from app.db.models import TaskKind, TaskPriority, TaskStatus
from app.services.assistant import CallOutcome, execute_calls
from app.services.clock import FixedClock
from app.services.context import build_ai_context
from app.services.errors import InvalidInput
from app.services.lists import ListName, open_list
from app.services.pending.service import confirm_pending
from app.services.recurrence import normalize_rule
from app.services.results import Ambiguous, Result
from app.services.search.service import search_tasks
from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import complete_task, delete_task, update_task
from app.services.tools import SearchTasksArgs
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.test_card_buttons import Card, get, load
from tests.test_commands import Harness as CommandHarness
from tests.test_recurrence import active, local_due, make, service
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    call,
    create,
    make_project,
    migrated,
    owner_id,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]


async def edit(factory: Factory, task_id: int, **changes: Any) -> int:
    """Change the task; the ID of the logged action."""
    result = await service(factory, update_task, task_id, UpdateTaskData(**changes))
    assert result.action_log_id is not None
    return result.action_log_id


# --- undo reverts one action ------------------------------------------------------------------


async def test_undo_keeps_later_changes_of_other_fields(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, None, "2026-03-06")
    first = await edit(session_factory, task_id, priority=TaskPriority.HIGH)
    await edit(session_factory, task_id, title="Новое название")

    await service(session_factory, undo, first)

    task = await get(session_factory, task_id)
    assert (task.title, task.priority) == ("Новое название", TaskPriority.MEDIUM)


async def test_undo_of_an_older_edit_does_not_reopen_a_done_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    first = await edit(session_factory, task_id, priority=TaskPriority.HIGH)
    await service(session_factory, complete_task, task_id)

    await service(session_factory, undo, first)

    done = await get(session_factory, task_id)
    assert done.status == TaskStatus.DONE and done.completed_at is not None
    assert [t.status for t in await active(session_factory)].count(TaskStatus.TODO) == 1


async def test_undo_of_an_older_edit_does_not_restore_a_deleted_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, None)
    first = await edit(session_factory, task_id, title="Другое")
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        question = await delete_task(uow, task_id)
        await confirm_pending(uow, question.id)
        await uow.commit()

    await service(session_factory, undo, first)

    assert (await get(session_factory, task_id)).archived_at is not None


async def test_undo_removes_only_the_project_it_added(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, None)
    one = await make_project(session_factory, "Один")
    two = await make_project(session_factory, "Два")
    first = await edit(session_factory, task_id, project_ids=[one])
    await edit(session_factory, task_id, project_ids=[one, two])

    await service(session_factory, undo, first)

    assert (await load(session_factory, task_id))["projects"] == [two]


async def test_undo_restores_the_date_together_with_its_time(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, None)
    dated = await get(session_factory, await make(session_factory, None, "2026-03-09"))
    first = await edit(session_factory, task_id, due_at=dated.due_at)
    await edit(session_factory, task_id, due_has_time=True)

    await service(session_factory, undo, first)

    task = await get(session_factory, task_id)
    assert (task.due_at, task.due_has_time) == (None, False)


async def test_undo_that_would_leave_a_meeting_without_a_date_is_refused(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, None)
    timed = await get(session_factory, await make(session_factory, None, "2026-03-09T15:00"))
    first = await edit(session_factory, task_id, due_at=timed.due_at, due_has_time=True)
    await edit(session_factory, task_id, kind=TaskKind.MEETING)

    with pytest.raises(InvalidInput):
        await service(session_factory, undo, first)

    task = await get(session_factory, task_id)
    assert task.kind == TaskKind.MEETING and local_due(task) == "2026-03-09T15:00"


# --- a task named in words --------------------------------------------------------------------


async def run(factory: Factory, *calls: Any, transcript: str | None = None) -> list[CallOutcome]:
    async with UnitOfWork(factory, await owner_id(factory), clock=FixedClock(NOW)) as uow:
        outcomes = await execute_calls(uow, list(calls), transcript=transcript)
        await uow.commit()
    return outcomes


async def test_tasks_of_one_voice_message_are_told_apart(
    session_factory: Factory,  # noqa: F811
) -> None:
    await run(
        session_factory,
        create("Купить хлеб"),
        create("Позвонить маме"),
        transcript="купить хлеб и позвонить маме",
    )

    [outcome] = await run(session_factory, call("complete_task", task_ref={"query": "хлеб"}))

    assert isinstance(outcome.result, Result)
    done = [t.title for t in await active(session_factory) if t.status == TaskStatus.DONE]
    assert done == ["Купить хлеб"]


async def test_description_is_searched_when_no_title_matches(
    session_factory: Factory,  # noqa: F811
) -> None:
    await run(session_factory, create("Позвонить", description="Обсудить договор"))

    [outcome] = await run(session_factory, call("complete_task", task_ref={"query": "договор"}))

    assert isinstance(outcome.result, Result)


async def test_closed_title_does_not_hide_an_open_task_found_by_description(
    session_factory: Factory,  # noqa: F811
) -> None:
    await run(session_factory, create("Договор"))
    await run(session_factory, call("complete_task", task_ref={"query": "договор"}))
    await run(session_factory, create("Позвонить", description="Обсудить договор"))

    [outcome] = await run(session_factory, call("complete_task", task_ref={"query": "договор"}))

    assert isinstance(outcome.result, Result)
    assert all(t.status == TaskStatus.DONE for t in await active(session_factory))


async def test_several_titles_are_still_a_choice(session_factory: Factory) -> None:  # noqa: F811
    await run(session_factory, create("Купить хлеб"), create("Испечь хлеб"))

    [outcome] = await run(session_factory, call("complete_task", task_ref={"query": "хлеб"}))

    assert isinstance(outcome.result, Ambiguous)


async def test_search_shows_title_matches_first(session_factory: Factory) -> None:  # noqa: F811
    await run(session_factory, create("Купить хлеб"))
    await run(session_factory, create("Магазин", description="хлеб, ещё хлеб и снова хлеб"))

    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        found = [t.title for t in await search_tasks(uow, SearchTasksArgs(keywords="хлеб"))]

    assert found == ["Купить хлеб", "Магазин"]


# --- the history ------------------------------------------------------------------------------


async def test_every_task_of_the_longest_list_reaches_the_model(
    session_factory: Factory,  # noqa: F811
) -> None:
    ids = [
        await make(session_factory, None, "2026-03-06", title=f"Задача {number} " + "я" * 200)
        for number in range(20)
    ]

    async with UnitOfWork(
        session_factory, await owner_id(session_factory), clock=FixedClock(NOW)
    ) as uow:
        await open_list(uow, ListName.TODAY)
        messages = build_messages(await build_ai_context(uow), "закрой последнюю")

    history = messages[1]["content"]
    assert [task_id for task_id in ids if f"#{task_id} «" not in history] == []


# --- recurrence rules -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=DAILY;BYSETPOS=5;BYDAY=MO",
        "FREQ=WEEKLY;BYDAY=MO;BYSETPOS=50",
    ],
)
def test_rule_that_never_matches_is_refused_quickly(rule: str) -> None:
    started = time.process_time()

    with pytest.raises(InvalidInput):
        normalize_rule(rule, date(2026, 3, 6))

    # The bot answers nobody while a rule is checked.
    assert time.process_time() - started < 1


@pytest.mark.parametrize("rule", ["FREQ=YEARLY;INTERVAL=10", "FREQ=MONTHLY;INTERVAL=120"])
def test_rule_that_would_never_repeat_is_refused(rule: str) -> None:
    with pytest.raises(InvalidInput):
        normalize_rule(rule, date(2026, 3, 6))


@pytest.mark.parametrize(
    ("rule", "start"),
    [
        ("FREQ=YEARLY", date(2028, 2, 29)),
        ("FREQ=YEARLY;INTERVAL=4", date(2026, 3, 6)),
        ("FREQ=DAILY;UNTIL=20260306", date(2026, 3, 6)),  # its last date
    ],
)
def test_rare_or_ending_rule_is_accepted(rule: str, start: date) -> None:
    assert normalize_rule(rule, start).startswith("FREQ=")


# --- the card and the fallback ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("menu", "choice"),
    [("Приоритет", "высокий"), ("Категория", "Health & Fitness"), ("Срок", "Завтра")],
)
async def test_same_choice_again_keeps_the_undo_button(
    session_factory: Factory,  # noqa: F811
    menu: str,
    choice: str,
) -> None:
    task_id = await make(session_factory, None)
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)
    await card.press("Изменить", menu, choice)
    await card.press("Изменить", menu, choice)

    await card.press("Отменить")

    assert await load(session_factory, task_id) == before


@pytest.mark.parametrize(
    "content",
    [
        {"paid_media": {"star_count": 1, "paid_media": [{"type": "preview"}]}},
        {"checklist": {"title": "Список", "tasks": [{"id": 1, "text": "хлеб"}]}},
        {
            "game": {
                "title": "Игра",
                "description": "Игра",
                "photo": [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}],
            }
        },
    ],
)
async def test_rare_message_is_answered(
    session_factory: Factory,  # noqa: F811
    content: dict[str, Any],
) -> None:
    harness = CommandHarness(session_factory)

    await harness.send(**content)

    [message] = harness.sent()
    assert "текст" in message.text
