"""The owner's own words for a «дословно» draft, cut out of the owner's message (ADR-036).

The message shows where the text starts: a command of known words («напиши Алишеру
дословно»), then a colon, a quotation or the text itself. The text goes on to the end of
the message, or of a quotation followed only by what is known not to be a part of it.

So a command gives one text, the longest it can be. Where its bounds are clear, the
model's version does not matter. Where they are not, the model's version must be the same
text: a shorter one never confirms a part. Anything else is `NotVerbatim`: a question costs
less than a text the owner did not write.
"""
# ruff: noqa: RUF001 - Russian words, quotes and dashes.

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.services.errors import NotVerbatim
from app.services.messages.service import is_called, same_name

# The words that ask for the owner's own text; «не дословно» does not.
MARKER = r"(?<!не )(?<!\w)(?:дословно|слово в слово)(?!\w)"
AS_IS = r"без (?:изменений|правок|исправлений)"
# «(дословно)», «дословно (без изменений)»: one marker with its brackets.
MARKED = rf"(?:\({MARKER}(?:,? {AS_IS})?\)|{MARKER}(?:\s*\({AS_IS}\))?)"
MONTHS = r"января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
DATE = r"\d{1,2}\.\d\d(?:\.(?:\d{4}|\d\d))?"
VERB = r"(?:напиши|передай|отправь|скажи|сообщи|ответь|пошли|подготовь|составь)(?:те)?"
# What a command may have besides the verb, the recipient and the marker.
FILLER = (
    r"пожалуйста|нет|сообщени[ея]м?|текст|черновик|мо[ийюяе]|мое|моё|моей|моему|моим|слова"
    r"|в|во|на|к|и|а|для|через|минут\w*|полчаса|также|ещё|еще|потом|затем|группу|группе|чат|телеграм\w*"
    r"|сегодня|завтра|послезавтра|утром|днём|днем|вечером|утра|вечера|час\w*|\d{1,2}(?::\d\d)?"
    rf"|{DATE}|{MONTHS}|\d{{4}}|года?|числа|день|дня|дней|недел[юяиь]|неделе|месяц\w*"
    r"|после|до|обеда?|обеду|ночью|ночи|полдень|полночь|полудня|полудню|конце|начале|выходные"
    r"|следующей|следующую|следующем"
    r"|следующее|следующий|это|вот|так|такое|такой"
    r"|понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье"
)
# «дословно вот это: …»: with a colon these words belong to the command. One short word does
# not have to: «это: кабинет 3» may be the text.
INTRO = r"следующ\w+|это|вот|так|такое|такой|сообщение|текст|слова|пожалуйста"
SHORT = frozenset({"это", "вот", "так", "такое", "такой"})
PRONOUN = r"ему|ей|им"
QUOTES = {"«": "»", "“": "”", "„": "“", '"': '"'}
TOKEN = re.compile(
    rf"(?P<marker>{MARKED})"
    rf"|(?P<word>\d{{1,2}}:\d\d(?!\d)|{DATE}(?![\w.]\w|\w)|\w+)"
    r"|(?P<sign>(?<=\s):['-]?[)(|/\\*DdPp3](?!\w))"  # a smile, not a colon
    r"|(?P<soft>[ \t,@—–-]+)|(?P<colon>:)|(?P<quote>[«“„\"])|(?P<stop>[.!?;…\n])|(?P<other>.)",
    re.IGNORECASE | re.DOTALL,
)
# Between the command and a text with no colon: «дословно, приду», «дословно. Приду».
GAP = re.compile(r"(?:[ \t]*[,.](?=\s))?\s*")
DASH = re.compile(r"[—–-][ \t]+")
CLOCK = r"\d{1,2}(?:[:.]\d\d)?(?:\s+(?:час(?:а|ов)?|утра|дня|вечера|ночи))*"
TIME = (
    r"(?:(?:на\s+)?(?:сегодня|завтра|послезавтра)|утром|дн[её]м|вечером|ночью"
    r"|в\s+(?:полдень|полночь|час\s+дня|обед)|после\s+обеда|на\s+следующей\s+неделе"
    r"|во?\s+(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)"
    r"|через\s+(?:\d+\s+)?(?:полчаса|минут\w*|час\w*|день|дня|дней|недел\w+|месяц\w*)"
    rf"|(?:\d{{1,2}}\s+(?:{MONTHS})|{DATE})(?:\s+\d{{4}}(?:\s+года)?)?|в\s+{CLOCK}|\d{{1,2}}:\d\d)"
)
# After a quotation: when to send it and other words of the command, not of the text.
AFTER = re.compile(rf"(?:[\s,.—–-]*(?:{TIME}|{MARKED}|пожалуйста)(?!\w))*", re.IGNORECASE)
# Between two names of one command.
LINKED = re.compile(r"\s*,?\s*(?:(?:и|а|также|ещё|еще)\s+)*", re.IGNORECASE)
# After a quotation: a new clause, maybe about the next thing the owner asks for.
NEXT = re.compile(
    r"(?=\s*[.,;\n]|\s+(?:и|а|но|ещё|еще|также|потом|затем|плюс)\s)"
    r"[\s.,;—–-]*(?:(?:и|а|но|ещё|еще|также|потом|затем|плюс)\s+)*(?P<word>\w+)",
    re.IGNORECASE,
)
DEED = re.compile(
    r"(?:запиш|запомни|созда|добав|напомни|постав|перенес|удали|закрой|отмет|найди|покажи"
    r"|измени|сделай|заведи|задач)\w*",
    re.IGNORECASE,
)
# «…: где ты, дословно»: the last word is set off from the text, so it is a request.
LAST = re.compile(
    rf"(?P<text>.*(?:[,.!?…;)»”\"\n]|\s[—–-]))\s*{MARKED}[\s.!]*", re.IGNORECASE | re.DOTALL
)
# Ignored when the model's version is compared with a fragment of the message.
EDGES = " .,!?;:—–-…"
QUOTE_SIGNS = str.maketrans("", "", '«»"“”„')

COMMAND = frozenset({"marker", "verb", "own", "other", "filler", "soft"})
BETWEEN = frozenset({"soft", "filler", "stop", "marker"})  # what may part two drafts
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
        self.names = names
        self.others = others
        self.only_drafts = only_drafts
        # Two texts for one person: only the model can tell which draft is which.
        self.repeated = any(same_name(other, name) for other in others for name in names)
        self.tokens = _tokens(said, names, others)
        self.has_marker = any(token.kind == "marker" for token in self.tokens)
        self.sure: set[str] = set()
        self.possible: set[str] = set()
        self.taken = 0  # up to here the message is a text already found
        self.asked = False
        self.unsure = False

    def run(self) -> None:
        if self._listed():
            return
        for index, token in enumerate(self.tokens):
            if token.kind == "marker":
                self._marked(index)
            elif token.kind in ("colon", "quote") and token.start >= self.taken:
                self._unmarked(index)

    def chosen(self) -> str | None:
        self.sure.discard("")
        texts = self.sure | self.possible
        for form in (_close, _loose):  # «готово» is not «готово?» if the message has both
            wanted = form(self.proposed)
            matching = [text for text in texts if wanted and form(text) == wanted]
            if matching:
                return matching[0] if len(matching) == 1 else None
        return next(iter(self.sure)) if len(self.sure) == 1 and not self.repeated else None

    def _marked(self, index: int) -> None:
        """«напиши Алишеру дословно …», «дословно напиши Алишеру: …»."""
        before = self._lead(index)
        kinds = set(before.kinds) | {"marker"}
        named_before = "own" in before.kinds
        last = name = index  # the last word that is surely the command's, the last name
        at = index + 1
        while at < len(self.tokens) and (kind := self.tokens[at].kind) in COMMAND:
            if kind == "verb" and "verb" in kinds:
                break
            if kind in ("own", "other"):
                if named_before or not self._joins(index, at):
                    break
                name = at
            kinds.add(kind)
            if kind in LINK:
                last = at
            at += 1
        if "own" not in kinds and "other" in kinds:
            # Another draft's; «дословно напиши Анвару …, Алишеру …» may be about this one too.
            self.unsure = self.unsure or not before.kinds & {"own", "other"}
            return
        begins = before.opens or (before.apart and "verb" in kinds)
        if not before.kinds & {"own", "verb"} and not begins:
            self.unsure = True  # «перевести дословно»: about the text, it seems
            return
        self.asked = True
        if self.tokens[index].start < self.taken:
            return

        if self._begun(before):
            self.taken = len(self.said)  # «передай Анвару скажи ему дословно: …»
            return
        if "own" in kinds:
            sure = named_before or "other" not in before.kinds
        else:
            earlier = any(token.kind == "verb" for token in self.tokens[: before.first])
            sure = not self.others and not earlier
        sure = sure and not before.doubled
        head = [token.text for token in self.tokens[before.first : at] if token.kind != "soft"]
        shared = all(any(is_called(word, [other]) for word in head) for other in self.others)
        whole = sure and self.only_drafts and shared
        named = "own" in kinds
        bare = self.tokens[name if name != index else last].end
        start = self._opening(last, at)
        if start is None:
            text = _after_gap(self.said[bare:])
            if text is None:
                self.taken = len(self.said)
            else:
                self._take(len(self.said) - len(text), sure=False, whole=False, named=named)
            return
        # «дословно вот это: …»: the words before the colon may be the text's too.
        if bare != self.tokens[last].end or at - last > 2:
            self.possible.add(self.said[bare:].lstrip(" \t\n,.—–-").rstrip())
        self._take(start, sure=sure, whole=whole, named=named)

    def _unmarked(self, index: int) -> None:
        """«напиши Алишеру: где ты, дословно»."""
        lead = self._lead(index)
        if "marker" in lead.kinds or not ("verb" in lead.kinds or lead.opens):
            return
        if "own" not in lead.kinds and (self.others or "verb" not in lead.kinds):
            return
        last = max(at for at in range(index) if self.tokens[at].kind in LINK)
        start = self._opening(last, index)
        if start is None or self._begun(lead):
            self.taken = len(self.said)  # the text may have started before
            self.asked = self.asked or LAST.fullmatch(self.said) is not None
            return
        ending = LAST.fullmatch(self.said[start:])
        if ending is None:
            self._take(start, sure=False, whole=False, named=True)
            return
        self.asked = True
        text = re.sub(r"(?:,|\s[—–-])$", "", ending["text"].rstrip())
        alone = self.only_drafts and not self.others
        self._take(start, sure=alone, whole=False, named=True, end=start + len(text))

    def _begun(self, lead: _Lead) -> bool:
        """«передай Анвару скажи ему …»: the text may have started before this command."""
        if lead.opens or lead.apart:
            return False
        before = [token.kind for token in self.tokens[: lead.first]]
        told = "verb" in before and "own" in before[before.index("verb") :]
        return lead.doubled or (told and not self.others)

    def _listed(self) -> bool:
        """«дословно напиши Анвару «…», Алишеру «…»»: one word for every quotation."""
        index = next((i for i, token in enumerate(self.tokens) if token.kind == "marker"), None)
        if index is None or not self.others:
            return False
        lead = self._lead(index)
        at = index + 1
        while at < len(self.tokens) and self.tokens[at].kind in ("soft", "filler", "verb", "colon"):
            at += 1
        verbs = lead.kinds | {token.kind for token in self.tokens[index:at]}
        if lead.kinds & {"own", "other"} or not lead.opens or "verb" not in verbs:
            return False
        called: list[str] = []
        texts: set[str] = set()
        count = 0
        while True:
            whom = []
            while at < len(self.tokens) and self.tokens[at].kind in COMMAND | {"colon", "stop"}:
                if self.tokens[at].kind in ("own", "other"):
                    whom.append(self.tokens[at])
                at += 1
            quoted = (
                _quotation(self.said[self.tokens[at].start :]) if at < len(self.tokens) else None
            )
            if not whom or quoted is None:
                return False
            called += [token.text for token in whom]
            count += 1
            if quoted[0] and any(token.kind == "own" for token in whom):
                texts.add(quoted[0])
            end = len(self.said) - len(quoted[1])
            at = next((i for i, t in enumerate(self.tokens) if t.start >= end), len(self.tokens))
            kinds = (t.kind for t in self.tokens[at:] if t.kind not in BETWEEN)
            if next(kinds, None) not in ("own", "other"):
                break
        everyone = all(any(is_called(word, [other]) for word in called) for other in self.others)
        if count < 2 or not texts or not everyone or not self._explained(end, named=True):
            return False
        self.asked = True
        self.sure = texts
        return True

    def _joins(self, index: int, at: int) -> bool:
        """Whether the name at `at` goes on with the names after the marker at `index`.

        «Анвару Каримову», «Анвару и Алишеру» do; in «Анвару Анвар: я тут» the text begins.
        """
        names = [i for i in range(index, at) if self.tokens[i].kind in ("own", "other")]
        if not names:
            return True
        between = self.said[self.tokens[names[-1]].end : self.tokens[at].start]
        if not between.isspace():
            again = any(self.tokens[i].kind == "own" for i in names)
            return bool(LINKED.fullmatch(between)) and not (again and self.tokens[at].kind == "own")
        run = [at]
        while run[-1] - 2 in names:
            run.append(run[-1] - 2)
        words = [self.tokens[i].text for i in run]
        known = [*self.names, *self.others]
        as_is = [any(same_name(word, own) for own in _words(known)) for word in words]
        # «Анвару Каримов: я тут»: not the same case. «Анвару ака» is: «ака» has no cases.
        if as_is[0] and not all(as_is) and re.search(r"[бвгджзклмнпрстфхцчшщ]$", words[0], re.I):
            return False
        return _one_name(words, known)

    def _opening(self, last: int, at: int) -> int | None:
        """Where the text of a command with a colon or a quotation starts.

        `last` is the last sure word of the command, `at` the token after it. None if other
        words stand between: «дословно завтра в 9: встреча» is all the text.
        """
        if at == len(self.tokens):
            return None
        opener = self.tokens[at]
        between = [token for token in self.tokens[last + 1 : at] if token.kind != "soft"]
        if opener.kind == "quote" and not between:
            return opener.start
        intro = all(re.fullmatch(INTRO, token.text, re.IGNORECASE) for token in between)
        short = [token.text.casefold() in SHORT for token in between]
        if short == [True]:
            return None
        # «дословно следующее это: кабинет 3»; in «вот это: …» both words are the command's.
        if short[-2:] == [False, True] and between[-1].text.casefold() == "это":
            return None
        return opener.end if opener.kind == "colon" and intro else None

    def _take(
        self, start: int, *, sure: bool, whole: bool, named: bool, end: int | None = None
    ) -> None:
        """Add the text from `start`: a quotation if nothing of the text follows it, or all.

        `sure`: the model's version does not matter for a quotation, `whole`: for all.
        """
        end = len(self.said) if end is None else end
        text = self.said[start:end].strip()
        start = self.said.find(text, start)
        quoted = _quotation(text)
        if quoted is not None:
            after = start + len(text) - len(quoted[1])
            if self._explained(after, named=named, end=end):
                self.taken = after
                (self.sure if sure else self.possible).add(quoted[0])
                return
        self.taken = len(self.said)
        if quoted is not None and _loose(quoted[0]) == _loose(text):
            return  # «привет»!: the model's version cannot tell one from the other
        # «Логотип» готов: all of it, but only if the model says so too.
        (self.sure if whole and quoted is None else self.possible).add(text)

    def _explained(self, start: int, *, named: bool, end: int | None = None) -> bool:
        """Whether what follows a quotation is known: a time, the recipient, another thing."""
        rest = AFTER.sub("", self.said[start:end], count=1)
        if not named:
            offset = len(self.said[:end]) - len(rest)
            for token in self.tokens:
                if token.start < offset:
                    continue
                if token.kind not in ("soft", "filler", "own"):
                    break
                if token.kind == "own":
                    rest = self.said[token.end : end]
            rest = AFTER.sub("", rest, count=1)
        if not rest.strip(" \t\n,.@—–-"):
            return True
        following = NEXT.match(rest)
        if following is None:
            return False
        if not self.only_drafts and DEED.fullmatch(following["word"]):
            return True
        offset = len(self.said[:end]) - len(rest) + following.start("word")
        for token in self.tokens:
            if token.start >= offset and token.kind not in ("soft", "filler", "verb", "marker"):
                return token.kind == "other" or (token.kind == "own" and self.repeated)
        return False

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
    # «напиши Павлу» for «Павел»: whom a verb is followed by. After «дословно» the word may
    # be the first of the text, so there it must be like the name.
    for index, token in enumerate(tokens):
        if token.kind != "verb":
            continue
        after = index + 1
        while after < len(tokens) and tokens[after].kind in ("soft", "filler", "marker"):
            after += 1
        if after < len(tokens) and tokens[after].kind == "word":
            whom = tokens[after]
            marked = any(before.kind == "marker" for before in tokens[:after])
            if not marked or _skeleton(whom.text) in map(_skeleton, _words(names)):
                tokens[after] = _Token("own", whom.text, whom.start, whom.end)
        break
    return tokens


def _words(names: Sequence[str]) -> list[str]:
    return [word for name in names for word in re.findall(r"\w+", name)]


def _skeleton(word: str) -> str:
    """The consonants: the same in «Павел» and «Павлу»."""
    return re.sub(r"[аеёиоуыэюяьй]", "", word.casefold())


def _one_name(words: Sequence[str], names: Sequence[str]) -> bool:
    """Whether the words are different words of one name: «Анвару Каримову»."""
    return any(_fits(words, re.findall(r"\w+", name)) for name in names)


def _fits(words: Sequence[str], own: Sequence[str]) -> bool:
    if not words:
        return True
    return any(
        is_called(words[0], [word]) and _fits(words[1:], [*own[:at], *own[at + 1 :]])
        for at, word in enumerate(own)
    )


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
