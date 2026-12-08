"""Websocket API for Scheduler+.

The frontend communicates with Scheduler+ exclusively through these
commands - no REST endpoints, no direct service calls for managing
schedules. Validation of untrusted input lives entirely here, at the
system boundary; the domain models (Schedule/Rule) and the scheduling
engine assume any data reaching them is already well-formed.
"""

from __future__ import annotations

import base64
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Final

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ENABLE_BRIGHTNESS,
    CONF_ENABLE_FADE_IN,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_WEEKDAY_DAYS,
    CONF_WEEKEND_DAYS,
    CONF_WORKING_HOURS_END,
    CONF_WORKING_HOURS_START,
    DEFAULT_ENABLE_BRIGHTNESS,
    DEFAULT_ENABLE_FADE_IN,
    DEFAULT_WEEKDAY_DAYS,
    DEFAULT_WEEKEND_DAYS,
    DEFAULT_WORKING_HOURS_END,
    DEFAULT_WORKING_HOURS_START,
    DOMAIN,
    DayConditionType,
    DeviceType,
    TimeProviderType,
)
from .coordinator import SchedulerPlusCoordinator
from .day_conditions.hebrew_dates import describe_day, parse_hebrew_day
from .models import Rule, RuleDateMode, Schedule, ScheduleTemplate, TemplateScope, Weekday
from .modes import (
    orphaned_run_schedules,
    prune_dates,
    revise,
    window_suppresses_timestamp,
    with_date,
)
from .report import MAX_REPORT_ENTITIES, ReportError, ReportRangeError, async_build_report
from .report_branding import async_get_site_logo
from .scheduler import ScheduleConflict, SchedulerEngine, apply_edit
from .storage import SchedulerPlusStoreData


_DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
_TIME_RE = r"^\d{2}:\d{2}$"

_TIME_PLAN_PERIOD_SCHEMA = vol.Schema(
    {
        vol.Required("start"): vol.Match(_TIME_RE),
        vol.Required("end"): vol.Match(_TIME_RE),
        # This period's own settings, merged over the rule's action when
        # it starts - e.g. {"target_temperature": 72} for a climate rule.
        vol.Optional("action"): dict,
    }
)


def _validate_date_range(value: Any) -> tuple[str, str]:
    """Validate a [start, end] pair of "YYYY-MM-DD" strings, start <= end."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise vol.Invalid("date_ranges entries must be a [start, end] pair")
    start, end = value
    if not (
        isinstance(start, str)
        and isinstance(end, str)
        and re.match(_DATE_RE, start)
        and re.match(_DATE_RE, end)
    ):
        raise vol.Invalid('date_ranges entries must be "YYYY-MM-DD" strings')
    if start > end:
        raise vol.Invalid("date_ranges start must not be after end")
    return (start, end)


def _validate_hebrew_range(value: Any) -> tuple[str, str]:
    """Validate a ["kislev-25", "teves-2"] pair of yearly Hebrew dates."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise vol.Invalid("hebrew_date_ranges entries must be a [start, end] pair")
    start, end = value
    try:
        parse_hebrew_day(str(start))
        parse_hebrew_day(str(end))
    except ValueError as err:
        raise vol.Invalid(str(err)) from err
    return (str(start), str(end))


def _validate_time_enabled(value: dict[str, Any]) -> dict[str, Any]:
    """Require at least one of on_enabled/off_enabled to stay True.

    A rule that acts on neither side would be scheduled and simply do
    nothing, which is never useful and is almost certainly a UI bug or a
    mistaken edit, so it's rejected here rather than silently accepted.
    """
    if not value.get("on_enabled", True) and not value.get("off_enabled", True):
        raise vol.Invalid("At least one of on_enabled or off_enabled must be true")
    time_plan = value.get("time_plan") or {}
    if time_plan.get("enabled") and (
        not value.get("on_enabled", True) or not value.get("off_enabled", True)
    ):
        raise vol.Invalid("A Time plan requires both On time and Off time")
    if time_plan.get("enabled") and not time_plan.get("periods") and not (
        time_plan.get("on_minutes") and time_plan.get("off_minutes")
    ):
        raise vol.Invalid("A Time plan requires at least one time period")
    if value.get("manual_auto_off_minutes") is not None and (
        not value.get("on_enabled", True) or not value.get("off_enabled", True)
    ):
        raise vol.Invalid("Manual auto-off requires both On time and Off time")
    outdoor = value.get("outdoor_condition")
    if outdoor is not None and outdoor["watch"]:
        if not value.get("on_enabled", True) or not value.get("off_enabled", True):
            raise vol.Invalid(
                "Watching the outdoor temperature requires both On time and Off time"
            )
        if time_plan.get("enabled"):
            raise vol.Invalid(
                "Watching the outdoor temperature is not available with a Time plan"
            )
    return value


def _get_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the single Scheduler+ config entry, if set up.

    Looked up dynamically (rather than captured at registration time)
    because websocket commands are registered once in async_setup(), before
    any config entry necessarily exists.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def get_coordinator(hass: HomeAssistant) -> SchedulerPlusCoordinator | None:
    """Return the coordinator for the single Scheduler+ config entry.

    Public because services.py needs the same lookup: set_mode goes through
    the same data and the same persist helper as the websocket commands,
    so a mode toggled from an automation is indistinguishable from one
    toggled on the card.
    """
    entry = _get_entry(hass)
    return entry.runtime_data.coordinator if entry is not None else None


_TIME_SPEC_SCHEMA = vol.Schema(
    {
        vol.Required("provider"): vol.Coerce(TimeProviderType),
        vol.Optional("params", default=dict): dict,
    }
)

_RULE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("id"): str,
            vol.Required("name"): str,
            vol.Optional("enabled", default=True): bool,
            # Required even for RuleDateMode.INCLUDE rules, which ignore it -
            # keeping it non-optional avoids a conditional-on-date_mode schema.
            # The frontend fills it with every day for INCLUDE rules.
            vol.Required("days"): vol.All(
                cv.ensure_list, [vol.Coerce(Weekday)], vol.Length(min=1)
            ),
            vol.Optional("date_mode", default=RuleDateMode.ALWAYS): vol.Coerce(
                RuleDateMode
            ),
            vol.Optional("dates", default=list): vol.All(
                cv.ensure_list, [vol.Match(_DATE_RE)]
            ),
            vol.Optional("date_ranges", default=list): vol.All(
                cv.ensure_list, [_validate_date_range]
            ),
            vol.Optional("day_conditions", default=list): vol.All(
                cv.ensure_list, [vol.Coerce(DayConditionType)]
            ),
            vol.Optional("hebrew_date_ranges", default=list): vol.All(
                cv.ensure_list, [_validate_hebrew_range]
            ),
            vol.Required("on_time"): _TIME_SPEC_SCHEMA,
            vol.Required("off_time"): _TIME_SPEC_SCHEMA,
            vol.Optional("on_enabled", default=True): bool,
            vol.Optional("off_enabled", default=True): bool,
            vol.Optional("allow_override", default=True): bool,
            vol.Optional("override_grace_minutes", default=15): vol.All(
                vol.Coerce(int), vol.Range(min=1)
            ),
            vol.Optional("action", default=dict): dict,
            vol.Optional("actions", default=None): vol.Any(None, [dict]),
            vol.Optional("off_action", default=None): vol.Any(None, dict),
            vol.Optional("time_plan", default=None): vol.Any(
                None,
                vol.Schema(
                    {
                        vol.Optional("enabled", default=False): bool,
                        vol.Optional("on_minutes", default=60): vol.All(
                            vol.Coerce(int), vol.Range(min=1)
                        ),
                        vol.Optional("off_minutes", default=60): vol.All(
                            vol.Coerce(int), vol.Range(min=1)
                        ),
                        vol.Optional("periods", default=list): [_TIME_PLAN_PERIOD_SCHEMA],
                    }
                ),
            ),
            vol.Optional("manual_auto_off_minutes", default=None): vol.Any(
                None, vol.All(vol.Coerce(int), vol.Range(min=1, max=1440))
            ),
            # See outdoor.py. Only offered for climate rules by the editor.
            vol.Optional("outdoor_condition", default=None): vol.Any(
                None,
                vol.Schema(
                    {
                        vol.Required("operator"): vol.In(["below", "above"]),
                        vol.Required("threshold"): vol.All(
                            vol.Coerce(float), vol.Range(min=-100, max=150)
                        ),
                        vol.Optional("hysteresis", default=2): vol.All(
                            vol.Coerce(float), vol.Range(min=0, max=20)
                        ),
                        vol.Optional("watch", default=False): bool,
                        vol.Optional("entity_id", default=None): vol.Any(
                            None, cv.entity_id
                        ),
                    }
                ),
            ),
        }
    ),
    _validate_time_enabled,
)

_SCHEDULE_FIELDS = {
    vol.Required("name"): str,
    vol.Required("device_type"): vol.Coerce(DeviceType),
    vol.Required("entities"): vol.All(
        cv.ensure_list, [cv.entity_id], vol.Length(min=1)
    ),
    vol.Optional("enabled", default=True): bool,
    vol.Optional("rules", default=list): [_RULE_SCHEMA],
    # Seasonal active window - see Schedule.is_active_on's docstring for why
    # this is a schedule-level, date-range-only concept distinct from a
    # Rule's own date_mode/dates/date_ranges.
    vol.Optional("active_date_mode", default=RuleDateMode.ALWAYS): vol.Coerce(
        RuleDateMode
    ),
    vol.Optional("active_date_ranges", default=list): vol.All(
        cv.ensure_list, [_validate_date_range]
    ),
    # A manager-triggered pause, "paused through and including this date" -
    # see Schedule.is_overridden's docstring. Date-granularity (not
    # datetime), reusing the same _DATE_RE every other date field already
    # validates against.
    vol.Optional("override_until", default=None): vol.Any(None, vol.Match(_DATE_RE)),
    # Per-device stagger, entity_id -> minutes - see Schedule.entity_offsets.
    vol.Optional("entity_offsets", default=dict): {
        cv.entity_id: vol.All(vol.Coerce(int), vol.Range(min=-240, max=240))
    },
}


_TEMPLATE_FIELDS = {
    vol.Required("name"): str,
    vol.Required("device_type"): vol.Coerce(DeviceType),
    vol.Optional("rules", default=list): [_RULE_SCHEMA],
    vol.Optional("scope", default=TemplateScope.SCHEDULE): vol.Coerce(TemplateScope),
}


_DEVICE_TYPE_DOMAINS: dict[DeviceType, tuple[str, ...]] = {
    DeviceType.LIGHT: ("light",),
    DeviceType.CLIMATE: ("climate",),
    DeviceType.SWITCH: ("switch",),
    DeviceType.LIGHT_SWITCH: ("light", "switch"),
}


def _mismatched_entities(device_type: DeviceType, entities: list[str]) -> list[str]:
    """Return any entity_ids whose domain doesn't match `device_type`.

    LIGHT_SWITCH allows either light.* or switch.* - see DeviceType's
    docstring for why it's a domain *group*, not a single domain.
    """
    allowed_prefixes = tuple(f"{domain}." for domain in _DEVICE_TYPE_DOMAINS[device_type])
    return [
        entity_id for entity_id in entities if not entity_id.startswith(allowed_prefixes)
    ]


def _prepare_rule_data(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill in a server-generated id for a rule payload that doesn't have one.

    Rule ids are opaque server-side identifiers with no independent
    websocket commands addressing them directly, so the client is never
    required to manage them: a rule echoed back from a previous
    create/update keeps its id, and a newly added rule gets a fresh one.
    """
    return {**raw, "id": raw.get("id") or str(uuid.uuid4())}


def _build_schedule(schedule_id: str, msg: dict[str, Any]) -> Schedule:
    """Build a Schedule from an already-validated create/update message."""
    rules = []
    for raw_rule in msg["rules"]:
        prepared = _prepare_rule_data(raw_rule)
        if prepared.get("actions") is None:
            prepared["actions"] = [prepared.get("action", {})]
        rules.append(Rule.from_dict(prepared))
    return Schedule(
        id=schedule_id,
        name=msg["name"],
        enabled=msg["enabled"],
        device_type=msg["device_type"],
        entities=list(msg["entities"]),
        rules=rules,
        active_date_mode=msg["active_date_mode"],
        active_date_ranges=frozenset(msg["active_date_ranges"]),
        override_until=msg["override_until"],
        entity_offsets={
            entity_id: minutes
            for entity_id, minutes in msg["entity_offsets"].items()
            if minutes and entity_id in msg["entities"]
        },
    )


def _build_template(template_id: str, msg: dict[str, Any]) -> ScheduleTemplate:
    """Build a ScheduleTemplate from an already-validated create_template message.

    Rules run through _prepare_rule_data just like a schedule's do, since a
    template saved from an in-progress schedule editor will contain rules
    that don't have an id yet - Rule.from_dict requires one.
    """
    return ScheduleTemplate(
        id=template_id,
        name=msg["name"],
        device_type=msg["device_type"],
        rules=[Rule.from_dict(_prepare_rule_data(rule)) for rule in msg["rules"]],
        scope=msg["scope"],
    )


async def _async_persist(
    coordinator: SchedulerPlusCoordinator, schedules: list[dict[str, Any]]
) -> None:
    """Replace the schedules list, notify listeners, and persist to storage.

    Notifying listeners (via async_set_updated_data) is what causes the
    SchedulerEngine to immediately rescan and reschedule based on the new
    data - the engine never has to be told about a change directly.
    `user_preferences`/`templates` are carried over unchanged - this
    function only ever touches schedules, and coordinator.data is replaced
    wholesale, so dropping either here would silently erase every user's
    saved preferences or every saved template the next time any schedule
    was created, updated, or deleted.
    """
    known = {raw["id"] for raw in schedules}
    modes = []
    for mode in coordinator.data.get("modes", []):
        modes.append(
            {
                **mode,
                "run_schedules": [
                    sid for sid in mode.get("run_schedules", []) if sid in known
                ],
                "skip_schedules": [
                    sid for sid in mode.get("skip_schedules", []) if sid in known
                ],
            }
        )

    new_data: SchedulerPlusStoreData = {
        **coordinator.data,
        "schedules": schedules,
        "modes": prune_dates(modes, dt_util.now().date()),
        "occurrence_edits": _prune_edits(
            coordinator.data.get("occurrence_edits") or [], schedules
        ),
    }
    coordinator.async_set_updated_data(new_data)
    await coordinator.async_save()


# One-day edits older than this are dropped on the next save: the engine
# looks back at most three days (an open Shabbos/Yom Tov window).
_EDIT_RETENTION_DAYS: Final = 4


def _prune_edits(
    edits: list[dict[str, Any]], schedules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop edits for past dates and for rules or schedules that are gone."""
    rule_keys = {
        (raw["id"], rule["id"]) for raw in schedules for rule in raw.get("rules", [])
    }
    cutoff = (dt_util.now().date() - timedelta(days=_EDIT_RETENTION_DAYS)).isoformat()
    return [
        edit
        for edit in edits
        if (edit.get("schedule_id"), edit.get("rule_id")) in rule_keys
        and edit.get("date", "") >= cutoff
    ]


async def _async_persist_edits(
    coordinator: SchedulerPlusCoordinator, edits: list[dict[str, Any]]
) -> None:
    """Replace the one-day edits, notify listeners, and persist to storage."""
    new_data: SchedulerPlusStoreData = {
        **coordinator.data,
        "occurrence_edits": _prune_edits(edits, coordinator.data["schedules"]),
    }
    coordinator.async_set_updated_data(new_data)
    await coordinator.async_save()


async def _async_persist_templates(
    coordinator: SchedulerPlusCoordinator, templates: list[dict[str, Any]]
) -> None:
    """Replace the templates list, notify listeners, and persist to storage.

    Mirrors _async_persist exactly, but for `templates` instead of
    `schedules` - `schedules`/`user_preferences` are carried over unchanged
    for the same reason _async_persist carries the other two over.
    """
    new_data: SchedulerPlusStoreData = {**coordinator.data, "templates": templates}
    coordinator.async_set_updated_data(new_data)
    await coordinator.async_save()


async def async_persist_modes(
    coordinator: SchedulerPlusCoordinator,
    modes: list[dict[str, Any]],
    *,
    schedules: list[dict[str, Any]] | None = None,
) -> None:
    """Replace the modes list (and optionally schedules), notify, and persist.

    Mirrors _async_persist for `modes`. `schedules` is only passed when a
    mode change has to pause one (see _paused_by, below); everything else
    in coordinator.data is carried over for the same reason the other
    persist helpers carry their siblings over.

    Past date choices are pruned on the way out - see modes.prune_dates.
    """
    new_data: SchedulerPlusStoreData = {
        **coordinator.data,
        "modes": prune_dates(modes, dt_util.now().date()),
    }
    if schedules is not None:
        new_data["schedules"] = schedules
    coordinator.async_set_updated_data(new_data)
    await coordinator.async_save()


def _paused_by(
    coordinator: SchedulerPlusCoordinator,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pause every schedule the `before` -> `after` mode change orphaned.

    Returns the (possibly unchanged) schedules list and the *names* of the
    schedules that were paused, so the caller can tell the user what its
    save just did to schedules it wasn't editing - an unannounced pause is
    exactly the kind of thing someone only discovers at 6am.
    """
    orphaned = orphaned_run_schedules(before, after)
    if not orphaned:
        return coordinator.data["schedules"], []
    schedules = [
        {**raw, "enabled": False} if raw["id"] in orphaned and raw["enabled"] else raw
        for raw in coordinator.data["schedules"]
    ]
    paused = [
        raw["name"]
        for raw in coordinator.data["schedules"]
        if raw["id"] in orphaned and raw["enabled"]
    ]
    return schedules, paused


# How far _next_active_date will walk forward before giving up. A mode's
# weekly repeat resolves within 7 days and its date choices are explicit,
# so anything this far out is a schedule that has no next active date
# rather than one we just haven't found yet.
_NEXT_ACTIVE_SCAN_DAYS: Final = 370


def _next_active_date(
    engine: SchedulerEngine, schedule: Schedule, today: date
) -> str | None:
    """The soonest upcoming date `schedule` can actually run, if any.

    Combines the seasonal window (Schedule.is_active_on) with operating
    modes, because either can hold a schedule back and the card shows a
    single "resumes on" line for both - promising a resume date that a
    mode will block is worse than showing nothing.

    RuleDateMode.INCLUDE still supplies the starting point (a window
    that's "off" now but has a known future start); EXCLUDE has no such
    anchor, so its scan starts today. From there this walks forward day by
    day - both checks are cheap dict/string comparisons, and the walk only
    runs at all for a schedule that can't run today.
    """
    start = today
    if not schedule.is_active_on(today):
        if schedule.active_date_mode is RuleDateMode.INCLUDE:
            today_str = today.isoformat()
            upcoming = [
                start_str
                for start_str, end_str in schedule.active_date_ranges
                if end_str >= today_str
            ]
            if not upcoming:
                return None
            start = max(today, date.fromisoformat(min(upcoming)))
    elif engine.mode_allows(schedule.id, today):
        return None

    for offset in range(_NEXT_ACTIVE_SCAN_DAYS):
        day = start + timedelta(days=offset)
        if schedule.is_active_on(day) and engine.mode_allows(schedule.id, day):
            return day.isoformat()
    return None


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list_schedules"})
@websocket_api.async_response
async def websocket_list_schedules(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the stored schedules, each annotated with its next event.

    `next_event`/`next_event_action` are computed here (via the engine)
    rather than left for the frontend to work out from a separate sensor
    entity - a schedule's own list response is the one place the UI already
    has to read, and it keeps "what's next" logic in one place instead of
    duplicated between SchedulerEngine and the frontend.

    `override_pending_until` surfaces the engine's in-memory override-
    enforcement state (see SchedulerEngine.pending_override_revert_at) -
    set when one of the schedule's entities was changed manually during a
    not-allow_override rule's on-window and is still awaiting reversion,
    so the card can show that rather than leaving the change unexplained.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    engine = entry.runtime_data.engine
    today = dt_util.now().date()
    schedules = []
    for raw_schedule in entry.runtime_data.coordinator.data["schedules"]:
        schedule = Schedule.from_dict(raw_schedule)
        next_event = await engine.async_get_next_event(schedule)
        override_pending_until = engine.pending_override_revert_at(schedule.entities)
        schedules.append(
            {
                **raw_schedule,
                "next_event": next_event[0].isoformat() if next_event else None,
                "next_event_action": next_event[1] if next_event else None,
                "active_now": schedule.is_active_on(today)
                and not schedule.is_overridden(today)
                and engine.mode_allows(schedule.id, today),
                "mode_blocked": not engine.mode_allows(schedule.id, today),
                "next_active_date": _next_active_date(engine, schedule, today),
                "override_pending_until": (
                    override_pending_until.isoformat() if override_pending_until else None
                ),
            }
        )

    connection.send_result(msg["id"], {"schedules": schedules})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/create_schedule", **_SCHEDULE_FIELDS}
)
@websocket_api.async_response
async def websocket_create_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create a new schedule."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    if mismatched := _mismatched_entities(msg["device_type"], msg["entities"]):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            f"Entities do not match device_type '{msg['device_type'].value}': "
            f"{mismatched}",
        )
        return

    schedule = _build_schedule(str(uuid.uuid4()), msg)
    schedules = [*coordinator.data["schedules"], schedule.to_dict()]
    await _async_persist(coordinator, schedules)

    connection.send_result(msg["id"], {"schedule": schedule.to_dict()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/update_schedule",
        vol.Required("schedule_id"): str,
        **_SCHEDULE_FIELDS,
    }
)
@websocket_api.async_response
async def websocket_update_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Replace an existing schedule's fields."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    existing = coordinator.data["schedules"]
    if not any(s["id"] == msg["schedule_id"] for s in existing):
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Schedule not found"
        )
        return

    if mismatched := _mismatched_entities(msg["device_type"], msg["entities"]):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            f"Entities do not match device_type '{msg['device_type'].value}': "
            f"{mismatched}",
        )
        return

    schedule = _build_schedule(msg["schedule_id"], msg)
    schedules = [
        schedule.to_dict() if s["id"] == msg["schedule_id"] else s for s in existing
    ]
    await _async_persist(coordinator, schedules)

    connection.send_result(msg["id"], {"schedule": schedule.to_dict()})


def _conflict_to_dict(conflict: ScheduleConflict) -> dict[str, Any]:
    """Serialize a ScheduleConflict to the plain dict shape sent to the frontend."""
    return {
        "entity_ids": list(conflict.entity_ids),
        "candidate_rule_id": conflict.candidate_rule_id,
        "candidate_rule_name": conflict.candidate_rule_name,
        "conflicting_schedule_id": conflict.conflicting_schedule_id,
        "conflicting_schedule_name": conflict.conflicting_schedule_name,
        "conflicting_rule_id": conflict.conflicting_rule_id,
        "conflicting_rule_name": conflict.conflicting_rule_name,
        "date": conflict.date.isoformat(),
        "candidate_on_at": conflict.candidate_on_at.isoformat(),
        "candidate_off_at": conflict.candidate_off_at.isoformat(),
        "conflicting_on_at": conflict.conflicting_on_at.isoformat(),
        "conflicting_off_at": conflict.conflicting_off_at.isoformat(),
        "fixable": conflict.fixable,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/check_schedule_conflicts",
        vol.Optional("schedule_id"): str,
        **_SCHEDULE_FIELDS,
    }
)
@websocket_api.async_response
async def websocket_check_schedule_conflicts(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Preview overlap conflicts a candidate schedule would have with other schedules.

    Read-only - never persists anything, and create_schedule/update_schedule
    are unmodified by this. The frontend calls this before create/update to
    warn about entities that would be controlled by two schedules during an
    overlapping window; the schedule is only actually saved once the
    manager confirms (optionally after excluding a conflicting date on the
    other schedule via a plain update_schedule call). Advisory only: any
    caller that skips this and calls create/update directly bypasses the
    check entirely.

    `schedule_id` is omitted when previewing a brand-new schedule (not yet
    saved, so it has no id to exclude from the scan) and set to the real id
    when previewing an edit (so the schedule doesn't conflict with its own
    prior version). The same entity-domain validation as create/update is
    mirrored here so a candidate that would be rejected on save doesn't
    first report back "0 conflicts" - a confusing sequence otherwise.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    if mismatched := _mismatched_entities(msg["device_type"], msg["entities"]):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            f"Entities do not match device_type '{msg['device_type'].value}': "
            f"{mismatched}",
        )
        return

    # Real ids are always server-generated uuid4 strings, so "" can never
    # collide with one - a safe placeholder for a not-yet-saved candidate.
    candidate = _build_schedule(msg.get("schedule_id") or "", msg)
    conflicts = await entry.runtime_data.engine.async_find_conflicts(
        candidate, exclude_schedule_id=msg.get("schedule_id")
    )

    connection.send_result(
        msg["id"], {"conflicts": [_conflict_to_dict(c) for c in conflicts]}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/delete_schedule",
        vol.Required("schedule_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Delete a schedule."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    existing = coordinator.data["schedules"]
    schedules = [s for s in existing if s["id"] != msg["schedule_id"]]
    if len(schedules) == len(existing):
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Schedule not found"
        )
        return

    await _async_persist(coordinator, schedules)

    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_preferences"})
@websocket_api.async_response
async def websocket_get_preferences(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the calling user's own scheduling preferences.

    Each Home Assistant user can set their own weekday/weekend/working-
    hours split (see websocket_set_preferences) rather than sharing one
    org-wide value - this falls back to the admin-configured defaults from
    Scheduler+'s options flow (Settings > Devices & Services > Scheduler+ >
    Configure) only for a user who hasn't set their own yet. The rule
    editor uses the result to power its Weekdays/Weekend/After hours
    quick-fill presets.

    enable_brightness/enable_fade_in are different: they're org-wide
    feature toggles with no per-user override at all, so they're always
    read from the options flow and merged into the response regardless of
    which branch below fires - unlike weekday_days/etc., a user's own
    saved preferences dict never contains them.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    options = entry.options
    feature_toggles = {
        "enable_brightness": options.get(CONF_ENABLE_BRIGHTNESS, DEFAULT_ENABLE_BRIGHTNESS),
        "enable_fade_in": options.get(CONF_ENABLE_FADE_IN, DEFAULT_ENABLE_FADE_IN),
        "outdoor_temperature_entity": options.get(CONF_OUTDOOR_TEMPERATURE_ENTITY),
    }

    user_preferences = entry.runtime_data.coordinator.data["user_preferences"].get(
        connection.user.id
    )
    if user_preferences is not None:
        connection.send_result(msg["id"], {**user_preferences, **feature_toggles})
        return

    connection.send_result(
        msg["id"],
        {
            "weekday_days": list(options.get(CONF_WEEKDAY_DAYS, DEFAULT_WEEKDAY_DAYS)),
            "weekend_days": list(options.get(CONF_WEEKEND_DAYS, DEFAULT_WEEKEND_DAYS)),
            "working_hours_start": options.get(
                CONF_WORKING_HOURS_START, DEFAULT_WORKING_HOURS_START
            ),
            "working_hours_end": options.get(
                CONF_WORKING_HOURS_END, DEFAULT_WORKING_HOURS_END
            ),
            **feature_toggles,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_preferences",
        vol.Required("weekday_days"): vol.All(
            cv.ensure_list, [vol.Coerce(Weekday)], vol.Length(min=1)
        ),
        vol.Required("weekend_days"): vol.All(
            cv.ensure_list, [vol.Coerce(Weekday)], vol.Length(min=1)
        ),
        vol.Required("working_hours_start"): vol.Match(_TIME_RE),
        vol.Required("working_hours_end"): vol.Match(_TIME_RE),
    }
)
@websocket_api.async_response
async def websocket_set_preferences(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Save the calling user's own scheduling preferences.

    Stored per Home Assistant user (connection.user.id) in Scheduler+'s own
    storage, not shared org-wide - each user gets their own weekday/
    weekend/working-hours split, independent of the admin-only options
    flow defaults (which remain the fallback for anyone who hasn't set
    their own).
    """
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    preferences = {
        "weekday_days": [day.value for day in msg["weekday_days"]],
        "weekend_days": [day.value for day in msg["weekend_days"]],
        "working_hours_start": msg["working_hours_start"],
        "working_hours_end": msg["working_hours_end"],
    }
    new_data: SchedulerPlusStoreData = {
        **coordinator.data,
        "version": coordinator.data["version"],
        "schedules": coordinator.data["schedules"],
        "user_preferences": {
            **coordinator.data["user_preferences"],
            connection.user.id: preferences,
        },
    }
    coordinator.async_set_updated_data(new_data)
    await coordinator.async_save()

    connection.send_result(msg["id"], preferences)


async def _collect_day_events(
    coordinator: SchedulerPlusCoordinator,
    engine: SchedulerEngine,
    reference_date: date,
    device_type_filter: DeviceType | None,
) -> list[dict[str, Any]]:
    """Every rule occurrence on `reference_date`, across all schedules, as plain dicts.

    Shared by websocket_get_day_schedule (one date) and
    websocket_get_week_schedule (called once per day of the week) so both
    read-only reports stay backed by the exact same
    SchedulerEngine.async_get_day_occurrences resolution logic.

    One occurrence becomes one event per group of entities that run at
    the same times: a per-device offset, or a mode override suppressing
    some devices, splits it. `on_at`/`off_at` are when each side actually
    runs (None if disabled, skipped or suppressed); `planned_on_at`/
    `planned_off_at` are the rule's own times before any one-day edit, and
    `edits` holds those edits by side, so the Day view can show and undo
    them. An occurrence skipped outright is still listed.
    """
    override_ids, override_windows = await engine.async_override_windows(
        [reference_date]
    )
    events: list[dict[str, Any]] = []
    for raw_schedule in coordinator.data["schedules"]:
        schedule = Schedule.from_dict(raw_schedule)
        if device_type_filter is not None and schedule.device_type != device_type_filter:
            continue

        check_override = bool(override_windows) and schedule.id not in override_ids
        for rule, occurrence in await engine.async_get_day_occurrences(
            schedule, reference_date
        ):
            # Group entities by their effective times (offset, and which
            # sides survive override suppression).
            buckets: dict[
                tuple[int, datetime | None, datetime | None], list[str]
            ] = {}
            for eid in schedule.entities:
                offset = schedule.offset_for(eid)
                eff_on = occurrence.on_when + offset if occurrence.on_when else None
                eff_off = occurrence.off_when + offset if occurrence.off_when else None
                if check_override:
                    scheduled = eff_on is not None or eff_off is not None
                    if eff_on is not None and window_suppresses_timestamp(
                        override_windows, eid, dt_util.as_utc(eff_on)
                    ):
                        eff_on = None
                    if eff_off is not None and window_suppresses_timestamp(
                        override_windows, eid, dt_util.as_utc(eff_off)
                    ):
                        eff_off = None
                    if scheduled and eff_on is None and eff_off is None:
                        continue  # wholly taken over by a mode's schedule
                minutes = int(offset.total_seconds() // 60)
                buckets.setdefault((minutes, eff_on, eff_off), []).append(eid)

            for (minutes, eff_on, eff_off), ents in buckets.items():
                offset = timedelta(minutes=minutes)
                events.append(
                    {
                        "schedule_id": schedule.id,
                        "schedule_name": schedule.name,
                        "device_type": schedule.device_type.value,
                        "entities": ents,
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "date": reference_date.isoformat(),
                        "action": engine.action_at(
                            rule, reference_date, occurrence.on_at
                        ),
                        "off_action": rule.off_action if eff_off else None,
                        "outdoor_condition": rule.outdoor_condition,
                        "on_at": eff_on.isoformat() if eff_on else None,
                        "off_at": eff_off.isoformat() if eff_off else None,
                        "on_enabled": rule.on_enabled,
                        "off_enabled": rule.off_enabled,
                        "planned_on_at": (occurrence.on_at + offset).isoformat()
                        if rule.on_enabled
                        else None,
                        "planned_off_at": (occurrence.off_at + offset).isoformat()
                        if rule.off_enabled
                        else None,
                        "offset_minutes": minutes,
                        "time_plan": bool(
                            rule.time_plan and rule.time_plan.get("enabled")
                        ),
                        "edits": occurrence.edits,
                    }
                )
    return events


def _calendar(hass: HomeAssistant, day: date) -> dict[str, Any]:
    """Hebrew date, holidays and parsha for `day` - see hebrew_dates.describe_day."""
    return describe_day(day, israel=hass.config.country == "IL")


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_day_schedule",
        vol.Required("date"): vol.Match(_DATE_RE),
        vol.Optional("device_type"): vol.Coerce(DeviceType),
    }
)
@websocket_api.async_response
async def websocket_get_day_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return every rule occurrence on a given date, across all schedules.

    Read-only reporting endpoint powering the card's Day view dialog.
    Reuses the engine's own occurrence-resolution logic (weekday matching,
    date filters, day conditions, time providers) via
    SchedulerEngine.async_get_day_events, so the report always matches what
    the engine would actually do instead of the frontend re-deriving that
    logic independently.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    reference_date = date.fromisoformat(msg["date"])
    device_type_filter: DeviceType | None = msg.get("device_type")
    events = await _collect_day_events(
        entry.runtime_data.coordinator,
        entry.runtime_data.engine,
        reference_date,
        device_type_filter,
    )

    connection.send_result(
        msg["id"], {"events": events, "calendar": _calendar(hass, reference_date)}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_week_schedule",
        vol.Required("start_date"): vol.Match(_DATE_RE),
        vol.Optional("device_type"): vol.Coerce(DeviceType),
    }
)
@websocket_api.async_response
async def websocket_get_week_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return every rule occurrence across the 7 days starting at `start_date`.

    The week-at-a-glance view's backing endpoint: calls the same
    _collect_day_events helper as websocket_get_day_schedule once per day,
    so it inherits identical seasonal/pause gating and occurrence
    resolution without duplicating any of that logic.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    start_date = date.fromisoformat(msg["start_date"])
    device_type_filter: DeviceType | None = msg.get("device_type")
    coordinator = entry.runtime_data.coordinator
    engine = entry.runtime_data.engine

    days: list[dict[str, Any]] = []
    for offset in range(7):
        reference_date = start_date + timedelta(days=offset)
        events = await _collect_day_events(
            coordinator, engine, reference_date, device_type_filter
        )
        days.append(
            {
                "date": reference_date.isoformat(),
                "events": events,
                "calendar": _calendar(hass, reference_date),
            }
        )

    connection.send_result(msg["id"], {"days": days})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/generate_report",
        vol.Required("entities"): vol.All(
            cv.ensure_list, [cv.entity_id], vol.Length(min=1, max=MAX_REPORT_ENTITIES)
        ),
        vol.Required("start_date"): vol.Match(_DATE_RE),
        vol.Required("end_date"): vol.Match(_DATE_RE),
    }
)
@websocket_api.async_response
async def websocket_generate_report(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return a historical report of what happened to `entities` over a date range.

    Read-only, like get_day_schedule/get_week_schedule - reports what
    Home Assistant's recorder actually recorded (report.py), not anything
    Scheduler+ itself persists, so it's unaffected by which schedules
    exist. start_date/end_date are only format-checked by the schema;
    the actual start<=end and range/entity-count bounds are cross-field
    checks, so they're validated in report.async_build_report (via
    report.validate_report_bounds) and turned into ERR_INVALID_FORMAT here,
    matching how websocket_create_schedule validates device_type/entities.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    start_date = date.fromisoformat(msg["start_date"])
    end_date = date.fromisoformat(msg["end_date"])

    try:
        report = await async_build_report(hass, msg["entities"], start_date, end_date)
    except ReportRangeError as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    except ReportError as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    connection.send_result(msg["id"], report.to_dict())


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list_templates"})
@websocket_api.async_response
async def websocket_list_templates(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the stored schedule templates."""
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    connection.send_result(
        msg["id"], {"templates": entry.runtime_data.coordinator.data["templates"]}
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/create_template", **_TEMPLATE_FIELDS}
)
@websocket_api.async_response
async def websocket_create_template(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Save a new reusable schedule template.

    A template has no `entities`/`enabled` - it's applied later via
    websocket_create_schedule_from_template, which supplies those along
    with a fresh id for every rule.
    """
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    template = _build_template(str(uuid.uuid4()), msg)
    templates = [*coordinator.data["templates"], template.to_dict()]
    await _async_persist_templates(coordinator, templates)

    connection.send_result(msg["id"], {"template": template.to_dict()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/delete_template",
        vol.Required("template_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_template(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Delete a schedule template."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    existing = coordinator.data["templates"]
    templates = [t for t in existing if t["id"] != msg["template_id"]]
    if len(templates) == len(existing):
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Template not found"
        )
        return

    await _async_persist_templates(coordinator, templates)

    connection.send_result(msg["id"], {})


def _mode_date(value: str) -> str:
    """Normalize a "YYYY-MM-DD" string, rejecting non-dates like 2026-02-30."""
    try:
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError) as err:
        raise vol.Invalid("Use a valid date") from err


# Deliberately no "dates" field: individual date choices are made from the
# dashboard's per-date toggles (set_mode_date), never as part of saving the
# mode itself. Round-tripping them through the editor is what would let a
# form opened five minutes ago write a stale set of dates back over a
# toggle someone made in the meantime.
_MODE_FIELDS = {
    vol.Required("name"): vol.All(str, vol.Length(min=1, max=80)),
    vol.Optional("weekdays", default=list): [vol.In([day.value for day in Weekday])],
    vol.Optional("run_schedules", default=list): [str],
    vol.Optional("skip_schedules", default=list): [str],
    vol.Optional("override_overlapping", default=False): bool,
}


def _mode_payload(coordinator: SchedulerPlusCoordinator) -> dict[str, Any]:
    """The list_modes result body, also echoed back from every mutation."""
    return {
        "modes": coordinator.data.get("modes", []),
        "today": dt_util.now().date().isoformat(),
        "timezone": str(dt_util.DEFAULT_TIME_ZONE),
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list_modes"})
@websocket_api.async_response
async def websocket_list_modes(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return every operating mode, plus the server's idea of "today"."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return
    connection.send_result(msg["id"], _mode_payload(coordinator))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save_mode",
        vol.Inclusive("mode_id", "existing"): str,
        vol.Inclusive("rev", "existing"): int,
        **_MODE_FIELDS,
    }
)
@websocket_api.async_response
async def websocket_save_mode(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create a mode, or update an existing one the caller has actually seen.

    Updating requires the `rev` the editor was opened with. A mismatch
    means the mode changed underneath the open form - a date toggle, or
    another browser - and is rejected rather than silently overwritten.
    `mode_id` and `rev` are vol.Inclusive so an update can't skip the
    check by omitting the field.
    """
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    modes = coordinator.data.get("modes", [])
    existing: dict[str, Any] | None = None
    if "mode_id" in msg:
        existing = next((m for m in modes if m["id"] == msg["mode_id"]), None)
        if existing is None:
            connection.send_error(
                msg["id"], websocket_api.ERR_NOT_FOUND, "Mode no longer exists"
            )
            return
        if existing.get("rev", 0) != msg["rev"]:
            connection.send_error(
                msg["id"],
                "conflict",
                f"\"{existing['name']}\" was changed somewhere else while this was "
                "open. Close and reopen it to pick up the current settings.",
            )
            return

    known = {raw["id"] for raw in coordinator.data["schedules"]}
    run, skip = set(msg["run_schedules"]), set(msg["skip_schedules"])
    if not (run | skip) <= known or run & skip or not msg["name"].strip():
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "Choose existing schedules, with one action per schedule and a mode name",
        )
        return

    base = existing if existing is not None else {"id": uuid.uuid4().hex, "dates": {}}
    mode = revise(
        base,
        name=msg["name"].strip(),
        weekdays=msg["weekdays"],
        run_schedules=sorted(run),
        skip_schedules=sorted(skip),
        override_overlapping=bool(msg.get("override_overlapping", False)),
    )
    updated = (
        [mode if m["id"] == mode["id"] else m for m in modes]
        if existing is not None
        else [*modes, mode]
    )
    schedules, paused = _paused_by(coordinator, modes, updated)
    await async_persist_modes(coordinator, updated, schedules=schedules)
    connection.send_result(
        msg["id"],
        {"mode": mode, "paused_schedules": paused, **_mode_payload(coordinator)},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_mode_date",
        vol.Required("mode_id"): str,
        vol.Required("date"): _mode_date,
        vol.Required("active"): vol.Any(bool, None),
    }
)
@websocket_api.async_response
async def websocket_set_mode_date(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Pin one date on/off for a mode, or release it to the weekly repeat.

    Intentionally not revision-checked: this is a single toggle whose
    current value the caller can see on screen, not a form that can go
    stale, and rejecting it would only ever mean "press it again".
    """
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    modes = coordinator.data.get("modes", [])
    mode = next((m for m in modes if m["id"] == msg["mode_id"]), None)
    if mode is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Mode no longer exists"
        )
        return

    updated = with_date(mode, msg["date"], msg["active"])
    await async_persist_modes(
        coordinator, [updated if m["id"] == mode["id"] else m for m in modes]
    )
    connection.send_result(msg["id"], {"mode": updated, **_mode_payload(coordinator)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_mode_enabled",
        vol.Required("mode_id"): str,
        vol.Required("enabled"): bool,
    }
)
@websocket_api.async_response
async def websocket_set_mode_enabled(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Make a mode active or inactive without deleting it.

    An inactive mode is off every day (see modes.mode_active); its weekdays,
    dates and schedule choices are kept. Like set_mode_date this is a single
    visible toggle, so it isn't revision-checked.
    """
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    modes = coordinator.data.get("modes", [])
    mode = next((m for m in modes if m["id"] == msg["mode_id"]), None)
    if mode is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Mode no longer exists"
        )
        return

    updated = revise(mode, disabled=not msg["enabled"])
    await async_persist_modes(
        coordinator, [updated if m["id"] == mode["id"] else m for m in modes]
    )
    connection.send_result(msg["id"], {"mode": updated, **_mode_payload(coordinator)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/delete_mode",
        vol.Required("mode_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_mode(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Delete a mode, pausing any schedule that only ran because of it."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    modes = coordinator.data.get("modes", [])
    mode = next((m for m in modes if m["id"] == msg["mode_id"]), None)
    if mode is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Mode no longer exists"
        )
        return

    remaining = [m for m in modes if m["id"] != mode["id"]]
    schedules, paused = _paused_by(coordinator, modes, remaining)
    await async_persist_modes(coordinator, remaining, schedules=schedules)
    connection.send_result(
        msg["id"], {"paused_schedules": paused, **_mode_payload(coordinator)}
    )



_EDIT_SIDES: Final = ("on", "off", "all")
_EDIT_ACTIONS: Final = ("skip", "delay", "move")
_LOCAL_DATETIME_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$"


def _edit_error(rule: Rule, side: str, action: str, msg: dict[str, Any]) -> str | None:
    """Why this edit can't apply to `rule`, or None if its shape is fine."""
    if rule.time_plan and rule.time_plan.get("enabled"):
        if side != "all" or action == "move":
            return "A Time plan can only be skipped or delayed for the whole day"
    if side == "on" and not rule.on_enabled:
        return "This rule has no On time"
    if side == "off" and not rule.off_enabled:
        return "This rule has no Off time"
    if action == "move":
        if side == "all":
            return "Move one side at a time: choose On or Off"
        if not msg.get("at"):
            return "Choose the new time"
    if action == "delay" and not msg.get("minutes"):
        return "Choose how many minutes to delay"
    return None


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_occurrence_edit",
        vol.Required("schedule_id"): str,
        vol.Required("rule_id"): str,
        vol.Required("date"): _mode_date,
        vol.Required("side"): vol.In(_EDIT_SIDES),
        vol.Required("action"): vol.In(_EDIT_ACTIONS),
        vol.Optional("minutes"): vol.All(vol.Coerce(int), vol.Range(min=-720, max=720)),
        vol.Optional("at"): vol.Match(_LOCAL_DATETIME_RE),
    }
)
@websocket_api.async_response
async def websocket_set_occurrence_edit(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Skip, delay or move one rule occurrence, for that date only.

    `date` is the occurrence's own date (the Day view date it is listed
    under), even when its off time falls after midnight. `side` "all"
    applies to the whole occurrence and replaces any on/off edit for it;
    an on/off edit replaces an "all" one. The rule itself is unchanged.
    """
    entry = _get_entry(hass)
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return
    coordinator = entry.runtime_data.coordinator
    engine = entry.runtime_data.engine

    raw = next(
        (s for s in coordinator.data["schedules"] if s["id"] == msg["schedule_id"]), None
    )
    schedule = Schedule.from_dict(raw) if raw is not None else None
    rule = next(
        (r for r in schedule.rules if r.id == msg["rule_id"]), None
    ) if schedule is not None else None
    if schedule is None or rule is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Schedule or rule not found"
        )
        return

    side, action = msg["side"], msg["action"]
    if (problem := _edit_error(rule, side, action, msg)) is not None:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, problem)
        return

    day = date.fromisoformat(msg["date"])
    if day < dt_util.now().date() - timedelta(days=1):
        connection.send_error(
            msg["id"], websocket_api.ERR_INVALID_FORMAT, "That date has already passed"
        )
        return

    edit: dict[str, Any] = {
        "schedule_id": schedule.id,
        "rule_id": rule.id,
        "date": day.isoformat(),
        "side": side,
        "action": action,
    }
    if action == "delay":
        edit["minutes"] = msg["minutes"]
    elif action == "move":
        edit["at"] = msg["at"]

    if rule.time_plan and rule.time_plan.get("enabled"):
        runs = await engine._async_resolve_time_plan_windows(rule, day)  # noqa: SLF001
    else:
        runs = await engine._async_resolve_occurrence(rule, day)  # noqa: SLF001
        if runs is not None and rule.on_enabled and rule.off_enabled:
            current = engine.occurrence_edits(schedule.id, rule.id, day)
            on_edit = edit if side in ("on", "all") else current.get("on")
            off_edit = edit if side in ("off", "all") else current.get("off")
            on_when = apply_edit(runs[0], on_edit)
            off_when = apply_edit(runs[1], off_edit)
            if on_when is not None and off_when is not None and on_when >= off_when:
                connection.send_error(
                    msg["id"],
                    websocket_api.ERR_INVALID_FORMAT,
                    "That would turn it on after it turns off. "
                    "Change the Off time too, or skip the Off instead.",
                )
                return
    if not runs:
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "This rule doesn't run on that date",
        )
        return

    def _replaced(existing: dict[str, Any]) -> bool:
        return (
            existing.get("schedule_id") == schedule.id
            and existing.get("rule_id") == rule.id
            and existing.get("date") == edit["date"]
            and (side == "all" or existing.get("side") in (side, "all"))
        )

    edits = [
        e for e in coordinator.data.get("occurrence_edits") or [] if not _replaced(e)
    ]
    await _async_persist_edits(coordinator, [*edits, edit])
    connection.send_result(
        msg["id"], {"occurrence_edits": coordinator.data["occurrence_edits"]}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/clear_occurrence_edit",
        vol.Required("schedule_id"): str,
        vol.Required("rule_id"): str,
        vol.Required("date"): _mode_date,
        vol.Optional("side"): vol.In(_EDIT_SIDES),
    }
)
@websocket_api.async_response
async def websocket_clear_occurrence_edit(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Undo a one-day edit (one side, or every side if `side` is omitted)."""
    coordinator = get_coordinator(hass)
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Scheduler+ is not set up"
        )
        return

    side = msg.get("side")
    edits = [
        e
        for e in coordinator.data.get("occurrence_edits") or []
        if not (
            e.get("schedule_id") == msg["schedule_id"]
            and e.get("rule_id") == msg["rule_id"]
            and e.get("date") == msg["date"]
            and (side is None or e.get("side") == side)
        )
    ]
    await _async_persist_edits(coordinator, edits)
    connection.send_result(
        msg["id"], {"occurrence_edits": coordinator.data["occurrence_edits"]}
    )


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_report_logo"})
@websocket_api.async_response
async def websocket_get_report_logo(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the site's report logo (set in the options flow) as base64 PNG, or null.

    Signed-in users can already see it on every PDF report, so the printed
    day and week sheets use the same image.
    """
    png = await async_get_site_logo(hass)
    connection.send_result(
        msg["id"], {"png": base64.b64encode(png).decode("ascii") if png else None}
    )


def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register all Scheduler+ websocket commands."""
    websocket_api.async_register_command(hass, websocket_delete_mode)
    websocket_api.async_register_command(hass, websocket_list_modes)
    websocket_api.async_register_command(hass, websocket_save_mode)
    websocket_api.async_register_command(hass, websocket_set_mode_date)
    websocket_api.async_register_command(hass, websocket_set_mode_enabled)
    websocket_api.async_register_command(hass, websocket_list_schedules)
    websocket_api.async_register_command(hass, websocket_create_schedule)
    websocket_api.async_register_command(hass, websocket_update_schedule)
    websocket_api.async_register_command(hass, websocket_check_schedule_conflicts)
    websocket_api.async_register_command(hass, websocket_delete_schedule)
    websocket_api.async_register_command(hass, websocket_get_preferences)
    websocket_api.async_register_command(hass, websocket_set_preferences)
    websocket_api.async_register_command(hass, websocket_get_day_schedule)
    websocket_api.async_register_command(hass, websocket_get_week_schedule)
    websocket_api.async_register_command(hass, websocket_generate_report)
    websocket_api.async_register_command(hass, websocket_list_templates)
    websocket_api.async_register_command(hass, websocket_create_template)
    websocket_api.async_register_command(hass, websocket_delete_template)
    websocket_api.async_register_command(hass, websocket_set_occurrence_edit)
    websocket_api.async_register_command(hass, websocket_clear_occurrence_edit)
    websocket_api.async_register_command(hass, websocket_get_report_logo)
