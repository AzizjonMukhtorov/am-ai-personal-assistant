"""F-38a: commands, the Telegram command menu, and an answer to everything else.

List commands read the database directly: the model is not asked, so they work when it is
unavailable. The shown list is remembered in the dialog, so «закрой #5» works after it.
"""

from datetime import datetime, timedelta
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SetMyCommands
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.bot.commands import COMMANDS, set_command_menu
from app.bot.handlers import commands
from app.config import TASK_LIST_LIMIT
from app.db.models import DialogMessage, Project, ProjectStatus, TaskStatus
from app.main import build, close
from tests.test_main import settings
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    FakeAI,
    all_tasks,
    callback_data,
    calls_reply,
    create,
    make_project,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_text_message import Harness as MessageHarness
from tests.test_whitelist import OWNER_ID, STRANGER_ID

Factory = async_sessionmaker[AsyncSession]


class Harness(MessageHarness):
    """The bot with all routers, in the order `build` includes them."""

    def __init__(self, factory: Factory) -> None:
        super().__init__(factory, FakeAI(AIReply(ok=False, error="модель недоступна")))
        for router in list(self.dispatcher.sub_routers):
            if router.name == "messages":
                self.dispatcher.sub_routers.remove(router)
                router._parent_router = None
                self.dispatcher.include_router(commands.create_router())
                self.dispatcher.include_router(router)
        self.dispatcher.include_router(commands.create_fallback_router())

    async def send(self, **content: Any) -> None:
        """A message with any content, e.g. a sticker."""
        self._update_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._update_id,
                "message": {
                    "message_id": self._update_id,
                    "date": 1_700_000_000,
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    **content,
                },
            },
        )


async def ask(factory: Factory, command: str) -> str:
    """The bot's only answer to the command; the model must not be asked."""
    harness = Harness(factory)
    await harness.say(command)
    assert harness.ai.requests == []
    [message] = harness.sent()
    return message.text


def day(offset: int) -> str:
    return (datetime.now(DUSHANBE).date() + timedelta(days=offset)).isoformat()


# --- help -------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["/start", "/help", "/START", "/help что-то"])
async def test_help_shows_examples_and_every_command(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    text = await ask(session_factory, command)

    for name in COMMANDS:
        assert name == "start" or f"/{name}" in text
    assert "купить хлеб" in text


def test_menu_lists_the_commands() -> None:
    assert set(COMMANDS) == {
        "start",
        "help",
        "today",
        "week",
        "overdue",
        "tasks",
        "projects",
        "settings",
    }
    assert all(0 < len(description) <= 256 for description in COMMANDS.values())


# --- task lists -------------------------------------------------------------------------------


async def test_each_command_shows_its_tasks(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Вчерашняя", due=day(-1))
    await add(session_factory, "Сегодняшняя", due=day(0))
    await add(session_factory, "Начатая", due=day(0), status=TaskStatus.IN_PROGRESS)
    await add(session_factory, "Через шесть", due=day(6))
    await add(session_factory, "Через семь", due=day(7))
    await add(session_factory, "Бессрочная")
    await add(session_factory, "Закрытая", due=day(0), status=TaskStatus.DONE)
    await add(session_factory, "Отменённая", due=day(0), status=TaskStatus.CANCELLED)
    await add(session_factory, "Архивная", due=day(0), archived=True)
    await add(session_factory, "Чужая", due=day(0), user_id=await stranger_id(session_factory))
    titles = [task.title for task in await all_tasks(session_factory)]

    async def shown(command: str) -> set[str]:
        text = await ask(session_factory, command)
        return {title for title in titles if title in text}

    today = {"Сегодняшняя", "Начатая"}
    assert await shown("/today") == today
    assert await shown("/week") == today | {"Через шесть"}
    assert await shown("/overdue") == {"Вчерашняя"}
    assert await shown("/tasks") == today | {
        "Вчерашняя",
        "Через шесть",
        "Через семь",
        "Бессрочная",
    }


async def test_list_has_a_title_and_buttons(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт <важно>", due=day(0))
    harness = Harness(session_factory)

    await harness.say("/today")

    [message] = harness.sent()
    assert message.text.startswith("<b>Сегодня</b>")
    assert message.parse_mode == "HTML"
    assert "1. <b>Отчёт &lt;важно&gt;</b>" in message.text
    assert callback_data(message) == [f"done:{task_id}", f"move:{task_id}:tomorrow"]


async def test_longest_titled_list_fits_telegram(session_factory: Factory) -> None:  # noqa: F811
    for number in range(TASK_LIST_LIMIT + 1):
        await add(session_factory, f"{number} " + "я" * 200, status=TaskStatus.IN_PROGRESS)

    assert len(await ask(session_factory, "/tasks")) <= 4096


@pytest.mark.parametrize("command", ["/today", "/week", "/overdue", "/tasks"])
async def test_empty_list_is_said_plainly(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    text = await ask(session_factory, command)

    assert "нет" in text.lower()
    assert "Нашлось" not in text


async def test_shown_list_is_remembered(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=day(0))

    await ask(session_factory, "/today")

    async with session_factory() as session:
        [saved] = await session.scalars(select(DialogMessage))
    assert saved.role == "tool"
    assert f"#{task_id} «Отчёт»" in saved.content


# --- projects ---------------------------------------------------------------------------------


async def test_projects_are_listed(session_factory: Factory) -> None:  # noqa: F811
    await make_project(session_factory, "Школа", aliases=["школьный"], category="Teaching")
    await make_project(session_factory, "R&D")
    archived = await make_project(session_factory, "Старый")
    async with session_factory() as session:
        await session.execute(
            update(Project).where(Project.id == archived).values(status=ProjectStatus.ARCHIVED)
        )
        session.add(Project(user_id=await stranger_id(session_factory), name="Чужой"))
        await session.commit()

    text = await ask(session_factory, "/projects")

    assert text.index("R&amp;D") < text.index("Школа")
    assert "школьный" in text and "Teaching" in text
    assert "Старый" not in text and "Чужой" not in text


async def test_many_projects_fit_one_message(session_factory: Factory) -> None:  # noqa: F811
    for number in range(60):
        await make_project(session_factory, f"{number:02} " + "я" * 90, aliases=["ю" * 90] * 10)

    text = await ask(session_factory, "/projects")

    assert len(text) <= 4096
    assert "и ещё" in text


async def test_no_projects_says_how_to_create_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    assert "создай проект" in await ask(session_factory, "/projects")


# --- nothing is left without an answer --------------------------------------------------------


@pytest.mark.parametrize("command", ["/whatever", "/", "/сегодня"])
async def test_unknown_command_is_answered(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    assert "/help" in await ask(session_factory, command)


STICKER = {
    "file_id": "f",
    "file_unique_id": "u",
    "type": "regular",
    "width": 1,
    "height": 1,
    "is_animated": False,
    "is_video": False,
}
PHOTO = [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]


@pytest.mark.parametrize(
    "content",
    [
        {"sticker": STICKER},
        {"photo": PHOTO},
        {"photo": PHOTO, "caption": "купить это"},
        {"document": {"file_id": "f", "file_unique_id": "u"}},
        {"location": {"latitude": 38.5, "longitude": 68.7}},
    ],
)
async def test_unsupported_message_is_answered(
    session_factory: Factory,  # noqa: F811
    content: dict[str, Any],
) -> None:
    harness = Harness(session_factory)

    await harness.send(**content)

    [message] = harness.sent()
    assert "текст" in message.text and "голос" in message.text
    assert harness.ai.requests == []
    assert await all_tasks(session_factory) == []


async def test_service_message_gets_no_answer(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)

    await harness.send(message_auto_delete_timer_changed={"message_auto_delete_time": 86400})

    assert harness.sent() == []


async def test_plain_text_still_goes_to_the_model(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(create("Хлеб"))

    await harness.say("купить хлеб")

    assert len(harness.ai.requests) == 1
    assert [task.title for task in await all_tasks(session_factory)] == ["Хлеб"]


async def test_forwarded_command_is_data(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)
    origin = {"type": "hidden_user", "sender_user_name": "Анвар", "date": 1_700_000_000}

    await harness.send(text="/today", forward_origin=origin)

    assert len(harness.ai.requests) == 1


async def test_stranger_gets_no_list(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Секрет", due=day(0))
    harness = Harness(session_factory)

    await harness.say("/today", sender=STRANGER_ID)

    assert [message.text for message in harness.sent()] == ["Бот закрыт."]


# --- assembly ---------------------------------------------------------------------------------


async def test_build_includes_the_command_routers_around_messages() -> None:
    components = build(settings())
    try:
        names = [router.name for router in components.dispatcher.sub_routers]
    finally:
        await close(components)

    assert names == ["callbacks", "commands", "messages", "fallback"]


async def test_menu_is_registered_in_telegram(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)

    await set_command_menu(harness.bot)

    [request] = [r for r in harness.telegram.requests if isinstance(r, SetMyCommands)]
    assert {c.command: c.description for c in request.commands} == COMMANDS


async def test_telegram_error_does_not_stop_the_start() -> None:
    class BrokenBot:
        async def set_my_commands(self, *_args: Any, **_kwargs: Any) -> bool:
            raise TelegramNetworkError(method=SetMyCommands(commands=[]), message="no network")

    await set_command_menu(BrokenBot())  # type: ignore[arg-type]
