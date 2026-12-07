"""Minor Hebrew-calendar day conditions: Rosh Chodesh, Chanukah, and more.

Unlike the Shabbos/Yom Tov conditions (yidcal.py), these read no sensors:
the date comes from the Hebrew calendar (hebrew_dates.py) and the only
time of day that matters is sunset, when the Hebrew date turns over.
"""

from __future__ import annotations

from datetime import date, datetime

from homeassistant.core import HomeAssistant
from homeassistant.helpers import sun
from homeassistant.util import dt as dt_util

from ..const import DayConditionType
from . import hebrew_dates
from .base import DayCondition


def local_sunset(hass: HomeAssistant, day: date) -> datetime | None:
    """Sunset on `day` at Home Assistant's location, in local time."""
    sunset = sun.get_astral_event_date(hass, "sunset", day)
    return dt_util.as_local(sunset) if sunset is not None else None


def hebrew_day_for(hass: HomeAssistant, reference_date: date, start: datetime | None) -> date:
    """The civil date whose Hebrew day an occurrence starting at `start` falls on."""
    if start is None:
        return reference_date
    start = dt_util.as_local(start)
    return hebrew_dates.hebrew_day_for(start, local_sunset(hass, start.date()))


class HebrewDayCondition(DayCondition):
    """Matches one minor-holiday kind, following the Hebrew day from sunset."""

    def __init__(self, kind: DayConditionType) -> None:
        """Initialize with the condition kind (its value names the kind)."""
        self._kind = kind

    async def async_check(self, hass: HomeAssistant, reference_date: date) -> bool:
        """Return whether `reference_date`'s daytime is a matching day."""
        return hebrew_dates.matches_kind(
            self._kind.value, reference_date, None, None,
            israel=hass.config.country == "IL",
        )

    async def async_check_at(
        self, hass: HomeAssistant, reference_date: date, start: datetime | None
    ) -> bool:
        """Return whether an occurrence starting at `start` falls on a matching day."""
        if start is None:
            return await self.async_check(hass, reference_date)
        start = dt_util.as_local(start)
        return hebrew_dates.matches_kind(
            self._kind.value,
            reference_date,
            start,
            local_sunset(hass, start.date()),
            israel=hass.config.country == "IL",
        )
