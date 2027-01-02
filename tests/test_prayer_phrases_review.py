"""F-67, review: what the model says of the prayers by itself and what the bot makes of it.

The clock and the timetable are those of `test_prayer_phrases`: 30 December 2026, a Wednesday,
16:00, Asr 15:23 to 17:15, Maghrib 17:20.
"""
# ruff: noqa: RUF001 - Russian names of the prayers.

from typing import Any

import pytest

from app.ai.client import AIReply
from app.ai.prompts import SYSTEM_PROMPT
from app.bot import texts
from app.bot.handlers import prayer as prayer_handlers
from app.services.tools import TOOLS
from tests.test_clean_chat import Chat
from tests.test_prayer_command import Now, now
from tests.test_prayer_marks import ON_TIME, QAZA, days, factory, mark, migrated, session_factory
from tests.test_prayer_phrases import answered, left, marks_of, read, say
from tests.test_prayer_settings import FRIDAY, TODAY
from tests.test_prayer_table import Factory
from tests.test_text_message import calls_reply
from tests.test_voice import Transcript
from tests.test_voice import harness_for as voice_harness

__all__ = ["factory", "migrated", "now", "session_factory"]

PRAISE = "Отлично, так держать!"


# --- a reply without a call: what is made up --------------------------------------------------


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("время магриба?", "Магриб сегодня в 18:05"),
        ("скоро аср?", "Да, через 20 минут"),
        ("какое время асра", "Около шести вечера."),
        ("что там с асром", "Осталось примерно полчаса."),
        ("расписание намаза", "Фаджр 6.05, Зухр 12.30"),
        ("расскажи, во сколько аср", "Аср в 15:40."),
        ("что такое фаджр", "Утренний намаз, сегодня в 6:05."),
        ("а вечерний?", "Магриб в 17:45."),
        ("помолился?", "Пора, магриб через пять минут."),
        ("у нас в мечети иша во сколько", "В 19:30"),
        ("когда азан на фаджр", "В шесть утра"),
        ("сколько минут до магриба", "Осталось 17"),
    ],
)
async def test_a_time_made_up_by_the_model_is_not_shown(
    factory: Factory, now: Now, said: str, answer: str
) -> None:
    assert await answered(factory, said, answer) == (texts.PRAYER_NOT_UNDERSTOOD, 2)


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("долго ещё до асра", "Ещё долго."),
        ("аср уже начался?", "Да, уже начался."),
        ("до скольки можно читать аср", "До захода солнца."),
        ("успею на магриб?", "Да, успеете."),
        ("осталось ли время на зухр", "Да, ещё есть."),
        ("какой сейчас намаз?", "Сейчас время Зухра."),
        ("магриб сегодня рано?", "Да, довольно рано."),
    ],
)
async def test_a_question_of_the_time_is_not_answered_by_a_guess(
    factory: Factory, now: Now, said: str, answer: str
) -> None:
    assert await answered(factory, said, answer) == (texts.PRAYER_NOT_UNDERSTOOD, 2)


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("помолился аср", PRAISE),
        ("совершил аср", PRAISE),
        ("аср прочитан", PRAISE),
        ("аср ✅", PRAISE),
        ("зухр закрыт", PRAISE),
        ("был на джуме", PRAISE),
        ("прочитал аср, что дальше?", "Отлично! Отдыхайте."),
        ("не забыл прочитать аср", PRAISE),
        ("восполнил зухр", "Отлично, не забывайте."),
        ("аср прочитал", "Нет ничего лучше!"),
        ("прочитал аср", "Отлично! Чем ещё помочь?"),
        ("прочитал аср", "Отлично! Какие планы на сегодня?"),
        ("джамаат фаджра теперь в 5:30", "Хорошо!"),
        ("сдвинь джамаат на 10 минут позже", "Хорошо."),
    ],
)
async def test_praise_in_any_words_is_not_shown(
    factory: Factory, now: Now, said: str, answer: str
) -> None:
    assert await answered(factory, said, answer) == (texts.PRAYER_NOT_UNDERSTOOD, 2)
    assert await marks_of(factory) == {}


# --- a reply without a call: a talk -----------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("когда появился намаз", "Намаз был предписан в 621 году."),
        ("прочитал намаз", "Какой из 5 намазов?"),
        ("прочитал намаз", "Уточните, пожалуйста, какой именно: Фаджр, Зухр или Аср?"),
        ("прочитал аср", "За какой день отметить аср?"),
        ("что такое джамаат намаза", "Это коллективная молитва, она ценнее в 27 раз."),
        ("что делать, когда пропустил намаз", "Его нужно восполнить как можно скорее."),
        ("прочитал книгу о намазе", "Отлично! Чем помочь с задачами?"),
        ("почему аср важен", "Он упомянут отдельно."),
        ("сколько ракаатов в асре", "В асре 4 ракаата."),
        ("сколько длится намаз", "Обычно он длится 5–10 минут."),
        ("где в Коране про намаз", "Например, сура 17:78."),
        ("что подготовить к джуме", "За 30 минут до намаза примите гусль."),
        ("проспал фаджр", "Не расстраивайтесь, его можно восполнить."),
        ("купил коврик для намаза", "Поздравляю!"),
        ("спасибо за помощь с асром", "Пожалуйста!"),
        ("можно ли объединять зухр и аср", "В пути некоторые школы это допускают."),
        ("встреча после асра", "В какой день встреча?"),
        ("иду на джуму", "Хорошей пятницы!"),
    ],
)
async def test_a_talk_of_a_prayer_is_shown(
    factory: Factory, now: Now, said: str, answer: str
) -> None:
    assert await answered(factory, said, answer) == (answer, 1)


async def test_a_question_may_repeat_the_time_the_owner_named(factory: Factory, now: Now) -> None:
    answer = "Встреча в 15:00 — с кем?"

    assert (await answered(factory, "встреча в 15:00 после асра", answer))[0] == answer


# --- the status of a mark ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("clock", "said", "status", "stored"),
    [
        ("20:00", "прочитал аср", "on_time", QAZA),
        ("16:00", "прочитал аср", "qaza", ON_TIME),
        ("20:00", "прочитал аср не вовремя", "on_time", QAZA),
        ("20:00", "прочитал аср вовремя", "on_time", ON_TIME),
        ("20:00", "аср во время прочитал", "on_time", ON_TIME),  # as speech is recognized
        ("16:00", "аср каза", "qaza", QAZA),
        ("16:00", "восполнил аср", "qaza", QAZA),
    ],
)
async def test_the_status_is_taken_only_from_the_words_of_the_owner(
    factory: Factory, now: Now, clock: str, said: str, status: str, stored: str
) -> None:
    now.set(clock)

    await say(factory, said, read("asr", status=status))

    assert await marks_of(factory) == {(TODAY, "asr"): stored}


async def test_a_status_of_the_model_does_not_change_a_mark(factory: Factory, now: Now) -> None:
    await say(factory, "прочитал аср", read("asr"))

    await say(factory, "прочитал аср", read("asr", status="qaza"))

    assert await marks_of(factory) == {(TODAY, "asr"): ON_TIME}


@pytest.mark.parametrize(
    ("heard", "stored"), [("Прочитал аср", QAZA), ("Прочитал аср вовремя", ON_TIME)]
)
async def test_the_status_by_voice(factory: Factory, now: Now, heard: str, stored: str) -> None:
    now.set("20:00")
    call = read("asr", status="on_time")

    await voice_harness(factory, call, heard=Transcript(ok=True, text=heard)).voice()

    assert await marks_of(factory) == {(TODAY, "asr"): stored}


# --- Juma on another day ----------------------------------------------------------------------


async def test_juma_on_another_day_is_explained(factory: Factory, now: Now) -> None:
    message = await say(factory, "прочитал джуму", read("juma"))

    assert "только в пятницу" in message.text and "в прошлую пятницу" in message.text
    assert "неверные данные" not in message.text
    assert await marks_of(factory) == {}


async def test_juma_of_the_last_friday_is_marked(factory: Factory, now: Now) -> None:
    last = FRIDAY - days(7)

    call = read("juma", day=last.isoformat())
    message = await say(factory, "прочитал джуму в прошлую пятницу", call)

    assert "Джума" in message.text
    assert await marks_of(factory) == {(last, "zuhr"): QAZA}


# --- a mark is not taken back by a phrase -----------------------------------------------------


async def test_a_mark_is_not_taken_back_by_a_phrase(factory: Factory, now: Now) -> None:
    await mark(factory, "asr", now.moment)
    advice = "Снять отметку можно кнопкой: откройте /namaz и нажмите «Отменить»."

    assert await answered(factory, "не прочитал аср", advice) == (advice, 1)

    assert await marks_of(factory) == {(TODAY, "asr"): ON_TIME}
    # The model is told so, and has no tool for it.
    assert "«Не прочитал аср» ничего не отмечает" in SYSTEM_PROMPT
    assert "скажи открыть /namaz и нажать «Отменить»" in SYSTEM_PROMPT
    assert [name for name in TOOLS if "prayer" in name] == ["mark_prayer", "time_to_prayer"]


# --- the clean chat ---------------------------------------------------------------------------


async def test_the_answers_take_the_place_of_each_other(factory: Factory, now: Now) -> None:
    chat = Chat(factory)
    [fallback] = [r for r in chat.dispatcher.sub_routers if r.name == "fallback"]
    chat.dispatcher.sub_routers.remove(fallback)
    chat.dispatcher.include_router(prayer_handlers.create_router())
    ai: Any = chat.ai

    ai.reply = calls_reply(left("maghrib"))
    await chat.write("сколько до магриба")
    [text] = chat.seen()
    assert "До Магриба 80 минут" in text

    ai.reply = calls_reply(read("asr"))
    await chat.write("прочитал аср")
    [text] = chat.seen()
    assert "Аср, 1 из 5" in text

    await chat.press("namaz:u:")
    [text] = chat.seen()
    assert "0 из 5" in text
    assert await marks_of(factory) == {}


async def test_what_was_not_understood_stays_beside_the_answer(factory: Factory, now: Now) -> None:
    chat = Chat(factory)
    ai: Any = chat.ai
    ai.reply = AIReply(ok=True, provider="groq", text=PRAISE)

    await chat.write("прочитал аср")
    assert chat.seen() == ["прочитал аср", texts.PRAYER_NOT_UNDERSTOOD]

    ai.reply = calls_reply(read("asr"))
    await chat.write("прочитал аср")
    [text] = chat.seen()
    assert "Аср, 1 из 5" in text
