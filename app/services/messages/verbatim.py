"""The owner's own words for a «дословно» draft, cut out of the owner's message (ADR-036).

The message shows where the text starts: a command of known words («напиши Алишеру
дословно»), then a colon, a quotation or the text itself. Where the message alone settles
the text, the model's version does not matter. Where it does not, the model's version may
only confirm one of the possible fragments, as a whole. Anything else is `NotVerbatim`: a
question costs less than a text the owner did not write.
"""
# ruff: noqa: RUF001 - Russian words, quotes and dashes.

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.services.errors import NotVerbatim
from app.services.messages.service import is_called, same_name

# The words that ask for the owner's own text; «не дословно» does not.
MARKER = r"(?<!не )(?<!\w)(?:дословно|слово в слово)(?!\w)"
VERB = r"(?:напиши|передай|отправь|скажи|сообщи|ответь|пошли|подготовь|составь)(?:те)?"
# What a command may have besides the verb, the recipient and the marker.
FILLER = (
    r"пожалуйста|нет|сообщени[ея]м?|текст|черновик|мо[ийюяе]|мое|моё|моей|моему|моим|слова"
    r"|в|во|на|к|и|а|также|ещё|еще|потом|затем|группу|группе|чат|телеграм\w*"
    r"|сегодня|завтра|послезавтра|утром|днём|днем|вечером|утра|вечера|час\w*|\d{1,2}(?:[:.]\d\d)?"
    r"|следующее|это|вот|так|понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье"
)
PRONOUN = r"ему|ей|им"
QUOTES = {"«": "»", "“": "”", "„": "“", '"': '"'}
TOKEN = re.compile(
    rf"(?P<marker>{MARKER})"
    r"|(?P<word>\d{1,2}:\d\d(?!\d)|\w+)"
    r"|(?P<sign>(?<=\s):['-]?[)(|/\\*DdPp3](?!\w))"  # a smile, not a colon
    r"|(?P<soft>[ \t,@—–-]+)|(?P<colon>:)|(?P<quote>[«“„\"])|(?P<stop>[.!?;…\n])|(?P<other>.)",
    re.IGNORECASE | re.DOTALL,
)
# Between the command and a text with no colon: «дословно, приду», «дословно. Приду».
GAP = re.compile(r"(?:[ \t]*[,.](?=\s))?\s*")
DASH = re.compile(r"[—–-][ \t]+")
# After a quotation: the next thing the owner asks for, not the rest of the text.
NEXT = re.compile(
    r"[\s.,;—–-]*(?:(?:и|а|но|ещё|еще|также|потом|затем|плюс)\s+)*(?P<word>\w+)", re.IGNORECASE
)
DEED = re.compile(
    r"(?:запиш|запомни|созда|добав|напомни|постав|перенес|удали|закрой|отмет|найди|покажи"
    r"|измени|сделай|заведи|напиши|переда|отправ|скажи|сообщи|задач)\w*",
    re.IGNORECASE,
)
# «…: где ты, дословно»: the last word is set off from the text, so it is a request.
LAST = re.compile(
    rf"(?P<text>.*(?:[,.!?…;)»”\"\n]|\s[—–-]))\s*{MARKER}[\s.!]*", re.IGNORECASE | re.DOTALL
)
# Ignored when the model's version is compared with a fragment of the message.
EDGES = " .,!?;:—–-…"
QUOTE_SIGNS = str.maketrans("", "", '«»"“”„')

COMMAND = frozenset({"marker", "verb", "own", "other", "filler", "soft"})
LINK = frozenset({"marker", "verb", "own", "other"})  # what a colon of a command follows


@dataclass(frozen=True)
class Words:
    """`text` is None when the owner's words were not asked for, or not for this draft."""

    text: str | None
    unsure: bool = False  # «дословно» is there, but what it is about is not clear


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class _Lead:
    """The command words right before a place in the message."""

    first: int  # index of the first token
    kinds: frozenset[str]
    opens: bool  # nothing else in the sentence stands before them
    apart: bool  # «купи хлеб, дословно …»: set off from what stands before them
    doubled: bool  # a second verb stands before them


@dataclass
class _Found:
    sure: list[str] = field(default_factory=list)
    possible: list[str] = field(default_factory=list)

    def add(self, text: str, *, sure: bool) -> None:
        if text:
            (self.sure if sure else self.possible).append(text)


def owners_words(
    said: str,
    proposed: str,
    *,
    names: Sequence[str],
    others: Sequence[str] = (),
    only_drafts: bool = True,
    asked: bool = False,
) -> Words:
    """The owner's words for the recipient called `names`.

    `proposed` is the model's version, `asked` its flag. `others` are the recipients of the
    other drafts of the message, `only_drafts` says that it asks for nothing but drafts.
    NotVerbatim: the owner's words are asked for, but where they start or end is not clear.
    """
    search = _Search(said, proposed, names, others, only_drafts)
    if not search.has_marker and not asked:
        return Words(None)
    search.run()
    if not asked and not search.asked:
        return Words(None, unsure=search.unsure)
    text = search.chosen()
    if text is None:
        raise NotVerbatim("verbatim text")
    return Words(text)


class _Search:
    """One draft's text in the message; `asked` and `unsure` are about this draft."""

    def __init__(
        self,
        said: str,
        proposed: str,
        names: Sequence[str],
        others: Sequence[str],
        only_drafts: bool,
    ) -> None:
        self.said = said
        self.proposed = proposed
        self.others = others
        self.only_drafts = only_drafts
        self.alone = only_drafts and not others
        # Two texts for one person: only the model can tell which draft is which.
        self.repeated = any(same_name(other, name) for other in others for name in names)
        self.tokens = _tokens(said, names, others)
        self.has_marker = any(token.kind == "marker" for token in self.tokens)
        self.found = _Found()
        self.asked = False
        self.unsure = False

    def run(self) -> None:
        plain = self._unmarked()
        for index, token in enumerate(self.tokens):
            if token.kind == "marker":
                self._marked(index, inside=plain is not None and plain < token.start)

    def chosen(self) -> str | None:
        sure = set(self.found.sure)
        if len(sure) == 1 and not self.repeated:
            return sure.pop()
        fragments = sure | set(self.found.possible)
        for form in (_close, _loose):  # «готово» is not «готово?» if the message has both
            wanted = form(self.proposed)
            matching = [text for text in fragments if wanted and form(text) == wanted]
            if matching:
                return matching[0] if len(matching) == 1 else None
        return None

    def _marked(self, index: int, *, inside: bool) -> None:
        """«напиши Алишеру дословно …», «дословно напиши Алишеру: …».

        `inside`: a text with no marker has started before, this one may be a part of it.
        """
        before = self._lead(index)
        has_own = "own" in before.kinds
        kinds = set(before.kinds) | {"marker"}
        name_end = index + 1 if has_own else None
        last, at = "marker", index + 1
        while at < len(self.tokens) and (kind := self.tokens[at].kind) in COMMAND:
            if (kind == "verb" and "verb" in kinds) or (has_own and kind in ("own", "other")):
                break
            kinds.add(kind)
            at += 1
            if kind != "soft":
                last = kind
            if kind == "own" and name_end is None:
                name_end = at
        if "own" not in kinds and "other" in kinds:
            return  # another draft's
        begins = before.opens or (before.apart and "verb" in kinds)
        if not before.kinds & {"own", "verb"} and not begins:
            self.unsure = True  # «перевести дословно»: about the text, it seems
            return
        self.asked = True

        if "own" in kinds:
            sure = has_own or "other" not in before.kinds
        else:
            earlier = any(token.kind == "verb" for token in self.tokens[: before.first])
            sure = not self.others and not earlier
        sure = sure and not before.doubled and not inside
        head = [token.text for token in self.tokens[before.first : at] if token.kind != "soft"]
        shared = all(any(is_called(word, [other]) for word in head) for other in self.others)
        whole = self.only_drafts and shared
        opener = self.tokens[at] if at < len(self.tokens) else None
        if opener and last in LINK and opener.kind in ("colon", "quote"):
            colon = opener.kind == "colon"
            tail = self.said[opener.end if colon else opener.start :]
            self._take(tail, sure=sure, whole=whole and colon, named="own" in kinds)
            return
        start = self.tokens[(name_end or index + 1) - 1].end
        bare = _after_gap(self.said[start:])
        if bare is not None:
            self._take(bare, sure=False, whole=False, named="own" in kinds)

    def _unmarked(self) -> int | None:
        """«напиши Алишеру: где ты, дословно»; where the text starts, if there is one."""
        for index, token in enumerate(self.tokens):
            if token.kind not in ("colon", "quote"):
                continue
            lead = self._lead(index)
            if "marker" in lead.kinds or not ("verb" in lead.kinds or lead.opens):
                continue
            if "own" not in lead.kinds and (self.others or "verb" not in lead.kinds):
                continue
            colon = token.kind == "colon"
            tail = self.said[token.end if colon else token.start :].strip()
            if last := LAST.fullmatch(tail):
                self.asked = True
                text = re.sub(r"(?:,|\s[—–-])$", "", last["text"].rstrip()).rstrip()
                quoted = _quotation(text)
                exact = quoted is not None and not quoted[1]
                self.found.add(quoted[0] if quoted and exact else text, sure=exact and self.alone)
            self._take(tail, sure=False, whole=False, named=True)
            return token.start
        return None

    def _take(self, tail: str, *, sure: bool, whole: bool, named: bool) -> None:
        """Add what `tail` may give: a quotation it starts with or all of it."""
        tail = tail.strip()
        quoted = _quotation(tail)
        if quoted is None:
            self.found.add(tail, sure=sure and whole)
            return
        inner, rest = quoted
        if self._ends(rest, named=named):
            self.found.add(inner, sure=sure)
            return
        following = NEXT.match(rest)
        if following and (
            DEED.fullmatch(following["word"]) or is_called(following["word"], self.others)
        ):
            self.found.add(inner, sure=sure and not self.alone)
            self.found.add(tail, sure=False)
            return
        if whole and _loose(inner) == _loose(self.proposed):
            return  # the message says «Логотип» готов, the model only «Логотип»
        self.found.add(tail, sure=sure and whole)
        if not self.alone and rest.lstrip(" \t")[0] in ".,;\n":
            self.found.add(inner, sure=False)

    def _ends(self, rest: str, *, named: bool) -> bool:
        """Whether nothing of the text follows a quotation; `named`: the recipient is known."""
        allowed = {"soft", "marker"} | (set() if named else {"own", "filler"})
        start = len(self.said.rstrip()) - len(rest)
        return all(
            token.kind in allowed or token.text in ".\n"
            for token in self.tokens
            if start <= token.start < start + len(rest)
        )

    def _lead(self, index: int) -> _Lead:
        kinds: set[str] = set()
        first = index
        doubled = False
        while first and (kind := self.tokens[first - 1].kind) in COMMAND:
            if kind == "verb" and "verb" in kinds:
                doubled = True
                break
            kinds.add(kind)
            first -= 1
        opens = first == 0 or self.tokens[first - 1].kind == "stop"
        apart = any(
            "," in token.text or token.text.casefold() in ("и", "а")
            for token in self.tokens[first:index]
        )
        return _Lead(first, frozenset(kinds), opens=opens, apart=apart, doubled=doubled)


def _tokens(said: str, names: Sequence[str], others: Sequence[str]) -> list[_Token]:
    tokens = []
    for match in TOKEN.finditer(said):
        kind, text = match.lastgroup or "other", match[0]
        if kind == "other":
            kind = "sign"
        elif kind == "word":
            kind = _word_kind(text, names, others)
        tokens.append(_Token(kind, text, match.start(), match.end()))
    if others or any(token.kind == "own" for token in tokens):
        return tokens
    # «напиши Саше» for «Александр», «Павлу» for «Павел»: whom a verb is followed by.
    for index, token in enumerate(tokens):
        if token.kind != "verb":
            continue
        after = index + 1
        while after < len(tokens) and tokens[after].kind in ("soft", "filler", "marker"):
            after += 1
        if after < len(tokens) and tokens[after].kind == "word":
            whom = tokens[after]
            tokens[after] = _Token("own", whom.text, whom.start, whom.end)
        break
    return tokens


def _word_kind(word: str, names: Sequence[str], others: Sequence[str]) -> str:
    if re.fullmatch(VERB, word, re.IGNORECASE):
        return "verb"
    if is_called(word, names) or re.fullmatch(PRONOUN, word, re.IGNORECASE):
        return "own"
    if is_called(word, others):
        return "other"
    return "filler" if re.fullmatch(FILLER, word, re.IGNORECASE) else "word"


def _after_gap(rest: str) -> str | None:
    """The text after a command with no colon; None if a dash may be a part of it.

    «дословно — приду»: a separator. «дословно -5», or a list from a new line: the text.
    """
    gap = GAP.match(rest)
    text = rest[gap.end() :] if gap else rest
    dash = DASH.match(text)
    if dash is None or (gap and "\n" in gap[0]):
        return text
    after = text[dash.end() :]
    if after[:1].isdigit() or re.search(r"\n[ \t]*[—–-]", after):
        return None
    return after


def _quotation(text: str) -> tuple[str, str] | None:
    """The quotation `text` starts with, without its quotes, and what follows it."""
    closing = QUOTES.get(text[:1])
    if closing is None:
        return None
    depth = 1
    for at, char in enumerate(text[1:], start=1):
        if char == closing:
            depth -= 1
        elif char == text[0]:
            depth += 1
        if depth == 0:
            return text[1:at].strip(), text[at + 1 :]
    return None


def _close(text: str) -> str:
    """Case, spaces and quotes aside."""
    return " ".join(text.translate(QUOTE_SIGNS).casefold().replace("ё", "е").split())


def _loose(text: str) -> str:
    """The signs at the ends aside too."""
    return _close(text).strip(EDGES)
