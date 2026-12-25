"""`connect_notion`: the databases in the owner's Notion and their IDs in the settings."""

from app.notion.connect import NotionSetup, ensure_databases
from app.services.errors import NotionNotConfigured
from app.services.results import NotionConnection
from app.services.uow import UnitOfWork


async def connect_notion(uow: UnitOfWork, setup: NotionSetup | None) -> NotionConnection:
    """Create what is missing and switch the synchronisation on.

    A failure is returned, not raised, so that the caller commits and the databases made
    before it stay recorded. `setup` is None without NOTION_TOKEN or the parent page.
    """
    if setup is None:
        raise NotionNotConfigured("no NOTION_TOKEN or NOTION_PARENT_PAGE_ID")
    async with setup.lock:
        row = await uow.settings.row()
        categories = [category.name for category in await uow.categories.list_all()]
        bases = await ensure_databases(
            setup,
            projects_id=row.notion_projects_db_id,
            tasks_id=row.notion_tasks_db_id,
            connected=row.notion_enabled,
            categories=categories,
        )
        row.notion_projects_db_id = bases.projects_id
        row.notion_tasks_db_id = bases.tasks_id
        if bases.problem is None:
            row.notion_enabled = True
        await uow.session.flush()
    return NotionConnection(created=bases.created, problem=bases.problem, base=bases.base)
