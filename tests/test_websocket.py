"""Tests for Scheduler+'s websocket API.

No websocket command had a dedicated test before this file (see report.py's
history-report feature) - `scheduler_plus/generate_report` is exercised here
via pytest-homeassistant-custom-component's standard `hass_ws_client`
fixture, the conventional way to drive a registered websocket command
end-to-end in a Home Assistant custom-integration test.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.scheduler_plus.const import DOMAIN


async def _setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Set up a bare Scheduler+ config entry - no host/credentials required."""
    # A real HA instance always loads http before custom integrations;
    # async_setup registers a view on hass.http, so load it here too.
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_generate_report_not_set_up(hass, hass_ws_client) -> None:
    """Without any Scheduler+ config entry, the command reports not_found."""
    assert await async_setup_component(hass, "websocket_api", {})
    # Commands are registered by the integration's async_setup, so load the
    # integration itself - just with no config entry.
    assert await async_setup_component(hass, DOMAIN, {})
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/generate_report",
            "entities": ["light.a"],
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
        }
    )
    resp = await client.receive_json()

    assert resp["success"] is False
    assert resp["error"]["code"] == "not_found"


async def test_generate_report_rejects_start_after_end(
    recorder_mock, hass: HomeAssistant, hass_ws_client
) -> None:
    """start_date after end_date is a cross-field validation error, not a crash."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/generate_report",
            "entities": ["light.a"],
            "start_date": "2026-08-02",
            "end_date": "2026-08-01",
        }
    )
    resp = await client.receive_json()

    assert resp["success"] is False
    assert resp["error"]["code"] == "invalid_format"


async def test_generate_report_rejects_malformed_date(
    recorder_mock, hass: HomeAssistant, hass_ws_client
) -> None:
    """A non "YYYY-MM-DD" date fails schema validation before the handler runs."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/generate_report",
            "entities": ["light.a"],
            "start_date": "not-a-date",
            "end_date": "2026-08-01",
        }
    )
    resp = await client.receive_json()

    assert resp["success"] is False


async def test_generate_report_rejects_empty_entities(
    recorder_mock, hass: HomeAssistant, hass_ws_client
) -> None:
    """An empty entities list fails schema validation (vol.Length(min=1))."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/generate_report",
            "entities": [],
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
        }
    )
    resp = await client.receive_json()

    assert resp["success"] is False


async def test_generate_report_happy_path(
    recorder_mock, hass: HomeAssistant, hass_ws_client
) -> None:
    """A valid request returns a report dict with one entity entry."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    hass.states.async_set("light.kitchen", "on", {"brightness": 100})
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/generate_report",
            "entities": ["light.kitchen"],
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
        }
    )
    resp = await client.receive_json()

    assert resp["success"] is True
    assert resp["result"]["start_date"] == "2026-08-01"
    assert resp["result"]["end_date"] == "2026-08-01"
    assert len(resp["result"]["entities"]) == 1
    assert resp["result"]["entities"][0]["entity_id"] == "light.kitchen"


# --- One-day edits, per-device offsets, Hebrew date ranges -------------------

from homeassistant.util import dt as dt_util  # noqa: E402


def _rule(**extra) -> dict:
    return {
        "name": "Evening",
        "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        "on_time": {"provider": "fixed", "params": {"time": "18:00"}},
        "off_time": {"provider": "fixed", "params": {"time": "23:00"}},
        **extra,
    }


async def _create(client, **extra) -> dict:
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/create_schedule",
            "name": "Lights",
            "device_type": "light",
            "entities": ["light.a", "light.b"],
            "rules": [_rule()],
            **extra,
        }
    )
    resp = await client.receive_json()
    assert resp["success"], resp
    return resp["result"]["schedule"]


async def _day(client, day: str) -> list[dict]:
    await client.send_json_auto_id({"type": f"{DOMAIN}/get_day_schedule", "date": day})
    resp = await client.receive_json()
    assert resp["success"], resp
    return resp["result"]


async def _set_edit(client, schedule: dict, day: str, **edit) -> dict:
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/set_occurrence_edit",
            "schedule_id": schedule["id"],
            "rule_id": schedule["rules"][0]["id"],
            "date": day,
            **edit,
        }
    )
    return await client.receive_json()


async def test_occurrence_edit_round_trip(hass: HomeAssistant, hass_ws_client) -> None:
    """Delay one day's on, see it in the Day view, then undo it."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)
    schedule = await _create(client)
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    resp = await _set_edit(client, schedule, tomorrow, side="on", action="delay", minutes=30)
    assert resp["success"], resp

    [event] = (await _day(client, tomorrow))["events"]
    assert event["on_at"].startswith(f"{tomorrow}T18:30")
    assert event["planned_on_at"].startswith(f"{tomorrow}T18:00")
    assert event["edits"]["on"]["minutes"] == 30

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/clear_occurrence_edit",
            "schedule_id": schedule["id"],
            "rule_id": schedule["rules"][0]["id"],
            "date": tomorrow,
        }
    )
    assert (await client.receive_json())["success"]
    [event] = (await _day(client, tomorrow))["events"]
    assert event["on_at"].startswith(f"{tomorrow}T18:00")
    assert event["edits"] == {}


async def test_skip_whole_day_replaces_side_edits(hass: HomeAssistant, hass_ws_client) -> None:
    await _setup_entry(hass)
    client = await hass_ws_client(hass)
    schedule = await _create(client)
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    await _set_edit(client, schedule, tomorrow, side="on", action="delay", minutes=30)
    resp = await _set_edit(client, schedule, tomorrow, side="all", action="skip")

    assert [e["side"] for e in resp["result"]["occurrence_edits"]] == ["all"]
    [event] = (await _day(client, tomorrow))["events"]
    assert event["on_at"] is None and event["off_at"] is None


async def test_occurrence_edit_rejects_on_after_off(hass: HomeAssistant, hass_ws_client) -> None:
    await _setup_entry(hass)
    client = await hass_ws_client(hass)
    schedule = await _create(client)
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    resp = await _set_edit(
        client, schedule, tomorrow, side="on", action="move", at=f"{tomorrow}T23:30"
    )

    assert resp["success"] is False
    assert "after it turns off" in resp["error"]["message"]


async def test_occurrence_edit_rejects_move_for_whole_day(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await _setup_entry(hass)
    client = await hass_ws_client(hass)
    schedule = await _create(client)
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    resp = await _set_edit(
        client, schedule, tomorrow, side="all", action="move", at=f"{tomorrow}T19:00"
    )

    assert resp["success"] is False


async def test_entity_offsets_split_day_view_events(
    hass: HomeAssistant, hass_ws_client
) -> None:
    """A +5 min device gets its own Day view row; unknown entities are dropped."""
    await _setup_entry(hass)
    client = await hass_ws_client(hass)
    schedule = await _create(client, entity_offsets={"light.b": 5, "light.zzz": 9})
    assert schedule["entity_offsets"] == {"light.b": 5}
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    events = sorted((await _day(client, tomorrow))["events"], key=lambda e: e["on_at"])

    assert [e["entities"] for e in events] == [["light.a"], ["light.b"]]
    assert events[1]["on_at"].startswith(f"{tomorrow}T18:05")
    assert events[1]["offset_minutes"] == 5


async def test_hebrew_date_ranges_validated(hass: HomeAssistant, hass_ws_client) -> None:
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    schedule = await _create(
        client,
        rules=[_rule(date_mode="include", hebrew_date_ranges=[["kislev-25", "teves-2"]])],
    )
    assert schedule["rules"][0]["hebrew_date_ranges"] == [["kislev-25", "teves-2"]]

    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/create_schedule",
            "name": "Bad",
            "device_type": "light",
            "entities": ["light.a"],
            "rules": [_rule(date_mode="include", hebrew_date_ranges=[["kislev-40", "teves-2"]])],
        }
    )
    assert (await client.receive_json())["success"] is False


async def test_week_schedule_includes_hebrew_calendar(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await _setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/get_week_schedule", "start_date": "2026-12-06"}
    )
    days = (await client.receive_json())["result"]["days"]

    shabbos = days[6]
    assert shabbos["date"] == "2026-12-12"
    assert shabbos["calendar"]["parsha"]["en"] == "Mikeitz"
    assert days[0]["calendar"]["hebrew_date"]["en"] == "26 Kislev 5787"


async def test_get_report_logo_returns_site_logo_or_null(
    recorder_mock, hass: HomeAssistant, hass_ws_client
) -> None:
    """The printed sheet gets the same logo the PDF report uses, or null if none is set."""
    import base64

    from custom_components.scheduler_plus.report_branding import report_logo_store

    entry = await _setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json_auto_id({"type": f"{DOMAIN}/get_report_logo"})
    resp = await client.receive_json()
    assert resp["success"] is True
    assert resp["result"] == {"png": None}

    png = b"\x89PNG\r\n\x1a\nfake"
    await report_logo_store(hass, entry.entry_id).async_replace(png)
    await client.send_json_auto_id({"type": f"{DOMAIN}/get_report_logo"})
    resp = await client.receive_json()
    assert base64.b64decode(resp["result"]["png"]) == png
