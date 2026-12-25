"""F-44, the owner's decision: a briefing sent after midnight has no "to tomorrow" button.

The button counts from the press, so for yesterday's tasks it would skip a day.
"""

from datetime import time
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from app.bot import texts
from app.scheduler.jobs import send_evening_briefing
from tests.test_evening_briefing import Factory, change_settings, evening
from tests.test_morning_briefing_review import Line, run
from tests.test_reminders import local
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

DAY = "2026-03-06"


def buttons(markup: Any) -> list[list[tuple[str, str]]]:
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


def both(number: int, task_id: int) -> list[tuple[str, str]]:
    return [
        (f"{number}. {texts.BUTTON_TOMORROW}", f"move:{task_id}:tomorrow"),
        *pick_only(number, task_id),
    ]


def pick_only(number: int, task_id: int) -> list[tuple[str, str]]:
    return [(f"{number}. {texts.BUTTON_PICK_DATE}", f"move:{task_id}:pick")]


@pytest.mark.parametrize(
    ("moment", "row"),
    [(f"{DAY}T23:59", both), ("2026-03-07T00:10", pick_only)],
    ids=["in time", "after midnight"],
)
async def test_only_a_briefing_of_the_same_day_offers_tomorrow(
    session_factory: Factory,  # noqa: F811
    moment: str,
    row: Any,
) -> None:
    await change_settings(session_factory, evening_briefing_time=time(23, 30))
    first = await add(session_factory, "Звонок", due=f"{DAY}T10:00")
    second = await add(session_factory, "Отчёт", due=DAY)

    _, message = await evening(session_factory, local(moment))

    assert buttons(message.reply_markup) == [row(1, first), row(2, second)]


async def test_retry_that_ends_after_midnight_does_not_offer_tomorrow(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Recorder(Line):
        markups: list[Any]

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
            self.markups.append(kwargs["reply_markup"])
            await super().send_message(chat_id, text, **kwargs)

    await change_settings(session_factory, evening_briefing_time=time(23, 59))
    task_id = await add(session_factory, "Отчёт", due=DAY)
    failure = TelegramNetworkError(SendMessage(chat_id=OWNER_ID, text=""), "no network")
    line = Recorder(f"{DAY}T23:59", failure)
    line.markups = []

    await run(session_factory, monkeypatch, send_evening_briefing, line)

    refused, delivered = line.markups
    assert buttons(refused) == [both(1, task_id)]
    assert buttons(delivered) == [pick_only(1, task_id)]
