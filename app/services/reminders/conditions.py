"""SQL conditions on a reminder's state, shared by the reminder and task queries.

Moving a task moves `remind_at` but keeps `sent_at`, so a reminder moved past the moment it
was sent waits again, and undoing the move makes it sent again.
"""

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, or_

from app.config import REMINDER_LATE_MINUTES
from app.db.models import Reminder

LATE = timedelta(minutes=REMINDER_LATE_MINUTES)


def unsent() -> ColumnElement[bool]:
    """Not sent for its present moment."""
    return or_(Reminder.sent_at.is_(None), Reminder.sent_at < Reminder.remind_at)


def waiting(now: datetime) -> ColumnElement[bool]:
    """Will still be sent: unsent and not missed for long."""
    return and_(unsent(), Reminder.remind_at >= now - LATE)


def in_force(now: datetime) -> ColumnElement[bool]:
    """Asked for by the owner and replacing the rules: waiting, or sent when its time came.

    One that a move left in the past does not count, or the task would have no reminder.
    """
    sent_in_time = and_(
        Reminder.sent_at >= Reminder.remind_at, Reminder.sent_at <= Reminder.remind_at + LATE
    )
    return and_(Reminder.is_explicit, or_(waiting(now), sent_in_time))
