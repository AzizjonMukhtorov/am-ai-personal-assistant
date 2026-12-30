"""Pydantic inputs of task scenarios. Contract: docs/API.md."""

from datetime import UTC, datetime
from typing import Annotated, Any, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.models import TaskKind, TaskPriority, TaskSource, TaskStatus

# Bounds of the ID column types, so a huge number fails here and not in the database.
CategoryId = Annotated[int, Field(gt=0, le=2**31 - 1)]
ProjectId = Annotated[int, Field(gt=0, le=2**63 - 1)]


class CreateTaskData(BaseModel):
    """Arguments of `create_task` with names and dates already resolved to IDs and UTC."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1)
    description: str | None = None
    due_at: AwareDatetime | None = None
    due_has_time: bool = False
    kind: TaskKind = TaskKind.TASK
    priority: TaskPriority = TaskPriority.MEDIUM
    # None: taken from the first project that has a default category.
    category_id: CategoryId | None = None
    project_ids: list[ProjectId] = []
    recurrence_rule: str | None = None
    # Moments to remind at, in place of the default reminder.
    remind_at: list[AwareDatetime] = []
    source: TaskSource = TaskSource.TEXT
    source_ref: str | None = None

    @field_validator("description", "recurrence_rule", "source_ref")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("due_at")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def _check_due(self) -> Self:
        if self.due_has_time and self.due_at is None:
            raise ValueError("due_has_time needs due_at")
        if self.kind == TaskKind.MEETING and not self.due_has_time:
            raise ValueError("a meeting needs a date and time")
        return self


# Fields of `UpdateTaskData` that hold a value on every task.
NOT_NULL_FIELDS = (
    "title",
    "due_has_time",
    "kind",
    "priority",
    "category_id",
    "project_ids",
    "status",
    "remind_at",
)


class UpdateTaskData(BaseModel):
    """Changes for `update_task`: only fields that were passed are applied.

    An explicit None clears an optional field; `project_ids` replaces the
    whole set of projects, `remind_at` all reminders still to come.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    due_at: AwareDatetime | None = None
    due_has_time: bool | None = None
    kind: TaskKind | None = None
    priority: TaskPriority | None = None
    category_id: CategoryId | None = None
    project_ids: list[ProjectId] | None = None
    recurrence_rule: str | None = None
    status: TaskStatus | None = None
    remind_at: list[AwareDatetime] | None = None

    @field_validator("description", "recurrence_rule")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("due_at")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("no changes given")
        cleared = [
            name
            for name in NOT_NULL_FIELDS
            if name in self.model_fields_set and getattr(self, name) is None
        ]
        if cleared:
            raise ValueError(f"fields cannot be cleared: {cleared}")
        if "due_at" in self.model_fields_set and self.due_at is None and self.due_has_time:
            raise ValueError("due_has_time needs due_at")
        return self

    def changes(self) -> dict[str, Any]:
        """The passed fields and their values."""
        return {name: getattr(self, name) for name in self.model_fields_set}
