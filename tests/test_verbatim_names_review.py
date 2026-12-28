"""Review of F-57: a name of two words after «дословно» is not taken for the text."""

import pytest

from app.services.messages.verbatim import Words, owners_words


@pytest.mark.parametrize(
    ("whom", "name"),
    [
        ("Анвару Каримову", "Анвар Каримов"),
        ("Анвару ака", "Анвар ака"),
        ("Гульшан Каримовой", "Гульшан Каримова"),
        ("Гульшан", "Гульшан"),
        ("рабочей группе", "Рабочая группа"),
    ],
)
def test_the_whole_name_belongs_to_the_command(whom: str, name: str) -> None:
    for command in ("дословно напиши {}: превет", "напиши {} дословно: превет"):
        assert owners_words(command.format(whom), "Привет", names=[name]) == Words("превет")
