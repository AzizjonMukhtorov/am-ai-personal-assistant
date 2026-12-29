"""Plain text helpers that know nothing of Telegram."""

import unicodedata

# In the genitive, as after a day of a month.
MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
# As the name of a month.
MONTH_NAMES = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)


def is_readable(text: str) -> bool:
    """Whether there is a letter, a digit or an emoji in it, not only punctuation."""
    return any(unicodedata.category(char)[0] in "LN" or _is_emoji(char) for char in text)


def _is_emoji(char: str) -> bool:
    return unicodedata.category(char) == "So"


def shortened(text: str, limit: int) -> str:
    """The text itself, or its beginning with an ellipsis: `limit` characters at most."""
    return text if len(text) <= limit else text[: limit - 1] + "…"
