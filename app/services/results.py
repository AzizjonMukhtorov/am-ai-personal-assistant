"""Shared return types of service functions. Contract: docs/API.md."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.db.models import TaskStatus


class Result(BaseModel):
    ok: bool
    message: str
    entity_ids: list[int] = []
    # Drives the "Отменить" button.
    action_log_id: int | None = None
    # The next task of a recurring one that was just completed.
    next_task_id: int | None = None


class PendingAction(BaseModel):
    id: UUID
    tool_name: str
    summary: str
    expires_at: datetime


class TaskBrief(BaseModel):
    id: int
    title: str
    status: TaskStatus
    due_at: datetime | None = None
    due_has_time: bool = False
    overdue: bool = False


class Ambiguous(BaseModel):
    """A text reference matched several tasks; the call waits for a `pick:` button."""

    pending_id: UUID
    query: str
    candidates: list[TaskBrief]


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
