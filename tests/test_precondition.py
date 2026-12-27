"""Precondition schedules: the next-run sensor, its set/remove actions and polling."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import tesla_ble
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from test_manager import VIN, settle_until, setup_entry, state_of

from custom_components.tesla_ble import manager as manager_module
from custom_components.tesla_ble.const import DOMAIN
from custom_components.tesla_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_ble.precondition import days_to_mask, mask_to_days
from custom_components.tesla_ble.schedules import next_occurrence, next_ready, pin_one_time_schedules

SENSOR = f"{VIN}_sensor_next_precondition"


class RecordingVehicle:
    """Delegates to the real bindings and records schedule calls, or answers them itself."""

    def __init__(self, vehicle) -> None:
        self._vehicle = vehicle
        self.schedule_polls: list[tesla_ble.WakePolicy] = []
        self.infotainment_polls = 0
        self.command_result = None
        self.answer_schedule_polls = True

    def __getattr__(self, name):
        return getattr(self._vehicle, name)

    def precondition_schedule_state_poll(self, wake_policy):
        self.schedule_polls.append(wake_policy)
        if self.answer_schedule_polls:
            self._vehicle.precondition_schedule_state_poll(wake_policy)

    def infotainment_poll(self, wake_policy):
        self.infotainment_polls += 1
        self._vehicle.infotainment_poll(wake_policy)

    def add_precondition_schedule(self, *args, on_complete, **kwargs):
        if self.command_result is None:
            self._vehicle.add_precondition_schedule(*args, on_complete=on_complete, **kwargs)
        elif self.command_result != "silent":
            on_complete(self.command_result)


def failed(message: str, *, may_have_succeeded: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        success=False,
        skipped=False,
        may_have_succeeded=may_have_succeeded,
        error_message=message,
        outcome="FAILURE",
        terminal_reason="ERROR",
    )


async def ready(hass: HomeAssistant, sim, monkeypatch, hass_storage, **kwargs):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage, **kwargs)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(
        hass,
        lambda: (
            "precondition_schedule_state" in manager.state_observed_at and manager._vehicle.pending_command_count == 0
        ),
    )
    return entry, manager


def sensor_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, SENSOR)
    assert entity_id
    return entity_id


async def call(hass: HomeAssistant, service: str, data: dict):
    """Run a schedule action while the manager ticks deliver the car's replies."""
    task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, service, {"entity_id": sensor_id(hass), **data}, blocking=True, return_response=True
        )
    )
    await settle_until(hass, task.done)
    return task.result()[sensor_id(hass)]


def test_weekday_mask_starts_on_sunday():
    assert days_to_mask(["sun"]) == 0b1
    assert days_to_mask(["sat", "mon", "mon"]) == 0b1000010
    assert mask_to_days(0b1000010) == ["mon", "sat"]
    assert mask_to_days(0x7F) == ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


async def test_next_occurrence_follows_local_weekdays_and_dst(hass: HomeAssistant):
    await hass.config.async_set_time_zone("America/New_York")
    tz = ZoneInfo("America/New_York")
    monday_noon = datetime(2026, 3, 2, 12, 0, tzinfo=tz)
    weekdays = {"days_of_week": days_to_mask(["mon", "tue", "wed", "thu", "fri"]), "precondition_time": 6 * 60 + 30}

    assert next_occurrence(weekdays, monday_noon) == datetime(2026, 3, 3, 6, 30, tzinfo=tz)
    assert next_occurrence({**weekdays, "precondition_time": 13 * 60}, monday_noon) == datetime(
        2026, 3, 2, 13, 0, tzinfo=tz
    )
    # Friday afternoon rolls over the weekend.
    friday = datetime(2026, 3, 6, 18, 0, tzinfo=tz)
    assert next_occurrence(weekdays, friday) == datetime(2026, 3, 9, 6, 30, tzinfo=tz)
    # Only Mondays, asked just after it ran: a week later.
    monday_only = {"days_of_week": days_to_mask(["mon"]), "precondition_time": 11 * 60}
    assert next_occurrence(monday_only, monday_noon) == datetime(2026, 3, 9, 11, 0, tzinfo=tz)
    # Ready-by times are local wall-clock times, also on the day clocks change.
    sunday = {"days_of_week": days_to_mask(["sun"]), "precondition_time": 7 * 60}
    at = next_occurrence(sunday, datetime(2026, 3, 7, 12, 0, tzinfo=tz))
    assert (at.hour, at.minute, at.utcoffset().total_seconds()) == (7, 0, -4 * 3600)
    # Input from UTC is compared in local time.
    assert next_occurrence(weekdays, monday_noon.astimezone(dt_util.UTC)) == datetime(2026, 3, 3, 6, 30, tzinfo=tz)

    for broken in ({}, {"days_of_week": 0, "precondition_time": 60}, {"days_of_week": 1, "precondition_time": 1440}):
        assert next_occurrence(broken, monday_noon) is None


async def test_set_and_remove_round_trip(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    """A set schedule is confirmed by reading the car's list back; removal likewise."""
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    entity_id = sensor_id(hass)
    assert hass.states.get(entity_id).state == "unknown"
    assert hass.states.get(entity_id).attributes["schedules"] == []

    before = int(time.time())
    response = await call(hass, "set_precondition_schedule", {"time": "06:30", "days": ["mon", "fri"]})
    schedule_id = response["schedule_id"]
    assert before <= schedule_id <= int(time.time())
    assert response["confirmed"] is True
    assert response["schedules"] == [
        {
            "schedule_id": schedule_id,
            "name": None,
            "time": "06:30",
            "days": ["mon", "fri"],
            "one_time": False,
            "enabled": True,
            "latitude": pytest.approx(hass.config.latitude),
            "longitude": pytest.approx(hass.config.longitude),
        }
    ]
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Set Precondition Schedule: ok"
    state = hass.states.get(entity_id)
    expected = next_occurrence(manager.precondition_schedule_state["schedules"][0], dt_util.now())
    assert dt_util.parse_datetime(state.state) == expected
    assert state.attributes["schedules"] == response["schedules"]
    assert state.attributes["stale"] is False

    # Same id: the car replaces it. A disabled schedule never sets the sensor.
    response = await call(
        hass,
        "set_precondition_schedule",
        {
            "time": "07:45",
            "days": "sat",
            "one_time": True,
            "enabled": False,
            "schedule_id": schedule_id,
            "latitude": 37.4419,
            "longitude": -122.143,
        },
    )
    assert response["confirmed"] is True
    [schedule] = response["schedules"]
    assert schedule["time"] == "07:45"
    assert schedule["days"] == ["sat"]
    assert schedule["one_time"] is True
    assert schedule["enabled"] is False
    assert schedule["latitude"] == pytest.approx(37.4419)
    assert hass.states.get(entity_id).state == "unknown"

    response = await call(hass, "remove_precondition_schedule", {"schedule_id": schedule_id})
    assert response == {"schedule_id": schedule_id, "confirmed": True, "schedules": []}
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Remove Precondition Schedule: ok"


async def test_one_time_schedule_does_not_move_to_the_next_week(hass: HomeAssistant):
    """The car may keep a one-time schedule enabled after it ran; it still only stands for one time."""
    await hass.config.async_set_time_zone("America/New_York")
    tz = ZoneInfo("America/New_York")
    thursday, ready_by, after = (
        datetime(2026, 3, 5, 21, 0, tzinfo=tz),
        datetime(2026, 3, 6, 6, 30, tzinfo=tz),
        datetime(2026, 3, 6, 15, 0, tzinfo=tz),
    )
    raw = {"id": 7, "days_of_week": days_to_mask(["fri"]), "precondition_time": 390, "one_time": True, "enabled": True}

    pinned = pin_one_time_schedules([raw], [], thursday)
    assert next_ready(pinned[0], thursday) == ready_by
    assert next_ready(pinned[0], after) is None
    # Later reads of the unchanged schedule keep the time it had.
    pinned = pin_one_time_schedules([raw], pinned, after)
    assert next_ready(pinned[0], after) is None

    # A changed time, or enabling it again, is a new run.
    [moved] = pin_one_time_schedules([{**raw, "precondition_time": 16 * 60}], pinned, after)
    assert next_ready(moved, after) == datetime(2026, 3, 6, 16, 0, tzinfo=tz)
    disabled = pin_one_time_schedules([{**raw, "enabled": False}], pinned, after)
    assert next_ready(disabled[0], after) is None
    [enabled] = pin_one_time_schedules([raw], disabled, after)
    assert next_ready(enabled, after) == datetime(2026, 3, 13, 6, 30, tzinfo=tz)

    # Weekly schedules carry on.
    [weekly] = pin_one_time_schedules([{**raw, "one_time": False}], [], thursday)
    assert next_ready(weekly, after) == datetime(2026, 3, 13, 6, 30, tzinfo=tz)


async def test_passed_one_time_schedule_is_hidden_until_it_is_set_again(hass, sim, monkeypatch, hass_storage):
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    entity_id = sensor_id(hass)
    data = {"time": "06:30", "one_time": True}
    schedule_id = (await call(hass, "set_precondition_schedule", data))["schedule_id"]
    assert hass.states.get(entity_id).state != "unknown"

    # Its time passes while the car keeps listing it as enabled.
    manager.precondition_schedule_state["schedules"][0]["one_time_due"] = dt_util.utcnow().isoformat()
    observed = manager.state_observed_at["precondition_schedule_state"]
    await manager.async_force_update()
    await settle_until(hass, lambda: manager.state_observed_at["precondition_schedule_state"] > observed)
    assert hass.states.get(entity_id).attributes["schedules"][0]["enabled"] is True
    assert hass.states.get(entity_id).state == "unknown"

    # Setting the identical schedule again is a new run.
    await call(hass, "set_precondition_schedule", {**data, "schedule_id": schedule_id})
    assert dt_util.parse_datetime(hass.states.get(entity_id).state) > dt_util.utcnow()


async def test_schedules_added_in_the_same_second_both_survive(hass, sim, monkeypatch, hass_storage):
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    now = dt_util.utcnow()
    with monkeypatch.context() as patch:
        patch.setattr(manager_module.dt_util, "utcnow", lambda: now)
        assert [manager.new_schedule_id() for _ in range(3)] == [int(now.timestamp()) + n for n in range(3)]

    tasks = [
        asyncio.create_task(
            hass.services.async_call(
                DOMAIN,
                "set_precondition_schedule",
                {"entity_id": sensor_id(hass), "time": at},
                blocking=True,
                return_response=True,
            )
        )
        for at in ("06:30", "07:30")
    ]
    await settle_until(hass, lambda: all(task.done() for task in tasks))
    responses = [task.result()[sensor_id(hass)] for task in tasks]
    assert all(response["confirmed"] for response in responses)
    assert len({response["schedule_id"] for response in responses}) == 2
    schedules = hass.states.get(sensor_id(hass)).attributes["schedules"]
    assert sorted(schedule["time"] for schedule in schedules) == ["06:30", "07:30"]


@pytest.mark.parametrize("schedule_id", [0, 2**64])
@pytest.mark.parametrize("service", ["set_precondition_schedule", "remove_precondition_schedule"])
async def test_schedule_id_must_fit_the_car(hass, sim, monkeypatch, hass_storage, service, schedule_id):
    await ready(hass, sim, monkeypatch, hass_storage)
    data = {"entity_id": sensor_id(hass), "schedule_id": schedule_id}
    if service == "set_precondition_schedule":
        data["time"] = "06:30"
    with pytest.raises(vol.Invalid, match="schedule_id"):
        await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)


async def test_largest_schedule_id_is_accepted(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    await ready(hass, sim, monkeypatch, hass_storage)
    response = await call(hass, "set_precondition_schedule", {"time": "06:30", "schedule_id": 2**64 - 1})
    assert response["confirmed"] is True
    assert response["schedules"][0]["schedule_id"] == 2**64 - 1


async def test_location_needs_both_coordinates(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    await ready(hass, sim, monkeypatch, hass_storage)
    with pytest.raises(vol.Invalid, match="inclusion 'location'"):
        await hass.services.async_call(
            DOMAIN,
            "set_precondition_schedule",
            {"entity_id": sensor_id(hass), "time": "06:30", "latitude": 37.4},
            blocking=True,
            return_response=True,
        )


@pytest.mark.parametrize("role", ["CHARGING_MANAGER", "VEHICLE_MONITOR"])
async def test_restricted_keys_read_but_cannot_change_schedules(hass, sim, monkeypatch, hass_storage, role):
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage, role=role)
    assert hass.states.get(sensor_id(hass)).state == "unknown"
    with pytest.raises(HomeAssistantError, match="not allowed"):
        await manager.async_set_precondition_schedule(
            schedule_id=1, days_of_week=1, precondition_time=60, latitude=0, longitude=0, one_time=False, enabled=True
        )
    with pytest.raises(HomeAssistantError, match="not allowed"):
        await manager.async_remove_precondition_schedule(1)


async def test_failures_raise_instead_of_reporting_success(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    vehicle = manager._vehicle = RecordingVehicle(manager._vehicle)

    vehicle.command_result = failed("CANNOT_SCHEDULE")
    with pytest.raises(HomeAssistantError, match=r"Set Precondition Schedule: failed \(CANNOT_SCHEDULE\)"):
        await call(hass, "set_precondition_schedule", {"time": "06:30"})
    assert vehicle.schedule_polls == [], "a rejected command is not read back"

    # The command succeeds but the list cannot be read (for example too many schedules for one reply).
    vehicle.command_result = None
    vehicle.answer_schedule_polls = False
    task = asyncio.create_task(manager.async_remove_precondition_schedule(42))
    await settle_until(hass, lambda: bool(vehicle.schedule_polls))
    manager._on_poll_result("Precondition Schedule Poll", failed("RESPONSE_MTU_EXCEEDED"))
    with pytest.raises(HomeAssistantError, match="RESPONSE_MTU_EXCEEDED"):
        await task
    assert manager._precondition_waiters == []
    assert manager.polling_diagnostics["groups"]["precondition_schedule_state"]["poll"]["outcome"] == "FAILURE"

    # Neither a command reply nor a schedule list ever arrives.
    monkeypatch.setattr(manager_module, "PRECONDITION_COMMAND_TIMEOUT", 0.05)
    vehicle.command_result = "silent"
    with pytest.raises(HomeAssistantError, match=r"did not answer; outcome unknown\. Use schedule_id 1 to retry"):
        await manager.async_set_precondition_schedule(
            schedule_id=1, days_of_week=1, precondition_time=60, latitude=0, longitude=0, one_time=False, enabled=True
        )
    with pytest.raises(HomeAssistantError, match="did not report"):
        await manager._async_read_precondition_schedules()
    assert manager._precondition_waiters == []


async def test_unknown_outcome_names_the_schedule_to_retry(hass, sim, monkeypatch, hass_storage):
    """Without the id, retrying a change the car did apply would add a second schedule."""
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    vehicle = manager._vehicle = RecordingVehicle(manager._vehicle)
    monkeypatch.setattr(manager, "new_schedule_id", lambda: 1234)

    vehicle.command_result = failed("Command step timeout", may_have_succeeded=True)
    with pytest.raises(HomeAssistantError, match=r"outcome unknown\. Use schedule_id 1234 to retry"):
        await call(hass, "set_precondition_schedule", {"time": "06:30"})

    # Applied, but the read-back failed: the same advice holds.
    vehicle.command_result = None
    vehicle.answer_schedule_polls = False
    task = asyncio.create_task(
        manager.async_set_precondition_schedule(
            schedule_id=5, days_of_week=1, precondition_time=60, latitude=0, longitude=0, one_time=False, enabled=True
        )
    )
    await settle_until(hass, lambda: bool(vehicle.schedule_polls))
    manager._on_poll_result("Precondition Schedule Poll", failed("RESPONSE_MTU_EXCEEDED"))
    with pytest.raises(HomeAssistantError, match=r"accepted.*RESPONSE_MTU_EXCEEDED.*Use schedule_id 5 to retry"):
        await task


@pytest.mark.parametrize("waiting_for", ["command", "read-back"])
async def test_unload_fails_a_pending_change(hass, sim, monkeypatch, hass_storage, waiting_for):
    """Unloading must not leave the action waiting for a reply that can no longer arrive."""
    entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    vehicle = manager._vehicle = RecordingVehicle(manager._vehicle)
    if waiting_for == "command":
        vehicle.command_result = "silent"
        pending, message = manager._command_waiters, "unloaded before the vehicle answered; outcome unknown"
    else:
        vehicle.answer_schedule_polls = False
        pending, message = manager._precondition_waiters, "Tesla BLE was unloaded"
    task = asyncio.create_task(
        manager.async_set_precondition_schedule(
            schedule_id=1, days_of_week=1, precondition_time=60, latitude=0, longitude=0, one_time=False, enabled=True
        )
    )
    await settle_until(hass, lambda: bool(manager._command_waiters or manager._precondition_waiters))
    if waiting_for == "read-back":
        await settle_until(hass, lambda: bool(vehicle.schedule_polls))
    assert pending
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(HomeAssistantError, match=message):
        async with asyncio.timeout(2):
            await task
    assert not manager._command_waiters
    assert not manager._precondition_waiters


async def test_automatic_polling_reads_schedules_once_per_sleep_window(hass, sim, monkeypatch, hass_storage):
    """Schedules ride along with no-wake infotainment polls, at most once per sleep timeout."""
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    vehicle = manager._vehicle = RecordingVehicle(manager._vehicle)

    for _ in range(3):
        manager._poll_policy.reset()
        manager._refresh_pending = True
        await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0 and not manager._refresh_pending)
    assert vehicle.infotainment_polls >= 3
    assert vehicle.schedule_polls == []
    sleep_timeout = manager._poll_policy.sleep_timeout_ms / 1000
    assert manager._next_precondition_poll - time.monotonic() == pytest.approx(sleep_timeout, abs=60)

    manager._next_precondition_poll = 0
    manager._refresh_pending = True
    await settle_until(hass, lambda: bool(vehicle.schedule_polls))
    assert vehicle.schedule_polls == [tesla_ble.WakePolicy.NO_WAKE_SKIP]


@pytest.mark.parametrize(
    ("role", "policy"),
    [("DRIVER", tesla_ble.WakePolicy.WAKE_IF_NEEDED), ("VEHICLE_MONITOR", tesla_ble.WakePolicy.NO_WAKE_SKIP)],
)
async def test_force_refresh_reads_schedules(hass, sim, monkeypatch, hass_storage, role, policy):
    _entry, manager = await ready(hass, sim, monkeypatch, hass_storage, role=role)
    vehicle = manager._vehicle = RecordingVehicle(manager._vehicle)
    await manager.async_force_update()
    assert vehicle.schedule_polls == [policy]


async def test_availability_follows_vehicle_status(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    """Schedules live in the car: last reading stays while status is live, like other vehicle data."""
    entry, manager = await ready(hass, sim, monkeypatch, hass_storage)
    await call(hass, "set_precondition_schedule", {"time": "06:30"})
    entity_id = sensor_id(hass)

    manager._state_received_at["precondition_schedule_state"] = time.monotonic() - 3600
    manager._notify()
    state = hass.states.get(entity_id)
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["stale"] is True

    manager._state_received_at["vehicle_status"] = time.monotonic() - 3600
    manager._notify()
    assert hass.states.get(entity_id).state == "unavailable"

    # Cached across a reload, but not shown until the car answers again.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    assert manager.precondition_schedule_state["schedules"]
    assert hass.states.get(entity_id).state == "unavailable"
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: hass.states.get(entity_id).state not in ("unknown", "unavailable"))


async def test_diagnostics_redact_schedule_locations(hass: HomeAssistant, sim, monkeypatch, hass_storage):
    entry, _manager = await ready(hass, sim, monkeypatch, hass_storage)
    await call(hass, "set_precondition_schedule", {"time": "06:30"})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    [schedule] = diagnostics["state"]["precondition_schedule_state"]["schedules"]
    assert schedule["latitude"] == "**REDACTED**"
    assert schedule["longitude"] == "**REDACTED**"
    assert schedule["precondition_time"] == 6 * 60 + 30
