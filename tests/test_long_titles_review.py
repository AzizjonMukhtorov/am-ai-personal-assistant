"""Review of F-51: Notion gives titles of any length, Telegram takes 4096 characters.

Only what is shown is cut; the stored title stays whole.
"""

from datetime import timedelta
from html import unescape

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.render import render_task_card
from app.db.models import TaskStatus
from app.scheduler.jobs import send_due_reminders
from app.services.assistant import execute_calls
from app.services.clock import FixedClock
from app.services.uow import UnitOfWork
from tests.test_task_card import DUSHANBE, make_task
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
)

TELEGRAM_MAX = 4096
LONG = "Начало " + "я" * 6000


def size(text: str) -> int:
    """As Telegram counts: UTF-16 units."""
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize("letter", ["я", "🚀"])
def test_a_card_fits_a_message(letter: str) -> None:
    title = letter * 6000
    task = make_task(title=title, status=TaskStatus.DONE, recurrence_rule="FREQ=DAILY")
    projects = [f"{number} " + letter * 98 for number in range(100)]

    card = render_task_card(task, category="Работа", projects=projects, timezone=DUSHANBE)

    # Room for a heading above the card and a line below it.
    assert size(card) <= TELEGRAM_MAX - 300
    assert letter * 100 in card and "…" in card
    assert "Работа" in card and "выполнена" in card
    assert task.title == title


def test_an_ordinary_title_is_shown_whole() -> None:
    title = "Подготовить отчёт " * 20

    card = render_task_card(make_task(title=title), category="Работа", timezone=DUSHANBE)

    assert title in card and "…" not in card


def test_a_cut_title_leaves_the_markup_whole() -> None:
    card = render_task_card(make_task(title="<&>" * 3000), category="Работа", timezone=DUSHANBE)

    assert card.count("<b>") == card.count("</b>") == 1
    inside = card.split("<b>")[1].split("</b>")[0].removesuffix("…")
    assert not inside.replace("&lt;", "").replace("&amp;", "").replace("&gt;", "")


@pytest.mark.parametrize("arguments", [{}, {"kind": "meeting", "due": "2026-03-06T15:30"}])
async def test_a_reminder_of_a_long_title_is_sent(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    arguments: dict[str, str],
) -> None:
    due = {"due": "2026-03-06T15:30", **arguments}
    async with UnitOfWork(
        session_factory, await owner_id(session_factory), clock=FixedClock(NOW)
    ) as uow:
        [outcome] = await execute_calls(uow, [create(LONG, **due)])
        assert outcome.error is None
        await uow.commit()
    harness = Harness(session_factory, FakeAI(calls_reply()))

    later = FixedClock(NOW + timedelta(minutes=31))
    await send_due_reminders(harness.bot, session_factory, clock=later)

    [message] = harness.sent()
    assert size(unescape(message.text)) <= TELEGRAM_MAX
    assert "Начало" in message.text
    [task] = await all_tasks(session_factory)
    assert task.title == LONG


async def test_every_answer_about_a_long_title_fits(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply(create(LONG)))
    harness = Harness(session_factory, ai)

    await harness.say("запиши")  # the card and the question about the due date
    [task] = await all_tasks(session_factory)
    ai.reply = calls_reply(call("delete_task", task_ref={"id": task.id}))
    await harness.say("удали")  # the question whether to delete it

    texts = [message.text for message in harness.sent()]
    assert len(texts) == 3
    assert all(size(unescape(text)) <= TELEGRAM_MAX and "Начало" in text for text in texts)
    assert texts[1].endswith("к какому сроку?")
    assert texts[2].endswith("»?")
    assert task.title == LONG
