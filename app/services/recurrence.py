"""Recurrence rules (RFC 5545 RRULE, ADR-009): checking them and finding dates.

A rule works on local days of the user; the time of day comes from the task. The rule
comes from the model, so its form is checked here strictly: `dateutil` reads some wrong
values as "every day" and never stops on others. `COUNT` is refused: every task counts
from its own due date, so it would never run out.
"""

import re
from collections.abc import Iterator
from datetime import MAXYEAR, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dateutil.rrule import rrule, rrulestr

from app.config import DUE_MAX_FUTURE_DAYS
from app.services.dates import on_day
from app.services.errors import InvalidInput

RULE_MAX_LENGTH = 200
CALENDAR_CYCLE = 400  # years
WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")

_DAY = r"(MO|TU|WE|TH|FR|SA|SU)"
_MONTH_DAY = r"-?([1-9]|[12]\d|3[01])"
_MONTH = r"([1-9]|1[0-2])"
_PATTERNS = {
    "FREQ": r"DAILY|WEEKLY|MONTHLY|YEARLY",
    "INTERVAL": r"[1-9]\d{0,2}",
    "BYDAY": rf"([+-]?[1-5])?{_DAY}(,([+-]?[1-5])?{_DAY})*",
    "BYMONTHDAY": rf"{_MONTH_DAY}(,{_MONTH_DAY})*",
    "BYMONTH": rf"{_MONTH}(,{_MONTH})*",
    "BYSETPOS": r"-?[1-9]\d?",
    "WKST": _DAY,
    "UNTIL": r"\d{8}(T\d{6}Z?)?",
}


def parse_rule(rule: str) -> dict[str, str]:
    """The rule's parts by name, in their order; raises InvalidInput if malformed."""
    rule = rule.strip().upper().removeprefix("RRULE:")
    if len(rule) > RULE_MAX_LENGTH:
        raise InvalidInput("recurrence rule is too long")
    parts: dict[str, str] = {}
    for item in rule.split(";"):
        name, _, value = item.partition("=")
        pattern = _PATTERNS.get(name)
        if pattern is None or name in parts or not re.fullmatch(pattern, value):
            raise InvalidInput("unsupported recurrence rule")
        parts[name] = value
    if "FREQ" not in parts:
        raise InvalidInput("recurrence rule needs FREQ")
    # «The first Monday» means something only within a month or a year.
    if parts["FREQ"] in ("DAILY", "WEEKLY") and re.search(r"\d", parts.get("BYDAY", "")):
        raise InvalidInput("a numbered weekday needs a monthly rule")
    return parts


def normalize_rule(rule: str, start: date) -> str:
    """The checked rule with its day written out, taken from `start` if it was not given.

    Without that, moving one task to another day would move all the next ones.
    """
    parts = parse_rule(rule)
    freq = parts["FREQ"]
    by_day = "BYDAY" in parts
    if freq == "WEEKLY" and not by_day and "BYMONTHDAY" not in parts:
        parts["BYDAY"] = WEEKDAY_CODES[start.weekday()]
    if freq == "YEARLY" and not by_day:
        parts.setdefault("BYMONTH", str(start.month))
    if freq in ("MONTHLY", "YEARLY") and not by_day:
        parts.setdefault("BYMONTHDAY", str(start.day))
    normalized = _join(parts)
    days = _days(normalized, start)
    if next(days, None) is None:
        raise InvalidInput("recurrence rule has no dates")
    # With UNTIL one date may be the last; without it the task would silently not repeat.
    if "UNTIL" not in parts and next(days, None) is None:
        raise InvalidInput("recurrence rule repeats too rarely")
    return normalized


def first_due(rule: str, now: datetime, zone: ZoneInfo) -> datetime:
    """The due date of a new task without one: the rule's first day from today on."""
    day = next(_days(rule, now.astimezone(zone).date()), None)
    if day is None:
        raise InvalidInput("recurrence rule has no dates")
    return on_day(None, False, day, zone)


def next_due(
    rule: str, due_at: datetime | None, has_time: bool, now: datetime, zone: ZoneInfo
) -> datetime | None:
    """The rule's first date after `due_at` that is still ahead; None if the rule has ended."""
    current = (due_at or now).astimezone(zone).date()
    for day in _days(rule, current):
        at = on_day(due_at, has_time, day, zone)
        if day > current and at > now:
            return at
    return None


def _join(parts: dict[str, str]) -> str:
    return ";".join(f"{name}={value}" for name, value in parts.items())


def _days(rule: str, start: date) -> Iterator[date]:
    """Days of the rule from `start` on, inclusive, within the years a due date may be in."""
    parts = parse_rule(rule)
    until = parts.pop("UNTIL", None)
    last = start + timedelta(days=DUE_MAX_FUTURE_DAYS)
    try:
        if until is not None:
            last = min(last, datetime.strptime(until[:8], "%Y%m%d").date())
        # `dateutil` looks for a rule that never matches, like 30 February, up to the year
        # 9999, for seconds. The calendar repeats every 400 years, weekdays included, so
        # the same days are counted close to that end.
        shift = (MAXYEAR - last.year) // CALENDAR_CYCLE * CALENDAR_CYCLE
        first = datetime.combine(_shifted(start, shift), time.min)
        days = rrulestr(_join(parts), dtstart=first)
    except (ValueError, IndexError):
        raise InvalidInput("unsupported recurrence rule") from None
    assert isinstance(days, rrule)  # one rule, not a set
    limited = days.replace(until=datetime.combine(_shifted(last, shift), time.min))
    return (_shifted(moment.date(), -shift) for moment in limited)


def _shifted(day: date, years: int) -> date:
    """The day `years` later; a multiple of CALENDAR_CYCLE, so 29 February exists there too."""
    return day.replace(year=day.year + years)
