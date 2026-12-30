"""A task named with a mistake: the bot offers similar ones instead of «не нашёл».

The owner's case of 2026-12-30: speech recognition wrote «стать видеокурсом HTML» for the task
«Снять видео курса HTML». Every word had to match, so nothing was found. A similar task is
only offered as a button: a guess must never change a task by itself.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import update

from app.bot import texts
from app.config import TASK_PICK_LIMIT
from app.db.models import Task, TaskStatus
from app.services.errors import NoMatch
from app.services.results import Ambiguous, Result
from app.services.users import get_or_create_user
from tests.test_reminders import Factory, planned
from tests.test_search import add_task
from tests.test_task_ref import labels, picks, said, set_status, task
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    call,
    migrated,
    run_calls,
    session_factory,
)
from tests.test_whitelist import STRANGER_ID

TITLE = "Снять видео курса HTML"
HEARD = "стать видеокурсом HTML"


async def offered(factory: Factory, query: str, tool: str = "complete_task") -> list[str]:
    """Titles offered for the query; [] if the bot finds nothing."""
    [outcome] = await run_calls(factory, call(tool, task_ref={"query": query}))
    if isinstance(outcome.error, NoMatch):
        return []
    assert isinstance(outcome.result, Ambiguous), outcome
    assert outcome.result.similar
    return [candidate.title for candidate in outcome.result.candidates]


@pytest.mark.parametrize(
    ("title", "query"),
    [
        (TITLE, HEARD),
        (TITLE, "снять видеокурс HTML"),
        ("Записать видеокурс", "видео курс"),
        ("Купить молоко", "купить молко"),
        ("Созвон с Алишером", "созвон с Олишером"),  # noqa: RUF001
        ("Отчёт для Анвара", "отчет для Анфара"),
    ],
)
async def test_misheard_name_offers_the_task(
    session_factory: Factory,  # noqa: F811
    title: str,
    query: str,
) -> None:
    await add_task(session_factory, title)
    await add_task(session_factory, "Оплатить интернет")

    assert await offered(session_factory, query) == [title]


@pytest.mark.parametrize(
    ("title", "query"),
    [
        ("Купить хлеб", "купить молоко"),
        ("Позвонить Алишеру", "позвонить маме"),
        ("Купить хлеб", "купить сыр"),
        ("Забронировать отель", "забронировать стол"),
        ("Отчёт по продажам", "отчёт по складу"),
        (TITLE, "оплатить интернет"),
        (TITLE, "на"),
        (TITLE, "!!!"),
    ],
)
async def test_another_thing_is_still_not_found(
    session_factory: Factory,  # noqa: F811
    title: str,
    query: str,
) -> None:
    await add_task(session_factory, title)

    assert await offered(session_factory, query) == []


@pytest.mark.parametrize("tool", ["update_task", "complete_task", "delete_task"])
async def test_a_guess_changes_nothing_by_itself(
    session_factory: Factory,  # noqa: F811
    tool: str,
) -> None:
    task_id = await add_task(session_factory, TITLE)
    changes = {"changes": {"title": "Другое"}} if tool == "update_task" else {}

    [outcome] = await run_calls(session_factory, call(tool, task_ref={"query": HEARD}, **changes))

    assert isinstance(outcome.result, Ambiguous)
    found = await task(session_factory, task_id)
    assert (found.title, found.status, found.archived_at) == (TITLE, TaskStatus.TODO, None)


async def test_exact_match_is_used_without_a_question(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add_task(session_factory, TITLE)
    await add_task(session_factory, "Снять видео курса CSS")

    [outcome] = await run_calls(
        session_factory, call("complete_task", task_ref={"query": "видео курса HTML"})
    )

    assert isinstance(outcome.result, Result)
    assert outcome.result.entity_ids == [task_id]


async def test_closed_archived_and_foreign_tasks_are_not_offered(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await add_task(session_factory, TITLE)
    await set_status(session_factory, closed, TaskStatus.DONE)
    archived = await add_task(session_factory, TITLE)
    async with session_factory() as session:
        await session.execute(
            update(Task).where(Task.id == archived).values(archived_at=datetime.now(UTC))
        )
        await session.commit()
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
        await session.commit()
    await add_task(session_factory, TITLE, user_id=stranger.id)

    assert await offered(session_factory, HEARD) == []


async def test_closest_come_first_and_are_bounded(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add_task(session_factory, TITLE)
    for number in range(TASK_PICK_LIMIT + 2):
        await add_task(session_factory, f"Снять видеоурок HTML {number}")

    found = await offered(session_factory, HEARD)

    assert found[0] == TITLE
    assert len(found) == TASK_PICK_LIMIT


async def test_bot_asks_and_the_button_sets_the_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add_task(session_factory, TITLE)
    moment = f"{datetime.now(UTC).year + 1}-01-15T12:41"
    harness = await said(
        session_factory,
        call("update_task", task_ref={"query": HEARD}, changes={"reminders": [moment]}),
    )

    [question] = harness.pick_messages()
    assert question.text == texts.SIMILAR_TASK.format(query=HEARD)
    assert labels(question) == [TITLE]
    assert not any(texts.CALLS_FAILED in message.text for message in harness.sent())

    await harness.press(picks(question)[0])

    [card] = harness.cards()
    assert TITLE in card.text and "Напомню" in card.text and "12:41" in card.text
    assert await planned(session_factory, task_id) == [(moment, True)]
