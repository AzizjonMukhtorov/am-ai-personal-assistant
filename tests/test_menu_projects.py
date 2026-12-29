"""F-38d: the lists and the projects are buttons; the command menu keeps the other three."""

import pytest

from app.bot import texts
from tests.test_commands import Factory, Harness
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    all_tasks,
    calls_reply,
    create,
    make_project,
    migrated,
    session_factory,
)
from tests.test_whitelist import STRANGER_ID

PROJECTS = "📁 Проекты"
MOVED = ("today", "week", "overdue", "tasks", "projects")


@pytest.mark.parametrize("empty", [True, False])
async def test_projects_button_answers_like_the_command(
    session_factory: Factory,  # noqa: F811
    empty: bool,
) -> None:
    if not empty:
        await make_project(session_factory, "Рыбалка")
    harness = Harness(session_factory)

    await harness.say("/projects")
    await harness.say(PROJECTS)

    by_command, by_button = harness.sent()
    assert ("Рыбалка" in by_button.text) is not empty
    assert by_button.text == by_command.text
    assert by_button.parse_mode == by_command.parse_mode
    assert harness.ai.requests == []


async def test_help_points_to_the_buttons(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)

    await harness.say("/help")

    [message] = harness.sent()
    assert "кнопки внизу чата" in message.text
    assert "/settings" in message.text and "/help" in message.text
    assert not [name for name in MOVED if f"/{name}" in message.text]


@pytest.mark.parametrize("name", MOVED)
async def test_moved_command_still_works_when_typed(
    session_factory: Factory,  # noqa: F811
    name: str,
) -> None:
    harness = Harness(session_factory)

    await harness.say(f"/{name}")

    [message] = harness.sent()
    assert message.text != texts.UNKNOWN_COMMAND
    assert harness.ai.requests == []


@pytest.mark.parametrize("text", ["Проекты", "проекты", "📁 Проекты школы"])
async def test_similar_text_still_goes_to_the_model(
    session_factory: Factory,  # noqa: F811
    text: str,
) -> None:
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(create("Хлеб"))

    await harness.say(text)

    assert len(harness.ai.requests) == 1


async def test_forwarded_label_is_data(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)
    origin = {"type": "hidden_user", "sender_user_name": "Анвар", "date": 1_700_000_000}

    await harness.send(text=PROJECTS, forward_origin=origin)

    assert len(harness.ai.requests) == 1


async def test_stranger_gets_no_projects(session_factory: Factory) -> None:  # noqa: F811
    await make_project(session_factory, "Секрет")
    harness = Harness(session_factory)

    await harness.say(PROJECTS, sender=STRANGER_ID)

    assert [message.text for message in harness.sent()] == ["Бот закрыт."]
