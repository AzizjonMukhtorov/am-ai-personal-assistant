"""Drafts of messages (F-56): the text and the link of a button. The entry point commits.

The bot sends nothing to anybody: the owner gets the draft and sends it with the
button. The recipient is `certain` (`find_recipients`), otherwise the draft waits as
a `pick_recipient` action for a button. With «дословно» the text is cut out of the
owner's own message (`verbatim`), so the model cannot change a character of it (ADR-036).

A draft waiting for a button keeps its text in `pending_actions` until it is shown or
expires; then the text is dropped.

With a time to send it (F-57) the draft is kept in `scheduled_events` instead and comes to
the owner at that moment; an unclear or past time gives the draft at once. A recipient not
chosen by then does not lose the text: the owner picks the chat in Telegram. The row keeps
the text only until it is sent or cancelled (ADR-037).
"""

import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID
from zoneinfo import ZoneInfo

from app.config import (
    DELAYED_LATE_MINUTES,
    DELAYED_OFTEN_TRIES,
    DELAYED_RARE_MINUTES,
    DRAFT_CHOICES_MAX,
    DRAFT_TEXT_MAX,
    DRAFT_URL_MAX,
    DUE_MAX_FUTURE_DAYS,
    RECIPIENT_CHOICE_TTL_HOURS,
)
from app.db.models import EventKind, EventStatus, Recipient, ScheduledEvent
from app.services.dates import parse_iso_moment, user_timezone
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
from app.services.results import Draft, RecipientBrief, RecipientChoice, Result, Scheduled
from app.services.uow import UnitOfWork

PICK_RECIPIENT_TOOL = "pick_recipient"


async def draft_message(
    uow: UnitOfWork,
    *,
    recipient: str,
    text: str,
    verbatim: bool = False,
    send_at: str = "",
    said: str | None = None,
    others: Sequence[str] = (),
    only_drafts: bool = True,
) -> Draft | RecipientChoice | Scheduled:
    """The draft for `recipient`, or the question who it is.

    `said` is the owner's message, `others` are the recipients of its other drafts,
    `only_drafts` says that it asks for nothing else. `send_at` is the model's time to send
    it: a clear one ahead delays the draft, any other one gives it now.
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
    run_at, problem = await _send_time(uow, send_at)
    later, past = problem == "unclear", problem == "past"
    if matches.certain is not None:
        if run_at is None:
            return _draft_to(
                matches.certain,
                text,
                verbatim=verbatim,
                later=later,
                past=past,
                reworded=reworded,
            )
        found = matches.certain
        event = await _delay(uow, run_at, text, found.id, found.name, verbatim, reworded)
        return await _scheduled(uow, event, found)
    candidates = [
        RecipientBrief(id=found.id, name=found.name, username=found.username)
        for found in matches.recipients[:DRAFT_CHOICES_MAX]
    ]
    summary = f"Кому: «{recipient}»?"
    ids = [c.id for c in candidates]
    has_more = len(matches) > len(candidates)
    if run_at is not None:
        event = await _delay(uow, run_at, text, None, recipient, verbatim, reworded)
        pending = await create_pending(
            uow, PICK_RECIPIENT_TOOL, {"event": event.id, "candidates": ids}, summary=summary
        )
        row = await uow.pending.get(pending.id)
        assert row is not None  # just created
        row.expires_at = max(row.expires_at, run_at)  # the choice is open until it comes
        await uow.session.flush()
        return RecipientChoice(
            pending_id=pending.id,
            query=recipient,
            text=text,
            candidates=candidates,
            has_more=has_more,
            event_id=event.id,
            run_at=run_at,
            timezone=(await user_timezone(uow)).key,
        )
    pending = await create_pending(
        uow,
        PICK_RECIPIENT_TOOL,
        {
            "text": text,
            "verbatim": verbatim,
            "later": later,
            "past": past,
            "reworded": reworded,
            "candidates": ids,
        },
        summary=summary,
        ttl=timedelta(hours=RECIPIENT_CHOICE_TTL_HOURS),
    )
    return RecipientChoice(
        pending_id=pending.id,
        query=recipient,
        text=text,
        candidates=candidates,
        has_more=has_more,
    )


async def pick_recipient(
    uow: UnitOfWork, pending_id: UUID, recipient_id: int
) -> Draft | Scheduled | Result:
    """The saved draft for the chosen recipient, as it is in the directory now.

    A delayed one only gets its recipient and still comes at its time.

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
    if "event" in saved:
        event = await uow.events.lock(saved["event"])
        if event is None:
            raise NotFound(f"delayed message {saved['event']}")
        row.resolved_at = now
        if event.status != EventStatus.SCHEDULED:
            await uow.session.flush()
            return _closed(event)
        event.payload = {**event.payload, "recipient_id": found.id, "name": found.name}
        await uow.session.flush()
        return await _scheduled(uow, event, found)
    row.resolved_at = now
    row.arguments = {key: value for key, value in saved.items() if key != "text"}
    await uow.session.flush()
    return _draft_to(
        found,
        saved["text"],
        verbatim=saved["verbatim"],
        later=saved["later"],
        past=saved.get("past", False),
        reworded=saved.get("reworded", False),
    )


async def due_messages(uow: UnitOfWork) -> list[int]:
    """IDs of delayed messages to send now, the missed ones too."""
    now = uow.clock.now()
    return [event.id for event in await uow.events.due(now) if _may_try(event, now)]


async def start_message(uow: UnitOfWork, event_id: int) -> bool:
    """Note one more attempt to send the message; False if it is not to be sent now.

    The caller commits before it sends: a database that cannot keep the note gets no
    message sent again and again.
    """
    now = uow.clock.now()
    event = await uow.events.lock_due(event_id, now)
    if event is None or not _may_try(event, now):
        return False
    tries = event.payload.get("tries", 0) + 1
    minutes = 1 if tries < DELAYED_OFTEN_TRIES else DELAYED_RARE_MINUTES
    event.payload = {**event.payload, "tries": tries}
    _try_again(event, now.replace(second=0, microsecond=0) + timedelta(minutes=minutes))
    await uow.session.flush()
    return True


async def put_off_message(uow: UnitOfWork, event_id: int, wait: timedelta) -> None:
    """Try the message again no sooner than Telegram asks."""
    now = uow.clock.now()
    event = await uow.events.lock_due(event_id, now)
    if event is not None and _try_at(event) < now + wait:
        _try_again(event, now + wait)
        await uow.session.flush()


async def take_message(uow: UnitOfWork, event_id: int) -> tuple[Draft, int] | None:
    """The draft and how many of its parts have been sent; None if there is nothing to send.

    The recipient is read now. The row stays locked: the caller sends one part, notes it
    with `part_sent` and commits, so a failure costs only that part.
    """
    now = uow.clock.now()
    event = await uow.events.lock_due(event_id, now)
    if event is None:
        return None
    saved = event.payload
    chosen = saved["recipient_id"]
    found = None if chosen is None else await uow.recipients.get(chosen)
    missing: Literal["not_chosen", "gone"] | None = None
    if found is None:
        missing = "not_chosen" if chosen is None else "gone"
    draft = _draft(
        saved["name"] if found is None else found.name,
        None if found is None else found.username,
        None if found is None else found.link,
        saved["text"],
        verbatim=saved["verbatim"],
        reworded=saved["reworded"],
    )
    draft.due = event.run_at
    draft.timezone = (await user_timezone(uow)).key
    draft.late = now - event.run_at > timedelta(minutes=DELAYED_LATE_MINUTES)
    draft.missing = missing
    return draft, saved.get("sent", 0)


async def part_sent(uow: UnitOfWork, event_id: int, *, last: bool) -> None:
    """Note that a part of the message has been sent; after the last one it is done."""
    event = await uow.events.lock(event_id)
    if event is None:
        raise NotFound(f"delayed message {event_id}")
    if last:
        _close(event, EventStatus.DONE)
    else:
        event.payload = {**event.payload, "sent": event.payload.get("sent", 0) + 1}
    await uow.session.flush()


async def cancel_message(uow: UnitOfWork, event_id: int) -> Result:
    """Do not send a delayed message; NotFound if it is not the user's."""
    event = await uow.events.lock(event_id)
    if event is None:
        raise NotFound(f"delayed message {event_id}")
    if event.status != EventStatus.SCHEDULED:
        return _closed(event)
    _close(event, EventStatus.CANCELLED)
    await uow.session.flush()
    return Result(ok=True, message="Отправка отменена")


async def move_delayed(uow: UnitOfWork, old: ZoneInfo, new: ZoneInfo) -> None:
    """Keep the local date and time of the messages still ahead in the new time zone.

    One whose time is already over there comes at once. The buttons to choose a recipient
    stay open until the new time.
    """
    now = uow.clock.now()
    # Before the messages, as `pick_recipient` locks them.
    picks = {
        row.arguments["event"]: row
        for row in await uow.pending.of_tool(PICK_RECIPIENT_TOOL)
        if "event" in row.arguments
    }
    for event in await uow.events.lock_ahead(now):
        local = event.run_at.astimezone(old).replace(tzinfo=new)
        event.run_at = max(local.astimezone(UTC), now)
        if pick := picks.get(event.id):
            pick.expires_at = max(pick.expires_at, event.run_at)
    await uow.session.flush()


async def forget_expired_texts(uow: UnitOfWork) -> None:
    """Drop the texts of drafts whose recipient was not chosen in time."""
    await uow.pending.drop_expired(PICK_RECIPIENT_TOOL, "text", uow.clock.now())


async def _refuse_confirm(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """A recipient is chosen with the `to:` buttons, never with «Подтвердить»."""
    raise InvalidInput("a recipient pick needs a recipient")


register_tool(PICK_RECIPIENT_TOOL, _refuse_confirm)


async def _send_time(
    uow: UnitOfWork, value: str
) -> tuple[datetime | None, Literal["past", "unclear"] | None]:
    """The moment to delay a draft to, or why it cannot wait; neither means now."""
    value = value.strip()
    if not value:
        return None, None
    now = uow.clock.now()
    try:
        at = parse_iso_moment(value, await user_timezone(uow))
    except (ValueError, OverflowError):  # OverflowError: the first or the last year
        return None, "unclear"
    if at > now + timedelta(days=DUE_MAX_FUTURE_DAYS):
        return None, "unclear"
    if at < now.replace(second=0, microsecond=0):
        return None, "past"
    return (at if at > now else None), None


async def _delay(
    uow: UnitOfWork,
    run_at: datetime,
    text: str,
    recipient_id: int | None,
    name: str,
    verbatim: bool,
    reworded: bool,
) -> ScheduledEvent:
    event = ScheduledEvent(
        user_id=uow.user_id,
        kind=EventKind.DELAYED_MESSAGE,
        run_at=run_at,
        payload={
            "text": text,
            "recipient_id": recipient_id,
            "name": name,
            "verbatim": verbatim,
            "reworded": reworded,
        },
        status=EventStatus.SCHEDULED.value,
    )
    uow.events.add(event)
    await uow.session.flush()
    return event


async def _scheduled(uow: UnitOfWork, event: ScheduledEvent, recipient: Recipient) -> Scheduled:
    return Scheduled(
        event_id=event.id,
        run_at=event.run_at,
        timezone=(await user_timezone(uow)).key,
        recipient=recipient.name,
        username=recipient.username,
        text=event.payload["text"],
        verbatim=event.payload["verbatim"],
        reworded=event.payload["reworded"],
    )


def _try_at(event: ScheduledEvent) -> datetime:
    """The moment before which the message is not tried again."""
    saved = event.payload.get("try_at")
    return event.run_at if saved is None else datetime.fromisoformat(saved)


def _try_again(event: ScheduledEvent, at: datetime) -> None:
    event.payload = {**event.payload, "try_at": at.isoformat()}


def _may_try(event: ScheduledEvent, now: datetime) -> bool:
    return _try_at(event) <= now


def _close(event: ScheduledEvent, status: EventStatus) -> None:
    """The text is not kept once the message is sent or cancelled."""
    event.status = status.value
    event.payload = {key: value for key, value in event.payload.items() if key != "text"}


def _closed(event: ScheduledEvent) -> Result:
    done = "отменено" if event.status == EventStatus.CANCELLED else "пришло"
    return Result(ok=True, message=f"Это сообщение уже {done}")


def _draft_to(
    recipient: Recipient,
    text: str,
    *,
    verbatim: bool,
    later: bool,
    past: bool,
    reworded: bool,
) -> Draft:
    draft = _draft(
        recipient.name,
        recipient.username,
        recipient.link,
        text,
        verbatim=verbatim,
        reworded=reworded,
    )
    draft.later, draft.past = later, past
    return draft


def _draft(
    name: str,
    username: str | None,
    link: str | None,
    text: str,
    *,
    verbatim: bool,
    reworded: bool,
) -> Draft:
    """A @username opens its chat with the text, anyone else the chat chooser."""
    encoded = quote(text, safe="")
    if username:
        chat: str | None = f"https://t.me/{username}"
        url = f"{chat}?text={encoded}"
    else:
        chat = link
        url = f"https://t.me/share/url?url=&text={encoded}"
    fits = len(url) <= DRAFT_URL_MAX
    return Draft(
        recipient=name,
        username=username,
        text=text,
        url=url if fits else None,
        chat_url=chat,
        verbatim=verbatim,
        later=False,
        reworded=reworded,
    )


def _clean(text: str) -> str:
    """The model's text without control characters and halves of surrogate pairs."""
    kept = (c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cs"})
    return "".join(kept).strip()
