"""Whether the fields of a database are still the ones the bot made (F-53).

Pure comparison, no requests. Fields and select options the owner adds are no concern of
the bot: only those it reads and writes are looked at, by name, type and, for a relation,
by the database it leads to.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.notion.connect import Schema

MISSING = "missing"
TYPE = "type"
TARGET = "target"  # a relation that leads to another database
OTHER = "other"  # another field of the bot has taken the name

# Field -> its ID in Notion and, of a relation, the data source it leads to.
Marks = dict[str, list[str | None]]


@dataclass(frozen=True)
class Mismatch:
    field: str
    problem: str  # MISSING, TYPE, TARGET or OTHER
    expected: str  # the type
    found: str | None = None  # the type, if there is a field of this name
    renamed: str | None = None  # the name the missing field goes by now
    was: str | None = None  # the field of the bot that goes by this name now


def compare(
    source: Mapping[str, Any],
    expected: Schema,
    known: Mapping[str, Sequence[str | None]],
    ids: Mapping[str, str],
) -> tuple[list[Mismatch], Marks]:
    """What is wrong with the data source, and the marks of the fields that are right.

    `known` are the marks seen before: a missing field is recognised by its ID under
    another name. `ids` are the fields every ID was ever seen right at: under the name of
    another one such a field holds the values of the first.
    """
    properties = source["properties"]
    names = {prop.get("id"): name for name, prop in properties.items() if prop.get("id")}
    wrong: list[Mismatch] = []
    marks: Marks = {}
    for name, config in expected.items():
        [kind] = config
        prop = properties.get(name)
        if prop is None:
            mark = known.get(name)
            renamed = names.get(mark[0]) if mark else None
            if renamed in expected:
                renamed = None
            wrong.append(Mismatch(name, MISSING, kind, renamed=renamed))
            continue
        if prop["type"] != kind:
            wrong.append(Mismatch(name, TYPE, kind, found=prop["type"]))
            continue
        was = ids.get(prop.get("id"), name)
        if was != name:
            wrong.append(Mismatch(name, OTHER, kind, found=kind, was=was))
            continue
        target = None
        if kind == "relation":
            target = _key(prop["relation"]["data_source_id"])
            if target != _key(config["relation"]["data_source_id"]):
                wrong.append(Mismatch(name, TARGET, kind, found=kind))
                continue
        marks[name] = [prop.get("id"), target]
    return wrong, marks


def _key(source_id: str) -> str:
    """Notion writes the same ID with or without dashes."""
    return source_id.replace("-", "").lower()
