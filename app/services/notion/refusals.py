"""What Notion has refused for so long that the owner is to know (ADR-030).

Each queued row notes in `last_error`, as JSON, since when Notion refuses its properties and
which of them the owner was told about. The row lives for as long as the refusal does, so
nothing is told twice, and a new refusal after it is told anew. No text of a task is noted.
"""

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Self

from app.config import NOTION_TELL_AFTER_S, NOTION_TELL_EVERY_S, NOTION_TELL_GATHER_S
from app.services.results import NotionRefusal
from app.services.uow import UnitOfWork

TELL_AFTER = timedelta(seconds=NOTION_TELL_AFTER_S)
TELL_EVERY = timedelta(seconds=NOTION_TELL_EVERY_S)
TELL_GATHER = timedelta(seconds=NOTION_TELL_GATHER_S)


@dataclass
class Note:
    """`last_error` of a queued row."""

    error: str = ""
    refused: dict[str, datetime] = field(default_factory=dict)  # what -> since when
    refused_at: datetime | None = None  # the last time
    told: dict[str, datetime] = field(default_factory=dict)  # what -> when
    # When the page was asked to go to the trash and the answer was lost: it may have gone.
    moved_at: datetime | None = None

    @classmethod
    def read(cls, text: str | None) -> Self:
        try:
            value = json.loads(text or "")
            return cls(
                error=value["error"],
                refused=_moments(value["refused"]),
                refused_at=datetime.fromisoformat(value["at"]) if value["at"] else None,
                told=_moments(value["told"]),
                moved_at=datetime.fromisoformat(value["moved"]) if value.get("moved") else None,
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            return cls()  # nothing noted, or an error in words from before

    def write(self) -> str:
        return json.dumps(
            {
                "error": self.error,
                "refused": {what: at.isoformat() for what, at in self.refused.items()},
                "at": self.refused_at.isoformat() if self.refused_at else None,
                "told": {what: at.isoformat() for what, at in self.told.items()},
                "moved": self.moved_at.isoformat() if self.moved_at else None,
            },
            ensure_ascii=False,
        )

    def refuse(self, what: Collection[str], now: datetime) -> None:
        """Notion has just refused exactly these."""
        self.refused = {name: self.refused.get(name, now) for name in what}
        self.told = {name: at for name, at in self.told.items() if name in self.refused}
        self.refused_at = now if what else None

    def long_refused(self) -> set[str]:
        """What was refused again a day after the first time: an outage in between is no proof."""
        if self.refused_at is None:
            return set()
        return {what for what, at in self.refused.items() if self.refused_at - at >= TELL_AFTER}

    def next_check(self, now: datetime) -> timedelta | None:
        """How long until a refusal that was not told is a day old."""
        waits = [
            at + TELL_AFTER - now for what, at in self.refused.items() if what not in self.told
        ]
        return min((wait for wait in waits if wait > timedelta()), default=None)


async def refusals_to_tell(uow: UnitOfWork) -> list[NotionRefusal]:
    """The refusals the owner does not know of yet, the oldest first.

    Those that come one after another make one message: nothing is returned for a while after
    the last one, nor when more are about to be a day old, unless the first has waited long.
    Deleted tasks are left out.
    """
    now = uow.clock.now()
    notes: dict[tuple[str, int], list[Note]] = {}
    for row in await uow.outbox.failed_rows():
        notes.setdefault((row.entity_type, row.entity_id), []).append(Note.read(row.last_error))
    told_at = [at for found in notes.values() for note in found for at in note.told.values()]
    if told_at and now - max(told_at) < TELL_EVERY:
        return []
    ages = [now - at - TELL_AFTER for found in notes.values() for at in _untold(found)]
    if ages and max(ages) < TELL_EVERY and any(-TELL_GATHER <= age < timedelta() for age in ages):
        return []
    refusals = []
    for (entity_type, entity_id), found in notes.items():
        known = {what for note in found for what in note.told}
        what = {what for note in found for what in note.long_refused()} - known
        name = await _name(uow, entity_type, entity_id) if what else None
        if name is not None:
            refusals.append(
                NotionRefusal(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    name=name,
                    what=sorted(what),
                )
            )
    return refusals


async def mark_told(uow: UnitOfWork, refusals: Sequence[NotionRefusal]) -> None:
    """Note that the owner was told; what is no longer queued needs no note."""
    now = uow.clock.now()
    for refusal in refusals:
        for row in await uow.outbox.rows(refusal.entity_type, refusal.entity_id):
            note = Note.read(row.last_error)
            fresh = {
                name: now for name in note.refused if name in refusal.what and name not in note.told
            }
            if fresh:
                note.told |= fresh
                row.last_error = note.write()
    await uow.session.flush()


def _untold(notes: Sequence[Note]) -> list[datetime]:
    """Since when what the owner does not know of is refused, for the rows of one record."""
    known = {what for note in notes for what in note.told}
    return [at for note in notes for what, at in note.refused.items() if what not in known]


async def _name(uow: UnitOfWork, entity_type: str, entity_id: int) -> str | None:
    if entity_type == "project":
        project = await uow.projects.get(entity_id)
        return None if project is None else project.name
    task = await uow.tasks.get(entity_id)
    return None if task is None or task.archived_at is not None else task.title


def _moments(value: dict[str, str]) -> dict[str, datetime]:
    return {what: datetime.fromisoformat(at) for what, at in value.items()}
