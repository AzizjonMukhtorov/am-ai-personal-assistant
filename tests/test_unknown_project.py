"""F-26: a task naming an unknown project is saved, and the bot offers three buttons.

«Создать проект X» (`proj:new:`) creates the project only on the press: the offer
is a pending action, nothing is created before it. «Выбрать из существующих»
(`proj:pick:`) lists the owner's active projects (`proj:set:`), «Без проекта»
(`proj:none:`) leaves the task as it is.
"""

from datetime import UTC, datetime

from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.db.models import PendingAction, Project, ProjectStatus, Task
from app.services.users import get_or_create_user
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    callback_data,
    calls_reply,
    create,
    make_project,
    migrated,
    owner_id,
    project_links,
    session_factory,
)
from tests.test_whitelist import OWNER_ID, STRANGER_ID


class ProjectHarness(Harness):
    """The message harness plus button presses."""

    async def press(self, data: str) -> None:
        self._update_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._update_id,
                "callback_query": {
                    "id": f"cb-{self._update_id}",
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "ci-1",
                    "data": data,
                    "message": {
                        "message_id": 100,
                        "date": 1_700_000_000,
                        "chat": {"id": OWNER_ID, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                        "text": "offer",
                    },
                },
            },
        )

    def offers(self) -> list[SendMessage]:
        """Sent messages with unknown project buttons."""
        return [m for m in self.sent() if any(d.startswith("proj:") for d in callback_data(m))]

    def button(self, prefix: str, message: SendMessage | None = None) -> str:
        source = message or self.offers()[-1]
        [data] = [d for d in callback_data(source) if d.startswith(prefix)]
        return data

    def answers(self) -> list[str]:
        return [r.text or "" for r in self.telegram.requests if isinstance(r, AnswerCallbackQuery)]

    def edits(self) -> list[EditMessageReplyMarkup]:
        return [r for r in self.telegram.requests if isinstance(r, EditMessageReplyMarkup)]


def edit_data(edit: EditMessageReplyMarkup) -> list[str]:
    markup = edit.reply_markup
    if not isinstance(markup, InlineKeyboardMarkup):
        return []
    return [button.callback_data or "" for row in markup.inline_keyboard for button in row]


async def all_projects(factory: async_sessionmaker[AsyncSession]) -> list[Project]:
    async with factory() as session:
        return list((await session.scalars(select(Project).order_by(Project.id))).all())


async def pending_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(PendingAction)) or 0


async def only_task(factory: async_sessionmaker[AsyncSession]) -> Task:
    [task] = await all_tasks(factory)
    return task


async def offered(factory: async_sessionmaker[AsyncSession], *names: str) -> ProjectHarness:
    harness = ProjectHarness(factory, FakeAI(calls_reply(create("Лого", projects=list(names)))))
    await harness.say("лого для Юпитера")
    return harness


# --- the offer ----------------------------------------------------------------------------------


async def test_unknown_project_saves_task_and_offers_three_buttons(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")

    task = await only_task(session_factory)
    assert task.title == "Лого"
    assert await project_links(session_factory, task.id) == []
    assert len(harness.cards()) == 1
    [offer] = harness.offers()
    assert "Юпитер" in offer.text
    data = callback_data(offer)
    assert len(data) == 3
    assert {d.split(":")[1] for d in data} == {"new", "pick", "none"}
    assert all(len(d.encode()) <= 64 for d in data)
    markup = offer.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert any("Юпитер" in label for label in labels)


async def test_offer_creates_nothing_before_the_press(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await offered(session_factory, "Юпитер")

    assert await all_projects(session_factory) == []
    assert await pending_count(session_factory) == 1


async def test_known_project_is_linked_and_only_the_unknown_one_is_offered(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    known = await make_project(session_factory, "SoftClub Online")

    harness = await offered(session_factory, "SoftClub Online", "Юпитер")

    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == [known]
    [offer] = harness.offers()
    assert "Юпитер" in offer.text
    assert "SoftClub" not in offer.text


async def test_two_unknown_projects_get_an_offer_each(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер", "Сатурн")

    offers = harness.offers()
    assert len(offers) == 2
    assert "Юпитер" in offers[0].text
    assert "Сатурн" in offers[1].text


async def test_task_with_known_projects_gets_no_offer(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await make_project(session_factory, "SoftClub Online")

    harness = await offered(session_factory, "SoftClub Online")

    assert harness.offers() == []
    assert await pending_count(session_factory) == 0


async def test_project_name_is_escaped_in_the_offer(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "<b>Юпитер</b>")

    [offer] = harness.offers()
    assert "<b>Юпитер</b>" not in offer.text
    assert "&lt;b&gt;" in offer.text


# --- «Создать» ----------------------------------------------------------------------------------


async def test_create_press_creates_project_and_links_task(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")

    await harness.press(harness.button("proj:new:"))

    [project] = await all_projects(session_factory)
    assert project.name == "Юпитер"
    assert project.status == ProjectStatus.ACTIVE
    assert project.user_id == await owner_id(session_factory)
    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == [project.id]
    assert len(harness.edits()) == 1
    assert harness.edits()[0].reply_markup is None


async def test_second_create_press_makes_no_duplicate(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")
    data = harness.button("proj:new:")

    await harness.press(data)
    await harness.press(data)

    assert len(await all_projects(session_factory)) == 1
    task = await only_task(session_factory)
    assert len(await project_links(session_factory, task.id)) == 1


async def test_expired_offer_creates_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")
    async with session_factory() as session:
        await session.execute(
            update(PendingAction).values(expires_at=datetime(2020, 1, 1, tzinfo=UTC))
        )
        await session.commit()

    await harness.press(harness.button("proj:new:"))

    assert await all_projects(session_factory) == []
    assert harness.answers()[-1] == texts.BUTTON_EXPIRED


async def test_create_press_of_another_user_creates_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")
    data = harness.button("proj:new:")
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
        await session.execute(update(PendingAction).values(user_id=stranger.id))
        await session.commit()

    await harness.press(data)

    assert await all_projects(session_factory) == []
    assert harness.answers()[-1] == texts.BUTTON_NOT_FOUND


async def test_create_press_reuses_a_project_made_meanwhile(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")
    made = await make_project(session_factory, "юпитер")

    await harness.press(harness.button("proj:new:"))

    assert [project.id for project in await all_projects(session_factory)] == [made]
    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == [made]


# --- «Без проекта» ------------------------------------------------------------------------------


async def test_none_press_leaves_task_as_it_is(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")
    before = await only_task(session_factory)
    create_data = harness.button("proj:new:")

    await harness.press(harness.button("proj:none:"))

    after = await only_task(session_factory)
    assert after.updated_at == before.updated_at
    assert await project_links(session_factory, after.id) == []
    assert await all_projects(session_factory) == []
    assert await pending_count(session_factory) == 0
    assert harness.edits()[-1].reply_markup is None

    await harness.press(create_data)
    assert await all_projects(session_factory) == []


# --- «Выбрать» ----------------------------------------------------------------------------------


async def test_pick_lists_active_projects_and_links_the_chosen_one(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    alpha = await make_project(session_factory, "Альфа")
    beta = await make_project(session_factory, "Бета")
    archived = await make_project(session_factory, "Старый")
    async with session_factory() as session:
        await session.execute(
            update(Project).where(Project.id == archived).values(status=ProjectStatus.ARCHIVED)
        )
        await session.commit()
    harness = await offered(session_factory, "Юпитер")

    await harness.press(harness.button("proj:pick:"))

    [edit] = harness.edits()
    choices = [d for d in edit_data(edit) if d.startswith("proj:set:")]
    assert len(choices) == 2
    assert all(len(d.encode()) <= 64 for d in edit_data(edit))
    assert all(str(archived) != d.rsplit(":", 1)[1] for d in choices)
    [to_beta] = [d for d in choices if d.endswith(f":{beta}")]
    assert any(d.endswith(f":{alpha}") for d in choices)

    await harness.press(to_beta)

    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == [beta]
    assert len(await all_projects(session_factory)) == 3
    assert harness.edits()[-1].reply_markup is None


async def test_pick_without_projects_says_so_and_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")

    await harness.press(harness.button("proj:pick:"))

    assert harness.answers()[-1] == texts.NO_PROJECTS_TO_PICK
    assert harness.edits() == []
    assert await pending_count(session_factory) == 1


async def test_choice_of_a_foreign_project_is_not_linked(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await make_project(session_factory, "Альфа")
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
        foreign = Project(user_id=stranger.id, name="Чужой")
        session.add(foreign)
        await session.commit()
        foreign_id = foreign.id
    harness = await offered(session_factory, "Юпитер")
    await harness.press(harness.button("proj:pick:"))
    [edit] = harness.edits()
    choice = next(d for d in edit_data(edit) if d.startswith("proj:set:"))
    forged = f"{choice.rsplit(':', 1)[0]}:{foreign_id}"

    await harness.press(forged)

    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == []
    assert harness.answers()[-1] == texts.BUTTON_NOT_FOUND


async def test_choice_after_create_does_not_link_twice(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    alpha = await make_project(session_factory, "Альфа")
    harness = await offered(session_factory, "Юпитер")
    await harness.press(harness.button("proj:pick:"))
    [edit] = harness.edits()
    [to_alpha] = [d for d in edit_data(edit) if d.endswith(f":{alpha}")]
    await harness.press(harness.button("proj:new:"))

    await harness.press(to_alpha)

    task = await only_task(session_factory)
    links = await project_links(session_factory, task.id)
    assert alpha not in links
    assert len(links) == 1


# --- bad buttons --------------------------------------------------------------------------------


async def test_malformed_project_button_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Юпитер")

    for data in ("proj:new:not-a-uuid", "proj:set:abc:1", "proj:boom:x", "proj:"):
        await harness.press(data)

    assert harness.answers() == [texts.BUTTON_BAD_DATA] * 4
    assert await all_projects(session_factory) == []
