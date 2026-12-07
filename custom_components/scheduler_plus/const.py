"""Constants for the Scheduler+ integration."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "scheduler_plus"

# Platforms forwarded from the config entry.
PLATFORMS: Final[list[Platform]] = [Platform.BINARY_SENSOR, Platform.SENSOR]

# Fired by SchedulerEngine (under the same Context passed to the resulting
# light/switch/climate service call) each time a rule turns an entity on or
# off, so logbook.py can describe *why* it happened - this is what lets the
# entity's own Logbook entry show "triggered by Scheduler+" instead of
# nothing, the same mechanism the built-in automation/script integrations
# use for their own "triggered by automation 'X'" entries.
EVENT_RULE_TRIGGERED: Final = f"{DOMAIN}_rule_triggered"

# Home Assistant Storage helper configuration. Bump STORAGE_VERSION and add a
# migration function whenever the persisted schema shape changes.
STORAGE_VERSION: Final = 1
STORAGE_KEY: Final = DOMAIN


class DeviceType(StrEnum):
    """Device types a Schedule can target.

    LIGHT/CLIMATE/SWITCH are opaque keys into the device-handler plugin
    registry (device_handlers/__init__.py) - the engine never branches on
    their meaning, it just dispatches to whichever handler is registered
    for a given *entity's own domain* (SchedulerEngine._handler_for_entity),
    resolved per entity rather than once per schedule.

    LIGHT_SWITCH is different: it's a schedule-level tag meaning "this
    schedule's entities may be light.* or switch.*, mixed together" (see
    websocket.py's entity-domain validation) - it is never itself a
    device-handler registry key, since a mixed schedule still dispatches
    each entity to its own real handler (light.* -> LightDeviceHandler,
    switch.* -> SwitchDeviceHandler) based on that entity's actual domain.
    """

    LIGHT = "light"
    CLIMATE = "climate"
    SWITCH = "switch"
    LIGHT_SWITCH = "light_switch"


class TimeProviderType(StrEnum):
    """Time providers a Rule's on_time/off_time can resolve through.

    Identifiers only. The scheduling engine treats these as opaque keys into
    a time-provider plugin registry and never branches on their meaning.
    """

    FIXED = "fixed"
    SUNRISE = "sunrise"
    SUNSET = "sunset"
    YIDCAL = "yidcal"


class DayConditionType(StrEnum):
    """YidCal-backed day-type conditions a Rule's date filter can reference.

    Identifiers only, like DeviceType/TimeProviderType - the scheduling
    engine treats these as opaque keys into a day-condition plugin registry
    and never branches on their meaning.
    """

    SHABBOS = "shabbos"
    YOM_TOV = "yom_tov"
    EREV_SHABBOS = "erev_shabbos"
    EREV_YOM_TOV = "erev_yom_tov"
    ROSH_CHODESH = "rosh_chodesh"
    CHANUKAH = "chanukah"
    CHOL_HAMOED = "chol_hamoed"
    PURIM = "purim"
    FAST_DAY = "fast_day"


# Options-flow keys and defaults for scheduling preferences (weekday/weekend
# split, working hours). These power the frontend rule editor's quick-fill
# presets (Weekdays/Weekend/After hours). They're stored on the config
# entry's `options` - Home Assistant's standard place for integration-wide
# settings - rather than in Scheduler+'s own versioned schedules storage,
# since they're a one-time-per-installation preference, not schedule data.
CONF_WEEKDAY_DAYS: Final = "weekday_days"
CONF_WEEKEND_DAYS: Final = "weekend_days"
CONF_WORKING_HOURS_START: Final = "working_hours_start"
CONF_WORKING_HOURS_END: Final = "working_hours_end"

DEFAULT_WEEKDAY_DAYS: Final[list[str]] = ["mon", "tue", "wed", "thu", "fri"]
DEFAULT_WEEKEND_DAYS: Final[list[str]] = ["sat", "sun"]
DEFAULT_WORKING_HOURS_START: Final = "09:00"
DEFAULT_WORKING_HOURS_END: Final = "17:00"

# Org-wide feature toggles for the light rule editor's optional action
# controls (brightness, fade-in transition). Unlike the preferences above,
# these have no per-user override - they're a single admin-controlled
# switch for the whole installation, gating whether the corresponding
# control even appears in the rule editor at all.
CONF_ENABLE_BRIGHTNESS: Final = "enable_brightness"
CONF_ENABLE_FADE_IN: Final = "enable_fade_in"

DEFAULT_ENABLE_BRIGHTNESS: Final = True
DEFAULT_ENABLE_FADE_IN: Final = True

# Org-wide default outdoor temperature source for rules with an outdoor
# condition (Rule.outdoor_condition) - a temperature sensor, or a weather
# entity whose `temperature` attribute is read. A rule may name its own
# entity instead. Unset means only rules naming their own entity can check
# the outdoor temperature; the rest run as if the condition were met.
CONF_OUTDOOR_TEMPERATURE_ENTITY: Final = "outdoor_temperature_entity"
# An opt-in installation preference; an absent value preserves existing behavior.
CONF_SKIP_LATE_CLIMATE_STARTS: Final = "skip_late_climate_starts"
