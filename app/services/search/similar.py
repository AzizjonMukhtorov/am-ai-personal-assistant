"""Titles that look like a name written with mistakes, mostly by speech recognition.

Every word of the name is compared with the words of the title. Two neighbours are also taken
as one word: speech recognition writes «видео курса» as «видеокурсом» and the other way round.
The result is a guess: it is only offered to the owner, never acted on.
"""

import re
from collections.abc import Sequence
from difflib import SequenceMatcher
from itertools import pairwise

WORD = re.compile(r"\w+")
# Shorter words and these ones say nothing about what the task is.
WORD_MIN = 3
EMPTY_WORDS = frozenset(
    (
        *("без", "для", "над", "под", "при", "про"),
        *("задача", "задачи", "задаче", "задачу", "задачей", "встреча", "встрече", "встречу"),
    )
)
# A word that is less like every word of the title makes it another task.
WORD_SIMILARITY = 0.55
# Two words of the name are one word of the title only if they are nearly the same.
JOINED_SIMILARITY = 0.9
# The least mean over the words of the name.
SIMILARITY = 0.7


def similarity(name: str, title: str) -> float:
    """How much `title` looks like `name`, from SIMILARITY to 1; 0 if it is something else."""
    wanted = [w for w in _words(name) if len(w) >= WORD_MIN and w not in EMPTY_WORDS]
    words = _words(title)
    options = words + _joined(words)
    if not wanted or not options:
        return 0.0
    scores = [_closest(word, options) for word in wanted]
    for index, pair in enumerate(_joined(wanted)):
        if (score := _closest(pair, words)) >= JOINED_SIMILARITY:
            scores[index : index + 2] = [max(score, each) for each in scores[index : index + 2]]
    mean = sum(scores) / len(scores)
    return mean if min(scores) >= WORD_SIMILARITY and mean >= SIMILARITY else 0.0


def same_title(name: str, title: str) -> bool:
    """The same words in the same order, whatever the case and the punctuation."""
    words = _words(name)
    return bool(words) and words == _words(title)


def _closest(word: str, options: Sequence[str]) -> float:
    return max(SequenceMatcher(None, word, option).ratio() for option in options)


def _joined(words: Sequence[str]) -> list[str]:
    return [first + second for first, second in pairwise(words)]


def _words(text: str) -> list[str]:
    return WORD.findall(text.casefold().replace("ё", "е"))  # noqa: RUF001
