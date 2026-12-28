"""Review of F-57: «дословно» gives all of the owner's text or a question, never a part of it.

The first test goes through commands, texts and versions of the model; the others are the
phrases of the review.
"""
# ruff: noqa: RUF001 - Russian messages of the owner.

from collections.abc import Iterator

import pytest

from app.services.errors import NotVerbatim
from app.services.messages.verbatim import Words, owners_words

NAMES = ["Анвар", "Анвар Каримов", "anvar"]

# With a colon and no quotation the text is all to the end, whatever the model gives.
COLON = [
    "напиши Анвару дословно: {}",
    "Напиши Анвару (дословно): {}",
    "дословно напиши Анвару: {}",
    "напиши дословно Анвару: {}",
    "напиши дословно Анвару Каримову: {}",
    "передай ему слово в слово: {}",
    "завтра в 9 напиши Анвару дословно: {}",
    "напиши Анвару завтра в 9:30 дословно:\n{}",
    "напиши Анвару дословно следующее: {}",
    "напиши Анвару дословно вот это: {}",
    "дословно напиши Анвару следующее сообщение: {}",
    "напиши Анвару дословно, пожалуйста: {}",
    "купи хлеб. Напиши Анвару дословно: {}",
]
QUOTED = [
    "напиши Анвару дословно «{}»",
    "напиши Анвару дословно: «{}»",
    "дословно напиши Анвару: «{}».",
    "напиши Анвару дословно вот это: «{}»",
    "напиши дословно «{}» Анвару",
    "напиши дословно «{}» Анвару завтра в 9",
    "напиши Анвару «{}» дословно",
    "напиши Анвару: «{}», дословно",
    "напиши Анвару дословно «{}» завтра в 9",
    "напиши Анвару дословно «{}» в 9",
    "напиши Анвару дословно: «{}», завтра",
    "напиши Анвару дословно «{}» в понедельник в 9:30 утра, пожалуйста",
    "напиши Анвару дословно «{}» через 10 минут",
    "напиши Анвару дословно «{}» 5 января в 18:00",
]
# The words after the command may be a part of it or of the text.
BARE = [
    "напиши Анвару дословно {}",
    "напиши Анвару дословно, {}",
    "напиши Анвару дословно\n{}",
    "напиши Анвару дословно. {}",
    "дословно напиши Анвару {}",
    "дословно напиши ему {}",
    "напиши дословно Анвару {}",
    "передай Анвару слово в слово {}",
    "напиши Анвару: {}, дословно",
]
# The command goes on after the text or has words that may start it.
UNCLEAR = [
    "напиши Анвару дословно завтра в 9 {}",
    "напиши Анвару дословно завтра в 9: {}",
    "напиши Анвару {} дословно",
    "передай Анвару: скажи ему дословно: {}",
    "передай Анвару скажи ему дословно: {}",
    "напиши Анвару скажи им: {}, дословно",
    "напиши Анвару дословно «{}» отправь мне до обеда",
    "напиши Анвару дословно: «{}» готов",
    "напиши Анвару дословно «{}» к 5",
    "напиши Анвару дословно «{}» завтра «праздник»",
]
TEXTS = [
    "превет",
    "превет, буду в 5 :) ёлки",
    "встреча в 5",
    "завтра в 9 встреча",
    "Скажи им: встреча в 5",
    "скажи ему: приходи",
    "напиши мне: где ты",
    "Анвар: я тут",
    "Анвар, скажи ему: я тут",
    "Каримов: я тут",
    "им: нужен отчёт",
    "в 5: у входа",
    "адрес: Рудаки 5: вход слева",
    "это: кабинет 3",
    "переведи дословно: договор и акт",
    "ответь дословно «да»",
    "«Отчёт» отправь мне до обеда",
    "«Отчёт», отправь мне до обеда",
    "«Отчёт» к 5",
    "«Да» и «нет»",
    "он сказал «да» и ушёл",
    "-5 градусов",
    "- хлеб\n- молоко",
    "привет. Пришли завтра в 9",
    "первая\n\n  вторая: да",
    "Алишер: я тут",
    ":) привет",
    "готово?",
]


def versions(text: str) -> Iterator[str]:
    """What the model may give: the text, it corrected, any part of it, something else."""
    yield text
    yield text[0].upper() + text[1:] + "."
    yield text.replace("превет", "Привет").replace("ё", "е").replace(":)", "")
    yield text.translate(str.maketrans("", "", "«»"))
    yield "Я опоздаю"
    yield ""
    words = text.split(" ")
    for start in range(len(words)):
        for end in range(start + 1, len(words) + 1):
            part = " ".join(words[start:end])
            yield part
            yield part.strip("«»:,.- ").capitalize()


def ask(said: str, proposed: str, *, flag: bool) -> str | None:
    """The text called verbatim; None if there is a question or the model's text instead."""
    try:
        return owners_words(said, proposed, names=NAMES, asked=flag).text
    except NotVerbatim:
        return None


@pytest.mark.parametrize("command", COLON + QUOTED + BARE + UNCLEAR)
def test_all_of_the_text_or_a_question(command: str) -> None:
    for text in TEXTS:
        # A quotation right after a command cannot be told from the marks of the text itself.
        said = command.format(text)
        whole = {text}
        if command in UNCLEAR and command.startswith("напиши Анвару дословно"):
            whole = {said.split("дословно", 1)[1].lstrip(": ")}
        for proposed in versions(text):
            for flag in (True, False):
                got = ask(said, proposed, flag=flag)
                assert got is None or got in whole, (said, proposed, flag, got)


@pytest.mark.parametrize("command", COLON + QUOTED)
def test_a_clear_command_is_never_asked_about(command: str) -> None:
    for text in TEXTS:
        if text.startswith("«") and command in COLON:
            continue  # may be a quotation with something after it
        for proposed in ("Я опоздаю", text):
            for flag in (True, False):
                assert ask(command.format(text), proposed, flag=flag) == text, (command, text)


@pytest.mark.parametrize("command", BARE)
@pytest.mark.parametrize("text", ["превет, буду в 5", "завтра в 9 встреча", "адрес: Рудаки 5"])
def test_a_text_the_model_gives_whole_is_taken(command: str, text: str) -> None:
    assert ask(command.format(text), text.capitalize() + ".", flag=True) == text


# --- several drafts and other calls -------------------------------------------------------------


TWO_QUOTED = [
    "напиши Анвару дословно «{}», а Алишеру дословно «пока»",
    "напиши Алишеру дословно «пока», а Анвару дословно «{}»",
    "дословно напиши Анвару «{}», Алишеру «пока»",
    "дословно напиши Алишеру «пока», Анвару «{}»",
    "напиши дословно: Анвару «{}», Алишеру «пока»",
    "напиши дословно Анвару: «{}»; Алишеру: «пока», завтра в 9",
]
TWO = [
    *TWO_QUOTED,
    "напиши Анвару и Алишеру дословно: {}",
    "напиши Алишеру, что опоздаю, и напиши Анвару дословно: {}",
]
# With no quotes the end of the text is not seen: always a question.
TWO_OPEN = [
    "напиши Анвару дословно: {}, а Алишеру напиши, что опоздаю",
    "напиши Анвару дословно {} и Алишеру дословно «пока»",
]


@pytest.mark.parametrize("command", TWO + TWO_OPEN)
def test_two_drafts_get_all_of_their_texts_or_a_question(command: str) -> None:
    for text in TEXTS:
        said = command.format(text)
        for proposed in versions(text):
            for flag in (True, False):
                try:
                    got = owners_words(
                        said, proposed, names=NAMES, others=["Алишер"], asked=flag
                    ).text
                except NotVerbatim:
                    continue
                assert got == text and command in TWO, (said, proposed, flag, got)


@pytest.mark.parametrize("command", TWO_QUOTED)
@pytest.mark.parametrize("flag", [True, False])
def test_quoted_texts_of_two_drafts_need_nothing_of_the_model(command: str, flag: bool) -> None:
    said = command.format("двва")

    first = owners_words(said, "Два", names=NAMES, others=["Алишер"], asked=flag)
    second = owners_words(said, "Привет", names=["Алишер"], others=["Анвар"], asked=flag)

    assert (first, second) == (Words("двва"), Words("пока"))


def test_a_draft_that_may_be_meant_by_the_word_says_so() -> None:
    said = "дословно напиши Анвару «раз», Алишеру двва"

    words = owners_words(said, "Два", names=["Алишер"], others=["Анвар"])

    assert words == Words(None, unsure=True)


@pytest.mark.parametrize(
    ("after", "clear"),
    [
        (", и запиши задачу купить хлеб", True),
        (" завтра в 9, и запиши задачу купить хлеб", True),
        (" отправь мне до обеда, и запиши задачу купить хлеб", False),
        (", отправь мне до обеда, и запиши задачу купить хлеб", False),
    ],
)
def test_a_quotation_among_other_calls(after: str, clear: bool) -> None:
    said = f"напиши Анвару дословно: «Отчёт»{after}"

    if clear:
        assert owners_words(said, "Да", names=NAMES, only_drafts=False) == Words("Отчёт")
        return
    with pytest.raises(NotVerbatim):
        owners_words(said, "Отчёт", names=NAMES, only_drafts=False)


# --- phrases ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "part", "whole"),
    [
        (
            "напиши Анвару дословно\nСкажи им: встреча в 5",
            "встреча в 5",
            "Скажи им: встреча в 5",
        ),
        ("дословно напиши Анвару скажи ему: приходи", "приходи", "скажи ему: приходи"),
        (
            "напиши Анвару дословно: «Отчёт» отправь мне до обеда",
            "Отчёт",
            "«Отчёт» отправь мне до обеда",
        ),
        ("напиши дословно Анвару Анвар: я тут", "я тут", "Анвар: я тут"),
        # Whom to write to is known from the dialog: the first word is not a name.
        ("напиши дословно скоро буду", "буду", "скоро буду"),
        ("дословно напиши встреча: кабинет 3", "кабинет 3", "встреча: кабинет 3"),
    ],
)
def test_a_part_is_asked_about_and_the_whole_is_taken(said: str, part: str, whole: str) -> None:
    assert ask(said, part, flag=True) is None
    assert ask(said, whole, flag=True) == whole


@pytest.mark.parametrize(
    "said",
    [
        "напиши Анвару дословно «привет» 5",
        "напиши Анвару дословно «привет» в 9 классе",
        "напиши Анвару дословно «привет» завтра всем",
        "напиши Анвару дословно «привет»!",
        "напиши Анвару дословно «привет», Бахтиёру «пока»",
    ],
)
def test_unknown_words_after_a_quotation_are_asked_about(said: str) -> None:
    assert ask(said, "Привет", flag=True) is None


def test_a_name_with_another_stem_is_the_recipient() -> None:
    for said in ("дословно напиши Павлу: превет", "напиши Павлу дословно: превет"):
        assert owners_words(said, "Привет", names=["Павел"]) == Words("превет")
