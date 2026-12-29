"""The directory of recipients of the owner's messages. The entry point commits.

It is filled by the owner's phrase (`add_recipient`, proposed by the model) and by
forwarded messages (`add_forwarded_sender`). A name or alias belongs to one
recipient, and so does a @username.

The phrase is the owner's word: it may change a recipient. The author of a forwarded
message is someone else's text: it only adds a new entry, never changes one and never
makes a second entry under a taken name. There is no Telegram ID in the directory
(SPECIFICATION 7), so a person is recognised by the @username, or else by the name.

`find_recipients` looks a recipient up by name, alias or @username; an exact name wins,
then the endings of Russian cases are tried («Анвару» is «Анвар»). The latter is a guess
(«Азиз» finds «Азиза»), and the result says so: a message needs the owner's word first.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Any

from app.config import RECIPIENT_ALIASES_MAX, RECIPIENT_NAME_MAX
from app.db.models import PendingAction, Recipient, RecipientKind
from app.services.errors import BadUsername, InvalidInput, RecipientExists
from app.services.results import ForwardedSender, RecipientMatches, Result, SenderStatus
from app.services.uow import UnitOfWork
from app.text import is_readable

USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
# A t.me address: of a user (`t.me/anvar`) or an invitation to a group (`t.me/+hash`).
ADDRESS = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(?:(?P<invite>(?:\+|joinchat/)[\w-]+)|(?P<name>\w+))/?",
    re.ASCII | re.IGNORECASE,
)
# Endings of the cases of names and of the words used as aliases, the longest first.
ENDINGS = (
    *("ою", "ею", "ой", "ей", "ом", "ем"),
    *("а", "я", "у", "ю", "е", "и", "ы", "ь", "й"),  # noqa: RUF001
)
STEM_MIN = 2
# Endings that names have too («Карим», «Адам»), so a pair counts only as a whole: the form in
# the directory and the form in the query, with the same stem.
FORMS = tuple(
    (re.compile(name), re.compile(query))
    for name, query in (
        # «Каримов», «Каримовы»: «Каримовым»
        (r"(.+(?:ов|ев|ин|ын))ы?", r"(.+(?:ов|ев|ин|ын))ыми?"),
        # «Толстой», «Близкие»: «Толстому», «близким»
        (r"(.{3,})(?:ый|ий|ой|ые|ие)", r"(.{3,})(?:ого|его|ому|ему|ыми?|ими?)"),  # noqa: RUF001
        # «Толстая»: «Толстой», «Толстую»
        (r"(.{3,})(?:ая|яя)", r"(.{3,})(?:ой|ей|ую|юю)"),
        # «Коллеги», «Друзья», «Ребята»: «коллегам», «друзьям», «ребятам»
        (r"(.{4,})[иы]|(.{3,}ь)я|(.{3,}ят)а", r"(.{4,})[ая]ми?"),  # noqa: RUF001
    )
)
WORD = re.compile(r"\w+")
# Letters and symbols that are drawn as nothing: Hangul fillers and the empty Braille pattern.
BLANKS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
# Rows of `pending_actions` that are no question: hints about a taken name already given.
TAKEN_TOOL = "recipient_name_taken"


async def add_recipient(
    uow: UnitOfWork,
    *,
    name: str,
    username: str | None = None,
    aliases: Sequence[str] = (),
    kind: RecipientKind | None = None,
) -> Result:
    """Add a recipient as the owner asked, or complete the one already there.

    `username` is a @username or a t.me address. The recipient with this username, or
    else with this name or alias, gets the new names as aliases and the new username.
    A name of another recipient is `RecipientExists`, a wrong username `BadUsername`.
    """
    given = name.strip()
    if given.startswith("@"):  # «добавь @anvar»
        username = username or given
        given = given.lstrip("@")
    name = _checked_name(given)
    others = [_checked_name(alias) for alias in aliases]
    handle, link = _parse_username(username)

    await uow.recipients.lock()
    known = await uow.recipients.list_all()
    target = _by_username(known, handle) if handle else None
    target = target or _by_name(known, name)
    names = [name, *others]
    for other in known:
        if other is not target and {_key(n) for n in names} & _names(other):
            raise RecipientExists("the name belongs to another recipient")

    if target is None:
        recipient = Recipient(
            name=name,
            aliases=_merged(name, [], others),
            kind=kind or RecipientKind.PERSON,
            username=handle,
            link=link,
        )
        await _create(uow, recipient)
        return Result(ok=True, message=f"Добавил в получатели: {_shown(recipient)}")

    before = _snapshot(target)
    old = target.username
    merged = _merged(target.name, target.aliases, names)
    if merged != target.aliases:
        target.aliases = merged
    if handle and _key(handle) != _key(old or ""):
        target.username = handle
    if link:
        target.link = link
    if kind:
        target.kind = kind
    if _snapshot(target) == before:
        return Result(ok=True, message=f"Уже есть в получателях: {_shown(target)}")
    await uow.session.flush()
    await uow.log("update_recipient", "recipient", target.id, before, _snapshot(target))
    was = f", раньше был @{old}" if old and target.username != old else ""
    return Result(ok=True, message=f"Обновил получателя: {_shown(target)}{was}")


async def add_forwarded_sender(
    uow: UnitOfWork, *, name: str, username: str | None
) -> ForwardedSender | None:
    """Add the author of a forwarded message; None if there is nothing to call them by.

    `name` and `username` are what Telegram shows. A person already there is left as is.
    `NAME_TAKEN` comes once for a recipient and a username, then the person is `KNOWN`:
    the owner has been told.
    """
    if username is not None and not USERNAME.fullmatch(username):
        username = None
    name = _visible(name)[:RECIPIENT_NAME_MAX].strip() or username or ""
    if not name:
        return None

    await uow.recipients.lock()
    known = await uow.recipients.list_all()
    if username and (same := _by_username(known, username)):
        return ForwardedSender(status=SenderStatus.KNOWN, name=same.name, username=username)
    namesake = _by_name(known, name)
    if namesake is None:
        await _create(uow, Recipient(name=name, aliases=[], username=username), forwarded=True)
        return ForwardedSender(status=SenderStatus.ADDED, name=name, username=username)
    if username is None or not await _first_time(uow, namesake, username):
        return ForwardedSender(status=SenderStatus.KNOWN, name=namesake.name, username=username)
    return ForwardedSender(
        status=SenderStatus.NAME_TAKEN,
        name=namesake.name,
        username=username,
        known_username=namesake.username,
    )


async def _first_time(uow: UnitOfWork, namesake: Recipient, username: str) -> bool:
    """Whether this username under the name of `namesake` is new; remembers it."""
    pair = {"recipient": namesake.id, "username": _key(username)}
    if any(row.arguments == pair for row in await uow.pending.of_tool(TAKEN_TOOL)):
        return False
    now = uow.clock.now()
    uow.pending.add(
        PendingAction(
            user_id=uow.user_id,
            tool_name=TAKEN_TOOL,
            arguments=pair,
            expires_at=now,
            resolved_at=now,
        )
    )
    await uow.session.flush()
    return True


async def find_recipients(uow: UnitOfWork, query: str) -> RecipientMatches:
    """The user's recipients that `query` names, by name.

    «@name» is a username only. Otherwise the first of these that finds anyone: the
    exact name or alias, the username, every word of the query among the words of one
    name or alias, endings aside. The last one is a guess (`exact` is False) even when it
    finds one person: ask the owner unless there is a `certain` recipient.
    """
    query = _visible(query)
    known = sorted(await uow.recipients.list_all(), key=lambda r: (_key(r.name), r.id))
    if query.startswith("@"):
        return _exact(r for r in known if r.username and _key(r.username) == _key(query[1:]))
    wanted = _key(query)
    if by_name := _exact(r for r in known if wanted in _names(r)):
        return by_name
    if by_username := _exact(r for r in known if r.username and _key(r.username) == wanted):
        return by_username
    words = WORD.findall(wanted)
    guesses = (r for r in known if any(_has_words(name, words) for name in _names(r)))
    return RecipientMatches(recipients=tuple(guesses) if words else (), exact=False)


def _exact(found: Iterable[Recipient]) -> RecipientMatches:
    recipients = tuple(found)
    return RecipientMatches(recipients=recipients, exact=bool(recipients))


def _has_words(name: str, words: Sequence[str]) -> bool:
    own = WORD.findall(name)
    return all(any(_same_word(other, word) for other in own) for word in words)


def _same_word(name: str, query: str) -> bool:
    """Whether a word of the query may be a case form of a word of a name."""
    if _stems(name) & _stems(query):
        return True
    return any(
        (base := of_name.fullmatch(name)) is not None
        and (form := of_query.fullmatch(query)) is not None
        and base[base.lastindex or 0] == form[1]
        for of_name, of_query in FORMS
    )


def is_called(word: str, names: Iterable[str]) -> bool:
    """Whether `word` may be a case form of a word of one of the names."""
    wanted = _key(word)
    return any(_same_word(own, wanted) for name in names for own in WORD.findall(_key(name)))


def same_name(one: str, other: str) -> bool:
    return _key(one.strip()) == _key(other.strip())


def _stems(word: str) -> set[str]:
    """The word and what is left of it without one ending."""
    return {word} | {
        word[: -len(ending)]
        for ending in ENDINGS
        if word.endswith(ending) and len(word) - len(ending) >= STEM_MIN
    }


def _key(name: str) -> str:
    return name.casefold().replace("ё", "е")  # noqa: RUF001


def _names(recipient: Recipient) -> set[str]:
    return {_key(name) for name in (recipient.name, *recipient.aliases)}


def _by_username(known: Sequence[Recipient], username: str) -> Recipient | None:
    return next((r for r in known if r.username and _key(r.username) == _key(username)), None)


def _by_name(known: Sequence[Recipient], name: str) -> Recipient | None:
    """The recipient called so: by the main name, else by an alias."""
    wanted = _key(name)
    main = next((r for r in known if _key(r.name) == wanted), None)
    return main or next((r for r in known if wanted in _names(r)), None)


def _visible(text: str) -> str:
    """One line without control, invisible or unassigned characters; "" if nothing is seen."""
    kept = "".join(
        " " if char.isspace() or char in BLANKS else char
        for char in text
        if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Cn"}
    )
    # Marks (accents, variation selectors) are drawn only on another character.
    if all(char == " " or unicodedata.category(char).startswith("M") for char in kept):
        return ""
    return " ".join(kept.split())


def _checked_name(value: str) -> str:
    if "\x00" in value:
        raise InvalidInput("a name has a zero byte")
    name = _visible(value)
    if not 0 < len(name) <= RECIPIENT_NAME_MAX:
        raise InvalidInput(f"name must be 1 to {RECIPIENT_NAME_MAX} characters")
    if not is_readable(name):
        raise InvalidInput("a name has no letters")
    return name


def _parse_username(value: str | None) -> tuple[str | None, str | None]:
    """(username without «@», link of an invitation) from what the owner named."""
    value = (value or "").strip()
    if not value:
        return None, None
    if address := ADDRESS.fullmatch(value):
        if invite := address["invite"]:
            return None, f"https://t.me/{invite}"
        value = address["name"]
    value = value.removeprefix("@")
    if not USERNAME.fullmatch(value):
        raise BadUsername("not a Telegram username or t.me address")
    return value, None


def _merged(name: str, aliases: Sequence[str], more: Sequence[str]) -> list[str]:
    """The aliases with the new ones, without repeats and the name itself."""
    merged = list(aliases)
    taken = {_key(alias) for alias in (name, *aliases)}
    for alias in more:
        if _key(alias) not in taken:
            taken.add(_key(alias))
            merged.append(alias)
    if len(merged) > RECIPIENT_ALIASES_MAX:
        raise InvalidInput(f"at most {RECIPIENT_ALIASES_MAX} aliases")
    return merged


def _shown(recipient: Recipient) -> str:
    details = []
    if recipient.username:
        details.append(f"@{recipient.username}")
    if recipient.kind == RecipientKind.GROUP:
        details.append("группа")
    if recipient.aliases:
        details.append(f"псевдонимы: {', '.join(recipient.aliases)}")
    return recipient.name + (f" ({'; '.join(details)})" if details else "")


def _snapshot(recipient: Recipient) -> dict[str, Any]:
    return {
        "name": recipient.name,
        "aliases": list(recipient.aliases),
        "kind": RecipientKind(recipient.kind).value,
        "username": recipient.username,
        "link": recipient.link,
    }


async def _create(uow: UnitOfWork, recipient: Recipient, *, forwarded: bool = False) -> None:
    """Store and log; the log tells who was added by a forward and not by the owner."""
    uow.recipients.add(recipient)
    await uow.session.flush()
    await uow.session.refresh(recipient)
    after = _snapshot(recipient) | ({"forwarded": True} if forwarded else {})
    await uow.log("create_recipient", "recipient", recipient.id, None, after)
