"""Whether a reply of the model about a prayer, given without a tool call, may be shown.

The model is not told the times of the prayers and marks nothing in words, so a reply is judged
by what it says, whatever the question was:

- a clock time or the minutes until a prayer are made up, and are never shown;
- a message about Asr itself («прочитал аср», «аср уже начался?») needs a call, in whatever
  words it is said. Without one only a question about what is missing, a refusal or the advice
  to press a button is an answer;
- a talk is what the model may have: a general question («что такое аср»), a prayer that is
  only mentioned («книга о намазе», «встреча после асра») or missed.
"""
# ruff: noqa: RUF001, RUF002, RUF003 - Russian words of the prayers.

import re

from app.ai.prompts import claims_action, names_button

_NAMED = re.compile(
    r"\b(?:(?:фаджр|зухр|аср|магриб)(?:а|у|ом|е)?|иш(?:[аиуе]|[ео]й)|джум(?:[аыуе]|[ео]й))\b",
    re.IGNORECASE,
)
_PRAYER = re.compile(
    _NAMED.pattern + r"|\b(?:намаз(?:а|у|ом|е|ы|ов|ам|ами|ах)?|молитв\w*|джамаат\w*)\b",
    re.IGNORECASE,
)

# --- a time in a reply ------------------------------------------------------------------------

_NUMBER = (
    r"(?:\d{1,2}|час|два|две|двух|три|тр[её]х|четыре|четыр[её]х|пять|пяти|шесть|шести|семь|семи"
    r"|восемь|восьми|девять|девяти|десять|десяти|одиннадцать|одиннадцати|двенадцать|двенадцати)"
)
_CLOCK = re.compile(
    r"(?<![\d.:])(?:[01]?\d|2[0-3])[:.][0-5]\d(?![\d.:]*\d)"
    r"|\b(?:в|во|к|ко|около|до|после|с)\s+" + _NUMBER + r"(?=\s*(?:[.,;!?)]|$)"
    r"|\s+(?:утра|дня|вечера|ночи|час(?:а|ов)?)\b)"
    r"|\bполовин[аеу]\s+\w+(?:го|ого)\b|\bбез\s+(?:четверти|" + _NUMBER + r")\s+\w+",
    re.IGNORECASE,
)
_MINUTES = re.compile(r"\b(?:минут\w*|полчаса|час(?:а|ов|ик\w*)?)\b", re.IGNORECASE)
# How long something lasts, or a rule counted from an event: not a time of today.
_LASTS = re.compile(
    r"\b(?:длит\w*|продолжа\w+|занима\w+|за\s+[^,.!?]*\s(?:до|после)"
    r"|(?:через|спустя)\s+[^,.!?]*\sпосле)\b",
    re.IGNORECASE,
)
# «Коран, 17:78» is a verse.
_VERSE = re.compile(r"\b(?:коран\w*|сур\w{1,2}|аят\w*)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?:[^.!?\n]|(?<=\d)\.(?=\d))+[.!?]*")

# --- what the owner said ----------------------------------------------------------------------

_QUOTED = re.compile(r"«[^»]*»|\"[^\"]*\"")
_CLAUSE = re.compile(r"[^,;.!?\n]+")
_GENERAL = re.compile(
    r"^\W*(?:[аи]\s+)?(?:что|почему|зачем|кто|(?:в\s+)?ч[её]м|какие|расскажи\w*|объясни\w*"
    r"|(?:можно|нужно|надо)(?!\s+(?:ли\s+)?(?:ещ[её]|уже|сейчас))"
    r"|как(?!\s+(?:скоро|долго|там|много)))\b(?!\s+(?:там|с|по)\b)"
    r"|\bсколько\s+(?:\w+\s+)?(?:ракаат|суннат|раз)\w*"
    r"|^\W*в\s+каком\s+(?!часу)|\b(?:любл\w+|нрав\w+|обязател\w+)\b"
    # «Когда появился аср», but not «когда начался аср».
    r"|\bкогда\s+(?:\w+\s+)?(?!нач|наступ|законч|был)\w{3,}(?:л|ла|ли|ло|лся|лась|лось|лись)\b",
    re.IGNORECASE,
)
# Not read: «не прочитал аср», «проспал фаджр».
_MISSED = re.compile(
    r"\bне\s+(?!забы)(?:успе\w+|\w+(?:л|ла|ли|н|на|ю))\b|(?<!не )\bзабы\w+"
    r"|\b(?:бы|если|пропу\w+|просп\w+|опоздал[аи]?)\b",
    re.IGNORECASE,
)
# A prayer that is only mentioned: «о намазе», «после асра», «для намаза».
_MENTIONED = re.compile(
    r"\b(?:об?|про|за|под|перед|после|до|от|из|с|со|к|ко|в|во|на|для|из-за)\s+(?:\w+\s+)?(?:"
    + _PRAYER.pattern
    + ")",
    re.IGNORECASE,
)
# …except in «долго ещё до асра», «успею на магриб», «был на джуме».
_LEFT_OR_WENT = re.compile(
    r"\b(?:сколько|долго|ещ[её]|остал\w+)\b.*\bдо\b|\b(?:успе\w+|остал\w+|был[аи]?|сходил[аи]?)\b.*\bна\b",
    re.IGNORECASE,
)
# «Намаз» without a name is mostly talked about; these are a mark and a question of its time.
_READ = re.compile(
    r"\b(?:(?:про|от)чита|соверши|выполни|исполни|восполни|сдела|закончи)(?:л|ла|ли)\b"
    r"|\b(?:проч[её]л|прочла)\b|\b(?:прочит|соверш|выполн|исполн|восполн|сдел)[аеё]н[аоы]?\b",
    re.IGNORECASE,
)
_PRAYED = re.compile(r"\bпомолил(?:ся|ась|ись)\b", re.IGNORECASE)
_NEXT = re.compile(
    r"\b(?:(?:во|через|до)\s+сколь\w+|сколько\s+(?:\w+\s+){0,3}(?:до|осталось)"
    r"|долго\s+(?:\w+\s+)?до|(?:скоро|когда)\s+(?:\w+\s+)?(?:намаз|джамаат)\w*\W*$"
    r"|(?:сейчас\s+(?:время\s+)?как\w+|как\w+\s+сейчас)\s+(?:намаз|молитв)\w*"
    r"|(?:врем\w+|расписани\w+|следующ\w+|ближайш\w+)\s+(?:намаз|молитв|джамаат)\w*)\b",
    re.IGNORECASE,
)
_JAMAAT = re.compile(r"\bджамаат\w*", re.IGNORECASE)
_SET = re.compile(
    r"\b(?:теперь|постав\w+|измени\w*|поменя\w+|смени\w*|сдвин\w+|перенес\w+|установи\w*)\b",
    re.IGNORECASE,
)

# --- what answers it without a call -----------------------------------------------------------

_ASKS = re.compile(r"\?\s*$|\b(?:уточни|назови|напиши|скажи|укажи)(?:те)?\b", re.IGNORECASE)
# What may be missing: the prayer, the day, the time. «Чем ещё помочь?» asks for nothing.
_MISSING = re.compile(
    r"\b(?:как(?:ой|ая|ую|ое|ие|их|ого|ому|ом)|котор\w+)\b.*(?:"
    + _PRAYER.pattern
    + r"|\b(?:день|дня|дню|время)\b)"
    r"|^\W*(?:а\s+)?как(?:ой|ая|ую|ие|ого)(?:\s+(?:именно|из\s.*))?\W*$"
    r"|\b(?:вчера\w*|вовремя|каза|во сколько|когда)\b",
    re.IGNORECASE,
)
# What the bot cannot do; «не забывайте» and «нет ничего лучше» are praise.
_REFUSES = re.compile(
    r"\bне\s+(?:мог(?:у|ла?)?|можем|умею|удалось|получ\w+|вышло|понял[аи]?|знаю|вижу"
    r"|наш[её]л|нашла|отме[тч]\w*|записа\w+|сохран\w+|измен\w+)\b"
    r"|\b(?:нельзя|невозможно)\s+(?:\w+\s+){0,3}(?:отме\w+|снять|запис\w+|сохран\w+|измен\w+"
    r"|узнать|определить)\b|\bвыключен\w*",
    re.IGNORECASE,
)


def leaves_prayer(said: str, answer: str) -> bool:
    """Whether a reply without a tool call to what the owner said must not be shown."""
    if _tells_time(said, answer):
        return True
    if not _needs_call(said):
        return False
    answers = (
        any(_ASKS.search(part) and _MISSING.search(part) for part in _SENTENCE.findall(answer))
        or _REFUSES.search(answer)
        or names_button(answer)
    )
    return claims_action(answer) or not answers


def _tells_time(said: str, answer: str) -> bool:
    """Whether the reply names a time of a prayer; the model can only have made it up."""
    if not any(_PRAYER.search(text) or _PRAYED.search(text) for text in (said, answer)):
        return False
    known = set(_CLOCK.findall(said))
    for sentence in _SENTENCE.findall(answer):
        times = set(_CLOCK.findall(sentence))
        # «Напомнить в 16:00 сегодня?» repeats the time the owner named.
        repeated = sentence.rstrip().endswith("?") and times <= known
        if times and not repeated and not _VERSE.search(sentence):
            return True
        if _MINUTES.search(_CLOCK.sub(" ", sentence)) and not _LASTS.search(sentence):
            return True
    return False


def _needs_call(said: str) -> bool:
    """Whether the owner made a mark, set a jamaat or asked about the time of a prayer."""
    return any(map(_is_request, _CLAUSE.findall(_QUOTED.sub(" ", said))))


def _is_request(clause: str) -> bool:
    if _GENERAL.search(clause) or _MISSED.search(clause):
        return False
    if _PRAYED.search(clause) or _NEXT.search(clause):
        return True
    if _JAMAAT.search(clause) and (_CLOCK.search(clause) or _SET.search(clause)):
        return True
    itself = clause if _LEFT_OR_WENT.search(clause) else _MENTIONED.sub(" ", clause)
    if _NAMED.search(itself):
        return True
    return re.search(r"\bнамаз(?:ы|ов)?\b", itself, re.I) is not None and bool(_READ.search(itself))
