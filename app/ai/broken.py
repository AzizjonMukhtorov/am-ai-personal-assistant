"""Answers of the model that are broken although the provider reported success.

A model sometimes gives garbage with HTTP 200: an error text instead of an answer, a
recipient named «}[(», a @username of the message lost or misspelt. Such an answer must
not be carried out, shown or remembered.
"""

import json
import re
from collections.abc import Sequence

from app.ai.client import ToolCall
from app.text import is_readable

RECIPIENT_TOOL = "add_recipient"

# The whole reply is an error: «[error: Unexpected error]», «<error>», «Error: timeout».
# «Error 404 — это…» is talk about one.
_ERROR = re.compile(r"[\[<({]\s*error\b[^\n]*[\]>)}]|error\s*:[^\n]*", re.IGNORECASE)
# A @username, not the domain of an e-mail address.
_HANDLE = re.compile(r"(?<![\w.@])@([A-Za-z][A-Za-z0-9_]{3,31})\b", re.ASCII)


def is_error_text(text: str | None) -> bool:
    """Whether the model wrote an error instead of an answer."""
    return _ERROR.fullmatch((text or "").strip()) is not None


def broken_calls(calls: Sequence[ToolCall], said: str) -> list[ToolCall]:
    """The `add_recipient` calls that do not match the owner's message `said`.

    The name has no letters, or a @username of the message is in none of the calls: then
    it is not known whose it was, so every recipient of the message is in doubt.
    """
    adding = [call for call in calls if call.name == RECIPIENT_TOOL]
    given = json.dumps([call.arguments for call in calls], ensure_ascii=False, default=str)
    words = {word.casefold() for word in re.findall(r"\w+", given, re.ASCII)}
    if any(handle.casefold() not in words for handle in _HANDLE.findall(said)):
        return adding
    return [call for call in adding if not is_readable(str(call.arguments.get("name") or ""))]
