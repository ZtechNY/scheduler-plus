"""Scheduling engine for Scheduler+.

Resolves each enabled Rule's on/off times for the current day (and, for
overnight rules, the previous day) via the TimeProviderRegistry, schedules
Home Assistant callbacks to fire at those moments, and dispatches the
resulting on/off actions to the appropriate DeviceHandler. This module has
no knowledge of what a "light" or "climate" entity is beyond each entity's
own domain being used to look up its handler - all device- and time-
specific behavior lives behind the two plugin registries.

Device-handler dispatch is resolved per *entity* (_handler_for_entity),
not once per schedule: a DeviceType.LIGHT_SWITCH schedule mixes light.*
and switch.* entities together, and light.turn_on/switch.turn_on are not
interchangeable services, so each entity needs its own handler lookup
based on its actual domain.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN, HVACMode
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .modes import (
    override_owner_schedule_ids,
    schedule_allowed,
    window_suppresses_timestamp,
)
from .const import DOMAIN, DayConditionType, DeviceType, EVENT_RULE_TRIGGERED
from .coordinator import SchedulerPlusCoordinator
from .day_conditions import DEFAULT_DAY_CONDITIONS, DayConditionRegistry
from .day_conditions.hebrew_dates import day_kinds, in_hebrew_ranges
from .day_conditions.hebrew_days import hebrew_day_for
from .device_handlers import (
    DEFAULT_DEVICE_HANDLERS,
    DeviceHandler,
    DeviceHandlerRegistry,
)
from .issues import async_clear_missing_entity, async_report_missing_entity
from .models import Rule, RuleDateMode, Schedule, TimeSpec, Weekday
from .outdoor import condition_met, describe, read_temperature
from .time_providers import (
    DEFAULT_TIME_PROVIDERS,
    TimeProvider,
    TimeProviderRegistry,
)

_LOGGER = logging.getLogger(__name__)

# Index i holds the Weekday for date.weekday() == i (0 = Monday ... 6 = Sunday).
_WEEKDAY_BY_ISO_INDEX: tuple[Weekday, ...] = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
    Weekday.SATURDAY,
    Weekday.SUNDAY,
)

# How far ahead async_find_conflicts checks a recurring (ALWAYS/EXCLUDE) rule
# for overlaps with other schedules - a bounded preview, not an unbounded
# scan; see async_find_conflicts' own docstring for what this misses.
_DEFAULT_CONFLICT_LOOKAHEAD_DAYS = 14

# How far ahead async_get_next_event looks for an INCLUDE rule's Hebrew
# dates or minor holidays, and how many candidate dates it collects.
_HEBREW_LOOKAHEAD_DAYS = 400
_HEBREW_MAX_CANDIDATES = 16
_HEBREW_DAY_KINDS = frozenset(
    {
        DayConditionType.ROSH_CHODESH,
        DayConditionType.CHANUKAH,
        DayConditionType.CHOL_HAMOED,
        DayConditionType.PURIM,
        DayConditionType.FAST_DAY,
    }
)

# Cap on how many days of an INCLUDE rule's date_range get checked at once
# (see _dates_in_range, used by both _candidate_dates and
# _conflict_check_dates), so a long-running range (e.g. a 90-day summer
# window) doesn't resolve an unbounded number of dates in one pass.
_MAX_INCLUDE_RANGE_CHECK_DAYS = 31

# Upper bound on one device service call, so an unresponsive device can't
# hold up the action (or catch-up) behind it. A device handler can set its
# own (DeviceHandler.service_call_timeout), e.g. for cloud thermostats.
_SERVICE_CALL_TIMEOUT_SECONDS = 15

# How many device calls run at once per integration, unless the device
# handler sets its own (DeviceHandler.max_concurrent_calls). A startup
# catch-up or a busy minute can send dozens of calls together; most
# integrations only process one at a time (PARALLEL_UPDATES), and cloud
# services throttle bursts. Waiting for a slot does not count toward the
# call's timeout, so queued calls no longer time out before they start.
_MAX_CONCURRENT_CALLS_PER_INTEGRATION = 1

# A scheduled event that fails is retried (see _RETRY_DELAYS_MINUTES);
# the failure notification and error log wait until this many attempts
# have failed, so a blip a retry fixes a minute later leaves no notice.
_NOTIFY_AFTER_FAILED_ATTEMPTS = 3

# The startup catch-up runs once Home Assistant has started and again this
# long after, for devices whose integrations finish loading late.
_SECOND_STARTUP_PASS_DELAY_SECONDS = 60

# Where the record of sent events (SchedulerEngine._fired), and the rule
# fingerprints it depends on, are kept across restarts - so a restart can
# tell an event sent before it from one missed while Home Assistant was down.
_FIRED_STORAGE_KEY = f"{DOMAIN}.fired"
_FIRED_STORAGE_VERSION = 1
_FIRED_SAVE_DELAY_SECONDS = 5

# How far back a missed event still sets its entity's state on catch-up.
_CATCH_UP_HORIZON = timedelta(hours=24)

# How many days after its on time a window's off may be found, for an off
# time that doesn't exist on the on day itself (e.g. candle lighting to
# motzei Shabbos, up to a three-day Yom Tov + Shabbos block). Refreshes
# look back as far, so a window still open from then is caught up.
_MAX_WINDOW_DAYS = 3

# How long a fired event is remembered (see SchedulerEngine._fired); longer
# than any event a refresh compares against it.
_FIRED_EVENT_RETENTION = timedelta(days=_MAX_WINDOW_DAYS + 1)

# A failed on/off is retried after these many minutes, the last one
# repeating, until it succeeds, a newer event for its entity is sent, or
# _RETRY_GIVE_UP_AFTER has passed since the first failure.
_RETRY_DELAYS_MINUTES = (1, 2, 5, 10)
_RETRY_GIVE_UP_AFTER = timedelta(hours=6)

# How long a "time could not be resolved" warning is remembered, so each
# rule warns once per day.
_UNRESOLVED_WARNING_RETENTION = timedelta(days=_MAX_WINDOW_DAYS + 7)


@dataclass(slots=True, kw_only=True, frozen=True)
class _DueEvent:
    """One scheduled on/off for one entity whose moment has already passed.

    Collected by a refresh so the entity can be caught up to its most
    recent scheduled state - see SchedulerEngine._async_refresh_all.
    """

    when: datetime
    turning_on: bool
    rule: Rule
    schedule_name: str
    entity_id: str
    device_handler: DeviceHandler
    # A Time plan period's own settings (e.g. a climate period's
    # target_temperature), layered over the rule's first on action. None
    # for every other event - see _on_actions.
    action_override: dict[str, Any] | None = None


@dataclass(slots=True, kw_only=True, frozen=True)
class Occurrence:
    """A rule's occurrence on one date, with that date's one-day edits applied.

    `on_at`/`off_at` are the rule's own times, as _async_resolve_occurrence
    returns them. `on_when`/`off_when` are when each side actually runs -
    moved or delayed by a one-day edit - or None if that side is skipped
    or disabled. `edits` maps side ("on", "off", "all") to the edit used.
    """

    on_at: datetime
    off_at: datetime
    on_when: datetime | None
    off_when: datetime | None
    edits: dict[str, dict[str, Any]]


def apply_edit(when: datetime, edit: dict[str, Any] | None) -> datetime | None:
    """Where a one-day edit puts an event planned for `when`; None if skipped.

    "delay" adds minutes (negative is earlier); "move" names the new local
    time as "YYYY-MM-DDTHH:MM".
    """
    if edit is None:
        return when
    action = edit.get("action")
    if action == "skip":
        return None
    if action == "delay":
        return when + timedelta(minutes=int(edit.get("minutes", 0)))
    if action == "move":
        moved = dt_util.parse_datetime(str(edit.get("at", "")))
        if moved is None:
            return when
        if moved.tzinfo is None:
            moved = moved.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return moved
    return when


def _period_window(
    period: Any, reference_date: date
) -> tuple[datetime, datetime] | None:
    """A Time plan period's (start, end) on `reference_date`; None if malformed.

    An end at or before the start runs past midnight into the next day.
    """
    try:
        start_time = datetime.strptime(str(period["start"]), "%H:%M").time()
        end_time = datetime.strptime(str(period["end"]), "%H:%M").time()
    except (KeyError, TypeError, ValueError):
        return None
    start_at = datetime.combine(
        reference_date, start_time, tzinfo=dt_util.DEFAULT_TIME_ZONE
    )
    end_at = datetime.combine(reference_date, end_time, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    if end_at <= start_at:
        end_at += timedelta(days=1)
    return (start_at, end_at)


def _fingerprint(schedule: Schedule, rule: Rule) -> str:
    """A digest of everything that decides when `rule` acts on which entity.

    Fields added after v0.6.7 are left out while empty, so upgrading
    doesn't change an existing rule's fingerprint - a change makes the
    next refresh forget the rule's sent events and send its latest again.
    """
    rule_data = rule.to_dict()
    if not rule_data.get("hebrew_date_ranges"):
        rule_data.pop("hebrew_date_ranges", None)
    parts: list[Any] = [rule_data, schedule.entities]
    if schedule.entity_offsets:
        parts.append(schedule.entity_offsets)
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str).encode()
    ).hexdigest()


def _is_window_rule(rule: Rule) -> bool:
    """Whether `rule` defines a state (on and off, or a Time plan), not one action."""
    if rule.time_plan and rule.time_plan.get("enabled"):
        return True
    return rule.on_enabled and rule.off_enabled


def _on_actions(
    rule: Rule, override: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """The actions a turn-on sends: rule.actions, with `override` merged into the first."""
    actions = [dict(action) for action in rule.actions] or [dict(rule.action)]
    if override:
        actions[0] = {**actions[0], **override}
    return actions


@dataclass(slots=True, kw_only=True)
class _Retry:
    """An event being sent, or waiting to be sent again after a failure.

    `unsub` cancels the pending retry timer; it is None while an attempt
    is in flight.
    """

    event: _DueEvent
    unsub: CALLBACK_TYPE | None = None


@dataclass(slots=True, kw_only=True, frozen=True)
class ScheduleConflict:
    """One detected overlap between a candidate schedule's rule and another schedule's.

    A transient computed result (never persisted - unlike models.py's
    round-tripping domain shapes), returned by SchedulerEngine.async_find_
    conflicts and serialized to a plain dict by the websocket layer.

    `entity_ids` is the *schedule-level* entity intersection between the
    two schedules (entities live on Schedule, not per-rule) - so a
    conflict spanning three shared entities is one record listing all
    three, not three separate records, and fixing it (see websocket.py's
    check_schedule_conflicts docstring) resolves it for all of them at
    once.
    """

    entity_ids: tuple[str, ...]
    candidate_rule_id: str
    candidate_rule_name: str
    conflicting_schedule_id: str
    conflicting_schedule_name: str
    conflicting_rule_id: str
    conflicting_rule_name: str
    date: date
    candidate_on_at: datetime
    candidate_off_at: datetime
    conflicting_on_at: datetime
    conflicting_off_at: datetime
    fixable: bool


class SchedulerEngine:
    """Evaluates schedules and drives entities via device-handler plugins.

    Owns no persistent state of its own: schedule/rule data always comes
    from the coordinator, which the engine treats as read-only and
    re-reads on every refresh. Only the set of currently pending
    async_track_point_in_time callbacks - plus, for climate rules with
    override enforcement active, a per-entity state-change subscription
    and the context id of our own last service call to that entity - is
    engine-local state, so a refresh can safely cancel and replace it. The
    record of which scheduled events were already sent (for catch-up) is
    saved to its own small store, so after a restart a one-sided rule's
    event that already went out isn't sent again (see _should_catch_up).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: SchedulerPlusCoordinator,
        *,
        time_providers: TimeProviderRegistry = DEFAULT_TIME_PROVIDERS,
        device_handlers: DeviceHandlerRegistry = DEFAULT_DEVICE_HANDLERS,
        day_conditions: DayConditionRegistry = DEFAULT_DAY_CONDITIONS,
        outdoor_temperature_entity: str | None = None,
        skip_late_climate_starts: bool = False,
    ) -> None:
        """Initialize the engine.

        `time_providers`/`device_handlers`/`day_conditions` default to the
        production registries but can be overridden, so the engine can be
        unit tested with fake plugins instead of real sun calculations,
        service calls, or YidCal sensor state.
        """
        self.hass = hass
        self._coordinator = coordinator
        self._time_providers = time_providers
        self._device_handlers = device_handlers
        self._day_conditions = day_conditions
        self._skip_late_climate_starts = skip_late_climate_starts
        self._unsub_rules: dict[str, list[CALLBACK_TYPE]] = {}
        self._unsub_midnight: CALLBACK_TYPE | None = None
        self._unsub_coordinator: CALLBACK_TYPE | None = None
        # entity_id -> context id of our own most recent service call to it,
        # so override enforcement can recognize "that state change was us".
        self._last_self_context: dict[str, str] = {}
        # entity_id -> teardown for that entity's currently-armed override
        # enforcement (state-change subscription + any pending reapply
        # timer), if any rule with allow_override=False is in its window.
        self._active_enforcement: dict[str, CALLBACK_TYPE] = {}
        # entity_id -> when a currently-pending reapply timer will fire, for
        # entities with a manual change awaiting reversion right now - a
        # side channel onto the same timer _arm_override_enforcement already
        # tracks in `unsub_timer`, purely so callers like the websocket API
        # can answer "is this overridden right now, and when does it
        # revert" without reaching into that closure. Populated/cleared
        # alongside the real timer; see _arm_override_enforcement.
        self._pending_reapply_at: dict[str, datetime] = {}
        # Serializes refreshes: each one cancels and re-creates rule
        # callbacks across awaits, so two interleaved refreshes could leave
        # callbacks behind for a rule that has since been deleted.
        self._refresh_lock = asyncio.Lock()
        # (rule_id, entity_id, timestamp, turning_on) -> when, for every
        # scheduled event already sent, so a rescan never re-sends one.
        self._fired: dict[tuple[str, str, int, bool], datetime] = {}
        # rule_id -> serialized rule as last refreshed; a change re-arms
        # that rule's catch-up.
        self._rule_fingerprints: dict[str, str] = {}
        self._fired_store: Store[dict[str, Any]] = Store(
            hass, _FIRED_STORAGE_VERSION, _FIRED_STORAGE_KEY
        )
        self._started = False
        self._unsub_started: CALLBACK_TYPE | None = None
        self._unsub_second_pass: CALLBACK_TYPE | None = None
        self._unsub_watched: CALLBACK_TYPE | None = None
        self._catch_up_tasks: set[asyncio.Task[None]] = set()
        # entity_id -> the event being sent to it until it succeeds; at most
        # one per entity, since a newer event supersedes it.
        self._retries: dict[str, _Retry] = {}
        # integration (entity platform) -> limit on concurrent device calls;
        # see _MAX_CONCURRENT_CALLS_PER_INTEGRATION.
        self._call_slots: dict[str, asyncio.Semaphore] = {}
        # (rule_id, date) already warned about as unresolvable.
        self._unresolved_warned: set[tuple[str, date]] = set()
        # Default source for Rule.outdoor_condition - see outdoor.py.
        self._outdoor_temperature_entity = outdoor_temperature_entity
        # rule_id -> (window on_at, whether the outdoor condition is met),
        # for a rule watching the outdoor temperature during its window.
        # Outlives a rescan's teardown/re-arm of the watch, so a window
        # keeps its hysteresis state; cleared when the window ends.
        self._outdoor_state: dict[str, tuple[datetime, bool]] = {}
        # rule_id -> token of the outdoor watch currently armed for it.
        self._outdoor_watching: dict[str, object] = {}
        # Rule ids already warned about having no outdoor temperature source.
        self._outdoor_unconfigured_warned: set[str] = set()

    async def async_start(self) -> None:
        """Start the engine once Home Assistant has started.

        The first scan waits for EVENT_HOMEASSISTANT_STARTED (or runs now if
        Home Assistant is already running), so the devices it catches up
        exist by then, and runs once more a minute later for late ones.
        After that it rescans at every local midnight, whenever the
        coordinator's data changes (so websocket edits apply immediately),
        and whenever an entity a time provider or day condition reads
        changes state.

        The record of events sent before the last shutdown is loaded first,
        so the startup catch-up can tell them from ones that were missed.
        """
        await self._async_load_fired()
        self._unsub_midnight = async_track_time_change(
            self.hass, self._async_handle_midnight, hour=0, minute=0, second=0
        )
        self._unsub_coordinator = self._coordinator.async_add_listener(
            self._handle_coordinator_update
        )
        watched = (
            self._time_providers.watched_entity_ids
            | self._day_conditions.watched_entity_ids
        )
        if watched:
            self._unsub_watched = async_track_state_change_event(
                self.hass, sorted(watched), self._handle_watched_entity_change
            )
        self._unsub_started = async_at_started(self.hass, self._async_handle_started)

    async def _async_handle_started(self, _hass: HomeAssistant) -> None:
        """Run the startup catch-up, then schedule the second one."""
        self._unsub_started = None
        self._started = True
        await self._async_refresh_all(startup=True)
        if self._started:  # not stopped while that ran
            self._unsub_second_pass = async_call_later(
                self.hass, _SECOND_STARTUP_PASS_DELAY_SECONDS, self._async_second_pass
            )

    async def _async_second_pass(self, _now: datetime) -> None:
        """Repeat the startup catch-up for devices that appeared late."""
        self._unsub_second_pass = None
        await self._async_refresh_all(startup=True, second_pass=True)

    async def _async_load_fired(self) -> None:
        """Restore the sent-event record and rule fingerprints saved last run.

        A missing or unreadable file just means a restart with no record:
        every due event is then caught up, as before this was saved.
        """
        try:
            data = await self._fired_store.async_load()
        except Exception:  # noqa: BLE001 - never block startup on this file
            _LOGGER.exception("Could not read the Scheduler+ sent-event record")
            return
        if not isinstance(data, dict):
            return
        cutoff = dt_util.utcnow() - _FIRED_EVENT_RETENTION
        for entry in data.get("fired") or []:
            try:
                rule_id, entity_id, timestamp, turning_on = entry
                when = dt_util.utc_from_timestamp(int(timestamp))
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            if when > cutoff:
                key = self._fired_key(str(rule_id), str(entity_id), when, bool(turning_on))
                self._fired[key] = when
        fingerprints = data.get("fingerprints")
        if isinstance(fingerprints, dict):
            for rule_id, fingerprint in fingerprints.items():
                self._rule_fingerprints.setdefault(str(rule_id), str(fingerprint))

    @callback
    def _schedule_fired_save(self) -> None:
        """Save the sent-event record shortly (and at Home Assistant's final write)."""
        self._fired_store.async_delay_save(
            self._fired_store_data, _FIRED_SAVE_DELAY_SECONDS
        )

    def _fired_store_data(self) -> dict[str, Any]:
        return {
            "fired": [list(key) for key in self._fired],
            "fingerprints": dict(self._rule_fingerprints),
        }

    @callback
    def async_stop(self) -> None:
        """Stop the engine, cancelling all pending callbacks."""
        self._started = False
        for unsub_attr in (
            "_unsub_midnight",
            "_unsub_coordinator",
            "_unsub_started",
            "_unsub_second_pass",
            "_unsub_watched",
        ):
            if (unsub := getattr(self, unsub_attr)) is not None:
                unsub()
                setattr(self, unsub_attr, None)
        for task in self._catch_up_tasks:
            task.cancel()
        self._catch_up_tasks.clear()
        for entity_id in list(self._retries):
            self._cancel_retry(entity_id)
        for unsub_list in self._unsub_rules.values():
            for unsub in unsub_list:
                unsub()
        self._unsub_rules.clear()
        # Defensive: enforcement teardowns above already self-remove from
        # these dicts, so both should already be empty by this point.
        self._active_enforcement.clear()
        self._pending_reapply_at.clear()
        self._outdoor_watching.clear()

    @callback
    def async_set_outdoor_temperature_entity(self, entity_id: str | None) -> None:
        """Change the default outdoor temperature source, rescanning if it changed."""
        if entity_id == self._outdoor_temperature_entity:
            return
        self._outdoor_temperature_entity = entity_id
        self._outdoor_unconfigured_warned.clear()
        if self._started:
            self.hass.async_create_task(self._async_refresh_all())

    async def async_get_next_event(
        self, schedule: Schedule
    ) -> tuple[datetime, str] | None:
        """Return the soonest upcoming (when, "on" | "off") for `schedule`.

        Read-only: reuses _async_resolve_occurrence but never schedules or
        fires anything. Returns None if the schedule is disabled, has no
        enabled rules, or none of them resolve to a future occurrence.

        Unlike _async_refresh_all (which only ever needs today and
        yesterday, since it re-runs every midnight to pick up each new
        day), this needs to look further ahead to answer "what's next" -
        see _candidate_dates for how far, which depends on the rule's
        RuleDateMode.
        """
        now = dt_util.now()
        if not schedule.enabled or schedule.is_overridden(now.date()):
            return None

        soonest: tuple[datetime, str] | None = None

        for rule in schedule.rules:
            if not rule.enabled:
                continue

            for reference_date in self._candidate_dates(rule, now):
                if not schedule.is_active_on(reference_date) or not self.mode_allows(schedule.id, reference_date):
                    continue
                candidates: list[tuple[datetime, str]] = []
                if rule.time_plan and rule.time_plan.get("enabled"):
                    plan = await self._async_time_plan_for(schedule, rule, reference_date)
                    if plan is None:
                        continue
                    candidates.extend(plan[1])
                else:
                    occurrence = await self.async_resolve_edited(
                        schedule, rule, reference_date
                    )
                    if occurrence is None:
                        continue
                    if occurrence.on_when is not None:
                        candidates.append((occurrence.on_when, "on"))
                    if occurrence.off_when is not None:
                        candidates.append((occurrence.off_when, "off"))
                if not candidates:
                    continue
                override_ids, override_windows = await self.async_override_windows(
                    [reference_date]
                )
                check_override = bool(override_windows) and schedule.id not in override_ids
                for planned, label in candidates:
                    for entity_id in schedule.entities:
                        when = planned + schedule.offset_for(entity_id)
                        if when <= now:
                            continue
                        if check_override and window_suppresses_timestamp(
                            override_windows, entity_id, dt_util.as_utc(when)
                        ):
                            continue
                        if soonest is None or when < soonest[0]:
                            soonest = (when, label)

        return soonest

    def occurrence_edits(
        self, schedule_id: str, rule_id: str, day: date
    ) -> dict[str, dict[str, Any]]:
        """One-day edits for a rule's occurrence on `day`, keyed by side.

        Stored apart from the schedule (coordinator.data["occurrence_edits"])
        so adding one never counts as editing the rule - see _fingerprint.
        """
        key = day.isoformat()
        return {
            edit["side"]: edit
            for edit in self._coordinator.data.get("occurrence_edits") or []
            if edit.get("schedule_id") == schedule_id
            and edit.get("rule_id") == rule_id
            and edit.get("date") == key
        }

    def _whole_day_edit(
        self, schedule_id: str, rule_id: str, day: date
    ) -> tuple[bool, timedelta]:
        """(skipped, shift) for a whole occurrence: its "all" edit, if any."""
        edit = self.occurrence_edits(schedule_id, rule_id, day).get("all")
        if edit is None:
            return False, timedelta()
        if edit.get("action") == "skip":
            return True, timedelta()
        if edit.get("action") == "delay":
            return False, timedelta(minutes=int(edit.get("minutes", 0)))
        return False, timedelta()

    async def async_resolve_edited(
        self, schedule: Schedule, rule: Rule, day: date
    ) -> Occurrence | None:
        """Resolve `rule` on `day` and apply that day's one-day edits.

        None when the rule doesn't run that day at all. A Time plan rule is
        not resolved here - see _async_resolve_time_plan.
        """
        occurrence = await self._async_resolve_occurrence(rule, day)
        if occurrence is None:
            return None
        on_at, off_at = occurrence
        edits = self.occurrence_edits(schedule.id, rule.id, day)
        whole = edits.get("all")
        if whole is not None:
            return Occurrence(
                on_at=on_at,
                off_at=off_at,
                on_when=apply_edit(on_at, whole) if rule.on_enabled else None,
                off_when=apply_edit(off_at, whole) if rule.off_enabled else None,
                edits=edits,
            )
        return Occurrence(
            on_at=on_at,
            off_at=off_at,
            on_when=apply_edit(on_at, edits.get("on")) if rule.on_enabled else None,
            off_when=apply_edit(off_at, edits.get("off")) if rule.off_enabled else None,
            edits=edits,
        )

    async def _async_time_plan_for(
        self, schedule: Schedule, rule: Rule, day: date
    ) -> tuple[
        list[tuple[datetime, datetime]], list[tuple[datetime, str]], timedelta
    ] | None:
        """A Time plan's (windows, transitions, shift) on `day`, after a whole-day edit.

        `shift` is how far a whole-day delay moved it (already applied to
        the windows and transitions). None if the plan doesn't run that day
        or the day is skipped.
        """
        skipped, shift = self._whole_day_edit(schedule.id, rule.id, day)
        if skipped:
            return None
        windows = await self._async_resolve_time_plan_windows(rule, day)
        transitions = await self._async_resolve_time_plan(rule, day)
        if not windows or not transitions:
            return None
        return (
            [(start + shift, end + shift) for start, end in windows],
            [(when + shift, action) for when, action in transitions],
            shift,
        )

    def mode_allows(self, schedule_id: str, day: date) -> bool:
        """Whether modes allow an occurrence starting on this date."""
        return schedule_allowed(self._coordinator.data.get("modes", []), schedule_id, day)

    async def async_override_windows(
        self, reference_dates: Sequence[date]
    ) -> tuple[set[str], dict[str, list[tuple[datetime, datetime]]]]:
        """Resolve active mode-override windows across `reference_dates` (plus prior day for overnight).

        Returns `(override_schedule_ids, windows_by_entity)` where every interval is
        `(start_utc, end_utc)`. When no active mode has `override_overlapping` enabled,
        returns `(set(), {})` immediately without resolving any rules.
        """
        if not reference_dates:
            return set(), {}
        modes = self._coordinator.data.get("modes", [])
        if not any(m.get("override_overlapping") for m in modes):
            return set(), {}

        dates_to_check = sorted(
            set(reference_dates) | {min(reference_dates) - timedelta(days=1)}
        )
        owners_by_day: dict[date, set[str]] = {}
        all_owner_ids: set[str] = set()
        for day in dates_to_check:
            ids = override_owner_schedule_ids(modes, day)
            if ids:
                owners_by_day[day] = ids
                all_owner_ids.update(ids)
        if not all_owner_ids:
            return set(), {}

        windows_by_entity: dict[str, list[tuple[datetime, datetime]]] = {}
        for raw_schedule in self._coordinator.data.get("schedules", []):
            sid = raw_schedule.get("id")
            if sid not in all_owner_ids:
                continue
            schedule = Schedule.from_dict(raw_schedule)
            if not schedule.enabled:
                continue
            for day, day_owners in owners_by_day.items():
                if (
                    sid not in day_owners
                    or not schedule.is_active_on(day)
                    or schedule.is_overridden(day)
                    or not self.mode_allows(sid, day)
                ):
                    continue
                for rule in schedule.rules:
                    if not rule.enabled:
                        continue
                    intervals: list[tuple[datetime, datetime]] = []
                    if rule.time_plan and rule.time_plan.get("enabled") and rule.time_plan.get("periods"):
                        plan = await self._async_time_plan_for(schedule, rule, day)
                        for start_at, end_at in plan[0] if plan else []:
                            intervals.append((dt_util.as_utc(start_at), dt_util.as_utc(end_at)))
                    else:
                        occ = await self.async_resolve_edited(schedule, rule, day)
                        if occ is None:
                            continue
                        on_utc = dt_util.as_utc(occ.on_when) if occ.on_when else None
                        off_utc = dt_util.as_utc(occ.off_when) if occ.off_when else None
                        if on_utc and off_utc and off_utc > on_utc:
                            intervals.append((on_utc, off_utc))
                        else:
                            if on_utc:
                                intervals.append((on_utc, on_utc))
                            if off_utc:
                                intervals.append((off_utc, off_utc))
                    if intervals:
                        for eid in schedule.entities:
                            offset = schedule.offset_for(eid)
                            windows_by_entity.setdefault(eid, []).extend(
                                (start + offset, end + offset) for start, end in intervals
                            )
        return all_owner_ids, windows_by_entity

    def pending_override_revert_at(self, entity_ids: Sequence[str]) -> datetime | None:
        """Soonest pending override-reapply time among `entity_ids`, if any.

        None when none of the given entities currently has a manual change
        awaiting reversion. Read-only, like async_get_next_event: reflects
        exactly what _arm_override_enforcement's _on_state_change/_reapply
        have recorded in `_pending_reapply_at`, with no resolution work of
        its own - so unlike async_get_next_event this needs no await.
        """
        pending = [
            self._pending_reapply_at[entity_id]
            for entity_id in entity_ids
            if entity_id in self._pending_reapply_at
        ]
        return min(pending) if pending else None

    async def async_get_day_events(
        self, schedule: Schedule, reference_date: date
    ) -> list[tuple[Rule, datetime | None, datetime | None]]:
        """Return (rule, on_at, off_at) for every enabled rule firing on `reference_date`.

        Read-only, like async_get_next_event - resolves without scheduling
        or firing anything. Powers the card's read-only day-agenda report:
        unlike the engine's own scheduling decisions, this only ever
        resolves exactly the requested date, not yesterday/tomorrow - a
        report for a specific day should show exactly that day's
        occurrences, not an overnight rule's bookkeeping window.

        on_at/off_at are None when the corresponding side is disabled
        (rule.on_enabled/off_enabled) or skipped for the day - an on-only
        or off-only rule only ever reports the side it actually acts on.
        Times include that day's one-day edits but not per-entity offsets;
        see async_get_day_occurrences for both, and for skipped sides.
        """
        return [
            (rule, occurrence.on_when, occurrence.off_when)
            for rule, occurrence in await self.async_get_day_occurrences(
                schedule, reference_date
            )
            if occurrence.on_when is not None or occurrence.off_when is not None
        ]

    async def async_get_day_occurrences(
        self, schedule: Schedule, reference_date: date
    ) -> list[tuple[Rule, Occurrence]]:
        """Every enabled rule's occurrences on `reference_date`, edits applied.

        Unlike async_get_day_events this keeps occurrences whose sides are
        all skipped, so a Day view can offer to restore them. A Time plan
        contributes one Occurrence per period.
        """
        if (
            not schedule.enabled
            or not self.mode_allows(schedule.id, reference_date)
            or not schedule.is_active_on(reference_date)
            or schedule.is_overridden(reference_date)
        ):
            return []

        occurrences: list[tuple[Rule, Occurrence]] = []
        for rule in schedule.rules:
            if not rule.enabled:
                continue
            if rule.time_plan and rule.time_plan.get("enabled") and rule.time_plan.get(
                "periods"
            ):
                windows = await self._async_resolve_time_plan_windows(
                    rule, reference_date
                )
                skipped, shift = self._whole_day_edit(
                    schedule.id, rule.id, reference_date
                )
                edits = self.occurrence_edits(schedule.id, rule.id, reference_date)
                for on_at, off_at in windows or []:
                    occurrences.append(
                        (
                            rule,
                            Occurrence(
                                on_at=on_at,
                                off_at=off_at,
                                on_when=None
                                if skipped or not rule.on_enabled
                                else on_at + shift,
                                off_when=None
                                if skipped or not rule.off_enabled
                                else off_at + shift,
                                edits=edits,
                            ),
                        )
                    )
                continue
            occurrence = await self.async_resolve_edited(schedule, rule, reference_date)
            if occurrence is not None:
                occurrences.append((rule, occurrence))
        return occurrences

    async def async_find_conflicts(
        self,
        candidate: Schedule,
        *,
        exclude_schedule_id: str | None = None,
        lookahead_days: int = _DEFAULT_CONFLICT_LOOKAHEAD_DAYS,
    ) -> list[ScheduleConflict]:
        """Find overlaps between `candidate`'s rules and OTHER schedules' rules.

        Read-only, like async_get_next_event/async_get_day_events - never
        schedules or fires anything, and never persists `candidate` itself
        (it may not even be saved yet - see websocket.py's
        check_schedule_conflicts, which calls this before create/update to
        preview conflicts). A conflict is a pair of rules (one from
        `candidate`, one from a *different*, enabled schedule) that target
        a shared entity and whose resolved on/off windows overlap on some
        checked date - candidate rules are never compared against each
        other (same-schedule conflicts are out of scope; the ask was
        cross-schedule specifically).

        Checked dates are bounded, not an unbounded future scan: INCLUDE-
        mode rules are checked on their own literal dates/date_ranges
        (ranges clamped to start no earlier than today and capped at
        _MAX_INCLUDE_RANGE_CHECK_DAYS days), ALWAYS/EXCLUDE-mode rules over
        the next `lookahead_days` days. This can miss a conflict that only
        manifests in a different season for a sunrise/sunset/YidCal-timed
        rule - an accepted scope limit for a preview, not a guarantee of
        "no conflicts ever". A YidCal-timed rule in particular will resolve
        to None for nearly every date beyond today regardless, since that
        plugin only ever confirms its own *current* state (see
        _candidate_dates' docstring) - not a limitation introduced here.
        """
        if not candidate.enabled:
            return []

        now = dt_util.now()
        today = now.date()
        others = [
            other
            for raw in self._coordinator.data["schedules"]
            if (other := Schedule.from_dict(raw)).id != candidate.id
            and other.id != exclude_schedule_id
            and other.enabled
        ]
        candidate_entities = set(candidate.entities)
        relevant_others = [
            other for other in others if candidate_entities & set(other.entities)
        ]
        if not relevant_others:
            return []

        conflicts: list[ScheduleConflict] = []
        for candidate_rule in candidate.rules:
            if not candidate_rule.enabled:
                continue
            for check_date in self._conflict_check_dates(
                candidate_rule, now, lookahead_days
            ):
                if not candidate.is_active_on(
                    check_date
                ) or candidate.is_overridden(check_date) or not self.mode_allows(candidate.id, check_date):
                    continue
                candidate_occurrence = await self._async_resolve_occurrence(
                    candidate_rule, check_date
                )
                if candidate_occurrence is None:
                    continue
                candidate_start, candidate_end = self._effective_window(
                    *candidate_occurrence,
                    candidate_rule.on_enabled,
                    candidate_rule.off_enabled,
                )

                for other in relevant_others:
                    if not other.is_active_on(
                        check_date
                    ) or other.is_overridden(check_date) or not self.mode_allows(other.id, check_date):
                        continue
                    entity_ids = tuple(
                        sorted(candidate_entities & set(other.entities))
                    )
                    for other_rule in other.rules:
                        if not other_rule.enabled:
                            continue
                        other_occurrence = await self._async_resolve_occurrence(
                            other_rule, check_date
                        )
                        if other_occurrence is None:
                            continue
                        other_start, other_end = self._effective_window(
                            *other_occurrence,
                            other_rule.on_enabled,
                            other_rule.off_enabled,
                        )
                        if not (
                            candidate_start < other_end
                            and other_start < candidate_end
                        ):
                            continue
                        conflicts.append(
                            ScheduleConflict(
                                entity_ids=entity_ids,
                                candidate_rule_id=candidate_rule.id,
                                candidate_rule_name=candidate_rule.name,
                                conflicting_schedule_id=other.id,
                                conflicting_schedule_name=other.name,
                                conflicting_rule_id=other_rule.id,
                                conflicting_rule_name=other_rule.name,
                                date=check_date,
                                candidate_on_at=candidate_occurrence[0],
                                candidate_off_at=candidate_occurrence[1],
                                conflicting_on_at=other_occurrence[0],
                                conflicting_off_at=other_occurrence[1],
                                fixable=self._is_exclusion_fixable(
                                    other_rule, check_date
                                ),
                            )
                        )

        return self._dedupe_conflicts(conflicts)

    @staticmethod
    def _dates_in_range(start_str: str, end_str: str, floor: date) -> list[date]:
        """Every day of [start, end] from `floor` onward, capped at _MAX_INCLUDE_RANGE_CHECK_DAYS.

        Shared by _candidate_dates and _conflict_check_dates - both need
        "which days of this date_ranges entry are still worth resolving",
        differing only in what `floor` means to each caller (yesterday vs.
        today). Naturally returns [] for a range that already ended before
        `floor`, so callers don't need a separate "already past" guard.
        """
        start = date.fromisoformat(start_str)
        end = date.fromisoformat(end_str)
        d = max(start, floor)
        result: list[date] = []
        count = 0
        while d <= end and count < _MAX_INCLUDE_RANGE_CHECK_DAYS:
            result.append(d)
            d += timedelta(days=1)
            count += 1
        return result

    @staticmethod
    def _conflict_check_dates(
        rule: Rule, now: datetime, lookahead_days: int
    ) -> list[date]:
        """Dates worth resolving `rule` against for async_find_conflicts.

        INCLUDE-mode: every literal date in `dates`, plus every day of each
        date_ranges entry (via _dates_in_range) - anchored to today, since a
        conflict preview only cares about the live remainder of an
        in-progress range, not days already past.

        ALWAYS/EXCLUDE-mode: the next `lookahead_days` days from today.
        """
        today = now.date()
        if rule.date_mode is RuleDateMode.INCLUDE:
            dates: set[date] = {
                d for raw in rule.dates if (d := date.fromisoformat(raw)) >= today
            }
            for start_str, end_str in rule.date_ranges:
                dates.update(
                    SchedulerEngine._dates_in_range(start_str, end_str, today)
                )
            return sorted(dates)
        return [(now + timedelta(days=offset)).date() for offset in range(lookahead_days)]

    @staticmethod
    def _effective_window(
        on_at: datetime, off_at: datetime, on_enabled: bool, off_enabled: bool
    ) -> tuple[datetime, datetime]:
        """A comparable (start, end) interval for overlap testing.

        `on_at`/`off_at` are always populated by _async_resolve_occurrence
        regardless of on_enabled/off_enabled - the disabled side's raw time
        is a meaningless leftover value, not a real boundary, so it can't
        be compared directly.

        Both enabled: the real window, unchanged.
        On-only: approximated as extending through the rest of that
        calendar day - the rule never turns the entity off, so its
        influence is genuinely open-ended; this is a bounded, documented
        approximation for a day-by-day preview, not an exact simulation
        (it won't detect the rule's effect carrying into a later checked
        day if that day's own on_at is later in the clock).
        Off-only: a momentary action, modeled as a ~1-minute window right
        at off_at, so the same overlap test naturally answers "does this
        off command land inside another rule's on-window".
        """
        if on_enabled and off_enabled:
            return on_at, off_at
        if on_enabled:
            midnight_after = on_at.replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(days=1)
            return on_at, midnight_after
        return off_at, off_at + timedelta(minutes=1)

    @staticmethod
    def _is_exclusion_fixable(rule: Rule, check_date: date) -> bool:
        """Whether `rule` can cleanly gain a date exclusion for `check_date`.

        ALWAYS: fixable only if there's no dormant date_ranges/day_conditions
        left over to reactivate alongside the new EXCLUDE - flipping the
        mode would otherwise silently exclude more than just this one date
        (see rule-editor-dialog.ts's mode-switch handling, which now clears
        these on transition to ALWAYS; this is a defensive backend check
        independent of whether the frontend ever produced messy data).
        EXCLUDE: always fixable - adding one more date is always safe.
        INCLUDE: only fixable if check_date is a literal `dates` entry with
        no *other* way the rule could still match that date (a date_ranges
        entry or a day_condition) - _matches_date_filter ORs all three, so
        removing it from `dates` alone wouldn't actually stop the rule from
        firing that day otherwise.
        """
        if rule.date_mode is RuleDateMode.ALWAYS:
            return not rule.date_ranges and not rule.day_conditions
        if rule.date_mode is RuleDateMode.EXCLUDE:
            return True
        if rule.day_conditions:
            return False
        date_str = check_date.isoformat()
        if date_str not in rule.dates:
            return False
        if any(start <= date_str <= end for start, end in rule.date_ranges):
            return False
        return True

    @staticmethod
    def _dedupe_conflicts(
        conflicts: list[ScheduleConflict],
    ) -> list[ScheduleConflict]:
        """Keep only the earliest-dated conflict per (candidate_rule, other_rule) pair.

        The same rule pair can conflict on multiple dates within the
        lookahead window (a recurring-vs-recurring overlap checked over 14
        days, say) - reporting every one of those would bury the single
        underlying conflict under repeats of itself.
        """
        best: dict[tuple[str, str], ScheduleConflict] = {}
        for conflict in conflicts:
            key = (conflict.candidate_rule_id, conflict.conflicting_rule_id)
            if key not in best or conflict.date < best[key].date:
                best[key] = conflict
        return sorted(
            best.values(), key=lambda c: (c.date, c.conflicting_schedule_name)
        )

    @staticmethod
    def _candidate_dates(rule: Rule, now: datetime) -> list[date]:
        """Reference dates worth resolving `rule` against for async_get_next_event.

        A RuleDateMode.INCLUDE rule can name a literal date (or a range)
        arbitrarily far in the future - a fixed day window could miss it
        entirely - so candidates are built directly from the rule's own
        `dates`/`date_ranges` instead, via _dates_in_range (every day of
        each range from yesterday onward, capped). Every day is checked,
        not just a range's first day: once "now" has moved past a range's
        start but is still inside it (a multi-day date_ranges entry, e.g. a
        4-day event), the first day's on/off has already passed and gets
        filtered out by async_get_next_event - if only that one day were
        offered as a candidate, the remaining in-progress days (including
        today/tomorrow) would never be considered, and the next real
        occurrence would be missed entirely in favor of a later range. If
        the rule also has day_conditions, today is added too: a
        day-condition's current-state-only sensor (see DayCondition) can
        only ever confirm *today*, so that's the furthest such a rule can
        be previewed, even though it will still fire correctly on some
        future date once that date actually arrives.

        Weekday-recurring rules (ALWAYS/EXCLUDE) only need yesterday
        through 7 days ahead: enough to guarantee hitting every day-of-week
        at least once, so e.g. a Saturday-only rule still reports its next
        occurrence even when today isn't Saturday.
        """
        if rule.date_mode is RuleDateMode.INCLUDE:
            yesterday = (now - timedelta(days=1)).date()
            candidates = {
                d for raw in rule.dates if (d := date.fromisoformat(raw)) >= yesterday
            }
            for start_str, end_str in rule.date_ranges:
                candidates.update(
                    SchedulerEngine._dates_in_range(start_str, end_str, yesterday)
                )
            if rule.day_conditions:
                candidates.add(now.date())
            candidates.update(SchedulerEngine._hebrew_candidate_dates(rule, now))
            return sorted(candidates)
        return [(now + timedelta(days=offset)).date() for offset in range(-1, 8)]

    @staticmethod
    def _hebrew_candidate_dates(rule: Rule, now: datetime) -> set[date]:
        """Upcoming dates an INCLUDE rule's Hebrew dates/holidays can fall on.

        These come from the calendar, so unlike a sensor-backed condition
        they can be found ahead of time: scan up to a year ahead for the
        first few matching days. The day before each is offered too, since
        an evening occurrence belongs to the next Hebrew day.
        """
        kinds = {
            cond.value for cond in rule.day_conditions if cond in _HEBREW_DAY_KINDS
        }
        if not rule.hebrew_date_ranges and not kinds:
            return set()
        found: set[date] = set()
        start = (now - timedelta(days=1)).date()
        for offset in range(_HEBREW_LOOKAHEAD_DAYS):
            day = start + timedelta(days=offset)
            if (
                rule.hebrew_date_ranges and in_hebrew_ranges(day, rule.hebrew_date_ranges)
            ) or kinds & (day_kinds(day) | day_kinds(day, israel=True)):
                found.update((day - timedelta(days=1), day))
                if len(found) >= _HEBREW_MAX_CANDIDATES:
                    break
        return found

    @callback
    def _handle_coordinator_update(self) -> None:
        """Re-scan schedules whenever the coordinator's data changes.

        Changes before the startup scan are left to that scan.
        """
        if self._started:
            self.hass.async_create_task(self._async_refresh_all())

    @callback
    def _handle_watched_entity_change(self, event: Event[EventStateChangedData]) -> None:
        """Re-scan when a zman or calendar sensor changes value."""
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if not self._started or (
            old_state is not None
            and new_state is not None
            and old_state.state == new_state.state
        ):
            return
        self.hass.async_create_task(self._async_refresh_all())

    async def _async_handle_midnight(self, _now: datetime) -> None:
        """Re-scan schedules at local midnight, when daily times shift."""
        if self._started:
            await self._async_refresh_all()

    async def _async_refresh_all(
        self, *, startup: bool = False, second_pass: bool = False
    ) -> None:
        """Recompute and reschedule every enabled, non-overridden rule in every schedule.

        Runs under _refresh_lock, so overlapping triggers (a burst of edits,
        an edit landing during the midnight scan) queue up rather than
        interleave - each pass then sees the latest data and cancels
        whatever the previous one scheduled.

        A schedule that's disabled or paused (Schedule.is_overridden) is
        never handed to _async_refresh_rule, so its rules' callbacks are
        cancelled explicitly here instead - _async_refresh_rule's own
        _cancel_rule call never runs for them otherwise, which would
        silently leave an already-scheduled on/off pending even though the
        schedule was just disabled or paused. The same applies to a schedule
        or rule removed from storage: it is not present in the loop below at
        all, so clean up any callback entry that is no longer represented by
        the coordinator data before refreshing the remaining rules. A stored
        schedule that fails to parse is logged and skipped, without stopping
        the others.

        Each entity is then caught up to its most recent scheduled event
        (on or off), as _should_catch_up decides. So a rescan never repeats
        an action and undoes a manual change, but an edited rule (whose
        fired events are forgotten), or an event that came due without its
        callback firing, still takes effect.
        """
        async with self._refresh_lock:
            await self._async_refresh_all_locked(startup, second_pass)

    async def _async_refresh_all_locked(
        self, startup: bool, second_pass: bool = False
    ) -> None:
        """Body of _async_refresh_all, run while holding _refresh_lock."""
        now = dt_util.now()
        today = now.date()
        schedules: list[Schedule] = []
        for raw_schedule in self._coordinator.data["schedules"]:
            try:
                schedules.append(Schedule.from_dict(raw_schedule))
            except Exception:  # noqa: BLE001 - isolate one bad stored schedule
                _LOGGER.exception(
                    "Skipping stored Scheduler+ schedule that could not be read: %r",
                    raw_schedule.get("name")
                    if isinstance(raw_schedule, dict)
                    else raw_schedule,
                )
        current_rule_ids = {
            rule.id for schedule in schedules for rule in schedule.rules
        }
        orphaned_rule_ids = set(self._unsub_rules) - current_rule_ids
        if orphaned_rule_ids:
            _LOGGER.debug(
                "Canceling callbacks for removed Scheduler+ rules: %s",
                sorted(orphaned_rule_ids),
            )
        for rule_id in orphaned_rule_ids:
            self._cancel_rule(rule_id)
        for rule_id in set(self._rule_fingerprints) - current_rule_ids:
            del self._rule_fingerprints[rule_id]
            self._forget_fired(rule_id)
            self._cancel_retries(rule_id)
            self._schedule_fired_save()
        for rule_id in set(self._outdoor_state) - current_rule_ids:
            del self._outdoor_state[rule_id]
        self._fired = {
            key: when
            for key, when in self._fired.items()
            if when > now - _FIRED_EVENT_RETENTION
        }
        self._unresolved_warned = {
            (rule_id, day)
            for rule_id, day in self._unresolved_warned
            if day > today - _UNRESOLVED_WARNING_RETENTION
        }

        due_by_entity: dict[str, list[_DueEvent]] = {}
        for schedule in schedules:
            if not schedule.enabled or schedule.is_overridden(today):
                for rule in schedule.rules:
                    self._cancel_rule(rule.id)
                continue

            for entity_id in schedule.entities:
                if self.hass.states.get(entity_id) is None:
                    async_report_missing_entity(
                        self.hass, entity_id, f"schedule '{schedule.name}'"
                    )
                else:
                    async_clear_missing_entity(self.hass, entity_id)

            for rule in schedule.rules:
                fingerprint = _fingerprint(schedule, rule)
                if self._rule_fingerprints.get(rule.id) != fingerprint:
                    self._rule_fingerprints[rule.id] = fingerprint
                    self._forget_fired(rule.id)
                    self._cancel_retries(rule.id)
                    self._schedule_fired_save()
                try:
                    due = await self._async_refresh_rule(
                        schedule, rule, now, catch_up=False
                    )
                except Exception:  # noqa: BLE001 - isolate one rule's failure
                    _LOGGER.exception(
                        "Failed to refresh rule '%s' in schedule '%s'",
                        rule.name,
                        schedule.name,
                    )
                    continue
                for event in due:
                    due_by_entity.setdefault(event.entity_id, []).append(event)

        for events in due_by_entity.values():
            latest = max(events, key=lambda event: event.when)
            if self._should_catch_up(latest, startup, second_pass):
                self._start_catch_up(latest)

    def _should_catch_up(
        self, event: _DueEvent, startup: bool, second_pass: bool
    ) -> bool:
        """Whether a refresh sends `event`, its entity's latest due event.

        A plain rescan sends it only if it hasn't been sent yet. The first
        startup pass also re-sends a window rule's (on and off, or a Time
        plan) latest event, since that says what state the device belongs
        in now, which a power cut may have undone. A one-sided rule's event
        is a single action, not a state: after a restart it is sent only if
        it was missed - or an 11 PM off-only rule would turn the light off
        again at every restart the next day. The second startup pass is
        for devices that loaded late, so it skips an event already sent.
        """
        if second_pass:
            key = self._fired_key(
                event.rule.id, event.entity_id, event.when, event.turning_on
            )
            return key not in self._fired
        if startup and _is_window_rule(event.rule):
            return True
        return not self._is_fired(event)

    @staticmethod
    def _fired_key(
        rule_id: str, entity_id: str, when: datetime, turning_on: bool
    ) -> tuple[str, str, int, bool]:
        return (rule_id, entity_id, int(when.timestamp()), turning_on)

    def _mark_fired(
        self, rule_id: str, entity_id: str, when: datetime, turning_on: bool
    ) -> None:
        """Remember that a scheduled event was sent - see _async_refresh_all."""
        self._fired[self._fired_key(rule_id, entity_id, when, turning_on)] = when
        self._schedule_fired_save()

    def _is_fired(self, event: _DueEvent) -> bool:
        """Whether `event` was sent, or is still being sent (see _async_send)."""
        key = self._fired_key(
            event.rule.id, event.entity_id, event.when, event.turning_on
        )
        retry = self._retries.get(event.entity_id)
        return key in self._fired or (
            retry is not None
            and self._fired_key(
                retry.event.rule.id,
                retry.event.entity_id,
                retry.event.when,
                retry.event.turning_on,
            )
            == key
        )

    def _forget_fired(self, rule_id: str) -> None:
        self._fired = {
            key: when for key, when in self._fired.items() if key[0] != rule_id
        }

    @callback
    def async_set_skip_late_climate_starts(self, enabled: bool) -> None:
        """Apply the site preference and cancel pending activation retries."""
        self._skip_late_climate_starts = enabled
        if enabled:
            for entity_id, retry in list(self._retries.items()):
                if retry.unsub is not None and self._blocks_late_start(retry.event):
                    self._cancel_retry(entity_id)

    def _climate_start_is_blocked(
        self, entity_id: str, actions: Sequence[dict[str, Any]]
    ) -> bool:
        """Allow a late climate action only when it exclusively requests Off."""
        return (
            self._skip_late_climate_starts
            and entity_id.partition(".")[0] == CLIMATE_DOMAIN
            and any(action.get("hvac_mode") != HVACMode.OFF for action in actions)
        )

    def _blocks_late_start(self, event: _DueEvent) -> bool:
        # An off-time action may actually request heating or cooling, and
        # an on-time action may explicitly request Off. Check the command.
        if not self._skip_late_climate_starts or not event.entity_id.startswith("climate."):
            return False
        if event.turning_on:
            actions = _on_actions(event.rule, event.action_override)
        else:
            actions = [event.rule.off_action] if event.rule.off_action is not None else []
        return self._climate_start_is_blocked(event.entity_id, actions)

    def _already_off(self, event: _DueEvent) -> bool:
        if not self._skip_late_climate_starts or not event.entity_id.startswith("climate."):
            return False
        state = self.hass.states.get(event.entity_id)
        return state is not None and state.state == HVACMode.OFF

    def _start_catch_up(self, event: _DueEvent) -> None:
        """Send a due event in the background, so a slow device holds up nothing else."""
        task = self.hass.async_create_background_task(
            self._async_send(event, late=True),
            name=f"Scheduler+ catch-up {event.entity_id}",
        )
        if not task.done():
            self._catch_up_tasks.add(task)
            task.add_done_callback(self._catch_up_tasks.discard)

    async def _async_send(
        self, event: _DueEvent, attempt: int = 0, first_failed: datetime | None = None,
        *, late: bool = False,
    ) -> None:
        """Send `event`, marking it fired once it succeeds or retrying it later.

        Sending supersedes any event still being retried for the same
        entity. A failure is retried after each of _RETRY_DELAYS_MINUTES
        (the last repeating) until _RETRY_GIVE_UP_AFTER has passed since
        the first failure. _cancel_retry stops it at any point.
        """
        blocks_start = self._blocks_late_start(event)
        if late or attempt:
            if blocks_start:
                # Select the latest event first, then skip it; never replace
                # a missed start with an unrelated, older shutoff.
                return
            if self._already_off(event):
                self._cancel_retry(event.entity_id)
                self._mark_fired(
                    event.rule.id, event.entity_id, event.when, event.turning_on
                )
                return

        self._cancel_retry(event.entity_id)
        retry = _Retry(event=event)
        self._retries[event.entity_id] = retry
        succeeded = await self._async_apply_due(
            event, report_failure=blocks_start or attempt + 1 >= _NOTIFY_AFTER_FAILED_ATTEMPTS
        )
        if self._retries.get(event.entity_id) is not retry:
            return  # cancelled or superseded while sending
        if succeeded:
            del self._retries[event.entity_id]
            self._mark_fired(
                event.rule.id, event.entity_id, event.when, event.turning_on
            )
            return

        if self._blocks_late_start(event):
            del self._retries[event.entity_id]
            # Treat the failed first attempt as consumed. Don't resend it on
            # refresh. Other events, including its shutoff, still run.
            self._mark_fired(event.rule.id, event.entity_id, event.when, event.turning_on)
            return

        now = dt_util.utcnow()
        first_failed = first_failed or now
        if now - first_failed >= _RETRY_GIVE_UP_AFTER:
            del self._retries[event.entity_id]
            self._mark_fired(
                event.rule.id, event.entity_id, event.when, event.turning_on
            )
            _LOGGER.error(
                "Giving up on rule '%s' turning %s %s after %s of failures",
                event.rule.name,
                "on" if event.turning_on else "off",
                event.entity_id,
                _RETRY_GIVE_UP_AFTER,
            )
            return

        delay = _RETRY_DELAYS_MINUTES[min(attempt, len(_RETRY_DELAYS_MINUTES) - 1)]

        async def _retry_now(_now: datetime) -> None:
            if self._retries.get(event.entity_id) is not retry:
                return
            retry.unsub = None
            await self._async_send(event, attempt + 1, first_failed)

        retry.unsub = async_call_later(self.hass, delay * 60, _retry_now)

    def _cancel_retry(self, entity_id: str) -> None:
        """Stop sending (or retrying) the pending event for `entity_id`."""
        retry = self._retries.pop(entity_id, None)
        if retry is not None and retry.unsub is not None:
            retry.unsub()

    def _cancel_retries(self, rule_id: str) -> None:
        """Stop retrying every event of `rule_id`."""
        for entity_id, retry in list(self._retries.items()):
            if retry.event.rule.id == rule_id:
                self._cancel_retry(entity_id)

    async def _async_apply_due(
        self, event: _DueEvent, *, report_failure: bool = True
    ) -> bool:
        """Bring one entity to the state its due event would have set.

        Returns whether the device call succeeded. `report_failure` is
        passed to _issue_turn_on/_issue_turn_off.
        """
        rule = event.rule
        if event.turning_on and not self._outdoor_allows(rule):
            _LOGGER.info(
                "Skipping rule '%s' turning on %s: %s is not met",
                rule.name,
                event.entity_id,
                describe(rule.outdoor_condition or {}),
            )
            return True
        if event.turning_on:
            return await self._issue_turn_on(
                event.device_handler,
                event.entity_id,
                _on_actions(rule, event.action_override),
                rule=rule,
                schedule_name=event.schedule_name,
                report_failure=report_failure,
            )
        if rule.off_action is not None:
            return await self._issue_turn_on(
                event.device_handler,
                event.entity_id,
                [rule.off_action],
                rule=rule,
                schedule_name=event.schedule_name,
                report_failure=report_failure,
            )
        return await self._issue_turn_off(
            event.device_handler,
            event.entity_id,
            rule=rule,
            schedule_name=event.schedule_name,
            report_failure=report_failure,
        )

    @staticmethod
    def _is_relevant_due(
        when: datetime, now: datetime, window_end: datetime | None
    ) -> bool:
        """Whether a past event still defines its entity's state for catch-up.

        Events in the last _CATCH_UP_HORIZON count - so an outage across
        midnight still catches up the evening's off - plus earlier events
        inside a window that is still open.
        """
        now_utc = dt_util.as_utc(now)
        return when > now_utc - _CATCH_UP_HORIZON or (
            window_end is not None and window_end > now_utc
        )

    def _catch_up_latest(self, due: list[_DueEvent]) -> None:
        """Send each entity's most recent event out of `due`."""
        latest: dict[str, _DueEvent] = {}
        for event in due:
            if (
                event.entity_id not in latest
                or event.when > latest[event.entity_id].when
            ):
                latest[event.entity_id] = event
        for event in latest.values():
            self._start_catch_up(event)

    def _handler_for_entity(self, entity_id: str) -> DeviceHandler | None:
        """Return the device handler for `entity_id`, based on its own domain.

        Resolved per entity rather than once per schedule, so a
        DeviceType.LIGHT_SWITCH schedule can mix light.* and switch.*
        entities and still dispatch each one to the right service. Returns
        None (logged by the caller) if the entity's domain has no
        registered handler - e.g. stale data referencing a since-removed
        device type, since normal validation at the websocket boundary
        already prevents this for newly saved schedules.
        """
        domain = entity_id.split(".", 1)[0]
        try:
            device_type = DeviceType(domain)
        except ValueError:
            return None
        try:
            return self._device_handlers.get(device_type)
        except LookupError:
            return None

    async def _async_refresh_rule(
        self,
        schedule: Schedule,
        rule: Rule,
        now: datetime,
        *,
        catch_up: bool = True,
    ) -> list[_DueEvent]:
        """Cancel a rule's pending callbacks and reschedule its next occurrence(s).

        Returns the rule's events that are already due (see _is_relevant_due).
        With `catch_up`, each entity is also sent its latest one right away;
        _async_refresh_all passes False and decides across all rules itself.
        """
        self._cancel_rule(rule.id, retries=not rule.enabled)

        if not rule.enabled:
            return []

        if rule.time_plan and rule.time_plan.get("enabled"):
            due = await self._async_refresh_time_plan_rule(schedule, rule, now)
            if catch_up:
                self._catch_up_latest(due)
            return due

        unsub_list: list[CALLBACK_TYPE] = []
        due: list[_DueEvent] = []

        # Yesterday's occurrence can still matter: its events may be the
        # latest an entity missed (an outage across midnight), and an
        # overnight window may still be open. A window can run up to
        # _MAX_WINDOW_DAYS, so a rule with one looks back that far. Only
        # future events are ever scheduled, and _fired keeps rescans from
        # re-sending an older one.
        both_enabled = rule.on_enabled and rule.off_enabled
        # Moments are compared in UTC: two local times sharing a tzinfo
        # compare by wall clock, which misorders the repeated DST hour.
        now_utc = dt_util.as_utc(now)
        lookback = _MAX_WINDOW_DAYS if both_enabled else 1
        ref_dates = [
            (now - timedelta(days=days_ago)).date()
            for days_ago in range(lookback, -1, -1)
        ]
        override_ids, override_windows = await self.async_override_windows(ref_dates)
        check_override = bool(override_windows) and schedule.id not in override_ids
        for reference_date in ref_dates:
            if not schedule.is_active_on(reference_date) or not self.mode_allows(schedule.id, reference_date):
                continue
            occurrence = await self.async_resolve_edited(schedule, rule, reference_date)
            if occurrence is None:
                continue

            # A one-day edit can skip or move either side. The window (for
            # catch-up, enforcement and manual auto-off) runs from when the
            # device actually turns on to when it actually turns off; a
            # skipped off still ends it at the planned time.
            base_on = occurrence.on_when or occurrence.on_at
            base_off = occurrence.off_when or occurrence.off_at

            for entity_id in schedule.entities:
                device_handler = self._handler_for_entity(entity_id)
                if device_handler is None:
                    _LOGGER.error(
                        "No device handler for entity '%s' in schedule '%s'",
                        entity_id,
                        schedule.name,
                    )
                    continue

                offset = schedule.offset_for(entity_id)
                on_at = base_on + offset
                off_at = base_off + offset
                window_end = off_at if both_enabled else None

                for turning_on, planned in (
                    (True, occurrence.on_when),
                    (False, occurrence.off_when),
                ):
                    if planned is None:
                        continue
                    when = planned + offset
                    if check_override and window_suppresses_timestamp(
                        override_windows, entity_id, dt_util.as_utc(when)
                    ):
                        continue
                    if when > now_utc:
                        unsub_list.append(
                            self._schedule_turn_on(
                                rule,
                                both_enabled,
                                device_handler,
                                entity_id,
                                when,
                                schedule.name,
                            )
                            if turning_on
                            else self._schedule_turn_off(
                                device_handler, entity_id, when, rule, schedule.name
                            )
                        )
                    elif self._is_relevant_due(when, now, window_end):
                        due.append(
                            _DueEvent(
                                when=when,
                                turning_on=turning_on,
                                rule=rule,
                                schedule_name=schedule.name,
                                entity_id=entity_id,
                                device_handler=device_handler,
                            )
                        )

                window_open = (
                    both_enabled
                    and occurrence.on_when is not None
                    and on_at <= now_utc < off_at
                )
                if (
                    window_open
                    and not rule.allow_override
                    and not (
                        check_override
                        and window_suppresses_timestamp(
                            override_windows, entity_id, now_utc
                        )
                    )
                ):
                    # Restarted/rescanned mid-window: keep enforcing it.
                    unsub_list.append(
                        self._arm_override_enforcement(
                            rule, entity_id, device_handler, schedule.name
                        )
                    )
                if (
                    both_enabled
                    and not rule.allow_override
                    and occurrence.on_when is not None
                    and occurrence.off_when is None
                    and off_at > now_utc
                ):
                    # The off is skipped for today, so nothing would end
                    # enforcement at the planned off time - do that alone.
                    unsub_list.append(self._schedule_enforcement_end(entity_id, off_at))
                if (
                    rule.manual_auto_off_minutes
                    and both_enabled
                    and occurrence.on_when is not None
                    and off_at > now_utc
                ):
                    unsub_list.append(
                        self._schedule_manual_auto_off_window(
                            device_handler,
                            entity_id,
                            rule,
                            schedule.name,
                            on_at,
                            off_at,
                            rule.manual_auto_off_minutes,
                        )
                    )

            if (
                rule.outdoor_condition
                and rule.outdoor_condition.get("watch")
                and both_enabled
                and occurrence.on_when is not None
                and base_off > now_utc
            ):
                unsub_list.append(
                    self._schedule_outdoor_watch(schedule, rule, base_on, base_off)
                )

        if unsub_list:
            self._unsub_rules[rule.id] = unsub_list
        if catch_up:
            self._catch_up_latest(due)
        return due

    async def _async_refresh_time_plan_rule(
        self, schedule: Schedule, rule: Rule, now: datetime
    ) -> list[_DueEvent]:
        """Schedule all transitions for a minute-based Time plan window.

        Returns the transitions already due, like _async_refresh_rule.
        """
        unsub_list: list[CALLBACK_TYPE] = []
        due: list[_DueEvent] = []
        now_utc = dt_util.as_utc(now)  # see _async_refresh_rule
        tp_dates = [(now - timedelta(days=days_ago)).date() for days_ago in (1, 0)]
        override_ids, override_windows = await self.async_override_windows(tp_dates)
        check_override = bool(override_windows) and schedule.id not in override_ids
        for reference_date in tp_dates:
            if not schedule.is_active_on(reference_date) or not self.mode_allows(
                schedule.id, reference_date
            ):
                continue
            plan = await self._async_time_plan_for(schedule, rule, reference_date)
            if plan is None:
                continue
            plan_windows, plan_transitions, shift = plan
            plan_overrides = self._time_plan_overrides(rule, reference_date)
            for entity_id in schedule.entities:
                device_handler = self._handler_for_entity(entity_id)
                if device_handler is None:
                    _LOGGER.error(
                        "No device handler for entity '%s' in schedule '%s'",
                        entity_id,
                        schedule.name,
                    )
                    continue

                offset = schedule.offset_for(entity_id)
                windows = [(start + offset, end + offset) for start, end in plan_windows]
                transitions = [(when + offset, action) for when, action in plan_transitions]
                overrides = {
                    start + shift + offset: action
                    for start, action in plan_overrides.items()
                }
                for when, action in transitions:
                    if check_override and window_suppresses_timestamp(
                        override_windows, entity_id, dt_util.as_utc(when)
                    ):
                        continue
                    if when <= now_utc:
                        window_end = max(
                            (end for start, end in windows if start <= when),
                            default=None,
                        )
                        if self._is_relevant_due(when, now, window_end):
                            due.append(
                                _DueEvent(
                                    when=when,
                                    turning_on=action == "on",
                                    rule=rule,
                                    schedule_name=schedule.name,
                                    entity_id=entity_id,
                                    device_handler=device_handler,
                                    action_override=(
                                        overrides.get(when) if action == "on" else None
                                    ),
                                )
                            )
                        continue
                    if action == "on":
                        unsub_list.append(
                            self._schedule_turn_on(
                                rule,
                                False,
                                device_handler,
                                entity_id,
                                when,
                                schedule.name,
                                action_override=overrides.get(when),
                            )
                        )
                    else:
                        unsub_list.append(
                            self._schedule_turn_off(
                                device_handler, entity_id, when, rule, schedule.name
                            )
                        )

                if rule.manual_auto_off_minutes:
                    for start_at, end_at in windows:
                        if end_at > now_utc:
                            unsub_list.append(
                                self._schedule_manual_auto_off_window(
                                    device_handler,
                                    entity_id,
                                    rule,
                                    schedule.name,
                                    start_at,
                                    end_at,
                                    rule.manual_auto_off_minutes,
                                )
                            )

        if unsub_list:
            self._unsub_rules[rule.id] = unsub_list
        return due

    async def _async_resolve_occurrence(
        self, rule: Rule, reference_date: date, *, both_sides: bool = False
    ) -> tuple[datetime, datetime] | None:
        """Resolve a rule's on/off datetimes for `reference_date`.

        Returns None if the rule does not apply on that date, an enabled
        side's time could not be resolved, or a referenced plugin is not
        registered. Only enabled sides are resolved (unless `both_sides`):
        a disabled side's slot is filled with the enabled side's time, so an
        on-only rule never fails on an off time it doesn't use. If both
        sides are enabled and off resolves at or before on, this is an
        overnight rule and off is shifted to the following day.

        RuleDateMode.INCLUDE rules ignore `days` entirely - they fire only
        when _matches_date_filter matches (a listed date, or a day
        condition, e.g. "only on Shabbos"). ALWAYS/EXCLUDE rules follow
        `days` as always; EXCLUDE additionally skips a date matched by
        _matches_date_filter, letting a normally-recurring rule be
        overridden for a one-off date - or every Yom Tov - without touching
        the rule's regular days/times. Day conditions are judged at the
        occurrence's start (its on time, or off time for an off-only rule),
        and that one decision covers the whole occurrence, off included.
        """
        if rule.date_mode is not RuleDateMode.INCLUDE and (
            _WEEKDAY_BY_ISO_INDEX[reference_date.weekday()] not in rule.days
        ):
            return None

        resolve_on = rule.on_enabled or both_sides or not rule.off_enabled
        resolve_off = rule.off_enabled or both_sides or not rule.on_enabled
        try:
            on_provider = (
                self._time_providers.get(rule.on_time.provider) if resolve_on else None
            )
            off_provider = (
                self._time_providers.get(rule.off_time.provider) if resolve_off else None
            )
        except LookupError:
            _LOGGER.error("Rule '%s' uses an unsupported time provider", rule.name)
            return None

        on_at = (
            await on_provider.async_resolve(
                self.hass, reference_date, rule.on_time.params
            )
            if on_provider is not None
            else None
        )
        off_at = (
            await off_provider.async_resolve(
                self.hass, reference_date, rule.off_time.params
            )
            if off_provider is not None
            else None
        )

        shift_overnight = True
        if (
            rule.on_enabled
            and rule.off_enabled
            and on_at is not None
            and off_at is None
            and off_provider is not None
        ):
            # An off time that only exists on a later day (candle lighting
            # to motzei Shabbos): the window ends at its next occurrence.
            for days_ahead in range(1, _MAX_WINDOW_DAYS + 1):
                later = await off_provider.async_resolve(
                    self.hass,
                    reference_date + timedelta(days=days_ahead),
                    rule.off_time.params,
                )
                if later is not None and later > on_at:
                    off_at = later
                    shift_overnight = False
                    break

        if (resolve_on and on_at is None) or (resolve_off and off_at is None):
            await self._async_warn_unresolved(
                rule,
                reference_date,
                [
                    (side, provider, spec)
                    for side, provider, spec, resolved in (
                        ("on", on_provider, rule.on_time, on_at),
                        ("off", off_provider, rule.off_time, off_at),
                    )
                    if provider is not None and resolved is None
                ],
            )
            return None
        on_at = on_at or off_at
        off_at = off_at or on_at

        if shift_overnight and resolve_on and resolve_off and off_at <= on_at:
            off_at += timedelta(days=1)

        start = on_at if rule.on_enabled or not rule.off_enabled else off_at
        if rule.date_mode is RuleDateMode.INCLUDE:
            if not await self._matches_date_filter(rule, reference_date, start):
                return None
        elif rule.date_mode is RuleDateMode.EXCLUDE and await self._matches_date_filter(
            rule, reference_date, start
        ):
            return None

        return on_at, off_at

    async def _async_warn_unresolved(
        self,
        rule: Rule,
        reference_date: date,
        failed: list[tuple[str, TimeProvider, TimeSpec]],
    ) -> None:
        """Warn, once per rule per day, that a day the rule should run is skipped.

        Quiet when the time isn't expected that day anyway (see
        TimeProvider.expects_time) or the rule's date filter excludes it.
        """
        if not rule.enabled or (rule.id, reference_date) in self._unresolved_warned:
            return
        sides = [
            side
            for side, provider, spec in failed
            if provider.expects_time(self.hass, reference_date, spec.params)
        ]
        if not sides:
            return
        if rule.date_mode is not RuleDateMode.ALWAYS:
            matches = await self._matches_date_filter(rule, reference_date)
            if matches is (rule.date_mode is RuleDateMode.EXCLUDE):
                return
        self._unresolved_warned.add((rule.id, reference_date))
        _LOGGER.warning(
            "Rule '%s' should run on %s but its %s time could not be resolved; "
            "it will not run that day",
            rule.name,
            reference_date.isoformat(),
            " and ".join(sides),
        )

    async def _async_resolve_time_plan(
        self, rule: Rule, reference_date: date
    ) -> list[tuple[datetime, str]] | None:
        """Resolve a Time plan into (moment, action) transitions.

        New plans contain separate fixed-clock periods. The old duration
        shape is still understood for plans saved by v0.5.0.
        """
        windows = await self._async_resolve_time_plan_windows(rule, reference_date)
        if windows is None:
            return None
        plan = rule.time_plan or {}

        if plan.get("periods"):
            # A period ending exactly when another starts hands straight
            # over (e.g. 68° until 9:00, then 72°) - no off in between,
            # which would briefly shut the device off and race the on.
            starts = {start_at for start_at, _ in windows}
            transitions: list[tuple[datetime, str]] = []
            for start_at, end_at in windows:
                transitions.append((start_at, "on"))
                if end_at not in starts:
                    transitions.append((end_at, "off"))
            return sorted(transitions)

        start_at, end_at = windows[0]
        try:
            on_minutes = max(1, int(plan.get("on_minutes", 60)))
            off_minutes = max(1, int(plan.get("off_minutes", 60)))
        except (TypeError, ValueError):
            _LOGGER.error("Rule '%s' has invalid Time plan durations", rule.name)
            return None

        transitions: list[tuple[datetime, str]] = [(start_at, "on")]
        cursor = start_at
        action = "on"
        while True:
            duration = on_minutes if action == "on" else off_minutes
            next_at = cursor + timedelta(minutes=duration)
            if next_at >= end_at:
                # Keep the outer window boundary even when the regular
                # durations land in an off phase. The duplicate off is
                # harmless and ensures the manual auto-off listener and
                # previews use the real end of the window.
                if transitions[-1][0] < end_at:
                    transitions.append((end_at, "off"))
                break
            action = "off" if action == "on" else "on"
            transitions.append((next_at, action))
            cursor = next_at
        return transitions

    async def _async_resolve_time_plan_windows(
        self, rule: Rule, reference_date: date
    ) -> list[tuple[datetime, datetime]] | None:
        """Resolve a Time plan into independent start/end windows."""
        if not rule.time_plan or not rule.time_plan.get("enabled"):
            return None

        raw_periods = rule.time_plan.get("periods") or []
        if raw_periods:
            windows: list[tuple[datetime, datetime]] = []
            for period in raw_periods:
                window = _period_window(period, reference_date)
                if window is None:
                    _LOGGER.error("Rule '%s' has an invalid Time plan period", rule.name)
                    return None
                windows.append(window)
            windows.sort()
            if rule.date_mode is not RuleDateMode.INCLUDE and (
                _WEEKDAY_BY_ISO_INDEX[reference_date.weekday()] not in rule.days
            ):
                return None
            # Like _async_resolve_occurrence: judged once, at the plan's start.
            matches = await self._matches_date_filter(
                rule, reference_date, windows[0][0] if windows else None
            )
            if (rule.date_mode is RuleDateMode.INCLUDE and not matches) or (
                rule.date_mode is RuleDateMode.EXCLUDE and matches
            ):
                return None
            return windows

        occurrence = await self._async_resolve_occurrence(
            rule, reference_date, both_sides=True
        )
        return [occurrence] if occurrence is not None else None

    def action_at(
        self, rule: Rule, reference_date: date, on_at: datetime | None
    ) -> dict[str, Any]:
        """The on action `rule` sends at `on_at` - its own, or a Time plan period's.

        For reports: pairs with async_get_day_events, whose on_at it takes.
        """
        override = None
        if on_at is not None and rule.time_plan and rule.time_plan.get("enabled"):
            override = self._time_plan_overrides(rule, reference_date).get(on_at)
        return _on_actions(rule, override)[0]

    @staticmethod
    def _time_plan_overrides(
        rule: Rule, reference_date: date
    ) -> dict[datetime, dict[str, Any]]:
        """Each Time plan period's own action settings, keyed by its start.

        Only periods that set something (e.g. a climate period's
        target_temperature) appear. If two periods start together, the
        later one in the list wins - they would race on the device anyway.
        """
        overrides: dict[datetime, dict[str, Any]] = {}
        for period in (rule.time_plan or {}).get("periods") or []:
            action = period.get("action") if isinstance(period, dict) else None
            window = _period_window(period, reference_date)
            if action and window is not None:
                overrides[window[0]] = dict(action)
        return overrides

    async def _matches_date_filter(
        self, rule: Rule, reference_date: date, start: datetime | None = None
    ) -> bool:
        """Return whether `reference_date` matches the rule's date filter.

        That is rule.dates, date_ranges, hebrew_date_ranges or day_conditions.
        A Hebrew date turns over at sunset, so an evening `start` is judged
        by the next day's Hebrew date (see hebrew_days.hebrew_day_for).

        `start` is the occurrence's start, for day conditions that depend on
        the time of day (see DayCondition.async_check_at).

        All three are combined with OR: a rule can mix a literal blackout
        date, a vacation date range, and e.g. "every Yom Tov", and any one
        of them alone is enough to match. date_ranges are stored as
        "YYYY-MM-DD" string pairs, which sort identically to their actual
        dates, so a plain string comparison is enough - no need to parse
        `reference_date` back and forth.
        """
        date_str = reference_date.isoformat()

        if date_str in rule.dates:
            return True

        if any(start <= date_str <= end for start, end in rule.date_ranges):
            return True

        if rule.hebrew_date_ranges and in_hebrew_ranges(
            hebrew_day_for(self.hass, reference_date, start), rule.hebrew_date_ranges
        ):
            return True

        for condition_type in rule.day_conditions:
            try:
                condition = self._day_conditions.get(condition_type)
            except LookupError:
                _LOGGER.error(
                    "Rule '%s' uses an unsupported day condition '%s'",
                    rule.name,
                    condition_type.value,
                )
                continue
            if await condition.async_check_at(self.hass, reference_date, start):
                return True

        return False

    async def _issue_turn_on(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        actions: Sequence[dict[str, Any]],
        *,
        rule: Rule,
        schedule_name: str,
        report_failure: bool = True,
    ) -> bool:
        """Call async_turn_on with a fresh Context, remembered for override detection.

        Sends `actions` in order - the rule's on actions (see _on_actions)
        or its eco-setback off_action, never both.

        Each service call goes through _async_call_device (a per-integration
        concurrency slot, then a timeout); a timeout is reported like any
        other failure. Returns whether every call succeeded. With
        `report_failure` False (an early attempt that will be retried), a
        failure is only logged as a one-line warning.

        Every turn-on the engine itself performs goes through here (never
        device_handler.async_turn_on directly), so _arm_override_enforcement
        can always recognize a resulting state_changed event as "us" via
        the context id, regardless of which code path issued it. Also fires
        EVENT_RULE_TRIGGERED under that same context before dispatching -
        see _fire_rule_triggered.
        """
        context = Context()
        self._last_self_context[entity_id] = context.id
        self._fire_rule_triggered(
            entity_id, rule, schedule_name, turning_on=True, context=context
        )
        try:
            for action_item in actions:
                await self._async_call_device(
                    device_handler,
                    entity_id,
                    lambda item=action_item: device_handler.async_turn_on(
                        self.hass, entity_id, item, context=context
                    ),
                )
        except Exception as err:
            self._report_action_failure(
                entity_id, rule, schedule_name, "on", err, report_failure
            )
            return False
        return True

    async def _issue_turn_off(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        *,
        rule: Rule,
        schedule_name: str,
        report_failure: bool = True,
    ) -> bool:
        """Call async_turn_off with a fresh Context - see _issue_turn_on."""
        context = Context()
        self._last_self_context[entity_id] = context.id
        self._fire_rule_triggered(
            entity_id, rule, schedule_name, turning_on=False, context=context
        )
        try:
            await self._async_call_device(
                device_handler,
                entity_id,
                lambda: device_handler.async_turn_off(
                    self.hass, entity_id, context=context
                ),
            )
        except Exception as err:
            self._report_action_failure(
                entity_id, rule, schedule_name, "off", err, report_failure
            )
            return False
        return True

    def _call_slot(
        self, device_handler: DeviceHandler, entity_id: str
    ) -> asyncio.Semaphore:
        """Return the concurrency limit shared by `entity_id`'s integration.

        Keyed by the entity registry's platform (e.g. "honeywell", "lutron"),
        so a slow cloud integration never holds up calls to another one;
        entities not in the registry share a limit per domain.
        """
        entry = er.async_get(self.hass).async_get(entity_id)
        key = entry.platform if entry is not None else entity_id.split(".", 1)[0]
        slot = self._call_slots.get(key)
        if slot is None:
            slot = self._call_slots[key] = asyncio.Semaphore(
                getattr(device_handler, "max_concurrent_calls", None)
                or _MAX_CONCURRENT_CALLS_PER_INTEGRATION
            )
        return slot

    async def _async_call_device(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        call: Callable[[], Awaitable[None]],
    ) -> None:
        """Run one device call in its integration's slot, bounded by a timeout.

        The timeout starts once the slot is acquired, so time spent queued
        behind other calls to the same integration never counts against it.
        """
        timeout = (
            getattr(device_handler, "service_call_timeout", None)
            or _SERVICE_CALL_TIMEOUT_SECONDS
        )
        async with self._call_slot(device_handler, entity_id):
            async with asyncio.timeout(timeout):
                await call()

    def _report_action_failure(
        self,
        entity_id: str,
        rule: Rule,
        schedule_name: str,
        action: str,
        error: Exception,
        report_failure: bool,
    ) -> None:
        """Notify about a failure, or just log a warning if it will be retried."""
        if report_failure:
            self._notify_action_failure(entity_id, rule, schedule_name, action, error)
            return
        _LOGGER.warning(
            "Schedule '%s', rule '%s': %s action failed for %s (%s); will retry",
            schedule_name,
            rule.name,
            action,
            entity_id,
            str(error).strip() or type(error).__name__,
        )

    def _notify_action_failure(
        self,
        entity_id: str,
        rule: Rule,
        schedule_name: str,
        action: str,
        error: Exception,
    ) -> None:
        """Keep a dismissible failure notice without interrupting other devices.

        Repeated failures replace the same rule/device notice. Successful
        calls do not dismiss it: users should still know a prior action failed.
        Cancellation is deliberately not caught by the dispatch wrappers.
        """
        detail = str(error).strip() or type(error).__name__
        _LOGGER.exception(
            "Schedule '%s', rule '%s': %s action failed for %s: %s",
            schedule_name, rule.name, action, entity_id, detail,
        )
        persistent_notification.async_create(
            self.hass,
            f"Schedule: {schedule_name}\n\n"
            f"Rule: {rule.name}\n\n"
            f"Device: {entity_id}\n\n"
            f"Action: {action}\n\n"
            f"Time: {dt_util.now().isoformat(timespec='seconds')}\n\n"
            f"Error: {detail}\n\n"
            "The device action did not complete successfully. "
            "Check the device's current state. This notice records a past "
            "failure and stays until you dismiss it.",
            title="Scheduler+: device action failed",
            notification_id=f"scheduler_plus_action_failed_{rule.id}_{entity_id}",
        )

    def _fire_rule_triggered(
        self,
        entity_id: str,
        rule: Rule,
        schedule_name: str,
        *,
        turning_on: bool,
        context: Context,
    ) -> None:
        """Fire EVENT_RULE_TRIGGERED under `context`, for logbook.py to describe.

        `context` is the same Context object about to be passed to the
        light/switch/climate service call - sharing it is what lets Home
        Assistant's Logbook link the entity's own "turned on/off" entry back
        to this event and show it as the cause, rather than the change
        looking like it came from nowhere.
        """
        self.hass.bus.async_fire(
            EVENT_RULE_TRIGGERED,
            {
                "entity_id": entity_id,
                "rule_id": rule.id,
                "rule_name": rule.name,
                "schedule_name": schedule_name,
                "turning_on": turning_on,
            },
            context=context,
        )

    def _schedule_turn_on(
        self,
        rule: Rule,
        both_enabled: bool,
        device_handler: DeviceHandler,
        entity_id: str,
        when: datetime,
        schedule_name: str,
        *,
        action_override: dict[str, Any] | None = None,
    ) -> CALLBACK_TYPE:
        """Schedule a single turn-on call at `when`.

        Sends the rule's on actions, with `action_override` (a Time plan
        period's own settings) merged in - see _on_actions.

        If the on-call succeeds and this rule has override enforcement
        active (both_enabled and not rule.allow_override), arms it -
        folded into _unsub_rules[rule.id] by key rather than by closure
        reference, so it's torn down correctly by _cancel_rule regardless
        of exactly when this fires relative to the refresh that scheduled
        it.
        """

        async def _fire(_now: datetime) -> None:
            await self._async_send(
                _DueEvent(
                    when=when,
                    turning_on=True,
                    rule=rule,
                    schedule_name=schedule_name,
                    entity_id=entity_id,
                    device_handler=device_handler,
                    action_override=action_override,
                )
            )
            if both_enabled and not rule.allow_override:
                teardown = self._arm_override_enforcement(
                    rule, entity_id, device_handler, schedule_name
                )
                self._unsub_rules.setdefault(rule.id, []).append(teardown)

        return async_track_point_in_time(self.hass, _fire, when)

    def _schedule_turn_off(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        when: datetime,
        rule: Rule,
        schedule_name: str,
    ) -> CALLBACK_TYPE:
        """Schedule a single turn-off (or eco-setback) call at `when`.

        When `rule.off_action` is set, off_time applies that action (via
        async_turn_on) instead of actually turning the entity off - see
        Rule.off_action's docstring. This is otherwise identical to a plain
        off: no enforcement is armed for a setback window, same as a plain
        off never has been.

        Disarms any override enforcement for this entity once this fires -
        essential, not optional: otherwise the state-change listener would
        outlive the window, and a legitimate later change (e.g. someone
        turning heat back on that evening) would be wrongly treated as an
        override needing reversion to a stale setpoint.
        """

        async def _fire(_now: datetime) -> None:
            await self._async_send(
                _DueEvent(
                    when=when,
                    turning_on=False,
                    rule=rule,
                    schedule_name=schedule_name,
                    entity_id=entity_id,
                    device_handler=device_handler,
                )
            )
            teardown = self._active_enforcement.get(entity_id)
            if teardown is not None:
                teardown()

        return async_track_point_in_time(self.hass, _fire, when)

    def _schedule_enforcement_end(
        self, entity_id: str, when: datetime
    ) -> CALLBACK_TYPE:
        """Disarm `entity_id`'s override enforcement at `when`, sending nothing."""

        @callback
        def _end(_now: datetime) -> None:
            teardown = self._active_enforcement.get(entity_id)
            if teardown is not None:
                teardown()

        return async_track_point_in_time(self.hass, _end, when)

    def _schedule_manual_auto_off_window(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        rule: Rule,
        schedule_name: str,
        start_at: datetime,
        end_at: datetime,
        minutes: int,
    ) -> CALLBACK_TYPE:
        """Watch a rule window and arm a timer for manual light turn-ons."""
        active_teardown: CALLBACK_TYPE | None = None
        start_unsub: CALLBACK_TYPE | None = None
        end_unsub: CALLBACK_TYPE | None = None
        torn_down = False

        @callback
        def _arm(_now: datetime | None = None) -> None:
            nonlocal active_teardown, end_unsub
            if torn_down or active_teardown is not None:
                return
            active_teardown = self._arm_manual_auto_off(
                device_handler, entity_id, rule, schedule_name, minutes
            )
            end_unsub = async_track_point_in_time(self.hass, _end, end_at)

        @callback
        def _end(_now: datetime) -> None:
            nonlocal active_teardown
            if active_teardown is not None:
                active_teardown()
                active_teardown = None

        if start_at <= dt_util.now() < end_at:
            _arm()
        elif start_at > dt_util.now():
            start_unsub = async_track_point_in_time(self.hass, _arm, start_at)

        @callback
        def _teardown() -> None:
            nonlocal torn_down, active_teardown, start_unsub, end_unsub
            if torn_down:
                return
            torn_down = True
            if start_unsub is not None:
                start_unsub()
                start_unsub = None
            if end_unsub is not None:
                end_unsub()
                end_unsub = None
            if active_teardown is not None:
                active_teardown()
                active_teardown = None

        return _teardown

    def _arm_manual_auto_off(
        self,
        device_handler: DeviceHandler,
        entity_id: str,
        rule: Rule,
        schedule_name: str,
        minutes: int,
    ) -> CALLBACK_TYPE:
        """Arm a manual-only delayed off listener for one rule/entity pair."""
        pending_timer: CALLBACK_TYPE | None = None
        torn_down = False

        @callback
        def _cancel_timer() -> None:
            nonlocal pending_timer
            if pending_timer is not None:
                pending_timer()
                pending_timer = None

        async def _turn_off(_now: datetime) -> None:
            nonlocal pending_timer
            pending_timer = None
            await self._issue_turn_off(
                device_handler, entity_id, rule=rule, schedule_name=schedule_name
            )

        @callback
        def _on_state_change(event: Event[EventStateChangedData]) -> None:
            nonlocal pending_timer
            if event.context.id == self._last_self_context.get(entity_id):
                return
            old_state = event.data.get("old_state")
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            _cancel_timer()
            if new_state.state == "on" and (
                old_state is None or old_state.state != "on"
            ):
                pending_timer = async_call_later(
                    self.hass, max(1, minutes) * 60, _turn_off
                )

        unsub_state = async_track_state_change_event(
            self.hass, entity_id, _on_state_change
        )

        @callback
        def _teardown() -> None:
            nonlocal torn_down
            if torn_down:
                return
            torn_down = True
            unsub_state()
            _cancel_timer()

        return _teardown

    def _arm_override_enforcement(
        self, rule: Rule, entity_id: str, device_handler: DeviceHandler, schedule_name: str
    ) -> CALLBACK_TYPE:
        """Watch `entity_id` for manual overrides during `rule`'s on-window.

        A genuine external change (not caused by our own last service
        call, and not already matching rule.action) arms a debounced
        reapply timer sized by rule.override_grace_minutes - reset on each
        further external change. If the entity still doesn't match
        rule.action when the timer elapses, it's reapplied.

        Tears down any enforcement already active for this entity first,
        so arming again (e.g. a second overlapping rule on the same
        entity, or a re-triggered catch-up) never leaks the previous
        subscription - "last rule to arm wins" for enforcement, matching
        the engine's existing "last writer wins" semantics for the actual
        device state in that scenario.

        A restart/reload mid-grace-period loses the pending timer (this is
        all in-memory, like everything else _unsub_rules tracks); if `now`
        is still inside the window on the next refresh, the catch-up
        branch re-fires and re-arms a fresh grace period rather than
        resuming the old countdown - consistent with the engine's existing
        restart behavior for on/off, just extended to enforcement.
        """
        if (existing := self._active_enforcement.get(entity_id)) is not None:
            existing()

        unsub_timer: CALLBACK_TYPE | None = None

        def _cancel_pending_reapply() -> None:
            nonlocal unsub_timer
            if unsub_timer is not None:
                unsub_timer()
                unsub_timer = None
            self._pending_reapply_at.pop(entity_id, None)

        async def _reapply(_now: datetime) -> None:
            nonlocal unsub_timer
            unsub_timer = None
            self._pending_reapply_at.pop(entity_id, None)
            if self._climate_start_is_blocked(entity_id, _on_actions(rule)):
                return
            if not self._outdoor_allows(rule):
                return  # the weather turned the rule off for now
            if device_handler.matches_action(self.hass, entity_id, rule.action):
                return
            await self._issue_turn_on(
                device_handler,
                entity_id,
                _on_actions(rule),
                rule=rule,
                schedule_name=schedule_name,
            )

        @callback
        def _on_state_change(event: Event[EventStateChangedData]) -> None:
            nonlocal unsub_timer
            if event.context.id == self._last_self_context.get(entity_id):
                return  # our own call, not a manual override
            if self._climate_start_is_blocked(entity_id, _on_actions(rule)):
                return
            if not self._outdoor_allows(rule):
                return  # the weather turned the rule off for now
            if device_handler.matches_action(self.hass, entity_id, rule.action):
                return  # already matches - nothing to correct
            _cancel_pending_reapply()
            grace = timedelta(minutes=rule.override_grace_minutes)
            self._pending_reapply_at[entity_id] = dt_util.now() + grace
            unsub_timer = async_call_later(self.hass, grace.total_seconds(), _reapply)

        unsub_state = async_track_state_change_event(
            self.hass, entity_id, _on_state_change
        )
        torn_down = False

        @callback
        def _teardown() -> None:
            nonlocal torn_down
            # Off-time or a replacement rule can disarm this listener before
            # the original rule's next refresh calls its saved teardown again.
            if torn_down:
                return
            torn_down = True
            unsub_state()
            _cancel_pending_reapply()
            if self._active_enforcement.get(entity_id) is _teardown:
                del self._active_enforcement[entity_id]

        self._active_enforcement[entity_id] = _teardown
        return _teardown

    def _outdoor_entity(self, rule: Rule) -> str | None:
        """The entity `rule`'s outdoor condition reads: its own, else the default."""
        condition = rule.outdoor_condition or {}
        return condition.get("entity_id") or self._outdoor_temperature_entity

    def _evaluate_outdoor(self, rule: Rule, *, active: bool) -> bool | None:
        """Check `rule`'s outdoor condition now; None if there is no reading.

        `active` is passed to outdoor.condition_met (hysteresis).
        """
        entity_id = self._outdoor_entity(rule)
        if entity_id is None:
            if rule.id not in self._outdoor_unconfigured_warned:
                self._outdoor_unconfigured_warned.add(rule.id)
                _LOGGER.warning(
                    "Rule '%s' has an outdoor temperature condition, but no "
                    "outdoor temperature sensor is set (Scheduler+ > Configure); "
                    "running it as scheduled",
                    rule.name,
                )
            return None
        temperature = read_temperature(self.hass, entity_id)
        if temperature is None:
            return None
        return condition_met(rule.outdoor_condition or {}, temperature, active=active)

    def _outdoor_allows(self, rule: Rule) -> bool:
        """Whether `rule`'s on side may run, given the outdoor temperature.

        Rules without an outdoor condition always may. A rule whose window
        is being watched follows the watch's decision; otherwise the
        temperature is checked now. With no reading (sensor unavailable or
        not set) the rule runs as scheduled - a heating schedule must not
        stop because a weather service is down.
        """
        if not rule.outdoor_condition:
            return True
        if rule.id in self._outdoor_watching and rule.id in self._outdoor_state:
            return self._outdoor_state[rule.id][1]
        met = self._evaluate_outdoor(rule, active=False)
        if met is None:
            if self._outdoor_entity(rule) is not None:
                _LOGGER.warning(
                    "No outdoor temperature from %s for rule '%s'; running it as scheduled",
                    self._outdoor_entity(rule),
                    rule.name,
                )
            return True
        return met

    def _schedule_outdoor_watch(
        self, schedule: Schedule, rule: Rule, on_at: datetime, off_at: datetime
    ) -> CALLBACK_TYPE:
        """Follow the outdoor temperature during one window of `rule`.

        From on_at to off_at, each change in the outdoor temperature that
        flips the condition (with hysteresis) turns every entity on (the
        rule's action) or off (its off action, as at off time). Readings
        while the sensor is unavailable are ignored, keeping the last
        decision. The scheduled on/off events themselves are untouched: the
        on event asks _outdoor_allows, which follows this watch's decision.
        """
        token = object()
        torn_down = False
        start_unsub: CALLBACK_TYPE | None = None
        end_unsub: CALLBACK_TYPE | None = None
        state_unsub: CALLBACK_TYPE | None = None

        def _is_current() -> bool:
            return not torn_down and self._outdoor_watching.get(rule.id) is token

        async def _apply(
            entity_id: str, device_handler: DeviceHandler, turning_on: bool
        ) -> None:
            if not turning_on:
                teardown = self._active_enforcement.get(entity_id)
                if teardown is not None:
                    teardown()
            await self._async_send(
                _DueEvent(
                    when=dt_util.utcnow(),
                    turning_on=turning_on,
                    rule=rule,
                    schedule_name=schedule.name,
                    entity_id=entity_id,
                    device_handler=device_handler,
                ),
                late=True,
            )
            if turning_on and not rule.allow_override and _is_current():
                self._unsub_rules.setdefault(rule.id, []).append(
                    self._arm_override_enforcement(
                        rule, entity_id, device_handler, schedule.name
                    )
                )

        @callback
        def _on_change(_event: Event[EventStateChangedData]) -> None:
            if not _is_current():
                return
            entity_id = self._outdoor_entity(rule)
            temperature = (
                read_temperature(self.hass, entity_id) if entity_id else None
            )
            if temperature is None:
                return
            was_met = self._outdoor_state[rule.id][1]
            met = condition_met(
                rule.outdoor_condition or {}, temperature, active=was_met
            )
            if met == was_met:
                return
            self._outdoor_state[rule.id] = (on_at, met)
            _LOGGER.info(
                "Outside is now %s: rule '%s' (%s) turning %s",
                temperature,
                rule.name,
                describe(rule.outdoor_condition or {}),
                "on" if met else "off",
            )
            for target in schedule.entities:
                device_handler = self._handler_for_entity(target)
                if device_handler is None:
                    continue
                task = self.hass.async_create_background_task(
                    _apply(target, device_handler, met),
                    name=f"Scheduler+ outdoor {target}",
                )
                if not task.done():
                    self._catch_up_tasks.add(task)
                    task.add_done_callback(self._catch_up_tasks.discard)

        @callback
        def _arm(_now: datetime | None = None) -> None:
            nonlocal start_unsub, end_unsub, state_unsub
            start_unsub = None
            if torn_down:
                return
            previous = self._outdoor_state.get(rule.id)
            was_met = (
                previous[1] if previous is not None and previous[0] == on_at else None
            )
            met = self._evaluate_outdoor(rule, active=bool(was_met))
            if met is None:
                # No reading: keep this window's last decision, else run as
                # scheduled.
                met = True if was_met is None else was_met
            self._outdoor_state[rule.id] = (on_at, met)
            self._outdoor_watching[rule.id] = token
            entity_id = self._outdoor_entity(rule)
            if entity_id is not None:
                state_unsub = async_track_state_change_event(
                    self.hass, entity_id, _on_change
                )
            end_unsub = async_track_point_in_time(self.hass, _end, off_at)

        @callback
        def _end(_now: datetime) -> None:
            nonlocal end_unsub
            end_unsub = None
            current = self._outdoor_state.get(rule.id)
            if current is not None and current[0] == on_at:
                del self._outdoor_state[rule.id]
            _teardown()

        @callback
        def _teardown() -> None:
            nonlocal torn_down, start_unsub, end_unsub, state_unsub
            if torn_down:
                return
            torn_down = True
            for unsub in (start_unsub, end_unsub, state_unsub):
                if unsub is not None:
                    unsub()
            start_unsub = end_unsub = state_unsub = None
            if self._outdoor_watching.get(rule.id) is token:
                del self._outdoor_watching[rule.id]

        if on_at <= dt_util.utcnow():
            _arm()
        else:
            start_unsub = async_track_point_in_time(self.hass, _arm, on_at)
        return _teardown

    def _cancel_rule(self, rule_id: str, *, retries: bool = True) -> None:
        """Cancel any callbacks previously scheduled for `rule_id`.

        Pending retries go too, unless `retries` is False - as when a
        refresh merely reschedules the rule, which must not drop a failed
        event still being retried.
        """
        for unsub in self._unsub_rules.pop(rule_id, []):
            unsub()
        if retries:
            self._cancel_retries(rule_id)
