"""F-28: the model names a task in words, `task_ref = {query}`.

`update_task`, `complete_task` and `delete_task` look the query up with the
full-text search. One match → the action runs at once. Several → the outcome is
`Ambiguous`, nothing changes, and the bot shows a `pick:<pending>:<task_id>`
button per candidate; the press runs the saved call on that task. No match →
the owner reads «не нашёл». `complete_task` looks only at open tasks.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import ToolCall
from app.bot import texts
from app.config import TASK_PICK_LIMIT
from app.db.models import PendingAction, Task, TaskStatus
from app.services.errors import NoMatch, NotFound
from app.services.results import Ambiguous, Result
from app.services.results import PendingAction as PendingResult
from app.services.users import get_or_create_user
from tests.test_search import add_task
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    all_tasks,
    call,
    callback_data,
    calls_reply,
    migrated,
    owner_id,
    run_calls,
    session_factory,
)
from tests.test_unknown_project import ProjectHarness, pending_count
from tests.test_whitelist import STRANGER_ID


async def task(factory: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    [found] = [t for t in await all_tasks(factory) if t.id == task_id]
    return found


async def set_status(
    factory: async_sessionmaker[AsyncSession], task_id: int, status: TaskStatus
) -> None:
    async with factory() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(status=status))
        await session.commit()


def picks(message: SendMessage) -> list[str]:
    return [d for d in callback_data(message) if d.startswith("pick:")]


def labels(message: SendMessage) -> list[str]:
    markup = message.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    return [button.text for row in markup.inline_keyboard for button in row]


class PickHarness(ProjectHarness):
    def pick_messages(self) -> list[SendMessage]:
        return [m for m in self.sent() if picks(m)]


async def said(factory: async_sessionmaker[AsyncSession], *calls: ToolCall) -> PickHarness:
    harness = PickHarness(factory, FakeAI(calls_reply(*calls)))
    await harness.say("сообщение владельца")
    return harness


def picked_id(data: str) -> int:
    return int(data.rsplit(":", 1)[1])


# --- the service: one match ---------------------------------------------------------------------


async def test_one_match_updates_the_task_at_once(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    report = await add_task(session_factory, "Отчёт для Алишера")
    other = await add_task(session_factory, "Купить хлеб")

    [outcome] = await run_calls(
        session_factory,
        call("update_task", task_ref={"query": "отчёт"}, changes={"title": "Отчёт за март"}),
    )

    assert outcome.error is None
    assert isinstance(outcome.result, Result)
    assert outcome.result.entity_ids == [report]
    assert (await task(session_factory, report)).title == "Отчёт за март"
    assert (await task(session_factory, other)).title == "Купить хлеб"


async def test_one_match_by_word_form_completes_the_task(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    report = await add_task(session_factory, "Сдать отчёта копию")

    [outcome] = await run_calls(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert outcome.error is None
    assert (await task(session_factory, report)).status == TaskStatus.DONE


async def test_one_match_delete_asks_for_confirmation(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    report = await add_task(session_factory, "Отчёт")

    [outcome] = await run_calls(session_factory, call("delete_task", task_ref={"query": "отчёт"}))

    assert isinstance(outcome.result, PendingResult)
    assert (await task(session_factory, report)).archived_at is None


async def test_complete_looks_only_at_open_tasks(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    closed = await add_task(session_factory, "Отчёт за январь")
    await set_status(session_factory, closed, TaskStatus.DONE)
    cancelled = await add_task(session_factory, "Отчёт за февраль")
    await set_status(session_factory, cancelled, TaskStatus.CANCELLED)
    open_one = await add_task(session_factory, "Отчёт за март")

    [outcome] = await run_calls(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert outcome.error is None
    assert isinstance(outcome.result, Result)
    assert outcome.result.entity_ids == [open_one]


async def test_update_finds_a_closed_task_too(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    closed = await add_task(session_factory, "Отчёт за январь")
    await set_status(session_factory, closed, TaskStatus.DONE)

    [outcome] = await run_calls(
        session_factory,
        call("update_task", task_ref={"query": "отчёт"}, changes={"status": "todo"}),
    )

    assert outcome.error is None
    assert (await task(session_factory, closed)).status == TaskStatus.TODO


# --- the service: no match ----------------------------------------------------------------------


async def test_no_match_is_reported_and_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    bread = await add_task(session_factory, "Купить хлеб")

    outcomes = await run_calls(
        session_factory,
        call("complete_task", task_ref={"query": "отчёт"}),
        call("create_task", title="Остаётся"),
    )

    assert isinstance(outcomes[0].error, NoMatch)
    assert isinstance(outcomes[0].error, NotFound)
    assert outcomes[1].error is None
    assert (await task(session_factory, bread)).status == TaskStatus.TODO
    assert [t.title for t in await all_tasks(session_factory)] == ["Купить хлеб", "Остаётся"]


async def test_foreign_and_archived_tasks_are_not_matched(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
        await session.commit()
    foreign = await add_task(session_factory, "Отчёт чужой", user_id=stranger.id)
    archived = await add_task(session_factory, "Отчёт в архиве")
    async with session_factory() as session:
        await session.execute(
            update(Task).where(Task.id == archived).values(archived_at=datetime.now(UTC))
        )
        await session.commit()

    [outcome] = await run_calls(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert isinstance(outcome.error, NoMatch)
    assert (await task(session_factory, foreign)).status == TaskStatus.TODO
    assert (await task(session_factory, archived)).status == TaskStatus.TODO


# --- the service: several matches --------------------------------------------------------------


async def test_several_matches_are_ambiguous_and_change_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    second = await add_task(session_factory, "Отчёт для банка")

    [outcome] = await run_calls(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert outcome.error is None
    assert isinstance(outcome.result, Ambiguous)
    assert {c.id for c in outcome.result.candidates} == {first, second}
    assert all(t.status == TaskStatus.TODO for t in await all_tasks(session_factory))
    assert await pending_count(session_factory) == 1


async def test_candidates_are_bounded(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    for number in range(TASK_PICK_LIMIT + 3):
        await add_task(session_factory, f"Отчёт номер {number}")

    [outcome] = await run_calls(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert isinstance(outcome.result, Ambiguous)
    assert len(outcome.result.candidates) == TASK_PICK_LIMIT


# --- the bot ------------------------------------------------------------------------------------


async def test_bot_shows_card_for_one_match(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Отчёт")

    harness = await said(
        session_factory,
        call("update_task", task_ref={"query": "отчёт"}, changes={"title": "Отчёт за март"}),
    )

    [card] = harness.cards()
    assert "Отчёт за март" in card.text
    assert harness.pick_messages() == []


async def test_bot_says_not_found_for_no_match(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    assert any("не нашёл" in m.text for m in harness.sent())
    assert harness.cards() == []


async def test_bot_shows_a_pick_button_per_candidate(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    second = await add_task(session_factory, "Отчёт для банка")

    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))

    [message] = harness.pick_messages()
    data = picks(message)
    assert {picked_id(d) for d in data} == {first, second}
    assert all(len(d.encode()) <= 64 for d in data)
    assert any("Алишера" in label for label in labels(message))
    assert any("банка" in label for label in labels(message))
    assert harness.cards() == []


async def test_title_is_escaped_in_the_pick_message(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Отчёт <b>один</b>")
    await add_task(session_factory, "Отчёт два")

    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт <b>"}))

    [message] = harness.pick_messages()
    assert "<b>" not in message.text


async def test_pick_runs_the_call_on_the_picked_task_only(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    second = await add_task(session_factory, "Отчёт для банка")
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))
    [data] = [d for d in picks(harness.pick_messages()[0]) if picked_id(d) == second]

    await harness.press(data)

    assert (await task(session_factory, second)).status == TaskStatus.DONE
    assert (await task(session_factory, first)).status == TaskStatus.TODO
    assert harness.edits()[-1].reply_markup is None
    assert len(harness.cards()) == 1


async def test_pick_keeps_the_changes_of_the_call(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    await add_task(session_factory, "Отчёт для банка")
    harness = await said(
        session_factory,
        call("update_task", task_ref={"query": "отчёт"}, changes={"priority": "high"}),
    )
    [data] = [d for d in picks(harness.pick_messages()[0]) if picked_id(d) == first]

    await harness.press(data)

    assert (await task(session_factory, first)).priority.value == "high"


async def test_pick_for_delete_asks_for_confirmation(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    await add_task(session_factory, "Отчёт для банка")
    harness = await said(session_factory, call("delete_task", task_ref={"query": "отчёт"}))
    [data] = [d for d in picks(harness.pick_messages()[0]) if picked_id(d) == first]

    await harness.press(data)

    assert (await task(session_factory, first)).archived_at is None
    confirm = [m for m in harness.sent() if any(d.startswith("confirm:") for d in callback_data(m))]
    assert len(confirm) == 1


async def test_second_pick_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    second = await add_task(session_factory, "Отчёт для банка")
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))
    data = {picked_id(d): d for d in picks(harness.pick_messages()[0])}

    await harness.press(data[first])
    await harness.press(data[second])

    assert (await task(session_factory, first)).status == TaskStatus.DONE
    assert (await task(session_factory, second)).status == TaskStatus.TODO
    assert len(harness.cards()) == 1


async def test_pick_of_a_task_outside_the_candidates_is_refused(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Отчёт для Алишера")
    await add_task(session_factory, "Отчёт для банка")
    bread = await add_task(session_factory, "Купить хлеб")
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))
    pending_hex = picks(harness.pick_messages()[0])[0].split(":")[1]

    await harness.press(f"pick:{pending_hex}:{bread}")

    assert (await task(session_factory, bread)).status == TaskStatus.TODO
    assert harness.answers()[-1] == texts.BUTTON_NOT_FOUND


async def test_expired_pick_is_refused(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await add_task(session_factory, "Отчёт для Алишера")
    await add_task(session_factory, "Отчёт для банка")
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))
    [data] = [d for d in picks(harness.pick_messages()[0]) if picked_id(d) == first]
    async with session_factory() as session:
        await session.execute(
            update(PendingAction).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await session.commit()

    await harness.press(data)

    assert (await task(session_factory, first)).status == TaskStatus.TODO
    assert harness.answers()[-1] == texts.BUTTON_EXPIRED


async def test_malformed_pick_data_is_refused(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await owner_id(session_factory)
    harness = PickHarness(session_factory, FakeAI(calls_reply()))

    await harness.press("pick:not-a-uuid:1")

    assert harness.answers()[-1] == texts.BUTTON_BAD_DATA


async def test_confirm_button_cannot_run_a_pick(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await add_task(session_factory, "Отчёт для Алишера")
    await add_task(session_factory, "Отчёт для банка")
    harness = await said(session_factory, call("complete_task", task_ref={"query": "отчёт"}))
    pending_hex = picks(harness.pick_messages()[0])[0].split(":")[1]

    await harness.press(f"confirm:{UUID(hex=pending_hex)}")

    assert all(t.status == TaskStatus.TODO for t in await all_tasks(session_factory))
