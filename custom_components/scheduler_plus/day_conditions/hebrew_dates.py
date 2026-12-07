"""Hebrew dates, minor holidays and parshiyos, via pyluach.

hebrew_calendar.py answers the one question the Shabbos/Yom Tov
conditions need (is melacha forbidden today?) from Rosh Hashanah alone.
Everything here needs the full calendar - month lengths, leap years, the
weekly parsha - so it comes from pyluach, a small pure-Python library.

A Hebrew date starts at sunset. Functions that take a `start` moment
use `hebrew_day_for`, which moves an evening moment onto the next civil
date, so a menorah rule at candle lighting on the 24th of Kislev counts
as the first night of Chanukah.

Yearly Hebrew dates are written "<month>-<day>", e.g. "kislev-25", with
months from HEBREW_MONTHS. "adar" is Adar in an ordinary year and Adar II
in a leap year; "adar_1" is Adar I in a leap year and plain Adar
otherwise. A day 30 that a month lacks that year is simply not reached.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

from pyluach import dates as hdates, hebrewcal, parshios

from .hebrew_calendar import is_yom_tov

# Month keys in calendar order, from Tishrei. Index = sort position.
HEBREW_MONTHS: tuple[str, ...] = (
    "tishrei",
    "cheshvan",
    "kislev",
    "teves",
    "shevat",
    "adar_1",
    "adar",
    "nisan",
    "iyar",
    "sivan",
    "tammuz",
    "av",
    "elul",
)

# pyluach month number (1 = Nisan ... 7 = Tishrei ... 12 = Adar / Adar I,
# 13 = Adar II) -> HEBREW_MONTHS key, for an ordinary year.
_KEY_BY_PYLUACH_MONTH = {
    1: "nisan",
    2: "iyar",
    3: "sivan",
    4: "tammuz",
    5: "av",
    6: "elul",
    7: "tishrei",
    8: "cheshvan",
    9: "kislev",
    10: "teves",
    11: "shevat",
    12: "adar",
    13: "adar",
}

ROSH_CHODESH = "rosh_chodesh"
CHANUKAH = "chanukah"
CHOL_HAMOED = "chol_hamoed"
PURIM = "purim"
FAST_DAY = "fast_day"

_TISHA_BAV = "9 of Av"


def parse_hebrew_day(value: str) -> tuple[str, int]:
    """Split "kislev-25" into ("kislev", 25); ValueError if malformed."""
    month, sep, day = value.rpartition("-")
    if not sep or month not in HEBREW_MONTHS or not day.isdigit():
        raise ValueError(f"Not a Hebrew date: {value!r}")
    number = int(day)
    if not 1 <= number <= 30:
        raise ValueError(f"Not a Hebrew date: {value!r}")
    return month, number


@lru_cache(maxsize=2048)
def _hebrew(day: date) -> hdates.HebrewDate:
    return hdates.HebrewDate.from_pydate(day)


@lru_cache(maxsize=64)
def _is_leap(year: int) -> bool:
    return hebrewcal.Year(year).leap


def _month_key(hebrew: hdates.HebrewDate) -> str:
    if hebrew.month == 12 and _is_leap(hebrew.year):
        return "adar_1"
    return _KEY_BY_PYLUACH_MONTH[hebrew.month]


def _position(month: str, day: int, leap: bool) -> tuple[int, int]:
    """Sort key of a yearly date within one Hebrew year."""
    if month == "adar_1" and not leap:
        month = "adar"
    return HEBREW_MONTHS.index(month), day


def in_hebrew_ranges(day: date, ranges: Iterable[tuple[str, str]]) -> bool:
    """Whether civil `day` falls in any yearly ("kislev-25", "teves-2") range.

    Inclusive at both ends. A range whose end comes before its start in
    the year (e.g. "elul-25" to "tishrei-2") wraps across Rosh Hashanah.
    """
    hebrew = _hebrew(day)
    leap = _is_leap(hebrew.year)
    here = _position(_month_key(hebrew), hebrew.day, leap)
    for start, end in ranges:
        try:
            low = _position(*parse_hebrew_day(start), leap)
            high = _position(*parse_hebrew_day(end), leap)
        except ValueError:
            continue
        if low <= high:
            if low <= here <= high:
                return True
        elif here >= low or here <= high:
            return True
    return False


def day_kinds(day: date, *, israel: bool = False) -> frozenset[str]:
    """Which minor-holiday kinds civil `day` (its daytime) belongs to."""
    hebrew = _hebrew(day)
    kinds: set[str] = set()
    if hebrew.day == 30 or (hebrew.day == 1 and hebrew.month != 7):
        kinds.add(ROSH_CHODESH)
    festival = hebrew.festival(israel=israel, include_working_days=True)
    if festival == "Chanuka":
        kinds.add(CHANUKAH)
    elif festival == "Purim":
        kinds.add(PURIM)
    elif festival in ("Pesach", "Succos") and not is_yom_tov(day, israel=israel):
        kinds.add(CHOL_HAMOED)
    if hebrew.fast_day() is not None:
        kinds.add(FAST_DAY)
    return frozenset(kinds)


def hebrew_day_for(start: datetime, sunset: datetime | None) -> date:
    """The civil date whose Hebrew day `start` belongs to.

    From sunset on, a moment belongs to the next date's Hebrew day.
    """
    local_day = start.date()
    if sunset is not None and start >= sunset:
        return local_day + timedelta(days=1)
    return local_day


def matches_kind(
    kind: str, day: date, start: datetime | None, sunset: datetime | None,
    *, israel: bool = False,
) -> bool:
    """Whether an occurrence for `day` starting at `start` is on a `kind` day.

    Minor fasts run dawn to nightfall, so only Tisha B'Av claims the
    evening before; every other kind follows the Hebrew day from sunset.
    """
    if start is None:
        return kind in day_kinds(day, israel=israel)
    hebrew_day = hebrew_day_for(start, sunset)
    if kind != FAST_DAY or hebrew_day == start.date():
        return kind in day_kinds(hebrew_day, israel=israel)
    return _hebrew(hebrew_day).fast_day() == _TISHA_BAV


def describe_day(day: date, *, israel: bool = False) -> dict[str, Any]:
    """Hebrew date, holidays and (on Shabbos) parsha for a printed calendar.

    Each label is {"en": ..., "he": ...}; English uses Ashkenazi spelling.
    """
    hebrew = _hebrew(day)
    holidays: list[dict[str, str]] = []
    if hebrew.day == 30 or (hebrew.day == 1 and hebrew.month != 7):
        holidays.append({"en": "Rosh Chodesh", "he": "ראש חודש"})
    festival = hebrew.festival(israel=israel, include_working_days=True)
    if festival is not None:
        label = {
            "en": festival,
            "he": hebrew.festival(israel=israel, hebrew=True, include_working_days=True),
        }
        if festival in ("Pesach", "Succos") and not is_yom_tov(day, israel=israel):
            label = {"en": f"Chol Hamoed {festival}", "he": f"חול המועד {label['he']}"}
        holidays.append(label)
    if (fast := hebrew.fast_day()) is not None:
        holidays.append({"en": fast, "he": hebrew.fast_day(hebrew=True)})
    parsha: dict[str, str] | None = None
    if day.weekday() == 5:
        gregorian = hdates.GregorianDate(day.year, day.month, day.day)
        english = parshios.getparsha_string(gregorian, israel=israel)
        if english is not None:
            parsha = {
                "en": english,
                "he": parshios.getparsha_string(gregorian, israel=israel, hebrew=True),
            }
    return {
        "hebrew_date": {
            "en": f"{hebrew.day} {hebrew.month_name()} {hebrew.year}",
            "he": hebrew.hebrew_date_string(),
        },
        "holidays": holidays,
        "parsha": parsha,
    }
