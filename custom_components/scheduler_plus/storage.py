"""Persistent storage for Scheduler+.

Owns reading and writing the integration's data file via Home Assistant's
Storage helper. This module has no knowledge of Schedule/Rule domain models
or device types - it only persists and versions plain dict data. Domain
parsing (raw dict <-> Schedule/Rule dataclasses) belongs to scheduler.py.
"""

from __future__ import annotations

from typing import Any, TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import STORAGE_KEY, STORAGE_VERSION


class SchedulerPlusStoreData(TypedDict):
    """Raw on-disk schema for Scheduler+ data.

    `version` is an internal schema version, tracked separately from the
    Store helper's own version envelope, so future schema migrations of the
    `schedules` payload can be handled explicitly in async_load() without
    being constrained by Store's migrate-callback mechanics.

    `user_preferences` holds each Home Assistant user's own weekday/weekend/
    working-hours split (keyed by user_id), separate from the org-wide
    defaults in the options flow (const.py's CONF_WEEKDAY_DAYS etc.) - a
    per-user override, not a replacement, so it only needs an entry for
    users who have actually set their own.

    `templates` holds reusable, entity-agnostic ScheduleTemplate payloads
    (see models.py) - kept separate from `schedules` since a template is
    never itself scheduled/dispatched.

    `occurrence_edits` holds one-day changes to a single rule occurrence
    (skip it, delay it, or move one side) - see SchedulerEngine.
    occurrence_edits. Kept apart from `schedules` so the schedule editor,
    which always resends a whole schedule, can never overwrite them.
    """

    modes: list[dict[str, Any]]
    version: int
    schedules: list[dict[str, Any]]
    user_preferences: dict[str, dict[str, Any]]
    templates: list[dict[str, Any]]
    occurrence_edits: list[dict[str, Any]]


def _default_data() -> SchedulerPlusStoreData:
    """Return the empty default payload for a fresh installation."""
    return {
        "version": STORAGE_VERSION,
        "schedules": [],
        "user_preferences": {},
        "templates": [],
        "modes": [],
        "occurrence_edits": [],
    }


class SchedulerPlusStore:
    """Thin persistence wrapper around Home Assistant's Storage helper."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store for a given Home Assistant instance."""
        self._store: Store[SchedulerPlusStoreData] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY
        )

    async def async_load(self) -> SchedulerPlusStoreData:
        """Load persisted data, seeding defaults on first run.

        `user_preferences`/`templates` are filled in with `.setdefault()`
        rather than assumed present, since data saved before these fields
        existed won't have them.
        """
        data = await self._store.async_load()
        if data is None:
            return _default_data()
        data.setdefault("user_preferences", {})
        data.setdefault("templates", [])
        data.setdefault("modes", [])
        data.setdefault("occurrence_edits", [])
        return data

    async def async_save(self, data: SchedulerPlusStoreData) -> None:
        """Persist data to disk."""
        await self._store.async_save(data)
