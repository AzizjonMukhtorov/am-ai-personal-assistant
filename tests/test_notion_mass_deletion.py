"""F-52, the owner's decision of 2026-12-26: when the pages of more than five tasks are found
in the trash of Notion at once, the bot asks before it deletes the tasks (ADR-032).

Without an answer nothing is deleted: not by later polls, not by the queue, not in parts.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app import main
from app.bot.dispatcher import create_dispatcher
from app.bot.handlers import callbacks
from app.bot.notices import ask_deletion
from app.db.models import TaskPriority, User
from app.services.errors import NotFound
from app.services.notion.sync import NotionSync
from app.services.pending.service import confirm_pending, reject_pending
from app.services.results import NotionDeletion
from app.services.tasks.service import delete_task
from tests.fake_notion import PAGE_ID, TOKEN
from tests.fake_notion_trash import TrashingEdits
from tests.test_main import settings
from tests.test_notion_poll import Polled, factory, make, migrated  # noqa: F401 - fixtures
from tests.test_notion_queue import Factory
from tests.test_notion_refusals import Telegram
from tests.test_whitelist import OWNER_ID

HOUR = 3600
DAY = 24 * HOUR
STRANGER = 999


class Asked(Polled):
    """The owner with a Telegram that shows the questions and takes the presses."""

    def __init__(self, factory: Factory) -> None:  # noqa: F811
        self.telegram = Telegram()
        self.bot = Bot(token="123456:AAH-test-token-for-messages", session=self.telegram)
        super().__init__(factory)
        self.edits.__class__ = TrashingEdits
        self.dispatcher = create_dispatcher(owner_telegram_id=OWNER_ID, session_factory=factory)
        self.dispatcher.include_router(callbacks.create_router())

    def worker(self) -> NotionSync:
        return NotionSync(
            self.factory,
            self.client,
            clock=self.clock,
            sleep=self.sleep,
            ask=partial(ask_deletion, self.bot, self.factory),
        )

    @property
    def notion(self) -> TrashingEdits:
        assert isinstance(self.edits, TrashingEdits)
        return self.edits

    @property
    def questions(self) -> list[SendMessage]:
        return [r for r in self.telegram.requests if isinstance(r, SendMessage)]

    @property
    def toasts(self) -> list[str]:
        return [r.text or "" for r in self.telegram.requests if isinstance(r, AnswerCallbackQuery)]

    async def round(self, seconds: float = 150) -> None:
        """What the running worker does in a few minutes."""
        await self.later(seconds)
        await self.sync.carry_out_deletions()
        await self.sync.poll()
        await self.sync.ask_deletions()

    async def press(self, action: str, question: int = -1, by: int = OWNER_ID) -> None:
        markup: Any = self.questions[question].reply_markup
        [data] = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
            if button.callback_data.startswith(action)
        ]
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": len(self.telegram.requests) + 1,
                "callback_query": {
                    "id": "1",
                    "from": {"id": by, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "1",
                    "data": data,
                    "message": {
                        "message_id": 1,
                        "date": 1_700_000_000,
                        "chat": {"id": by, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                        "text": "question",
                    },
                },
            },
        )

    async def trash(self, task_ids: list[int]) -> list[str]:
        pages = [await self.page_id(task_id) for task_id in task_ids]
        for page in pages:
            self.notion.trash(page)
        return pages

    async def alive(self, task_ids: list[int]) -> list[int]:
        """Those of the tasks that are not deleted."""
        return [i for i in task_ids if (await self.task(i)).archived_at is None]


@pytest.fixture
async def world(factory: Factory, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Asked]:  # noqa: F811
    monkeypatch.setattr("tests.test_notion_poll.Polled", Asked)
    made = await make(factory)
    assert isinstance(made, Asked)
    async with factory() as session:
        user = await session.get(User, made.user_id)
        assert user is not None
        user.telegram_id = OWNER_ID
        await session.commit()
    # The handlers of the buttons make their own Unit of Work.
    monkeypatch.setattr("app.services.uow.SystemClock", lambda: made.clock)
    yield made
    await made.http.aclose()


def names(count: int) -> list[str]:
    return [f"Задача {number}" for number in range(count)]


async def asked(world: Asked, count: int = 7) -> tuple[list[int], list[str]]:
    """Tasks whose pages are in the trash, and the owner is asked about them."""
    ids = await world.sent(*names(count))
    pages = await world.trash(ids)
    await world.round()
    assert len(world.questions) == 1
    return ids, pages


# --- when it is asked ----------------------------------------------------------------------------


async def test_five_pages_are_archived_without_a_question(world: Asked) -> None:
    ids = await world.sent(*names(7))
    await world.trash(ids[:5])

    await world.round()

    assert await world.alive(ids) == ids[5:]
    assert world.questions == []


async def test_six_pages_are_asked_about_and_nothing_is_archived(world: Asked) -> None:
    ids, _ = await asked(world, 6)

    [question] = world.questions
    assert question.chat_id == OWNER_ID
    assert "6" in question.text and "Задача 0" in question.text
    assert question.parse_mode is None
    assert await world.alive(ids) == ids
    assert world.notion.made("PATCH") == []


async def test_the_question_is_asked_once(world: Asked) -> None:
    ids, _ = await asked(world)
    for _ in range(5):
        await world.round()
    world.sync = world.worker()
    for _ in range(5):
        await world.round()

    assert len(world.questions) == 1
    assert await world.alive(ids) == ids


async def test_the_tasks_work_while_the_question_is_open(world: Asked) -> None:
    ids, _ = await asked(world)
    await world.change(ids[0], priority=TaskPriority.HIGH)
    await world.done(ids[1])

    for _ in range(4):
        await world.round()

    assert (await world.task(ids[0])).priority == TaskPriority.HIGH
    assert await world.alive(ids) == ids
    assert len(world.questions) == 1


async def test_the_queue_does_not_archive_before_the_question(world: Asked) -> None:
    """The queue runs before the poll and meets the pages one by one."""
    ids = await world.sent(*names(8))
    for task_id in ids:
        await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await world.trash(ids)

    for _ in range(4):
        await world.round()

    assert await world.alive(ids) == ids
    assert len(world.questions) == 1


async def test_the_queue_still_archives_a_single_task_at_once(world: Asked) -> None:
    ids = await world.sent(*names(2))
    await world.change(ids[0], priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await world.trash(ids[:1])

    await world.later(1)

    assert await world.alive(ids) == ids[1:]


async def test_the_threshold_is_not_passed_in_parts(world: Asked) -> None:
    ids, pages = await asked(world, 8)
    # Fewer than six are left in the trash, and one more page goes there.
    for page in pages[:5]:
        world.notion.restore(page)
    [late] = await world.sent("Ещё одна")
    await world.trash([late])

    for _ in range(3):
        await world.round()

    assert await world.alive([*ids, late]) == [*ids, late]


async def test_a_database_in_the_trash_deletes_nothing_by_itself(world: Asked) -> None:
    ids = await world.sent(*names(7))
    await world.trash(ids)
    world.notion.database("Задачи")["in_trash"] = True

    for _ in range(3):
        await world.round()

    assert await world.alive(ids) == ids
    assert len(world.questions) == 1


async def test_long_titles_fit_into_one_message(world: Asked) -> None:
    ids = await world.sent(*[f"{number} <b>&" + "ж" * 900 for number in range(30)])
    await world.trash(ids)

    await world.round()

    [question] = world.questions
    assert len(question.text) <= 4096 and "30" in question.text


# --- the owner agrees ----------------------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True])
async def test_confirmed_tasks_are_archived(world: Asked, restarted: bool) -> None:
    ids, _ = await asked(world)

    await world.press("confirm")
    if restarted:
        world.sync = world.worker()
    await world.round(5)

    assert await world.alive(ids) == []
    logs = [log for log in await world.logs("notion") if log.action == "delete_task"]
    assert sorted(log.entity_id or 0 for log in logs) == ids
    for _ in range(3):
        await world.round()
    assert len(world.questions) == 1
    assert await world.rows() == []
    assert world.notion.made("PATCH") == []


async def test_only_pages_still_in_the_trash_are_archived(world: Asked) -> None:
    ids, pages = await asked(world)
    world.clock.at += timedelta(seconds=120)
    world.notion.restore(pages[0])
    world.notion.destroy(pages[1])  # not found is no proof

    await world.press("confirm")
    await world.round(5)
    await world.round()

    assert await world.alive(ids) == ids[:2]


async def test_an_outage_after_the_confirmation_loses_nothing(world: Asked) -> None:
    ids, pages = await asked(world)
    await world.press("confirm")
    world.notion.fail("GET", f"/v1/pages/{pages[3]}", status=500, times=3)

    await world.round(5)
    world.sync = world.worker()
    for _ in range(3):
        await world.round(HOUR)

    assert await world.alive(ids) == []
    assert len([log for log in await world.logs("notion") if log.action == "delete_task"]) == 7


async def test_a_second_press_does_nothing(world: Asked) -> None:
    ids, pages = await asked(world)
    await world.press("confirm")
    await world.round(5)
    world.clock.at += timedelta(seconds=120)
    world.notion.restore(pages[0])
    await world.round()
    assert await world.alive(ids) == ids[:1]

    await world.press("confirm")
    await world.press("reject")
    await world.round()

    assert await world.alive(ids) == ids[:1]


async def test_a_confirmed_task_comes_back_with_its_page(world: Asked) -> None:
    ids, pages = await asked(world)
    await world.press("confirm")
    await world.round(5)

    world.clock.at += timedelta(seconds=120)
    for page in pages:
        world.notion.restore(page)
    await world.round()

    assert await world.alive(ids) == ids


async def test_a_stranger_cannot_answer(world: Asked) -> None:
    ids, _ = await asked(world)

    await world.press("confirm", by=STRANGER)
    for _ in range(2):
        await world.round()

    assert await world.alive(ids) == ids


# --- the owner refuses ---------------------------------------------------------------------------


async def test_refused_tasks_stay_and_are_not_asked_about_again(world: Asked) -> None:
    ids, pages = await asked(world)

    await world.press("reject")
    await world.change(ids[0], priority=TaskPriority.HIGH)
    for restarted in (False, True):
        if restarted:
            world.sync = world.worker()
        for _ in range(3):
            await world.round(DAY)

    assert await world.alive(ids) == ids
    assert len(world.questions) == 1
    assert all(world.notion.trashed(page) for page in pages)  # the bot leaves them there


async def test_after_a_refusal_the_pages_are_not_asked_for_at_every_poll(world: Asked) -> None:
    await asked(world)
    await world.press("reject")
    await world.round()
    world.notion.requests.clear()

    await world.round()

    assert world.notion.made("GET", "/v1/pages/") == []


async def test_other_pages_are_handled_after_a_refusal(world: Asked) -> None:
    ids, _ = await asked(world)
    await world.press("reject")
    single = await world.sent("Одна")
    await world.trash(single)
    await world.round()
    assert await world.alive([*ids, *single]) == ids

    many = await world.sent(*names(6))
    await world.trash(many)
    await world.round()

    assert await world.alive([*ids, *many]) == [*ids, *many]
    assert len(world.questions) == 2
    await world.press("confirm")
    await world.round(5)
    assert await world.alive([*ids, *many]) == ids


async def test_a_page_returned_and_deleted_again_is_a_new_deletion(world: Asked) -> None:
    ids, pages = await asked(world)
    await world.press("reject")
    world.clock.at += timedelta(seconds=120)
    world.notion.restore(pages[0])
    await world.round()

    world.notion.trash(pages[0])
    await world.round()

    assert await world.alive(ids) == ids[1:]


async def test_pressing_again_after_a_refusal_changes_nothing(world: Asked) -> None:
    ids, _ = await asked(world)
    await world.press("reject")
    await world.press("confirm")
    await world.press("reject")
    for _ in range(2):
        await world.round()

    assert await world.alive(ids) == ids
    assert world.toasts == [
        "Действие отклонено",
        "Действие уже отклонено",
        "Действие уже отклонено",
    ]


async def test_a_late_refusal_is_a_refusal(world: Asked) -> None:
    ids, _ = await asked(world)
    world.clock.at += timedelta(hours=25)

    await world.press("confirm")  # too late to delete anything
    await world.press("reject")
    for _ in range(3):
        await world.round()

    assert await world.alive(ids) == ids
    assert len(world.questions) == 1


async def test_other_confirmations_work_as_before(world: Asked) -> None:
    """A refused deletion of one task is dropped, a confirmed one is carried out once."""
    kept, deleted = await world.sent("Оставить", "Удалить")
    async with world.uow() as uow:
        refusal, consent = await delete_task(uow, kept), await delete_task(uow, deleted)
        await uow.commit()

    async with world.uow() as uow:
        assert (await reject_pending(uow, refusal.id)).message == "Действие отклонено"
        await uow.commit()
    for press in (confirm_pending, reject_pending):
        async with world.uow() as uow:
            with pytest.raises(NotFound):
                await press(uow, refusal.id)

    async with world.uow() as uow:
        assert (await confirm_pending(uow, consent.id)).message == "Задача удалена"
        await uow.commit()
    logged = len(await world.logs())
    for press in (confirm_pending, reject_pending):
        async with world.uow() as uow:
            assert (await press(uow, consent.id)).message == "Действие уже выполнено"
            await uow.commit()

    assert await world.alive([kept, deleted]) == [kept]
    assert len(await world.logs()) == logged


# --- no answer -----------------------------------------------------------------------------------


async def test_without_an_answer_the_tasks_stay_and_a_day_later_it_is_asked_anew(
    world: Asked,
) -> None:
    ids, pages = await asked(world)
    # Three are left in the trash: still those the owner has not decided on.
    for page in pages[:4]:
        world.notion.restore(page)
    for _ in range(20):
        await world.round(HOUR)
    assert len(world.questions) == 1

    for _ in range(10):
        await world.round(HOUR)

    assert await world.alive(ids) == ids
    assert len(world.questions) == 2
    await world.press("confirm", question=0)  # the old one is over
    await world.round(5)
    assert await world.alive(ids) == ids

    await world.press("confirm")
    await world.round(5)
    assert await world.alive(ids) == ids[:4]


async def test_an_expired_question_is_dropped_when_the_pages_are_back(world: Asked) -> None:
    ids, pages = await asked(world)
    for page in pages:
        world.notion.restore(page)

    for _ in range(30):
        await world.round(HOUR)

    assert await world.alive(ids) == ids
    assert len(world.questions) == 1


# --- sending -------------------------------------------------------------------------------------


async def test_a_question_not_sent_is_sent_later(world: Asked) -> None:
    ids = await world.sent(*names(6))
    await world.trash(ids)
    world.telegram.down = 2

    await world.round()
    world.sync = world.worker()
    await world.round()
    assert world.questions == [] and await world.alive(ids) == ids
    for _ in range(4):
        await world.round(HOUR)

    assert len(world.questions) == 1
    await world.press("confirm")
    await world.round(5)
    assert await world.alive(ids) == []


async def test_no_transaction_is_open_while_it_is_asked(world: Asked) -> None:
    ids = await world.sent(*names(6))
    await world.trash(ids)
    sessions: list[AsyncSession] = []
    busy: list[bool] = []

    def opened() -> AsyncSession:
        sessions.append(world.factory())
        return sessions[-1]

    def look() -> None:
        busy.append(any(session.in_transaction() for session in sessions))

    async def ask(user_id: int, question: NotionDeletion) -> None:
        assert user_id == world.user_id and len(question.titles) == 6
        look()

    world.sync = NotionSync(
        opened,  # type: ignore[arg-type]
        world.client,
        clock=world.clock,
        sleep=world.sleep,
        ask=ask,
    )

    def watch(request: httpx.Request) -> None:
        look()

    world.edits.watch = watch
    await world.round()

    assert busy and not any(busy)


async def test_the_running_worker_asks_and_carries_out(world: Asked) -> None:
    ids = await world.sent(*names(6))
    await world.trash(ids)
    pressed: list[datetime] = []
    done: list[datetime] = []

    async def sleep(seconds: float) -> None:
        world.clock.at += timedelta(seconds=seconds)
        if world.questions and not pressed:
            await world.press("confirm")
            pressed.append(world.clock.at)
        elif pressed and not await world.alive(ids):
            done.append(world.clock.at)
            raise asyncio.CancelledError
        elif len(world.telegram.requests) > 50 or world.clock.at.year > 2026:
            raise asyncio.CancelledError

    world.sync = NotionSync(
        world.factory,
        world.client,
        clock=world.clock,
        sleep=sleep,
        ask=partial(ask_deletion, world.bot, world.factory),
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(world.sync.run(), 20)

    # At once, and not at the next poll.
    assert (done[0] - pressed[0]).total_seconds() < 60


async def test_the_application_asks_through_its_bot(world: Asked, migrated: str) -> None:  # noqa: F811
    ids = await world.sent(*names(6))
    await world.trash(ids)
    components = main.build(
        settings(database_url=migrated, notion_token=TOKEN, notion_parent_page_id=PAGE_ID)
    )
    try:
        assert components.sync is not None
        reader = components.sync._reader
        components.bot.session = world.telegram
        components.sync._client = reader._client = world.sync._client
        components.sync._clock = reader._clock = world.clock
        world.sync = components.sync
        await world.round()
    finally:
        await main.close(components)

    assert len(world.questions) == 1
