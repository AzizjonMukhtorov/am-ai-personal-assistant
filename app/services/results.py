"""Shared return types of service functions. Contract: docs/API.md."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.db.models import Recipient, TaskStatus


class Result(BaseModel):
    ok: bool
    message: str
    entity_ids: list[int] = []
    # Drives the "Отменить" button.
    action_log_id: int | None = None
    # The next task of a recurring one that was just completed.
    next_task_id: int | None = None
    # The reminders the owner has just set for the task ([]: cancelled); None: not changed.
    remind_at: list[datetime] | None = None


class PendingAction(BaseModel):
    id: UUID
    tool_name: str
    summary: str
    expires_at: datetime


# In `NotionRefusal.what`, in place of a property: Notion takes no page of this record and
# does not say why, or the page or the database is not there.
REFUSED_PAGE = "page"
MISSING_PAGE = "missing"


class SenderStatus(StrEnum):
    """What became of the author of a forwarded message."""

    ADDED = "added"
    KNOWN = "known"
    NAME_TAKEN = "name_taken"  # another or no username under this name: left to the owner


class ForwardedSender(BaseModel):
    """The author of a forwarded message and the directory of recipients."""

    status: SenderStatus
    name: str
    username: str | None = None  # as forwarded
    known_username: str | None = None  # of the recipient that has the name


@dataclass(frozen=True)
class RecipientMatches:
    """Recipients found by `find_recipients`, by name."""

    recipients: tuple[Recipient, ...]
    # Found by the whole name, alias or @username. Otherwise by a part or a case form of a
    # name, and that may be another person: «Азиз» finds «Азиза».
    exact: bool

    @property
    def certain(self) -> Recipient | None:
        """The one the owner named; None means asking with buttons, even about one guess."""
        return self.recipients[0] if self.exact and len(self.recipients) == 1 else None

    def __iter__(self) -> Iterator[Recipient]:
        return iter(self.recipients)

    def __len__(self) -> int:
        return len(self.recipients)


class Draft(BaseModel):
    """A message for the owner to send; the bot sends nothing to the recipient."""

    recipient: str
    username: str | None
    text: str
    url: str | None  # carries the text; None when too long for a button
    chat_url: str | None  # the chat itself: offered without the text when `url` is None
    verbatim: bool
    later: bool  # asked for later, but the time is unclear: it comes at once
    # «дословно» is in the message, but not clearly about this text: the model worded it.
    reworded: bool = False
    past: bool = False  # asked for a time that is over: it comes at once
    # The rest is about a delayed message being delivered (F-57).
    due: datetime | None = None  # when it was to come, UTC
    timezone: str = ""
    late: bool = False
    missing: Literal["not_chosen", "gone"] | None = None  # why there is no recipient


class Scheduled(BaseModel):
    """A draft that will come at `run_at`; the recipient is known."""

    event_id: int
    run_at: datetime  # UTC
    timezone: str
    recipient: str
    username: str | None
    text: str
    verbatim: bool
    reworded: bool = False


class RecipientBrief(BaseModel):
    id: int
    name: str
    username: str | None = None


class RecipientChoice(BaseModel):
    """A draft waiting for the owner to say who it is for."""

    pending_id: UUID
    query: str  # the name the model gave
    text: str
    candidates: list[RecipientBrief]
    has_more: bool = False  # more recipients fit than are offered
    # Set for a delayed message: it comes at `run_at`, chosen or not.
    event_id: int | None = None
    run_at: datetime | None = None
    timezone: str = ""


class NotionDeletion(BaseModel):
    """Many tasks whose pages are in the trash of Notion: are they to be deleted?"""

    pending_id: UUID
    titles: list[str]


class NotionRefusal(BaseModel):
    """What of one record Notion has not been taking for more than a day."""

    entity_type: str  # "task" or "project"
    entity_id: int
    name: str
    what: list[str]  # names of the properties, or REFUSED_PAGE, or MISSING_PAGE


class NotionField(BaseModel):
    """A field of a database that is not as the bot made it."""

    base: str  # the title of the database
    field: str
    problem: str  # "missing", "type", "target" or "other"
    expected: str  # Notion's name of the type
    found: str | None = None
    renamed: str | None = None
    was: str | None = None  # the field of the bot that has taken this name


class NotionSchemaBreak(BaseModel):
    """Why the sync is paused; `keys` mark it as told."""

    fields: list[NotionField]
    keys: list[str]


class NotionProblem(StrEnum):
    """Why connecting Notion did not succeed."""

    BAD_PAGE_ID = "bad_page_id"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    PAGE_NOT_FOUND = "page_not_found"
    BASE_MISSING = "base_missing"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


class NotionConnection(BaseModel):
    """What `connect_notion` did."""

    created: list[str]  # titles of the databases made by this run
    problem: NotionProblem | None = None
    base: str | None = None  # title of the missing database
    # Titles of the databases that are not in the trash either: only these may be made anew.
    gone: list[str] = []


class MessageSchedule(BaseModel):
    """A briefing or a report: whether it comes and at what local time."""

    enabled: bool
    at: time


class SettingsView(BaseModel):
    """The user's settings."""

    morning_briefing: MessageSchedule
    evening_briefing: MessageSchedule
    weekly_report: MessageSchedule
    monthly_report: MessageSchedule
    weekly_report_weekday: int  # ISO, 1 = Monday
    monthly_report_day: int
    timezone: str
    storage_language: str
    notion_connected: bool = False
    # Why the sync with Notion is paused, by the last look at its databases (F-53).
    notion_broken: list[NotionField] = []
    prayer_enabled: bool = False
    # The name of a city; None for a point given by a geolocation.
    prayer_city: str | None = None


class TaskBrief(BaseModel):
    id: int
    title: str
    status: TaskStatus
    due_at: datetime | None = None
    due_has_time: bool = False
    overdue: bool = False


class Ambiguous(BaseModel):
    """A text reference is not one task for sure; the call waits for a `pick:` button."""

    pending_id: UUID
    query: str
    candidates: list[TaskBrief]
    # Nothing matched exactly: the candidates only look like the query, there may be one.
    similar: bool = False


class TaskList(BaseModel):
    """Tasks found by `search_tasks`, in the order they are shown."""

    tasks: list[TaskBrief]
    timezone: str
    # The filters match more tasks than the list holds.
    has_more: bool = False


class DayReview(BaseModel):
    """What of a day is done and what is left, for the evening briefing."""

    left: list[TaskBrief]
    done: list[TaskBrief]
    timezone: str
    # More tasks belong here than are shown.
    has_more: bool = False
    # Some of those not shown are done.
    has_more_done: bool = False

    @property
    def tasks(self) -> list[TaskBrief]:
        """The numbered ones first."""
        return [*self.left, *self.done]


class DayPlan(BaseModel):
    """Open tasks of the morning briefing, group by group in the order they are shown."""

    overdue: list[TaskBrief]
    today: list[TaskBrief]
    meetings: list[TaskBrief]
    timezone: str
    # More tasks belong here than are shown.
    has_more: bool = False

    @property
    def tasks(self) -> list[TaskBrief]:
        return [*self.overdue, *self.today, *self.meetings]


class GroupCount(BaseModel):
    name: str
    count: int


class WaitingTask(BaseModel):
    title: str
    days: int  # since it was created


class PeriodReport(BaseModel):
    """Figures of a period: what was done in it and what is open now."""

    first_day: date
    last_day: date
    done: int
    by_category: list[GroupCount]
    by_project: list[GroupCount]
    overdue: int
    waiting: list[WaitingTask]

    @property
    def empty(self) -> bool:
        """Nothing was done and nothing is open."""
        return not self.done and not self.waiting


class WeeklyReport(PeriodReport):
    """The seven days from `first_day` to `last_day`."""


class MonthlyReport(PeriodReport):
    """A calendar month, `first_day` to `last_day`."""
