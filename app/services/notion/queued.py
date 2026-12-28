"""Which page properties the queued and logged changes stand for.

Used by the queue that sends them (F-50) and by the poll that must not overwrite what is
still to be sent (F-51).
"""

from collections.abc import Mapping
from datetime import datetime

from app.db.models import ActionLog, NotionOutbox
from app.notion import mapping
from app.services.notion.repository import REFILL, RELINK, STALE, TRASHED, UNSENT

# In place of a property: the page is moved to the trash or back (F-52). The owner reads it
# when Notion refuses the return.
TRASH = "возврат из корзины"

# Column of the logged snapshot -> property of the page. «Создана» is only ever created.
TASK_PROPERTIES = {
    "title": mapping.TITLE,
    "description": mapping.DESCRIPTION,
    "status": mapping.STATUS,
    "priority": mapping.PRIORITY,
    "kind": mapping.KIND,
    "category_id": mapping.CATEGORY,
    "project_ids": mapping.PROJECTS,
    "due_at": mapping.DUE,
    "due_has_time": mapping.DUE,
    "source": mapping.SOURCE,
    "completed_at": mapping.COMPLETED,
    "archived_at": TRASH,
}
PROJECT_PROPERTIES = {
    "name": mapping.TITLE,
    "aliases": mapping.ALIASES,
    "default_category_id": mapping.CATEGORY,
    "status": mapping.STATUS,
    "description": mapping.DESCRIPTION,
}
NAMES = {"task": TASK_PROPERTIES, "project": PROJECT_PROPERTIES}
# Key of a logged `after`: the columns whose values came from the page itself (F-51).
FROM_NOTION = "from_notion"


def changed(logged: list[ActionLog], names: Mapping[str, str]) -> set[str]:
    """Properties that the logged changes touched; a creation touched all.

    A value taken from the page is there already and is not sent back.
    """
    found: set[str] = set()
    for log in logged:
        before, after = log.before, log.after or {}
        from_page = after.get(FROM_NOTION, ())
        found |= after.get(UNSENT, {}).keys()
        found |= {
            name
            for column, name in names.items()
            if column not in from_page
            and not (column == "archived_at" and after.get(TRASHED))  # done already
            # A new record has a new page, which is in no trash.
            and (
                column != "archived_at"
                if before is None
                else before.get(column) != after.get(column)
            )
        }
    return found


def deletion(logged: list[ActionLog]) -> ActionLog | None:
    """The last logged change that archived the record."""
    for log in reversed(logged):
        if (log.after or {}).get("archived_at") and not (log.before or {}).get("archived_at"):
            return log
    return None


def was_trashed(log: ActionLog | None) -> bool:
    """Whether the page is known to have been in the trash after this deletion."""
    after = (log.after if log else None) or {}
    return bool(after.get(TRASHED)) or "archived_at" in after.get(FROM_NOTION, ())


def unsent(
    row: NotionOutbox,
    rows: list[NotionOutbox],
    logged: list[ActionLog],
    left: Mapping[int, set[str]],
) -> set[str]:
    """Properties the queued row still has to send; `left` knows the ones partly sent."""
    if row.id in left:
        return left[row.id]
    if row.operation == RELINK:
        return {mapping.PROJECTS}
    name = refilled(row)
    if name is not None:
        return {name}
    return changed(_logs_of(row, rows, logged), NAMES[row.entity_type])


def refilled(row: NotionOutbox) -> str | None:
    """The property of a row that only writes it again (F-53)."""
    if not row.operation.startswith(REFILL):
        return None
    return row.operation.removeprefix(REFILL).partition(STALE)[0]


def stale_since(row: NotionOutbox) -> datetime | None:
    """Of a row that writes a property again: up to when what the field holds is no edit.

    None if the field is new and only its emptiness says nothing.
    """
    moment = row.operation.partition(STALE)[2]
    return datetime.fromisoformat(moment) if moment else None


def _logs_of(
    row: NotionOutbox, rows: list[NotionOutbox], logged: list[ActionLog]
) -> list[ActionLog]:
    """The logged change behind the row: `record` writes both with one moment.

    Changes of the same moment go in the same order. If some of them are already sent, it is
    not known which are left, and the row stands for all.
    """
    logs = [log for log in logged if log.created_at == row.created_at]
    same = [other.id for other in rows if other.created_at == row.created_at]
    return [logs[same.index(row.id)]] if len(logs) == len(same) else logs


def behind(
    name: str,
    rows: list[NotionOutbox],
    logged: list[ActionLog],
    left: Mapping[int, set[str]],
) -> list[ActionLog]:
    """The logged changes whose value of the property is still to be sent, oldest first."""
    found: dict[int, ActionLog] = {}
    for row in rows:
        stands_for_no_edit = row.operation == RELINK or refilled(row) is not None
        if stands_for_no_edit or name not in unsent(row, rows, logged, left):
            continue
        for log in _logs_of(row, rows, logged):
            earlier = (log.after or {}).get(UNSENT, {}).get(name)
            if earlier is not None:
                found |= {known.id: known for known in logged if known.id in earlier}
            elif name in changed([log], NAMES[row.entity_type]):
                found[log.id] = log
    return [found[key] for key in sorted(found)]
