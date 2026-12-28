"""Which of two changes of one property wins: the later one (F-52).

Only a property that the bot has yet to send can be changed on both sides. Notion does not say
which properties of a page were edited, so the page is compared with what the bot had: a value
the bot has had since it last sent the property, or since it last took one from the page, is
not an edit. Nor does Notion say when each
was edited: there is one time for the page, cut to the minute. In the same minute the bot,
the source of truth, wins.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from app.db.models import ActionLog, NotionOutbox
from app.notion import mapping
from app.services.notion import queued


def owner_wins(
    name: str,
    values: Mapping[str, Any],
    edited_at: datetime | None,
    rows: list[NotionOutbox],
    logged: list[ActionLog],
    left: Mapping[int, set[str]],
    linkable: Collection[int] = (),
) -> bool:
    """Whether the value of the page is applied over the one the bot has yet to send.

    `values` are the columns the page would change, `edited_at` is when the page was edited,
    `linkable` are the projects whose links the page can show.
    """
    logs = queued.behind(name, rows, logged, left)
    if not logs or not edited_since(max(log.created_at for log in logs), edited_at):
        return False
    return not any(_shows(values, snapshot, linkable) for snapshot in _had(logs[0], logged, values))


def edited_since(moment: datetime, edited_at: datetime | None) -> bool:
    """Whether the page was edited in a later minute."""
    return edited_at is not None and edited_at > moment.replace(second=0, microsecond=0)


def written_anew(
    name: str,
    values: Mapping[str, Any],
    edited_at: datetime | None,
    stale_since: datetime,
    rows: list[NotionOutbox],
    logged: list[ActionLog],
    left: Mapping[int, set[str]],
    linkable: Collection[int] = (),
) -> bool:
    """Whether the owner wrote the value in a field that came back with old values (F-54).

    The page has to be edited after `stale_since` and after the changes the bot has yet to
    send. That edit may be of another property, so a value the record has ever had is an old
    one.
    """
    behind = [log.created_at for log in queued.behind(name, rows, logged, left)]
    if not edited_since(max([stale_since, *behind]), edited_at):
        return False
    had = [snapshot for log in logged for snapshot in (log.before, log.after) if snapshot]
    return not any(_shows(values, snapshot, linkable) for snapshot in had)


def projects_had(
    rows: list[NotionOutbox], logged: list[ActionLog], left: Mapping[int, set[str]]
) -> set[int]:
    """Projects the task had since its links were last sent; none if they are sent."""
    logs = queued.behind(mapping.PROJECTS, rows, logged, left)
    if not logs:
        return set()
    return {
        project_id
        for snapshot in _had(logs[0], logged, ["project_ids"])
        for project_id in snapshot.get("project_ids") or ()
    }


def _had(
    first: ActionLog, logged: Sequence[ActionLog], columns: Collection[str]
) -> list[Mapping[str, Any]]:
    """What the record was before the first unsent change and after every change since.

    Once a value was taken from the page, the page showed that one: what was before it can
    only be there again if the owner put it back.
    """
    found = [first.before]
    for log in logged:
        if log.id < first.id:
            continue
        if set(columns) <= set((log.after or {}).get(queued.FROM_NOTION, ())):
            found = []
        found.append(log.after)
    return [snapshot for snapshot in found if snapshot]


def _shows(
    values: Mapping[str, Any], snapshot: Mapping[str, Any], linkable: Collection[int]
) -> bool:
    return all(
        _same(column, value, snapshot.get(column), linkable) for column, value in values.items()
    )


def _same(column: str, value: Any, had: Any, linkable: Collection[int]) -> bool:
    """Whether a value of the page is the one of a logged snapshot."""
    if value is None or had is None:
        return value is None and not had
    if isinstance(value, datetime):
        # Notion shows minutes.
        return value.replace(second=0, microsecond=0) == datetime.fromisoformat(had).replace(
            second=0, microsecond=0
        )
    if column == "project_ids":
        # The page says nothing of the projects it cannot show.
        return set(value) & set(linkable) == set(had or ()) & set(linkable)
    if column == "description":
        return bool(value == (had.strip() or None))
    if column == "title":
        return bool(value == had.strip())
    if column == "name":
        return bool(value == " ".join(had.split()))
    return bool(value == had)  # a choice is logged as its value, which it equals
