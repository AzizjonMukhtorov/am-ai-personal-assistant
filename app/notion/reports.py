"""The title and the content of the page of a report (F-54, ADR-034).

The page says what the message in Telegram says, with no need to fit one message: up to
`GROUPS_SHOWN` categories and projects, and longer names. All of it is within the limits of
one request: 100 blocks, 2000 units in a rich text object, 500 KB.
"""

# ruff: noqa: RUF001 - Russian texts.

from collections.abc import Sequence
from typing import Any

from app.notion import mapping
from app.services.results import GroupCount, MonthlyReport, PeriodReport
from app.text import MONTH_NAMES, MONTHS, shortened

ROOT_TITLE = "Отчёты"
GROUPS_SHOWN = 40
NAME_MAX = 500
CONCLUSION_MAX = 20_000

Block = dict[str, Any]


def title(report: PeriodReport) -> str:
    """Tells one period from another: a page is looked for by it."""
    first, last = report.first_day, report.last_day
    if isinstance(report, MonthlyReport):
        return f"Итоги месяца · {MONTH_NAMES[first.month - 1].lower()} {first.year}"
    start = f"{first.day} {MONTHS[first.month - 1]}"
    if first.year != last.year:
        start += f" {first.year}"
    return f"Итоги недели · {start} — {last.day} {MONTHS[last.month - 1]} {last.year}"


def blocks(report: PeriodReport, conclusion: str | None) -> list[Block]:
    if report.empty:
        period = "месяц" if isinstance(report, MonthlyReport) else "неделю"
        return [_block("paragraph", f"За {period} ничего не сделано, и открытых задач нет.")]
    found = [_block("heading_2", f"Сделано: {report.done}")]
    found += _groups("По категориям", report.by_category)
    found += _groups("По проектам", report.by_project)
    found.append(_block("heading_2", f"Просрочено: {report.overdue}"))
    if report.waiting:
        found.append(_block("heading_3", "Висят дольше всего"))
        found += [
            _block("bulleted_list_item", f"{shortened(task.title, NAME_MAX)} — {task.days} дн.")
            for task in report.waiting
        ]
    if conclusion:
        found.append(_block("heading_3", "Вывод"))
        found.append(_block("paragraph", shortened(conclusion, CONCLUSION_MAX)))
    return found


def _groups(header: str, groups: Sequence[GroupCount]) -> list[Block]:
    if not groups:
        return []
    found = [_block("heading_3", header)]
    found += [
        _block("bulleted_list_item", f"{shortened(group.name, NAME_MAX)} — {group.count}")
        for group in groups[:GROUPS_SHOWN]
    ]
    if len(groups) > GROUPS_SHOWN:
        found.append(_block("paragraph", f"… и ещё {len(groups) - GROUPS_SHOWN}"))
    return found


def _block(kind: str, text: str) -> Block:
    return {"object": "block", "type": kind, kind: {"rich_text": mapping.write_text(kind, text)}}
