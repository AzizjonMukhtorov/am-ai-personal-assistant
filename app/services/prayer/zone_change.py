"""The jamaat of a point after a change of its time zone (ADR-046).

The jamaat of Zuhr and Juma is a time of the clock. While the zone of a point is not chosen,
it is on the owner's clocks; in another zone the same time would be another moment.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.prayer.places import GEO_PREFIX
from app.services.prayer.times import jamaat_date
from app.services.uow import UnitOfWork


async def keep_jamaat(uow: UnitOfWork, place_key: str, old: ZoneInfo, new: ZoneInfo) -> None:
    """Rewrite the times of the clock for the new zone: the moments stay."""
    if old.key == new.key:
        return
    today = uow.clock.now().astimezone(old).date()
    for key, row in (await uow.prayer.jamaat(place_key)).items():
        if row.at_time is None:
            continue
        moment = datetime.combine(jamaat_date(key, today), row.at_time, old)
        await uow.prayer.set_jamaat(place_key, key, at=moment.astimezone(new).time())


async def keep_jamaat_of_points(uow: UnitOfWork, old: ZoneInfo, new: ZoneInfo) -> None:
    """After a change of the owner's zone: the points without their own follow it."""
    for point in await uow.prayer.places():
        if point.timezone is None:
            await keep_jamaat(uow, f"{GEO_PREFIX}{point.id}", old, new)
