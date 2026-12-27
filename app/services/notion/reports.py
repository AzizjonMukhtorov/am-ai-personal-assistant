"""The pages of the weekly and monthly reports in the owner's Notion (F-54, ADR-034).

The job of a report only notes it here; the worker (`sync.py`) makes the page, so Telegram
never waits for Notion. A report is a row of `pending_actions`, one for a period: its
`expires_at` is when it is tried next and `resolved_at` when its page was made. A made one
stays without its content, so the same period never gets a second page.

An attempt is noted before the first request. After a lost answer or a restart the page is
looked for by its title under «Отчёты» before one is made.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.config import NOTION_FIND_AFTER_S
from app.db.models import PendingAction
from app.notion import pages
from app.notion import reports as layout
from app.notion.client import NotionClient
from app.services.results import MonthlyReport, PeriodReport, WeeklyReport
from app.services.uow import UnitOfWork

REPORT_TOOL = "notion_report"
KINDS: dict[str, type[PeriodReport]] = {"weekly": WeeklyReport, "monthly": MonthlyReport}
PERIOD = ("kind", "first_day", "last_day")


@dataclass
class ReportJob:
    id: UUID
    attempts: int  # with this one
    report: PeriodReport
    conclusion: str | None
    root_id: str | None  # the page «Отчёты», if one is recorded


async def queue_report(uow: UnitOfWork, report: PeriodReport, conclusion: str | None) -> None:
    """Keep the report until its page is made; a period that is known is not added again.

    Until the first attempt the newest figures are kept.
    """
    content = {
        "kind": "monthly" if isinstance(report, MonthlyReport) else "weekly",
        **report.model_dump(mode="json", include={"first_day", "last_day"}),
        "attempts": 0,
        "report": report.model_dump(mode="json"),
        "conclusion": conclusion,
    }
    for row in await uow.pending.of_tool(REPORT_TOOL):
        if all(row.arguments[key] == content[key] for key in PERIOD):
            if row.resolved_at is None and not row.arguments["attempts"]:
                row.arguments = content
                await uow.session.flush()
            return
    uow.pending.add(
        PendingAction(
            user_id=uow.user_id,
            tool_name=REPORT_TOOL,
            arguments=content,
            expires_at=uow.clock.now(),
        )
    )
    await uow.session.flush()


async def take(uow: UnitOfWork) -> ReportJob | None:
    """The report that has waited the longest and is due, noted as being tried."""
    now = uow.clock.now()
    for row in await uow.pending.of_tool(REPORT_TOOL):
        if row.resolved_at is not None or row.expires_at > now:
            continue
        arguments: dict[str, Any] = {**row.arguments, "attempts": row.arguments["attempts"] + 1}
        row.arguments = arguments
        row.expires_at = now + timedelta(seconds=NOTION_FIND_AFTER_S)
        await uow.session.flush()
        return ReportJob(
            id=row.id,
            attempts=arguments["attempts"],
            report=KINDS[arguments["kind"]].model_validate(arguments["report"]),
            conclusion=arguments["conclusion"],
            root_id=(await uow.settings.row()).notion_reports_page_id,
        )
    return None


async def root_page(client: NotionClient, recorded: str | None, parent: str) -> str:
    """The page «Отчёты»: the recorded one, or the one on the parent page, or a new one.

    One that is in the trash or not found is replaced: it holds nothing the bot reads.
    """
    if recorded is not None and await pages.is_gone(client, recorded) is False:
        return recorded
    found = await pages.child_page(client, parent, layout.ROOT_TITLE)
    return found or await pages.create_child_page(client, parent, layout.ROOT_TITLE, [])


async def make_page(client: NotionClient, job: ReportJob, root_id: str) -> str:
    """The ID of the page of the report, made now or by an earlier attempt."""
    title = layout.title(job.report)
    if job.attempts > 1:
        found = await pages.child_page(client, root_id, title)
        if found is not None:
            return found
    content = layout.blocks(job.report, job.conclusion)
    return await pages.create_child_page(client, root_id, title, content)


async def record_root(uow: UnitOfWork, root_id: str) -> None:
    (await uow.settings.row()).notion_reports_page_id = root_id
    await uow.session.flush()


async def finish(uow: UnitOfWork, job: ReportJob, page_id: str) -> None:
    """The page is made: only the period stays, no text of a task."""
    row = await uow.pending.get(job.id)
    if row is not None:
        kept = {key: row.arguments[key] for key in PERIOD}
        row.arguments = {**kept, "attempts": job.attempts, "page_id": page_id}
        row.resolved_at = uow.clock.now()
        await uow.session.flush()


async def put_off(uow: UnitOfWork, job: ReportJob, delay: timedelta) -> None:
    """Try again after `delay`, and not before Notion had the time to show a made page."""
    row = await uow.pending.get(job.id)
    if row is not None:
        row.expires_at = uow.clock.now() + max(delay, timedelta(seconds=NOTION_FIND_AFTER_S))
        await uow.session.flush()


async def hurry(uow: UnitOfWork, moment: datetime) -> None:
    """Try every waiting report at `moment` or earlier: the page or the access is back."""
    for row in await uow.pending.of_tool(REPORT_TOOL):
        if row.resolved_at is None and row.expires_at > moment:
            row.expires_at = moment
    await uow.session.flush()
