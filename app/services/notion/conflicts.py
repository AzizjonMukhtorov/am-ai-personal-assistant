"""Which of two changes of one property wins: the later one (F-52).

Only a property that the bot has yet to send can be changed on both sides. Notion does not say
which properties of a page were edited, so the page is compared with what the bot had: a value
the bot has had since it last sent the property is not an edit. Nor does Notion say when each
was edited: there is one time for the page, cut to the minute. In the same minute the bot,
the source of truth, wins.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from app.db.models import ActionLog, NotionOutbox
from app.services.notion import queued


def owner_wins(
    name: str,
    values: Mapping[str, Any],
    edited_at: datetime | None,
    rows: list[NotionOutbox],
    logged: list[ActionLog],
    left: Mapping[int, set[str]],
) -> bool:
    """Whether the value of the page is applied over the one the bot has yet to send.

    `values` are the columns the page would change, `edited_at` is when the page was edited.
    """
    logs = queued.behind(name, rows, logged, left)
    if not logs or edited_at is None:
        return False
    if edited_at <= max(log.created_at for log in logs).replace(second=0, microsecond=0):
        return False
    return not any(_shows(values, snapshot) for snapshot in _had(logs[0], logged))


def _had(first: ActionLog, logged: Sequence[ActionLog]) -> list[Mapping[str, Any]]:
    """What the record was before the first unsent change and after every change since."""
    found = [first.before] + [log.after for log in logged if log.id >= first.id]
    return [snapshot for snapshot in found if snapshot]


def _shows(values: Mapping[str, Any], snapshot: Mapping[str, Any]) -> bool:
    return all(_same(column, value, snapshot.get(column)) for column, value in values.items())


def _same(column: str, value: Any, had: Any) -> bool:
    """Whether a value of the page is the one of a logged snapshot."""
    if value is None or had is None:
        return value is None and not had
    if isinstance(value, datetime):
        # Notion shows minutes.
        return value.replace(second=0, microsecond=0) == datetime.fromisoformat(had).replace(
            second=0, microsecond=0
        )
    if column == "project_ids":
        return sorted(value) == sorted(had)
    if column == "description":
        return bool(value == (had.strip() or None))
    if column == "title":
        return bool(value == had.strip())
    if column == "name":
        return bool(value == " ".join(had.split()))
    return bool(value == had)  # a choice is logged as its value, which it equals
