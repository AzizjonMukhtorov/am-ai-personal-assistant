"""Due-time consistency and same-user links between tasks, projects and reminders.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A time flag without a date, or a meeting without a date, is meaningless.
    op.drop_constraint("meeting_has_time", "tasks", type_="check")
    op.create_check_constraint(
        "meeting_has_time", "tasks", "kind <> 'meeting' OR (due_at IS NOT NULL AND due_has_time)"
    )
    op.create_check_constraint(
        "due_time_needs_date", "tasks", "NOT due_has_time OR due_at IS NOT NULL"
    )

    # Targets for composite (id, user_id) foreign keys.
    op.create_unique_constraint("uq_tasks_id_user", "tasks", ["id", "user_id"])
    op.create_unique_constraint("uq_projects_id_user", "projects", ["id", "user_id"])

    op.drop_constraint("tasks_recurrence_parent_id_fkey", "tasks", type_="foreignkey")
    op.create_foreign_key(
        "fk_tasks_recurrence_parent",
        "tasks",
        "tasks",
        ["recurrence_parent_id", "user_id"],
        ["id", "user_id"],
        ondelete="SET NULL (recurrence_parent_id)",
    )

    op.drop_constraint("reminders_task_id_fkey", "reminders", type_="foreignkey")
    op.create_foreign_key(
        "fk_reminders_task",
        "reminders",
        "tasks",
        ["task_id", "user_id"],
        ["id", "user_id"],
        ondelete="CASCADE",
    )

    op.add_column("task_projects", sa.Column("user_id", sa.BigInteger()))
    op.execute(
        "UPDATE task_projects tp SET user_id = t.user_id FROM tasks t WHERE t.id = tp.task_id"
    )
    op.alter_column("task_projects", "user_id", nullable=False)
    op.drop_constraint("task_projects_task_id_fkey", "task_projects", type_="foreignkey")
    op.drop_constraint("task_projects_project_id_fkey", "task_projects", type_="foreignkey")
    op.create_foreign_key(
        "fk_task_projects_task",
        "task_projects",
        "tasks",
        ["task_id", "user_id"],
        ["id", "user_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_task_projects_project",
        "task_projects",
        "projects",
        ["project_id", "user_id"],
        ["id", "user_id"],
        ondelete="CASCADE",
    )
    # The owner of a link is the owner of its task; the composite keys then
    # reject a project of another user or an explicit mismatching user_id.
    op.execute(
        """
        CREATE FUNCTION task_projects_fill_user_id() RETURNS trigger AS $$
        BEGIN
            IF NEW.user_id IS NULL THEN
                SELECT user_id INTO NEW.user_id FROM tasks WHERE id = NEW.task_id;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER task_projects_fill_user_id BEFORE INSERT ON task_projects "
        "FOR EACH ROW EXECUTE FUNCTION task_projects_fill_user_id()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER task_projects_fill_user_id ON task_projects")
    op.execute("DROP FUNCTION task_projects_fill_user_id()")
    op.drop_constraint("fk_task_projects_project", "task_projects", type_="foreignkey")
    op.drop_constraint("fk_task_projects_task", "task_projects", type_="foreignkey")
    op.create_foreign_key(
        "task_projects_task_id_fkey",
        "task_projects",
        "tasks",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "task_projects_project_id_fkey",
        "task_projects",
        "projects",
        ["project_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_column("task_projects", "user_id")

    op.drop_constraint("fk_reminders_task", "reminders", type_="foreignkey")
    op.create_foreign_key(
        "reminders_task_id_fkey", "reminders", "tasks", ["task_id"], ["id"], ondelete="CASCADE"
    )

    op.drop_constraint("fk_tasks_recurrence_parent", "tasks", type_="foreignkey")
    op.create_foreign_key(
        "tasks_recurrence_parent_id_fkey",
        "tasks",
        "tasks",
        ["recurrence_parent_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.drop_constraint("uq_projects_id_user", "projects", type_="unique")
    op.drop_constraint("uq_tasks_id_user", "tasks", type_="unique")

    op.drop_constraint("due_time_needs_date", "tasks", type_="check")
    op.drop_constraint("meeting_has_time", "tasks", type_="check")
    op.create_check_constraint("meeting_has_time", "tasks", "kind <> 'meeting' OR due_has_time")
