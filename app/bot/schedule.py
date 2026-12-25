"""Applying a change of settings to the scheduled jobs, after it is committed."""

import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

# Moves the scheduled jobs to what is stored now.
Reschedule = Callable[[], Awaitable[None]]


async def apply_schedule(reschedule: Reschedule | None) -> bool:
    """Run the rescheduling; False if it failed.

    The settings are stored either way, and the next start reads them.
    """
    if reschedule is None:
        return True
    try:
        await reschedule()
    except Exception:  # the change is committed: the owner must still get an answer
        logger.exception("jobs not rescheduled", extra={"action": "reschedule"})
        return False
    return True
