"""F-31: a message that is not about tasks gets a short text answer, nothing is created.

The model replies without tool calls; the bot sends its text as plain text (no
HTML parsing, no buttons), shortened to Telegram's limit. An empty reply falls
back to `texts.NOTHING_TO_DO`. The system prompt asks for a short answer that
the bot only helps with tasks.
"""

from aiogram.methods import SendMessage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import build_messages
from app.bot import texts
from app.db.models import ActionLog, NotionOutbox, PendingAction, Project, Task
from tests.test_ai_context import sample_context
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    migrated,
    owner_id,
    session_factory,
)

# Telegram's limit for a message text.
TELEGRAM_TEXT_MAX = 4096


def text_reply(text: str | None) -> FakeAI:
    return FakeAI(AIReply(ok=True, provider="groq", text=text))


async def count(factory: async_sessionmaker[AsyncSession], model: type) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def chat(
    factory: async_sessionmaker[AsyncSession], ai: FakeAI, text: str
) -> list[SendMessage]:
    await owner_id(factory)
    harness = Harness(factory, ai)
    await harness.say(text)
    return harness.sent()


async def test_text_reply_is_sent_and_nothing_is_created(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    reply = "Я помогаю только с задачами. Например: «купить хлеб завтра»."  # noqa: RUF001

    [sent] = await chat(session_factory, text_reply(reply), "как дела?")

    assert sent.text == reply
    assert sent.reply_markup is None
    for model in (Task, Project, PendingAction, ActionLog, NotionOutbox):
        assert await count(session_factory, model) == 0, model.__name__


async def test_text_reply_is_sent_as_plain_text(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    reply = "Используйте <b>теги</b> & символы < > как есть"

    [sent] = await chat(session_factory, text_reply(reply), "покажи html")

    assert sent.text == reply
    assert sent.parse_mode is None


async def test_empty_reply_falls_back_to_nothing_to_do(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    for empty in (None, "", "   \n "):
        [sent] = await chat(session_factory, text_reply(empty), "эээ")

        assert sent.text == texts.NOTHING_TO_DO
        assert await count(session_factory, Task) == 0


async def test_long_reply_is_shortened_to_telegram_limit(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    reply = "слово " * 2000

    [sent] = await chat(session_factory, text_reply(reply), "расскажи сказку")

    assert len(sent.text) <= TELEGRAM_TEXT_MAX
    assert sent.text.startswith("слово слово")


def test_prompt_asks_for_a_short_answer_about_tasks_only() -> None:
    system = build_messages(sample_context(), "как дела?")[0]["content"]

    assert "только с задачами" in system  # noqa: RUF001
