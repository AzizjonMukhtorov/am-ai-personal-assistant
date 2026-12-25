"""Review of F-45: what the tests of the weekly report did not protect."""

from datetime import date

import pytest

from app.bot.render import render_weekly_report
from app.services.results import GroupCount, WeeklyReport
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import Factory, done, project, report, section

# --- the week ends at the planned time (finding 1) ------------------------------------------------


@pytest.mark.parametrize(
    "moment", ["2026-03-08T19:40", "2026-03-09T00:20"], ids=["same evening", "after midnight"]
)
async def test_late_report_is_about_the_planned_week(
    session_factory: Factory,  # noqa: F811
    moment: str,
) -> None:
    # Each edge has its own category and its own number of tasks: a shifted week cannot
    # lose as many as it gains.
    await done(session_factory, "Раньше недели", "2026-03-01T18:59", category="Finance")
    await done(session_factory, "Первая", "2026-03-01T19:00", category="Teaching")
    await done(session_factory, "Последняя", "2026-03-08T18:59", category="Personal")
    for minute in (0, 10, 20):
        await done(session_factory, "Следующая", f"2026-03-08T19:{minute:02}", category="Finance")

    message = await report(session_factory, moment=moment)

    assert "Сделано: 2" in message.text
    assert section(message.text, "По категориям").splitlines()[1:] == [
        "• Personal — 1",
        "• Teaching — 1",
    ]
    assert "\n1 марта — 8 марта\n" in message.text


# --- requirements without a test ------------------------------------------------------------------


async def test_groups_count_only_what_was_done_in_the_week(
    session_factory: Factory,  # noqa: F811
) -> None:
    school = await project(session_factory, "Школа")
    site = await project(session_factory, "Сайт")
    await done(session_factory, "Урок", category="Teaching", projects=[school])
    for category, linked in (("Teaching", school), ("Personal", site)):
        await done(
            session_factory, "Давняя", "2026-02-10T12:00", category=category, projects=[linked]
        )
        await add(session_factory, "Открытая", category=category, projects=[linked])

    message = await report(session_factory)

    assert "Сделано: 1" in message.text
    assert section(message.text, "По категориям").splitlines()[1:] == ["• Teaching — 1"]
    assert section(message.text, "По проектам").splitlines()[1:] == ["• Школа — 1"]


async def test_title_names_both_months_of_the_week(
    session_factory: Factory,  # noqa: F811
) -> None:
    message = await report(session_factory, moment="2026-04-05T19:00")

    assert "\n29 марта — 5 апреля\n" in message.text


@pytest.mark.parametrize(("count", "note"), [(10, []), (12, ["… и ещё 2"])])
def test_groups_beyond_ten_are_only_counted(count: int, note: list[str]) -> None:
    def groups(name: str) -> list[GroupCount]:
        return [GroupCount(name=f"{name} {n}", count=1) for n in range(count)]

    text = render_weekly_report(
        WeeklyReport(
            first_day=date(2026, 3, 1),
            last_day=date(2026, 3, 8),
            done=count,
            by_category=groups("Категория"),
            by_project=groups("Проект"),
            overdue=0,
            waiting=[],
        )
    )

    for title, name in (("По категориям", "Категория"), ("По проектам", "Проект")):
        shown = [f"• {name} {n} — 1" for n in range(10)]
        assert section(text, title).splitlines()[1:] == [*shown, *note]
