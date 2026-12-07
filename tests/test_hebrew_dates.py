"""Tests for Hebrew dates, minor holidays and parshiyos (hebrew_dates.py)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.scheduler_plus.const import DayConditionType
from custom_components.scheduler_plus.day_conditions import DEFAULT_DAY_CONDITIONS
from custom_components.scheduler_plus.day_conditions.hebrew_dates import (
    CHANUKAH,
    CHOL_HAMOED,
    FAST_DAY,
    PURIM,
    ROSH_CHODESH,
    day_kinds,
    describe_day,
    hebrew_day_for,
    in_hebrew_ranges,
    matches_kind,
    parse_hebrew_day,
)

_CHANUKAH = [("kislev-25", "teves-2")]


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=dt_util.DEFAULT_TIME_ZONE)


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 12, 4), False),  # 24 Kislev
        (date(2026, 12, 5), True),  # 25 Kislev
        (date(2026, 12, 10), True),  # 30 Kislev
        (date(2026, 12, 12), True),  # 2 Teves
        (date(2026, 12, 13), False),  # 3 Teves
    ],
)
def test_range_across_months(day: date, expected: bool) -> None:
    assert in_hebrew_ranges(day, _CHANUKAH) is expected


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 9, 10), False),  # 28 Elul
        (date(2026, 9, 11), True),  # 29 Elul
        (date(2026, 9, 13), True),  # 2 Tishrei
        (date(2026, 9, 14), False),  # 3 Tishrei
    ],
)
def test_range_wraps_across_rosh_hashanah(day: date, expected: bool) -> None:
    assert in_hebrew_ranges(day, [("elul-29", "tishrei-2")]) is expected


def test_adar_means_adar_ii_in_a_leap_year() -> None:
    # 5787 is a leap year: Purim is 14 Adar II, Purim Katan 14 Adar I.
    assert in_hebrew_ranges(date(2027, 3, 23), [("adar-14", "adar-14")])
    assert not in_hebrew_ranges(date(2027, 2, 21), [("adar-14", "adar-14")])
    assert in_hebrew_ranges(date(2027, 2, 21), [("adar_1-14", "adar_1-14")])


def test_adar_1_means_adar_in_an_ordinary_year() -> None:
    # 5786 is not a leap year: Purim is 14 Adar.
    assert in_hebrew_ranges(date(2026, 3, 3), [("adar_1-14", "adar_1-14")])
    assert in_hebrew_ranges(date(2026, 3, 3), [("adar-14", "adar-14")])


def test_malformed_range_entries_never_match() -> None:
    assert not in_hebrew_ranges(date(2026, 12, 5), [("kislev-xx", "teves-2")])


@pytest.mark.parametrize("value", ["kislev", "kislev-0", "kislev-31", "nisan_2-1", "-5"])
def test_parse_rejects_bad_dates(value: str) -> None:
    with pytest.raises(ValueError):
        parse_hebrew_day(value)


def test_parse_accepts_adar_1() -> None:
    assert parse_hebrew_day("adar_1-14") == ("adar_1", 14)


@pytest.mark.parametrize(
    ("day", "kinds"),
    [
        (date(2026, 12, 7), {CHANUKAH}),
        (date(2026, 12, 10), {CHANUKAH, ROSH_CHODESH}),  # 30 Kislev
        (date(2026, 12, 11), {CHANUKAH, ROSH_CHODESH}),  # 1 Teves
        (date(2026, 9, 12), set()),  # Rosh Hashanah is not Rosh Chodesh
        (date(2026, 12, 20), {FAST_DAY}),  # 10 Teves
        (date(2026, 9, 26), set()),  # Succos - Yom Tov, not Chol Hamoed
        (date(2026, 9, 28), {CHOL_HAMOED}),
        (date(2027, 3, 23), {PURIM}),
        (date(2026, 12, 15), set()),
    ],
)
def test_day_kinds(day: date, kinds: set[str]) -> None:
    assert day_kinds(day) == kinds


def test_second_day_succos_is_chol_hamoed_in_israel() -> None:
    assert CHOL_HAMOED not in day_kinds(date(2026, 9, 27))
    assert CHOL_HAMOED in day_kinds(date(2026, 9, 27), israel=True)


def test_evening_belongs_to_next_hebrew_day() -> None:
    day = date(2026, 12, 4)
    sunset = _at(day, 16, 30)
    assert hebrew_day_for(_at(day, 16, 29), sunset) == day
    assert hebrew_day_for(_at(day, 16, 30), sunset) == day + timedelta(days=1)


def test_chanukah_starts_the_evening_before() -> None:
    eve = date(2026, 12, 4)
    sunset = _at(eve, 16, 30)
    assert matches_kind(CHANUKAH, eve, _at(eve, 17, 0), sunset)
    assert not matches_kind(CHANUKAH, eve, _at(eve, 12, 0), sunset)


def test_minor_fast_does_not_claim_the_evening_before() -> None:
    eve = date(2026, 12, 19)  # 10 Teves is the next day
    assert not matches_kind(FAST_DAY, eve, _at(eve, 19, 0), _at(eve, 16, 30))
    assert matches_kind(FAST_DAY, eve + timedelta(days=1), _at(eve + timedelta(days=1), 9, 0), None)


def test_tisha_bav_starts_the_evening_before() -> None:
    eve = date(2027, 8, 11)  # 9 Av is 2027-08-12
    assert matches_kind(FAST_DAY, eve, _at(eve, 20, 30), _at(eve, 19, 50))


def test_describe_shabbos_includes_parsha_and_dates() -> None:
    info = describe_day(date(2026, 12, 12))
    assert info["parsha"]["en"] == "Mikeitz"
    assert info["parsha"]["he"]
    assert info["hebrew_date"]["en"] == "2 Teves 5787"
    assert {"en": "Chanuka", "he": "חנוכה"} in info["holidays"]


def test_describe_weekday_has_no_parsha() -> None:
    info = describe_day(date(2026, 12, 15))
    assert info["parsha"] is None
    assert info["holidays"] == []


def test_describe_chol_hamoed_is_labelled() -> None:
    labels = [h["en"] for h in describe_day(date(2026, 9, 28))["holidays"]]
    assert labels == ["Chol Hamoed Succos"]


async def test_registered_condition_follows_sunset(hass: HomeAssistant) -> None:
    """The shipped Chanukah condition counts the first night from sunset."""
    hass.config.latitude = 40.7
    hass.config.longitude = -74.0
    condition = DEFAULT_DAY_CONDITIONS.get(DayConditionType.CHANUKAH)
    eve = date(2026, 12, 4)
    assert not await condition.async_check(hass, eve)
    assert await condition.async_check(hass, eve + timedelta(days=1))
    assert await condition.async_check_at(hass, eve, _at(eve, 20, 0))
    assert not await condition.async_check_at(hass, eve, _at(eve, 10, 0))
