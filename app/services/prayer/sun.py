"""The bounds of a day calculated from the position of the sun (ADR-042, ADR-045).

No network and no libraries. The position of the sun is the approximation of the US Naval
Observatory, good to about a hundredth of a degree for some centuries around 2000. The
results are UTC moments rounded to the minute.
"""

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.services.prayer.places import Method, Place
from app.services.prayer.ramadan import is_ramadan

# Degrees of the sun below the horizon. Umm al-Qura has no angle for Isha.
FAJR_ANGLE: dict[Method, float] = {"mwl": 18.0, "umm_al_qura": 18.5}
ISHA_ANGLE = 17.0
# The upper edge of the sun on the horizon, with the usual refraction.
SUNSET_ANGLE = 0.833
# Hanafi Asr: the shadow has grown by two lengths of its object since noon.
ASR_SHADOW = 2
UMM_AL_QURA_ISHA = timedelta(minutes=90)
UMM_AL_QURA_ISHA_IN_RAMADAN = timedelta(minutes=120)
MAKRUH_BEFORE_SUNSET = timedelta(minutes=20)
MAGHRIB_LASTS = timedelta(minutes=40)

_J2000 = datetime(2000, 1, 1, 12, tzinfo=UTC)


@dataclass(frozen=True)
class SunDay:
    fajr: datetime
    sunrise: datetime
    zuhr: datetime
    asr: datetime
    makruh: datetime
    sunset: datetime
    maghrib: datetime
    maghrib_end: datetime
    isha: datetime


def _position(moment: datetime) -> tuple[float, timedelta]:
    """Declination of the sun in radians and the equation of time."""
    days = (moment - _J2000) / timedelta(days=1)
    anomaly = math.radians(357.529 + 0.98560028 * days)
    mean = 280.459 + 0.98564736 * days
    ecliptic = math.radians(mean + 1.915 * math.sin(anomaly) + 0.020 * math.sin(2 * anomaly))
    tilt = math.radians(23.439 - 0.00000036 * days)
    ascension = math.degrees(math.atan2(math.cos(tilt) * math.sin(ecliptic), math.cos(ecliptic)))
    declination = math.asin(math.sin(tilt) * math.sin(ecliptic))
    difference = (mean - ascension + 180) % 360 - 180
    return declination, timedelta(hours=difference / 15)


class _Sun:
    """The sun over one place on one local date."""

    def __init__(self, latitude: float, longitude: float, zone: ZoneInfo, on: date) -> None:
        self.latitude = math.radians(latitude)
        # Noon by the mean sun, the one closest to the noon of the clock.
        mean = datetime.combine(on, time(12), UTC) - timedelta(hours=longitude / 15)
        near = datetime.combine(on, time(12), zone)
        self._mean_noon = mean + timedelta(days=round((near - mean) / timedelta(days=1)))
        self.noon = self._mean_noon - _position(self._mean_noon)[1]

    def declination(self, moment: datetime) -> float:
        return _position(moment)[0]

    def at(self, altitude: float, *, after_noon: bool) -> datetime | None:
        """When the centre of the sun is at the altitude (degrees); None if it never is."""
        moment = self.noon
        for _ in range(3):  # the sun moves on while it is on the way there
            declination, equation = _position(moment)
            cosine = (
                math.sin(math.radians(altitude)) - math.sin(self.latitude) * math.sin(declination)
            ) / (math.cos(self.latitude) * math.cos(declination))
            if not -1 <= cosine <= 1:
                return None
            arc = timedelta(hours=math.degrees(math.acos(cosine)) / 15)
            moment = self._mean_noon - equation + (arc if after_noon else -arc)
        return moment

    def asr(self) -> datetime | None:
        moment = self.noon
        for _ in range(2):
            zenith = abs(self.latitude - self.declination(moment))
            if zenith >= math.pi / 2:
                return None
            altitude = math.degrees(math.atan(1 / (ASR_SHADOW + math.tan(zenith))))
            found = self.at(altitude, after_noon=True)
            if found is None:
                return None
            moment = found
        return moment


def _minute(moment: datetime) -> datetime:
    return (moment + timedelta(seconds=30)).replace(second=0, microsecond=0)


def sun_day(place: Place, on: date) -> SunDay | None:
    """None beyond the polar circles: on days when the sun does not rise or set, or when it
    rises only by its edge, too low for a shadow to tell Asr."""
    if place.latitude is None or place.longitude is None:
        raise ValueError(f"no coordinates to calculate from: {place.key}")
    sun = _Sun(place.latitude, place.longitude, ZoneInfo(place.timezone), on)
    sunrise = sun.at(-SUNSET_ANGLE, after_noon=False)
    sunset = sun.at(-SUNSET_ANGLE, after_noon=True)
    asr = sun.asr()
    if sunrise is None or sunset is None or asr is None:
        return None
    # Where the sun does not get low enough, a share of the night: the angle over 60.
    night = timedelta(days=1) - (sunset - sunrise)
    fajr_angle = FAJR_ANGLE[place.method]
    fajr = sun.at(-fajr_angle, after_noon=False) or sunrise - night * (fajr_angle / 60)
    if place.method == "umm_al_qura":
        isha = sunset + (UMM_AL_QURA_ISHA_IN_RAMADAN if is_ramadan(on) else UMM_AL_QURA_ISHA)
    else:
        isha = sun.at(-ISHA_ANGLE, after_noon=True) or sunset + night * (ISHA_ANGLE / 60)
    sunset, asr, isha = _minute(sunset), _minute(asr), _minute(isha)
    return SunDay(
        fajr=_minute(fajr),
        sunrise=_minute(sunrise),
        zuhr=_minute(sun.noon),
        asr=asr,
        # Near the polar circles the day or the night is too short for the usual lengths.
        makruh=max(asr, sunset - MAKRUH_BEFORE_SUNSET),
        sunset=sunset,
        maghrib=sunset,
        maghrib_end=min(sunset + MAGHRIB_LASTS, isha),
        isha=isha,
    )
