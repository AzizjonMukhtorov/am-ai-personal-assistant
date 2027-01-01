"""The second reminder of a prayer (F-65).

The rows of the first reminders sent before stay empty here: their second is still to come.

Revision ID: 0014
Revises: 0013
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("prayer_reminders", sa.Column("second_sent_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("prayer_reminders", "second_sent_at")
