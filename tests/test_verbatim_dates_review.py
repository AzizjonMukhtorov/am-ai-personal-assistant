"""Review of F-58: times and «без изменений» in a «дословно» command, promises to cancel.

The sweep is the one of test_verbatim_review.py with more commands: all of the owner's text
or a question, never a part of it.
"""
# ruff: noqa: RUF001 - Russian messages of the owner.

import pytest

from app.ai.prompts import claims_action
from app.services.messages.verbatim import Words, owners_words
from tests.test_verbatim_review import TEXTS, ask, versions

TIMES = [
    "31 декабря",
    "31 декабря в 9",
    "1 января 2027 года",
    "31.12",
    "31.12.2026 в 9.30",
    "в обед",
    "после обеда",
    "в пятницу после обеда",
    "через неделю",
    "через 3 дня",
    "через месяц",
    "на следующей неделе",
]
CLEAR = [
    *(f"напиши Анвару {time} дословно: {{}}" for time in TIMES),
    *(f"напиши Анвару {time} дословно «{{}}»" for time in TIMES),
    *(f"напиши Анвару дословно «{{}}» {time}" for time in TIMES),
    "31 декабря напиши Анвару дословно: {}",
    "напиши Анвару 15 числа дословно: {}",
    "напиши Анвару в конце недели дословно: {}",
    "напиши Анвару дословно (без изменений): {}",
    "напиши Анвару (дословно, без изменений): {}",
    "напиши дословно (без правок) Анвару: {}",
    "напиши Анвару дословно (без изменений) «{}»",
    "напиши Анвару «{}», дословно (без изменений)",
]
# Where the text starts is not clear: all of it, if the model says so too, or a question.
UNCLEAR = [
    *(f"напиши Анвару дословно {time} {{}}" for time in TIMES),
    *(f"напиши Анвару дословно {time}: {{}}" for time in TIMES),
    "сообщи Анвару дословно, что {}",
    "напиши Анвару дословно следующее {}",
    "напиши Анвару дословно следующее\n{}",
    "напиши Анвару дословно без изменений: {}",
    "напиши Анвару дословно, без изменений: {}",
]
MORE_TEXTS = [
    "31 декабря встреча",
    "31.12: сбор в 9.30",
    "через неделю: отчёт",
    "после обеда буду",
    "неделя прошла, день тоже",
    "(без изменений) график тот же",
    "без изменений: график тот же",
    "следующее занятие в 5",
    "что ты купил?",
]


@pytest.mark.parametrize("command", CLEAR + UNCLEAR)
def test_all_of_the_text_or_a_question(command: str) -> None:
    for text in TEXTS + MORE_TEXTS:
        said = command.format(text)
        whole = {text}
        if command in UNCLEAR:
            whole = {said.split("дословно", 1)[1].lstrip(":, ")}
        for proposed in versions(text):
            for flag in (True, False):
                got = ask(said, proposed, flag=flag)
                assert got is None or got in whole, (said, proposed, flag, got)


@pytest.mark.parametrize("command", CLEAR)
def test_a_clear_command_needs_nothing_of_the_model(command: str) -> None:
    for text in TEXTS + MORE_TEXTS:
        if text.startswith("«") and "«" not in command:
            continue  # may be a quotation with something after it
        for flag in (True, False):
            assert ask(command.format(text), "Я опоздаю", flag=flag) == text, (command, text)


@pytest.mark.parametrize(
    ("said", "part"),
    [
        ("сообщи Анвару дословно, что преду в 5", "Преду в 5"),
        ("напиши Анвару дословно следующее занятие в 5", "Занятие в 5"),
        ("напиши Анвару дословно через неделю приду", "Приду"),
    ],
)
def test_a_word_that_may_be_the_text_is_not_dropped(said: str, part: str) -> None:
    assert ask(said, part, flag=True) is None
    whole = said.split("дословно", 1)[1].lstrip(", ")
    assert ask(said, whole.capitalize(), flag=True) == whole


def test_a_name_like_a_month_is_a_name() -> None:
    said = "напиши Майе 5 мая дословно: превет"

    assert owners_words(said, "Привет", names=["Майя"]) == Words("превет")


# --- promises to cancel ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "claim",
    [
        "Отправка будет отменена, кнопку нажимать не нужно.",
        "Кнопку нажать не нужно, отправка будет отменена.",
        "Не нажимайте кнопку — отправка будет отменена.",
        "Отправка будет отменена, даже если не нажать кнопку.",
        "Отправка будет отменена без нажатия на кнопку.",
        "Отправка будет отменена, кнопка исчезнет.",
    ],
)
def test_a_promise_to_cancel_that_names_the_button_is_a_claim(claim: str) -> None:
    assert claims_action(claim)


@pytest.mark.parametrize(
    "advice",
    [
        "Если не хотите отправлять, нажмите кнопку, и отправка будет отменена.",
        "Когда вы нажмёте кнопку, отправка будет отменена.",
        "После нажатия кнопки отправка будет отменена.",
        "Отправка будет отменена, если нажать кнопку под сообщением.",
    ],
)
def test_advice_to_press_the_button_is_no_claim(advice: str) -> None:
    assert not claims_action(advice)
