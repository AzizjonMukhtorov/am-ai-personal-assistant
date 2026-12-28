"""Review of F-55: the directory of recipients.

- What the bot says about a recipient never costs the task, and neither does a failure
  of the directory itself.
- A match by anything but the whole name is a guess, even when it is the only one: F-56
  must ask before it drafts a message to that person.
- Forwards do not push the recipients the owner added out of what the model sees.
- The same hint is given once, blank characters are no name, and an empty argument of the
  model is one not given.
"""

import asyncio
import contextlib
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage, TelegramMethod
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import render_context
from app.ai.stt import Transcript
from app.bot.handlers import messages
from app.config import PROMPT_MAX_ITEMS
from app.db.models import RecipientKind, TaskSource
from app.services.context import build_ai_context
from app.services.errors import InvalidInput
from app.services.messages.service import add_forwarded_sender, add_recipient, find_recipients
from app.services.tools import AddRecipientArgs, parse_call
from app.services.users import get_or_create_user
from tests.test_recipients import (
    add,
    forwarding,
    found,
    hidden,
    notices,
    person,
    recipients,
    texts_of,
)
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
    uow_for,
)
from tests.test_voice import FakeSTT, VoiceHarness
from tests.test_whitelist import STRANGER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]

HEARD = "перезвони мне"


class BrokenTelegram(FakeTelegram):
    """Does not answer when a message with these words is sent."""

    def __init__(self, words: str) -> None:
        super().__init__()
        self.words = words
        self.failed = 0

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        if isinstance(method, SendMessage) and self.words in method.text:
            self.failed += 1
            raise TelegramNetworkError(method=method, message="no answer")
        return await super().make_request(bot, method, timeout)


def voice_harness(
    factory: Factory, transcript: Transcript | None = None, *, broken: str | None = None
) -> VoiceHarness:
    harness = VoiceHarness(
        factory,
        FakeAI(calls_reply(create("Перезвонить"))),
        FakeSTT(transcript or Transcript(ok=True, text=HEARD)),
    )
    if broken is not None:
        harness.telegram = BrokenTelegram(broken)
        harness.bot.session = harness.telegram
    return harness


# --- the task comes first -------------------------------------------------------------------------


async def test_forwarded_voice_tells_about_the_recipient_last(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = voice_harness(session_factory)

    await harness.voice(origin=person())

    heard, card, _question, notice = harness.sent()
    assert HEARD in heard.text
    assert card in harness.cards()
    assert [notice.text] == notices(harness)
    assert notice.parse_mode is None


@pytest.mark.parametrize("words", ["получател", HEARD], ids=["notice", "heard"])
async def test_unsent_message_does_not_cost_the_task_of_a_voice(
    session_factory: Factory,  # noqa: F811
    words: str,
) -> None:
    harness = voice_harness(session_factory, broken=words)

    with contextlib.suppress(TelegramNetworkError):  # what matters is what is stored
        await harness.voice(origin=person())

    assert isinstance(harness.telegram, BrokenTelegram)
    assert harness.telegram.failed == 1
    [task] = await all_tasks(session_factory)
    assert task.source == TaskSource.FORWARDED
    assert len(harness.cards()) == 1


async def test_own_voice_makes_the_task_when_the_transcript_is_not_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = voice_harness(session_factory, broken=HEARD)

    await harness.voice()

    assert len(await all_tasks(session_factory)) == 1
    assert len(harness.cards()) == 1


async def test_recipient_is_told_after_a_failed_transcript(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = voice_harness(session_factory, Transcript(ok=False, error="Речь не разобрать."))

    await harness.voice(origin=person())

    answer, notice = texts_of(harness)
    assert answer == "Речь не разобрать."
    assert [notice] == notices(harness)
    assert len(await recipients(session_factory)) == 1


@pytest.mark.parametrize(
    "error",
    [OperationalError("INSERT", {}, Exception("down")), ConnectionRefusedError(), TimeoutError()],
    ids=["database", "network", "timeout"],
)
@pytest.mark.parametrize("voice", [False, True], ids=["text", "voice"])
async def test_failure_of_the_directory_does_not_cost_the_task(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    voice: bool,
) -> None:
    async def failing(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(messages, "add_forwarded_sender", failing)

    if voice:
        harness: Harness = (spoken := voice_harness(session_factory))
        await spoken.voice(origin=person())
    else:
        harness = (written := forwarding(session_factory))
        await written.forward("Пришли смету", person())

    assert len(await all_tasks(session_factory)) == 1
    assert len(harness.cards()) == 1
    assert notices(harness) == []
    assert await recipients(session_factory) == []


# --- exact matches and guesses --------------------------------------------------------------------


async def search(factory: Factory, query: str) -> tuple[list[str], bool, str | None]:
    """(names found, whether they are named exactly, who needs no question)."""
    async with uow_for(factory, await owner_id(factory)) as uow:
        matches = await find_recipients(uow, query)
        assert len(matches) == len(list(matches)) == len(matches.recipients)
        certain = matches.certain
        return [r.name for r in matches], matches.exact, certain.name if certain else None


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Азиза", "Азиз"),
        ("Карима", "Карим"),
        ("Аля", "Али"),
        ("Фарид", "Фариде"),
        ("Анвар", "Анвару"),
        ("Алишер Каримов", "Алишер"),
        ("Алишер Каримов", "Каримов"),
    ],
)
async def test_the_only_match_by_a_part_or_an_ending_is_a_guess(
    session_factory: Factory,  # noqa: F811
    name: str,
    query: str,
) -> None:
    await add(session_factory, name=name, username="someone")

    assert await search(session_factory, query) == ([name], False, None)


@pytest.mark.parametrize("query", ["Артём", "артем", "жених", "ЖЕНИХ", "@artem_k", "Artem_K"])
async def test_the_whole_name_alias_or_username_is_exact(
    session_factory: Factory,  # noqa: F811
    query: str,
) -> None:
    await add(session_factory, name="Артём", username="artem_k", aliases=["жених"])
    await add(session_factory, name="Артём Каримов")

    assert await search(session_factory, query) == (["Артём"], True, "Артём")


@pytest.mark.parametrize("query", ["Фаридун", "@nobody", "", "@"])
async def test_nobody_found_is_not_exact(session_factory: Factory, query: str) -> None:  # noqa: F811
    await add(session_factory, name="Анвар")

    assert await search(session_factory, query) == ([], False, None)
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        assert not await find_recipients(uow, query)


async def test_several_matches_are_never_certain(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер Каримов")
    await add(session_factory, name="Алишер Рахимов")

    assert await search(session_factory, "Алишеру") == (
        ["Алишер Каримов", "Алишер Рахимов"],
        False,
        None,
    )


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Каримов", "Каримовым"),
        ("Алишер Каримов", "Алишером Каримовым"),
        ("Каримовы", "Каримовым"),
        ("Соловьёв", "Соловьевым"),
        ("Бородин", "Бородиным"),
        ("Каримова", "Каримовой"),
        ("Толстой", "Толстому"),
        ("Толстой", "Толстого"),
        ("Толстой", "Толстым"),
        ("Толстая", "Толстой"),
        ("Толстая", "Толстую"),
        ("Достоевский", "Достоевскому"),
        ("Достоевский", "Достоевским"),
        ("Достоевская", "Достоевской"),
        ("Близкие", "близким"),
        ("Коллеги", "коллегам"),
        ("Коллеги", "коллегами"),
        ("Родители", "родителям"),
        ("Друзья", "друзьям"),
        ("Ребята", "ребятам"),
        ("Команда дизайнеры", "дизайнерам"),
    ],
)
async def test_cases_of_surnames_and_plurals(
    session_factory: Factory,  # noqa: F811
    name: str,
    query: str,
) -> None:
    await add(session_factory, name=name)

    assert await search(session_factory, query) == ([name], False, None)


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Кара", "Карим"),  # noqa: RUF001
        ("Рахмон", "Рахим"),
        ("Макс", "Максим"),
        ("Ада", "Адам"),
        ("Али", "Алам"),
        ("Гули", "Гулям"),
        ("Мария", "Мариям"),
        ("Мари", "Мариам"),
        ("Арсен", "Арсений"),
        ("Арсений", "Арсен"),
        ("Карим", "Каримов"),
        ("Каримов", "Карим"),
        ("Касымов", "Касым"),
        ("Вадик", "Вадим"),
        ("Рустам", "Руста"),
        ("Юра", "Юрий"),
        ("Салима", "Салам"),
    ],
)
async def test_similar_names_are_not_mixed_up(
    session_factory: Factory,  # noqa: F811
    name: str,
    query: str,
) -> None:
    await add(session_factory, name=name)

    assert await found(session_factory, query) == []


# --- what the model sees --------------------------------------------------------------------------


async def forward_many(factory: Factory, count: int) -> None:
    async with uow_for(factory, await owner_id(factory)) as uow:
        for n in range(count):
            await add_forwarded_sender(uow, name=f"Aaron {n:03}", username=f"aaron_{n:03}")
        await uow.commit()


async def shown_to_the_model(factory: Factory) -> list[str]:
    async with uow_for(factory, await owner_id(factory)) as uow:
        text = render_context(await build_ai_context(uow))
    return text.split("Получатели:\n")[1].split("\n\n")[0].splitlines()


async def test_forwards_do_not_push_out_the_recipients_of_the_owner(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Мадина", aliases=["жена"])
    await add(session_factory, name="Анвар", username="@anvar")
    await add(session_factory, name="Команда", kind=RecipientKind.GROUP)
    await forward_many(session_factory, PROMPT_MAX_ITEMS + 5)

    lines = await shown_to_the_model(session_factory)

    assert lines[:4] == [
        "- Анвар; @anvar",
        "- Команда; группа",
        "- Мадина (псевдонимы: жена)",
        "- Aaron 000; @aaron_000",
    ]
    assert len(lines) == PROMPT_MAX_ITEMS + 1  # and how many more there are


async def test_forwarded_person_completed_by_the_owner_goes_first(
    session_factory: Factory,  # noqa: F811
) -> None:
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        await add_forwarded_sender(uow, name="Яна", username="yana_k")
        await uow.commit()
    await forward_many(session_factory, PROMPT_MAX_ITEMS + 5)
    assert not any("Яна" in line for line in await shown_to_the_model(session_factory))

    await add(session_factory, name="Яна", aliases=["сестра"])

    lines = await shown_to_the_model(session_factory)
    assert lines[0] == "- Яна (псевдонимы: сестра); @yana_k"


# --- one hint, no blank names ---------------------------------------------------------------------


async def test_hint_about_a_taken_name_is_given_once(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="@alisher_old")
    harness = forwarding(session_factory)

    for n in range(5):
        await harness.forward(f"сообщение {n}", person("Алишер", "alisher_new"))
    await harness.forward("ещё", person("алишер", "Alisher_New"))

    assert len(notices(harness)) == 1
    assert len(await all_tasks(session_factory)) == 6


async def test_hint_is_given_once_for_messages_forwarded_together(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="@alisher_old")
    harness = forwarding(session_factory)

    await asyncio.gather(
        *(harness.forward(f"текст {n}", person("Алишер", "alisher_new")) for n in range(5))
    )

    assert len(notices(harness)) == 1


async def test_another_username_or_name_has_its_own_hint(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="@alisher_old")
    await add(session_factory, name="Анвар")
    harness = forwarding(session_factory)

    for origin in (
        person("Алишер", "alisher_new"),
        person("Алишер", "alisher_third"),
        person("Анвар", "alisher_new"),
        person("Алишер", "alisher_new"),
    ):
        await harness.forward("текст", origin)

    first, second, third = notices(harness)
    assert "«Алишер»" in first and "@alisher_new" in first
    assert "«Алишер»" in second and "@alisher_third" in second
    assert "«Анвар»" in third and "@alisher_new" in third


async def test_hints_of_another_user_do_not_count(session_factory: Factory) -> None:  # noqa: F811
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
    async with uow_for(session_factory, stranger.id) as uow:
        await add_recipient(uow, name="Алишер", username="@alisher_old")
        await add_forwarded_sender(uow, name="Алишер", username="alisher_new")
        await uow.commit()
    await add(session_factory, name="Алишер", username="@alisher_old")
    harness = forwarding(session_factory)

    await harness.forward("текст", person("Алишер", "alisher_new"))

    assert len(notices(harness)) == 1


BLANKS = [
    "\u3164",  # Hangul filler
    "\u2800",  # empty Braille pattern
    "\uffa0",
    "\u115f\u1160",
    "\ufe0f",  # variation selector: nothing to vary
    "\u034f\u0301",  # marks with no letter
    " \u3164 \u200b\u2800 ",
]


@pytest.mark.parametrize("blank", BLANKS)
async def test_blank_name_falls_back_to_the_username(
    session_factory: Factory,  # noqa: F811
    blank: str,
) -> None:
    harness = forwarding(session_factory)

    await harness.forward("текст", person(blank, "blank_user"))

    [recipient] = await recipients(session_factory)
    assert (recipient.name, recipient.username) == ("blank_user", "blank_user")


@pytest.mark.parametrize("blank", BLANKS)
async def test_blank_name_without_a_username_adds_nobody(
    session_factory: Factory,  # noqa: F811
    blank: str,
) -> None:
    harness = forwarding(session_factory)

    await harness.forward("один", person(blank, None))
    await harness.forward("два", hidden(blank))

    assert await recipients(session_factory) == []
    assert notices(harness) == []
    assert len(await all_tasks(session_factory)) == 2
    with pytest.raises(InvalidInput):
        await add(session_factory, name=blank, username="@blank_user")


@pytest.mark.parametrize("name", ["🌸", "李", "♥️", "é", "Анвар 2"])
async def test_visible_name_is_kept(session_factory: Factory, name: str) -> None:  # noqa: F811
    harness = forwarding(session_factory)

    await harness.forward("текст", person(name, "some_user"))

    [recipient] = await recipients(session_factory)
    assert recipient.name == name


async def test_blanks_around_a_name_are_dropped(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Анвар")
    harness = forwarding(session_factory)

    await harness.forward("текст", person("\u3164Анвар\u2800", None))  # noqa: RUF001

    assert [r.name for r in await recipients(session_factory)] == ["Анвар"]


# --- empty arguments of the model -----------------------------------------------------------------


@pytest.mark.parametrize(
    "empty",
    [
        {"username": ""},
        {"username": "  "},
        {"kind": ""},
        {"aliases": None},
        {"aliases": ""},
        {"aliases": [""]},
        {"aliases": [None, " "]},
        {"username": "", "kind": "", "aliases": None},
        {"username": None, "kind": None, "aliases": []},
    ],
)
async def test_empty_argument_is_one_not_given(
    session_factory: Factory,  # noqa: F811
    empty: dict[str, Any],
) -> None:
    harness = Harness(
        session_factory, FakeAI(calls_reply(call("add_recipient", name="Анвар", **empty)))
    )

    await harness.say("добавь Анвара")

    [recipient] = await recipients(session_factory)
    assert (recipient.name, recipient.username, recipient.aliases, recipient.kind) == (
        "Анвар",
        None,
        [],
        RecipientKind.PERSON,
    )
    [answer] = texts_of(harness)
    assert "Добавил в получатели: Анвар" in answer


def test_empty_aliases_are_left_out_of_the_given_ones() -> None:
    args = parse_call("add_recipient", {"name": "Мадина", "aliases": ["", "жена", None]}).args

    assert isinstance(args, AddRecipientArgs)
    assert args.aliases == ["жена"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": ""},
        {"name": None},
        {"username": "@anvar"},
        {"name": "Анвар", "kind": "channel"},
        {"name": "Анвар", "aliases": "жена"},
        {"name": "Анвар", "aliases": [1]},
        {"name": "Анвар", "phone": ""},
    ],
)
def test_wrong_arguments_are_still_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("add_recipient", arguments)
