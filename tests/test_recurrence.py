"""F-38: a recurring task makes its next one when it is done.

The next due date is the first date of the rule after the current one that is not in the
past, at the same local time. The next task is a copy linked by `recurrence_parent_id`.
Undoing the completion archives it. A rule the bot cannot follow is `InvalidInput`.
"""

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import SYSTEM_PROMPT
from app.bot.render import describe_rule
from app.db.models import (
    ActionLog,
    NotionOutbox,
    Task,
    TaskKind,
    TaskPriority,
    TaskSource,
    TaskStatus,
    UserSettings,
)
from app.services.assistant import execute_calls
from app.services.clock import FixedClock
from app.services.dates import normalize_due
from app.services.errors import InvalidInput
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, move_to_tomorrow, update_task
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    NOW,
    FakeAI,
    all_tasks,
    call,
    calls_reply,
    category_id,
    create,
    make_project,
    migrated,
    owner_id,
    project_links,
    session_factory,
)
from tests.test_unknown_project import ProjectHarness

# NOW is Friday, 2026-03-06, 14:30 in Dushanbe.
Factory = async_sessionmaker[AsyncSession]


async def make(factory: Factory, rule: str | None, due: str | None = None, **fields: Any) -> int:
    fields.setdefault("category_id", await category_id(factory, "Personal"))
    async with UnitOfWork(factory, await owner_id(factory), clock=FixedClock(NOW)) as uow:
        parsed = await normalize_due(uow, due) if due else None
        result = await create_task(
            uow,
            CreateTaskData(
                title=fields.pop("title", "Зарядка"),
                recurrence_rule=rule,
                due_at=parsed.at if parsed else None,
                due_has_time=parsed.has_time if parsed else False,
                **fields,
            ),
        )
        await uow.commit()
    return result.entity_ids[0]


async def service(factory: Factory, function: Any, *arguments: Any) -> Result:
    async with UnitOfWork(factory, await owner_id(factory), clock=FixedClock(NOW)) as uow:
        result = await function(uow, *arguments)
        await uow.commit()
    assert isinstance(result, Result)
    return result


def local_due(task: Task) -> str | None:
    """The due date as the model would write it."""
    if task.due_at is None:
        return None
    return task.due_at.astimezone(DUSHANBE).strftime(
        "%Y-%m-%dT%H:%M" if task.due_has_time else "%Y-%m-%d"
    )


async def active(factory: Factory) -> list[Task]:
    return [task for task in await all_tasks(factory) if task.archived_at is None]


# --- the next task ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "due", "expected"),
    [
        ("FREQ=DAILY", "2026-03-06", "2026-03-07"),
        ("FREQ=DAILY", "2026-03-06T09:00", "2026-03-07T09:00"),
        # Overdue: missed dates are skipped, today counts while it is still ahead.
        ("FREQ=DAILY", "2026-03-01", "2026-03-06"),
        ("FREQ=DAILY", "2026-03-01T09:00", "2026-03-07T09:00"),
        ("FREQ=DAILY;INTERVAL=2", "2026-03-03", "2026-03-07"),
        ("FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR", "2026-03-06", "2026-03-09"),
        ("FREQ=WEEKLY;BYDAY=MO,WE", "2026-03-04", "2026-03-09"),
        ("FREQ=WEEKLY;BYDAY=MO,WE", "2026-03-09", "2026-03-11"),
        # Done ahead of time: the next one is after the due date, not after today.
        ("FREQ=WEEKLY;BYDAY=FR", "2026-03-13T10:00", "2026-03-20T10:00"),
        ("FREQ=WEEKLY;BYDAY=FR", "2026-03-06T01:00", "2026-03-13T01:00"),
        ("FREQ=MONTHLY;BYMONTHDAY=15", "2026-02-15", "2026-03-15"),
        ("FREQ=MONTHLY;BYMONTHDAY=-1", "2026-02-28", "2026-03-31"),
        # RFC 5545: months without this day are skipped.
        ("FREQ=MONTHLY;BYMONTHDAY=31", "2026-03-31", "2026-05-31"),
        ("FREQ=MONTHLY;BYDAY=1MO", "2026-03-02", "2026-04-06"),
        ("FREQ=YEARLY", "2026-03-01", "2027-03-01"),
        ("FREQ=DAILY;UNTIL=20260307", "2026-03-06", "2026-03-07"),
        ("FREQ=DAILY;UNTIL=20260307T235959Z", "2026-03-06", "2026-03-07"),
    ],
)
async def test_completing_creates_the_next_task(
    session_factory: Factory,  # noqa: F811
    rule: str,
    due: str,
    expected: str,
) -> None:
    task_id = await make(session_factory, rule, due)

    result = await service(session_factory, complete_task, task_id)

    [done, following] = await all_tasks(session_factory)
    assert (done.id, done.status) == (task_id, TaskStatus.DONE)
    assert local_due(done) == due
    assert local_due(following) == expected
    assert following.status == TaskStatus.TODO
    assert following.completed_at is None
    assert following.recurrence_parent_id == task_id
    assert following.recurrence_rule == done.recurrence_rule
    assert result.entity_ids == [task_id]
    assert result.next_task_id == following.id
    day = datetime.fromisoformat(expected)
    assert f"{day:%d.%m.%Y}" in result.message


async def test_next_task_copies_the_fields(session_factory: Factory) -> None:  # noqa: F811
    project = await make_project(session_factory, "SoftClub Online")
    family = await category_id(session_factory, "Family")
    task_id = await make(
        session_factory,
        "FREQ=WEEKLY;BYDAY=FR",
        "2026-03-06T15:00",
        title="Созвон",
        description="Итоги недели",
        kind=TaskKind.MEETING,
        priority=TaskPriority.HIGH,
        category_id=family,
        project_ids=[project],
        source=TaskSource.VOICE,
        source_ref="ref",
    )

    await service(session_factory, complete_task, task_id)

    following = (await all_tasks(session_factory))[1]
    assert (following.title, following.description) == ("Созвон", "Итоги недели")
    assert (following.kind, following.priority) == (TaskKind.MEETING, TaskPriority.HIGH)
    assert following.category_id == family
    assert (following.source, following.source_ref) == (TaskSource.VOICE, "ref")
    assert await project_links(session_factory, following.id) == [project]
    async with session_factory() as session:
        logged = await session.scalars(
            select(ActionLog.action).where(ActionLog.entity_id == following.id)
        )
        queued = await session.scalars(
            select(NotionOutbox.operation).where(NotionOutbox.entity_id == following.id)
        )
        assert list(logged) == ["create_task"]
        assert list(queued) == ["upsert"]


async def test_local_time_survives_a_clock_change(
    session_factory: Factory,  # noqa: F811
) -> None:
    user_id = await owner_id(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(UserSettings)
            .where(UserSettings.user_id == user_id)
            .values(timezone="Europe/London")
        )
        await session.commit()
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-28T09:00")

    await service(session_factory, complete_task, task_id)

    [before, after] = await all_tasks(session_factory)
    assert before.due_at is not None and after.due_at is not None
    assert (before.due_at.isoformat(), after.due_at.isoformat()) == (
        "2026-03-28T09:00:00+00:00",
        "2026-03-29T08:00:00+00:00",
    )


async def test_ended_rule_and_plain_task_make_nothing(
    session_factory: Factory,  # noqa: F811
) -> None:
    ended = await make(session_factory, "FREQ=DAILY;UNTIL=20260306", "2026-03-06")
    plain = await make(session_factory, None, "2026-03-06")

    for task_id in (ended, plain):
        result = await service(session_factory, complete_task, task_id)
        assert result.next_task_id is None
        assert result.message == "Задача выполнена"

    assert len(await all_tasks(session_factory)) == 2


async def test_second_completion_makes_no_second_copy(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    await service(session_factory, complete_task, task_id)

    await service(session_factory, complete_task, task_id)
    # Reopened by hand, not undone: the next task is still there.
    await service(session_factory, update_task, task_id, UpdateTaskData(status=TaskStatus.TODO))
    await service(session_factory, complete_task, task_id)

    assert len(await all_tasks(session_factory)) == 2


async def test_status_done_through_an_edit_makes_the_next_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")

    result = await service(
        session_factory, update_task, task_id, UpdateTaskData(status=TaskStatus.DONE)
    )

    following = (await all_tasks(session_factory))[1]
    assert result.next_task_id == following.id
    assert local_due(following) == "2026-03-07"


async def test_cancelled_task_does_not_repeat(session_factory: Factory) -> None:  # noqa: F811
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")

    await service(
        session_factory, update_task, task_id, UpdateTaskData(status=TaskStatus.CANCELLED)
    )

    assert len(await all_tasks(session_factory)) == 1


# --- undo -------------------------------------------------------------------------------------


async def test_undo_removes_the_created_task(session_factory: Factory) -> None:  # noqa: F811
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    completed = await service(session_factory, complete_task, task_id)

    await service(session_factory, undo, completed.action_log_id)
    await service(session_factory, undo, completed.action_log_id)

    [task] = await active(session_factory)
    assert (task.id, task.status, task.completed_at) == (task_id, TaskStatus.TODO, None)
    async with session_factory() as session:
        queued = await session.scalars(
            select(NotionOutbox.id).where(NotionOutbox.entity_id == completed.next_task_id)
        )
        assert len(list(queued)) == 2

    # Completed again after the undo: one new next task.
    await service(session_factory, complete_task, task_id)
    assert len(await active(session_factory)) == 2


async def test_undo_of_an_edit_to_done_removes_it_too(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    done = await service(
        session_factory, update_task, task_id, UpdateTaskData(status=TaskStatus.DONE)
    )

    await service(session_factory, undo, done.action_log_id)

    assert [task.id for task in await active(session_factory)] == [task_id]


async def test_undo_of_another_edit_keeps_the_next_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    await service(session_factory, complete_task, task_id)
    renamed = await service(session_factory, update_task, task_id, UpdateTaskData(title="Бег"))

    await service(session_factory, undo, renamed.action_log_id)

    assert len(await active(session_factory)) == 2


async def test_undo_keeps_a_next_task_that_is_already_done(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    first = await service(session_factory, complete_task, task_id)
    await service(session_factory, complete_task, first.next_task_id)

    await service(session_factory, undo, first.action_log_id)

    assert [(task.status) for task in await active(session_factory)] == [
        TaskStatus.TODO,
        TaskStatus.DONE,
        TaskStatus.TODO,
    ]


# --- the rule ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        "каждый день",
        "FREQ=HOURLY",
        "FREQ=DAILY;COUNT=5",
        "FREQ=DAILY;FREQ=WEEKLY",
        "FREQ=DAILY;INTERVAL=0",
        "FREQ=DAILY;INTERVAL=-1",
        "FREQ=DAILY;COLOUR=RED",
        "FREQ=WEEKLY;BYDAY=XX",
        "FREQ=WEEKLY;BYDAY=1MO",
        "FREQ=MONTHLY;BYDAY=99MO",
        "FREQ=MONTHLY;BYMONTHDAY=0",
        "FREQ=MONTHLY;BYMONTHDAY=32",
        "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=DAILY;UNTIL=20261399",
        "FREQ=DAILY;UNTIL=20200101",
        "BYDAY=MO",
        "FREQ=DAILY\nFREQ=DAILY",
        "FREQ=DAILY;" + "BYDAY=MO," * 200,
    ],
)
async def test_bad_rule_is_rejected(session_factory: Factory, rule: str) -> None:  # noqa: F811
    with pytest.raises(InvalidInput):
        await make(session_factory, rule, "2026-03-06")
    plain = await make(session_factory, None, "2026-03-06")
    with pytest.raises(InvalidInput):
        await service(session_factory, update_task, plain, UpdateTaskData(recurrence_rule=rule))

    [task] = await all_tasks(session_factory)
    assert task.recurrence_rule is None


@pytest.mark.parametrize(
    ("rule", "stored"),
    [
        ("RRULE:freq=daily", "FREQ=DAILY"),
        ("FREQ=WEEKLY", "FREQ=WEEKLY;BYDAY=FR"),
        ("FREQ=WEEKLY;INTERVAL=2", "FREQ=WEEKLY;INTERVAL=2;BYDAY=FR"),
        ("FREQ=MONTHLY", "FREQ=MONTHLY;BYMONTHDAY=6"),
        ("FREQ=YEARLY", "FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=6"),
        ("FREQ=WEEKLY;BYDAY=MO", "FREQ=WEEKLY;BYDAY=MO"),
    ],
)
async def test_rule_is_stored_with_its_day(
    session_factory: Factory,  # noqa: F811
    rule: str,
    stored: str,
) -> None:
    await make(session_factory, rule, "2026-03-06")

    [task] = await all_tasks(session_factory)
    assert task.recurrence_rule == stored


async def test_moving_one_task_does_not_shift_the_rule(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=WEEKLY", "2026-03-06")
    await service(session_factory, move_to_tomorrow, task_id)

    await service(session_factory, complete_task, task_id)

    [moved, following] = await all_tasks(session_factory)
    assert local_due(moved) == "2026-03-07"
    assert local_due(following) == "2026-03-13"


@pytest.mark.parametrize(
    ("rule", "due"),
    [("FREQ=DAILY", "2026-03-06"), ("FREQ=WEEKLY;BYDAY=MO", "2026-03-09")],
)
async def test_rule_without_a_due_date_starts_at_its_first_date(
    session_factory: Factory,  # noqa: F811
    rule: str,
    due: str,
) -> None:
    await make(session_factory, rule)
    plain = await make(session_factory, None)
    await service(session_factory, update_task, plain, UpdateTaskData(recurrence_rule=rule))

    assert [local_due(task) for task in await all_tasks(session_factory)] == [due, due]


async def test_recurrence_can_be_stopped(session_factory: Factory) -> None:  # noqa: F811
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    await service(session_factory, update_task, task_id, UpdateTaskData(recurrence_rule=None))

    await service(session_factory, complete_task, task_id)

    assert len(await all_tasks(session_factory)) == 1


# --- the bot ----------------------------------------------------------------------------------


async def test_bad_rule_from_the_model_is_reported(
    session_factory: Factory,  # noqa: F811
) -> None:
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        outcomes = await execute_calls(uow, [create("Зарядка", recurrence="каждый день")])

    assert isinstance(outcomes[0].error, InvalidInput)


async def test_card_shows_the_rule_and_asks_no_due_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    reply = calls_reply(create("Зарядка", recurrence="FREQ=DAILY"))
    harness = ProjectHarness(session_factory, FakeAI(reply))

    await harness.say("каждый день зарядка")

    [message] = harness.sent()
    assert "🔁 каждый день" in message.text
    assert "без срока" not in message.text


async def test_done_card_names_the_next_date(session_factory: Factory) -> None:  # noqa: F811
    task_id = await make(session_factory, "FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=9", "2026-03-09")
    reply = calls_reply(call("complete_task", task_ref={"id": task_id}))
    harness = ProjectHarness(session_factory, FakeAI(reply))

    await harness.say("сделал")

    following = (await all_tasks(session_factory))[1]
    assert following.due_at is not None
    [message] = harness.sent()
    assert "Следующая: " in message.text
    assert f"9 марта {following.due_at.astimezone(DUSHANBE).year}" in message.text


async def test_done_button_answers_with_the_next_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make(session_factory, "FREQ=DAILY", "2026-03-06")
    harness = ProjectHarness(session_factory, FakeAI(calls_reply()))

    await harness.press(f"done:{task_id}")

    assert "следующая" in harness.answers()[-1].lower()


@pytest.mark.parametrize(
    ("rule", "text"),
    [
        ("FREQ=DAILY", "каждый день"),
        ("FREQ=DAILY;INTERVAL=3", "раз в 3 дн."),
        ("FREQ=WEEKLY;BYDAY=MO,WE", "каждую неделю: пн, ср"),
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=FR", "раз в 2 нед.: пт"),
        ("FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR", "каждый день: пн, вт, ср, чт, пт"),
        ("FREQ=MONTHLY;BYMONTHDAY=15", "каждый месяц: 15-го"),
        ("FREQ=MONTHLY;BYMONTHDAY=-1", "каждый месяц: в последний день"),
        ("FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=6", "каждый год: 6 марта"),
        ("FREQ=DAILY;UNTIL=20260310", "каждый день, до 10.03.2026"),
        # Rare forms are named without details.
        ("FREQ=MONTHLY;BYDAY=1MO", "каждый месяц, по особому правилу"),
        ("старое правило", "повторяется"),
    ],
)
def test_rule_in_words(rule: str, text: str) -> None:
    assert describe_rule(rule) == text


def test_prompt_explains_recurrence() -> None:
    assert "FREQ=WEEKLY;BYDAY=" in SYSTEM_PROMPT
