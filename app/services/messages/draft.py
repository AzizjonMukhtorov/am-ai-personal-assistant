"""Drafts of messages (F-56): the text and the link of a button. The entry point commits.

The bot sends nothing to anybody: the owner gets the draft and sends it with the
button. The recipient is `certain` (`find_recipients`), otherwise the draft waits as
a `pick_recipient` action for a button. With «дословно» the text is cut out of the
owner's own message (`verbatim`), so the model cannot change a character of it (ADR-036).

A draft waiting for a button keeps its text in `pending_actions` until it is shown or
expires; then the text is dropped.
"""

import unicodedata
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote
from uuid import UUID

from app.config import DRAFT_CHOICES_MAX, DRAFT_TEXT_MAX, DRAFT_URL_MAX
from app.db.models import Recipient
from app.services.errors import (
    DraftTooLong,
    InvalidInput,
    NotFound,
    PendingExpired,
    UnknownRecipient,
)
from app.services.messages.service import find_recipients
from app.services.messages.verbatim import owners_words
from app.services.pending.service import create_pending, register_tool
from app.services.results import Draft, RecipientBrief, RecipientChoice, Result
from app.services.uow import UnitOfWork

PICK_RECIPIENT_TOOL = "pick_recipient"


async def draft_message(
    uow: UnitOfWork,
    *,
    recipient: str,
    text: str,
    verbatim: bool = False,
    later: bool = False,
    said: str | None = None,
    others: Sequence[str] = (),
    only_drafts: bool = True,
) -> Draft | RecipientChoice:
    """The draft for `recipient`, or the question who it is.

    `said` is the owner's message, `others` are the recipients of its other drafts,
    `only_drafts` says that it asks for nothing else.
    UnknownRecipient, NotVerbatim, DraftTooLong, InvalidInput (empty text).
    """
    matches = await find_recipients(uow, recipient)
    if not matches.recipients:
        raise UnknownRecipient("recipient")
    reworded = False
    own = None
    if said is not None:
        names = [recipient, *(n for found in matches for n in (found.name, *found.aliases))]
        names += [found.username for found in matches if found.username]
        words = owners_words(
            said, text, names=names, others=others, only_drafts=only_drafts, asked=verbatim
        )
        own, reworded = words.text, words.unsure
        verbatim = own is not None
    text = _clean(text) if own is None else own
    if not text:
        raise InvalidInput("an empty draft")
    if len(text) > DRAFT_TEXT_MAX:
        raise DraftTooLong("a draft over one message")
    if matches.certain is not None:
        return _draft(matches.certain, text, verbatim=verbatim, later=later, reworded=reworded)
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
            "reworded": reworded,
            "candidates": [c.id for c in candidates],
        },
        summary=f"Кому: «{recipient}»?",
    )
    return RecipientChoice(
        pending_id=pending.id,
        query=recipient,
        text=text,
        candidates=candidates,
        has_more=len(matches) > len(candidates),
    )


async def pick_recipient(uow: UnitOfWork, pending_id: UUID, recipient_id: int) -> Draft | Result:
    """The saved draft for the chosen recipient, as it is in the directory now.

    The row stays locked until the entry point commits, and it commits only once the draft
    is shown: a failure leaves the button working, a second press meanwhile waits.
    """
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
    row.arguments = {key: value for key, value in saved.items() if key != "text"}
    await uow.session.flush()
    return _draft(
        found,
        saved["text"],
        verbatim=saved["verbatim"],
        later=saved["later"],
        reworded=saved.get("reworded", False),
    )


async def forget_expired_texts(uow: UnitOfWork) -> None:
    """Drop the texts of drafts whose recipient was not chosen in time."""
    await uow.pending.drop_expired(PICK_RECIPIENT_TOOL, "text", uow.clock.now())


async def _refuse_confirm(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """A recipient is chosen with the `to:` buttons, never with «Подтвердить»."""
    raise InvalidInput("a recipient pick needs a recipient")


register_tool(PICK_RECIPIENT_TOOL, _refuse_confirm)


def _draft(
    recipient: Recipient, text: str, *, verbatim: bool, later: bool, reworded: bool
) -> Draft:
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
        reworded=reworded,
    )


def _clean(text: str) -> str:
    """The model's text without control characters and halves of surrogate pairs."""
    kept = (c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cs"})
    return "".join(kept).strip()
