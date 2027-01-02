"""What the AI model needs to know about the user before parsing a message.

Everything comes from the user's own data through the Unit of Work: the local
date and time, the time zone, active projects with aliases, categories,
recipients, the recent dialog and the task the bot asked a due date for. Other
tasks are not part of the context; the model finds them through tool calls.
Turning this into prompt text is `app.ai.prompts`.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.config import (
    DIALOG_HISTORY_LIMIT,
    DIALOG_HISTORY_WINDOW_MINUTES,
    DUE_QUESTION_WINDOW_MINUTES,
)
from app.db.models import RecipientKind
from app.services.dates import user_timezone
from app.services.prayer.preferences import current_date
from app.services.uow import UnitOfWork


@dataclass(frozen=True)
class ProjectContext:
    name: str
    aliases: tuple[str, ...]
    category: str | None  # name of the default category


@dataclass(frozen=True)
class CategoryContext:
    name: str
    description: str | None


@dataclass(frozen=True)
class RecipientContext:
    name: str
    aliases: tuple[str, ...]
    kind: RecipientKind
    username: str | None


@dataclass(frozen=True)
class HistoryMessage:
    role: str  # user, assistant or tool
    content: str
    forwarded: bool = False  # a forwarded text: data, not the owner's words


@dataclass(frozen=True)
class AwaitingDue:
    """The task whose due date the bot asked for; the next message may answer it."""

    task_id: int
    title: str


@dataclass(frozen=True)
class AIContext:
    now: datetime  # in the user's time zone
    timezone: str
    projects: tuple[ProjectContext, ...]
    categories: tuple[CategoryContext, ...]
    recipients: tuple[RecipientContext, ...]
    history: tuple[HistoryMessage, ...]
    awaiting_due: AwaitingDue | None = None
    # The day of the prayers that is going on; None while they are switched off.
    prayer_day: date | None = None


async def list_projects(uow: UnitOfWork) -> list[ProjectContext]:
    """The user's active projects by name, with aliases and the default category's name."""
    category_names = {category.id: category.name for category in await uow.categories.list_all()}
    projects = sorted(await uow.projects.list_active(), key=lambda p: p.name.casefold())
    return [
        ProjectContext(
            name=project.name,
            aliases=tuple(project.aliases or ()),
            category=category_names.get(project.default_category_id)
            if project.default_category_id is not None
            else None,
        )
        for project in projects
    ]


async def build_ai_context(uow: UnitOfWork) -> AIContext:
    zone = await user_timezone(uow)
    now = uow.clock.now()

    categories = await uow.categories.list_all()
    # The prompt shows only the first ones, so those the owner added come before strangers
    # whose messages were forwarded.
    forwarded = await uow.action_log.only_forwarded()
    recipients = sorted(
        await uow.recipients.list_all(), key=lambda r: (r.id in forwarded, r.name.casefold())
    )
    since = now - timedelta(minutes=DIALOG_HISTORY_WINDOW_MINUTES)
    history = await uow.dialog.recent(since, DIALOG_HISTORY_LIMIT)
    asked = await uow.tasks.awaiting_due(now - timedelta(minutes=DUE_QUESTION_WINDOW_MINUTES))

    prayers_on = (await uow.settings.row()).prayer_enabled

    return AIContext(
        now=now.astimezone(zone),
        timezone=zone.key,
        projects=tuple(await list_projects(uow)),
        categories=tuple(
            CategoryContext(name=category.name, description=category.description)
            for category in categories
        ),
        recipients=tuple(
            RecipientContext(
                name=recipient.name,
                aliases=tuple(recipient.aliases or ()),
                kind=recipient.kind,
                username=recipient.username,
            )
            for recipient in recipients
        ),
        history=tuple(
            HistoryMessage(role=message.role, content=message.content, forwarded=message.forwarded)
            for message in history
        ),
        awaiting_due=AwaitingDue(task_id=asked.id, title=asked.title) if asked else None,
        prayer_day=await current_date(uow) if prayers_on else None,
    )
