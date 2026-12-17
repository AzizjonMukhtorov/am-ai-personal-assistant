"""Pydantic inputs of task scenarios. Contract: docs/API.md."""

from datetime import UTC, datetime
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.models import TaskKind, TaskPriority, TaskSource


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
    category_id: int | None = None
    project_ids: list[int] = []
    recurrence_rule: str | None = None
    source: TaskSource = TaskSource.TEXT
    source_ref: str | None = None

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
