"""Review of F-42, finding 6: the due date was cleared and a new one was set later.

The owner's decision: the explicit «напомни…» stays on its own date, and the new due date gets
the usual reminders beside it: on the evening before and, if there is a time, ahead of it.
"""

from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import update_task
from app.services.undo.service import undo
from tests.test_reminders_review import Chat, Factory, act, add, move
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)

CLEARED = UpdateTaskData(due_at=None, due_has_time=False)


async def cleared_task(factory: Factory) -> int:
    """Due on March 8 at 18:00 with a reminder at 17:00; then the due date is cleared."""
    task_id = await add(factory, "Созвон", "2026-03-08T18:00", "2026-03-08T17:00")
    await act(factory, "2026-03-06T14:31", update_task, task_id, CLEARED)
    return task_id


async def test_new_date_with_a_time_keeps_both_reminders(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await cleared_task(session_factory)

    await move(session_factory, "2026-03-06T14:32", task_id, "2026-03-20T18:00")

    assert len(await chat.at("2026-03-08T17:00")) == 1
    evening = await chat.at("2026-03-19T20:00") + await chat.evening("2026-03-19T20:00")
    assert len(evening) == 1
    assert len(await chat.at("2026-03-20T17:30")) == 1


async def test_new_date_without_a_time_is_reminded_of_on_the_evening_before(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await cleared_task(session_factory)

    await move(session_factory, "2026-03-06T14:32", task_id, "2026-03-20")

    assert len(await chat.at("2026-03-08T17:00")) == 1
    evening = await chat.at("2026-03-19T20:00") + await chat.evening("2026-03-19T20:00")
    assert len(evening) == 1


async def test_later_move_keeps_both_reminders(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await cleared_task(session_factory)
    await move(session_factory, "2026-03-06T14:32", task_id, "2026-03-20T18:00")

    await move(session_factory, "2026-03-06T14:33", task_id, "2026-03-21T18:00")

    assert len(await chat.at("2026-03-09T17:00")) == 1
    assert await chat.at("2026-03-20T17:30") == []
    evening = await chat.at("2026-03-20T20:00") + await chat.evening("2026-03-20T20:00")
    assert len(evening) == 1
    assert len(await chat.at("2026-03-21T17:30")) == 1


async def test_undone_clearing_returns_only_the_explicit_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Созвон", "2026-03-08T18:00", "2026-03-08T17:00")
    cleared = await act(session_factory, "2026-03-06T14:31", update_task, task_id, CLEARED)

    await act(session_factory, "2026-03-06T14:32", undo, cleared.action_log_id)

    assert await chat.at("2026-03-07T20:00") == []
    assert await chat.evening("2026-03-07T20:00") == []
    assert len(await chat.at("2026-03-08T17:00")) == 1
    assert await chat.at("2026-03-08T17:30") == []
