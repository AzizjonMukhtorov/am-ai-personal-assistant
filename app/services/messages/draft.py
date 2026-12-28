"""Drafts of messages (F-56): the text and the link of a button. The entry point commits.

The bot sends nothing to anybody: the owner gets the draft and sends it with the
button. The recipient is `certain` (`find_recipients`), otherwise the draft waits as
a `pick_recipient` action for a button. With «дословно» the text is cut out of the
owner's own message, so the model cannot change a character of it (ADR-036).
"""
# ruff: noqa: RUF001 - Russian words, quotes and dashes.

import re
import unicodedata
from typing import Any
from urllib.parse import quote
from uuid import UUID

from app.config import DRAFT_CHOICES_MAX, DRAFT_TEXT_MAX, DRAFT_URL_MAX
from app.db.models import Recipient
from app.services.errors import (
    InvalidInput,
    NotFound,
    NotVerbatim,
    PendingExpired,
    UnknownRecipient,
)
from app.services.messages.service import find_recipients
from app.services.pending.service import create_pending, register_tool
from app.services.results import Draft, RecipientBrief, RecipientChoice, Result
from app.services.uow import UnitOfWork

PICK_RECIPIENT_TOOL = "pick_recipient"

# The words that ask for the owner's own text.
MARKER = re.compile(r"(?<!\w)(?:дословно|слово в слово)(?!\w)", re.IGNORECASE)
# A colon that opens a text, not the one of «15:00» or of a link.
COLON = re.compile(r":(?=\s)")
QUOTES = (("«", "»"), ("“", "”"), ("„", "“"), ('"', '"'))
# What may stand between the marker and the text.
SEPARATORS = " \t\r\n:,—–-"
# What may stand between the marker and the colon: the rest of the command.
COMMAND = re.compile(
    r"[ \t,—–-]*(?:(?:напиши|передай|отправь|скажи|сообщи)(?!\w)[^.!?,\n]*)?", re.IGNORECASE
)
# Ignored when the model's text is compared with a fragment of the owner's message.
EDGES = ' \t\r\n.,!?;:—–-…«»"“”„'


async def draft_message(
    uow: UnitOfWork,
    *,
    recipient: str,
    text: str,
    verbatim: bool = False,
    later: bool = False,
    said: str | None = None,
    alone: bool = True,
) -> Draft | RecipientChoice:
    """The draft for `recipient`, or the question who it is.

    `said` is the owner's message, `alone` says that the draft is all it asks for.
    UnknownRecipient, NotVerbatim, InvalidInput (empty or too long text).
    """
    marked = alone and said is not None and MARKER.search(said) is not None
    verbatim = verbatim or marked
    if verbatim and said is not None:  # noqa: SIM108
        text = _owners_words(said, text, alone=alone)
    else:
        text = _clean(text)
    if not text:
        raise InvalidInput("an empty draft")
    if len(text) > DRAFT_TEXT_MAX:
        raise InvalidInput("a draft over one message")
    matches = await find_recipients(uow, recipient)
    if matches.certain is not None:
        return _draft(matches.certain, text, verbatim=verbatim, later=later)
    if not matches.recipients:
        raise UnknownRecipient("recipient")
    candidates = [
        RecipientBrief(id=found.id, name=found.name, username=found.username)
        for found in matches.recipients[:DRAFT_CHOICES_MAX]
    ]
    pending = await create_pending(
        uow,
        PICK_RECIPIENT_TOOL,
        {
            "text": text,
            "verbatim": verbatim,
            "later": later,
            "candidates": [c.id for c in candidates],
        },
        summary=f"Кому: «{recipient}»?",
    )
    return RecipientChoice(pending_id=pending.id, query=recipient, text=text, candidates=candidates)


async def pick_recipient(uow: UnitOfWork, pending_id: UUID, recipient_id: int) -> Draft | Result:
    """The saved draft for the chosen recipient, as it is in the directory now."""
    row = await uow.pending.get(pending_id)
    if row is None or row.tool_name != PICK_RECIPIENT_TOOL:
        raise NotFound(f"recipient pick {pending_id}")
    if row.resolved_at is not None:
        return Result(ok=True, message="Действие уже выполнено")
    now = uow.clock.now()
    if row.expires_at <= now:
        raise PendingExpired(f"recipient pick {pending_id}")
    saved = row.arguments
    if recipient_id not in saved.get("candidates", []):
        raise NotFound(f"recipient {recipient_id}")
    found = await uow.recipients.get(recipient_id)
    if found is None:
        raise NotFound(f"recipient {recipient_id}")
    row.resolved_at = now
    await uow.session.flush()
    return _draft(found, saved["text"], verbatim=saved["verbatim"], later=saved["later"])


async def _refuse_confirm(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """A recipient is chosen with the `to:` buttons, never with «Подтвердить»."""
    raise InvalidInput("a recipient pick needs a recipient")


register_tool(PICK_RECIPIENT_TOOL, _refuse_confirm)


def _draft(recipient: Recipient, text: str, *, verbatim: bool, later: bool) -> Draft:
    """A @username opens its chat with the text, anyone else the chat chooser."""
    encoded = quote(text, safe="")
    if recipient.username:
        chat: str | None = f"https://t.me/{recipient.username}"
        url = f"{chat}?text={encoded}"
    else:
        chat = recipient.link
        url = f"https://t.me/share/url?url=&text={encoded}"
    fits = len(url) <= DRAFT_URL_MAX
    return Draft(
        recipient=recipient.name,
        username=recipient.username,
        text=text,
        url=url if fits else None,
        chat_url=chat,
        verbatim=verbatim,
        later=later,
    )


def _clean(text: str) -> str:
    """The model's text without control characters and halves of surrogate pairs."""
    kept = (c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cs"})
    return "".join(kept).strip()


def _owners_words(said: str, proposed: str, *, alone: bool) -> str:
    """The fragment of the owner's message that is the text; NotVerbatim if unclear.

    «дословно: <text>» (or «дословно напиши …: <text>») with nothing else to do is
    taken whole, whatever the model says. Otherwise the model only chooses between the
    fragments the message has: quoted words, what follows a colon or the marker. Its
    own characters are not used.
    """
    markers = list(MARKER.finditer(said))
    colon = COLON.search(said)
    told = (  # the colon right after the marker or the command says where the text starts
        alone
        and len(markers) == 1
        and colon is not None
        and markers[0].end() <= colon.start()
        and COMMAND.fullmatch(said, markers[0].end(), colon.start()) is not None
    )
    if told and colon and (tail := _unquoted(said[colon.end() :].strip())):
        return tail
    wanted = _key(proposed)
    for fragment in _fragments(said):
        if wanted and _key(fragment) == wanted:
            return fragment
    raise NotVerbatim("verbatim text")


def _fragments(said: str) -> list[str]:
    """The parts of a message that can be its text, the narrowest first."""
    found = []
    for opening, closing in QUOTES:
        found += re.findall(f"{opening}([^{opening}{closing}]+){closing}", said)
    for colon in COLON.finditer(said):
        tail = said[colon.end() :].strip()
        found += [_unquoted(tail), _without_marker(tail)]
    for marker in MARKER.finditer(said):
        found.append(_unquoted(said[marker.end() :].lstrip(SEPARATORS).rstrip()))
    return [fragment.strip() for fragment in found if fragment.strip()]


def _unquoted(text: str) -> str:
    """The inside of a text that is one quotation as a whole."""
    for opening, closing in QUOTES:
        found = re.fullmatch(f"{opening}([^{opening}{closing}]*){closing}[.]?", text)
        if found:
            return found[1].strip()
    return text


def _without_marker(text: str) -> str:
    """«где ты, дословно» -> «где ты»."""
    markers = list(MARKER.finditer(text))
    if markers and not text[markers[-1].end() :].strip(EDGES):
        return text[: markers[-1].start()].rstrip(SEPARATORS)
    return text


def _key(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split()).strip(EDGES)
