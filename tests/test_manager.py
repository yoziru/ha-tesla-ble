"""Full-stack tests: the integration manager driving the C++ Vehicle bindings.

A FakeGattClient replaces the Bluetooth transport: frames written by the
bindings are fed to a SimulatedVehicle, whose replies are pushed back through
the notification callback. No real Bluetooth is involved.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import json
import time
import weakref
from datetime import timedelta
from types import SimpleNamespace

import pytest
import tesla_ble
from conftest import TEST_PRIVATE_KEY_PEM
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.tesla_ble import ble as ble_module
from custom_components.tesla_ble import manager as manager_module
from custom_components.tesla_ble.const import CONF_ADDRESS, CONF_PAIR_ON_SETUP, CONF_ROLE, CONF_VIN, DOMAIN
from custom_components.tesla_ble.manager import RSSI_SAMPLE_SECONDS
from custom_components.tesla_ble.update import TeslaFirmwareUpdate

VIN = "5YJ30123456789ABC"
ADDRESS = "AA:BB:CC:DD:EE:FF"


class FakeGattClient:
    """Assembles length-prefixed frames and answers with the simulated car."""

    def __init__(self, sim: tesla_ble.SimulatedVehicle) -> None:
        self.sim = sim
        self.is_connected = True
        self._buffer = bytearray()
        self._notify = None
        self._on_disconnect = None
        self.frames = []
        self.active_writes = 0
        self.max_active_writes = 0

    async def start_notify(self, uuid, callback) -> None:
        await asyncio.sleep(0)
        self._notify = callback

    async def stop_notify(self, uuid) -> None:
        self._notify = None

    async def write_gatt_char(self, uuid, chunk, response: bool = False) -> None:
        self.active_writes += 1
        self.max_active_writes = max(self.max_active_writes, self.active_writes)
        await asyncio.sleep(0)
        self.active_writes -= 1
        self._buffer.extend(chunk)
        while len(self._buffer) >= 2:
            length = int.from_bytes(self._buffer[:2], "big")
            if len(self._buffer) < 2 + length:
                break
            frame = bytes(self._buffer[: 2 + length])
            self.frames.append(frame)
            del self._buffer[: 2 + length]
            for reply in self.sim.on_client_frame(frame):
                self._notify(None, bytearray(reply))

    async def disconnect(self) -> None:
        self.is_connected = False
        if self._on_disconnect:
            self._on_disconnect(self)


async def setup_entry(
    hass: HomeAssistant,
    sim: tesla_ble.SimulatedVehicle,
    monkeypatch,
    hass_storage,
    with_key: bool = True,
    pair_on_setup: bool = False,
    reachable: bool = True,
    role: str | None = None,
) -> tuple:
    client = FakeGattClient(sim)

    async def establish(_class, _device, _name, **kwargs):
        if not reachable:
            raise HomeAssistantError("test: vehicle not reachable")
        client.is_connected = True
        client._on_disconnect = kwargs["disconnected_callback"]
        return client

    from homeassistant.components import bluetooth

    monkeypatch.setattr(
        bluetooth,
        "async_ble_device_from_address",
        lambda *a, **kw: SimpleNamespace(address=ADDRESS, name="Tesla", rssi=-64),
    )
    monkeypatch.setattr(
        bluetooth,
        "async_last_service_info",
        lambda *a, **kw: SimpleNamespace(address=ADDRESS, name="Tesla", rssi=-64, time=time.monotonic()),
    )
    monkeypatch.setattr(ble_module, "establish_connection", establish)

    data = {CONF_VIN: VIN, CONF_ADDRESS: ADDRESS}
    if role is not None:
        data[CONF_ROLE] = role
    if pair_on_setup:
        data[CONF_PAIR_ON_SETUP] = True
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=VIN)
    if with_key:
        key = TEST_PRIVATE_KEY_PEM.encode() + b"\x00"
        hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
            "version": 1,
            "data": {"private_key": base64.b64encode(key).decode()},
        }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, client


async def settle(hass: HomeAssistant, ticks: int = 6) -> None:
    """Fire manager ticks so queued frames are processed and replied to."""
    now = dt_util.utcnow()
    for _ in range(ticks):
        now += timedelta(seconds=1)
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done(wait_background_tasks=True)


async def settle_until(hass: HomeAssistant, condition, max_ticks: int = 200) -> None:
    """Fire ticks until `condition()` is true."""
    now = dt_util.utcnow()
    for _ in range(max_ticks):
        if condition():
            return
        now += timedelta(seconds=1)
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done(wait_background_tasks=True)
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached within the tick budget")


def state_of(hass: HomeAssistant, platform: str, unique_id: str) -> str | None:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id, f"entity {platform}/{unique_id} not found"
    state = hass.states.get(entity_id)
    return None if state is None else state.state


def distance_in_miles(hass: HomeAssistant, platform: str, unique_id: str) -> float:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    state = hass.states.get(entity_id)
    value = float(state.state)
    if state.attributes.get("unit_of_measurement") == "km":
        value /= 1.609344
    return value


async def test_poll_updates_entities(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0

    await settle_until(hass, lambda: manager.charge_state and manager.vehicle_status and manager.drive_state)

    # User-visible entity ids stay stable (translation keys resolve to names).
    assert hass.states.get("sensor.tesla_789abc_battery") is not None
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55"
    assert state_of(hass, "sensor", f"{VIN}_sensor_charger_power") == "unknown"
    assert distance_in_miles(hass, "sensor", f"{VIN}_sensor_odometer") == pytest.approx(1234.5, abs=0.1)
    assert state_of(hass, "sensor", f"{VIN}_sensor_charging_state") == "Charging"
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_asleep") == "off"
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_charging") == "on"
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_connection") == "on"
    assert state_of(hass, "switch", f"{VIN}_switch_charging") == "on"
    assert state_of(hass, "number", f"{VIN}_number_charge_limit") == "80"
    assert state_of(hass, "lock", f"{VIN}_lock_doors") == "locked"
    signal_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_ble_signal")
    assert er.async_get(hass).async_get(signal_id).disabled_by == er.RegistryEntryDisabler.INTEGRATION
    assert manager.connected is True


async def test_lock_service_completes(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: bool(manager.vehicle_status))

    lock_id = er.async_get(hass).async_get_entity_id("lock", DOMAIN, f"{VIN}_lock_doors")
    await hass.services.async_call("lock", "lock", {"entity_id": lock_id}, blocking=True)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)

    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Lock: ok"
    assert state_of(hass, "lock", f"{VIN}_lock_doors") == "locked"

    manager._on_closures_state({"locked": True})
    manager._on_vehicle_status({"locked": False})
    assert state_of(hass, "lock", f"{VIN}_lock_doors") == "unlocked"


async def test_charging_switch_completes(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    sim.set_charging_state(tesla_ble.charging_state_tag("Disconnected"))
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: bool(manager.charge_state))

    switch_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{VIN}_switch_charging")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch_id}, blocking=True)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)

    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Start Charging: ok"


async def test_pair_button_persists_key(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    monkeypatch.setattr(
        "custom_components.tesla_ble.button.TeslaPairButton._attr_entity_registry_enabled_default", True
    )
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    manager = entry.runtime_data
    button_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{VIN}_button_pair")
    await hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)

    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Pair: ok"
    assert manager._store.load("private_key") is not None


@pytest.mark.parametrize("sleeping", [False, True])
async def test_force_update_button(hass: HomeAssistant, sim, monkeypatch, hass_storage, sleeping) -> None:
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    await manager.async_set_polling(False)
    if sleeping:
        sim.set_sleeping(True)
        manager._vehicle.vcsec_poll()
        await manager._transport.async_flush()
        await settle_until(
            hass, lambda: manager.vehicle_status.get("asleep") and manager._vehicle.pending_command_count == 0
        )
    sim.set_battery_level(61)
    sim.set_software_update_state(4)

    button_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{VIN}_button_force_update")
    await hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True)
    await settle_until(
        hass,
        lambda: manager.charge_state.get("battery_level") == 61 and manager.software_update_state.get("status") == 4,
    )

    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "61"


@pytest.mark.parametrize("shutdown", ["unload", "stop"])
async def test_shutdown_disconnects_and_releases_vehicle(hass, sim, monkeypatch, hass_storage, shutdown):
    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: manager.connected)
    assert manager.connected
    vehicle_ref = weakref.ref(manager._vehicle)

    if shutdown == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        await hass.async_stop()
    await hass.async_block_till_done()
    assert not manager.connected
    assert not client.is_connected
    gc.collect()
    assert vehicle_ref() is None


async def test_wedged_link_is_cycled(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    """If the library resets its session while GATT stays up, cycle the link."""
    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: manager.connected)

    # Simulate the library's auth-stall watchdog resetting its own connection.
    manager._vehicle.set_connected(False)
    await settle_until(hass, lambda: not manager.connected)

    assert manager.connected is False
    assert client.is_connected is False


async def test_pairing_issue_when_no_key(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    monkeypatch.setattr(
        "custom_components.tesla_ble.button.TeslaPairButton._attr_entity_registry_enabled_default", True
    )
    from homeassistant.helpers import issue_registry as ir

    from custom_components.tesla_ble.const import ISSUE_PAIRING_REQUIRED

    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    registry = ir.async_get(hass)
    issue_id = f"{ISSUE_PAIRING_REQUIRED}_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # Pairing clears the issue.
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: manager.connected)
    button_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{VIN}_button_pair")
    await hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_no_pairing_issue_with_key(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.tesla_ble.const import ISSUE_PAIRING_REQUIRED

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    await settle_until(hass, lambda: bool(entry.runtime_data.charge_state))
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{entry.entry_id}") is None


@pytest.mark.parametrize("role", [None, "DRIVER", "CHARGING_MANAGER", "VEHICLE_MONITOR"])
async def test_setup_pairs_automatically(hass: HomeAssistant, sim, monkeypatch, hass_storage, role) -> None:
    """The pairing step of onboarding hands off to a single automatic attempt."""
    from homeassistant.components import persistent_notification

    notifications: list[str] = []
    requested_roles = []
    pair = tesla_ble.Vehicle.pair

    def record_pair(vehicle, key_role, callback):
        requested_roles.append(key_role)
        return pair(vehicle, key_role, callback)

    monkeypatch.setattr(tesla_ble.Vehicle, "pair", record_pair)
    monkeypatch.setattr(
        persistent_notification,
        "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(message),
    )

    entry, _client = await setup_entry(
        hass, sim, monkeypatch, hass_storage, with_key=False, pair_on_setup=True, role=role
    )
    manager = entry.runtime_data
    await settle_until(hass, lambda: manager.paired)

    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Pair: ok"
    assert any("key card" in message for message in notifications)
    assert any("paired" in message.lower() for message in notifications)
    expected = getattr(tesla_ble.KeysRole, role or "DRIVER")
    assert requested_roles == [expected]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.paired
    assert requested_roles == [expected]
    await entry.runtime_data.async_pair()
    assert requested_roles == [expected, expected]


async def test_setup_pairing_reports_unreachable_vehicle(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    from homeassistant.components import persistent_notification

    notifications: list[str] = []
    monkeypatch.setattr(
        persistent_notification,
        "async_create",
        lambda hass, message, title=None, notification_id=None: notifications.append(message),
    )

    entry, _client = await setup_entry(
        hass, sim, monkeypatch, hass_storage, with_key=False, pair_on_setup=True, reachable=False
    )
    manager = entry.runtime_data
    await settle_until(hass, lambda: any("could not start" in message.lower() for message in notifications))

    assert manager.paired is False
    # The attempt generated the vehicle key, so restarts no longer auto-pair.
    assert manager._vehicle.has_private_key


VIN2 = "5YJ30123456789DEF"
ADDRESS2 = "11:22:33:44:55:66"


async def test_climate_entity(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    sim.set_inside_temp(21.0)
    sim.set_climate_on(True)
    sim.set_climate_keeper_mode(4)  # Dog Mode
    sim.set_bioweapon_mode(False)

    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: bool(manager.climate_state))

    climate_id = er.async_get(hass).async_get_entity_id("climate", DOMAIN, f"{VIN}_climate_climate")
    assert climate_id, "climate entity not found"
    state = hass.states.get(climate_id)
    assert state.state == "heat_cool"
    assert state.attributes["preset_mode"] == "Dog Mode"
    assert state.attributes["current_temperature"] == 21.0
    assert state.attributes["fan_mode"] == "Normal"

    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": climate_id, "temperature": 22.5}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Set Climate Temp: ok"

    await hass.services.async_call(
        "climate", "set_preset_mode", {"entity_id": climate_id, "preset_mode": "Dog Mode"}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Climate Keeper Dog: ok"

    await hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": climate_id, "fan_mode": "Bioweapon Mode"}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Bioweapon On: ok"

    await hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": climate_id, "hvac_mode": "off"}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert state_of(hass, "sensor", f"{VIN}_sensor_last_command") == "Climate Off: ok"

    await hass.services.async_call(
        "climate", "set_preset_mode", {"entity_id": climate_id, "preset_mode": "Defrost"}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    results = []
    remove = manager.async_add_listener(lambda: results.append(manager.last_command))
    await hass.services.async_call(
        "climate", "set_preset_mode", {"entity_id": climate_id, "preset_mode": "Normal"}, blocking=True
    )
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    remove()
    assert "Defrost Off: ok" in results
    assert manager.last_command == "Climate Keeper Off: ok"


async def test_parity_entities(hass: HomeAssistant, sim, monkeypatch, hass_storage) -> None:
    """ESPhome parity: charging diagnostics, parking brake, sentry, latch."""
    sim.set_charger_pilot_current(16)
    has_estimator = hasattr(sim, "set_fast_charger_present")
    if has_estimator:
        sim.set_fast_charger_present(False)
    sim.set_charger_phases(2)
    sim.set_charger_voltage(233)
    sim.set_charger_actual_current(16)
    sim.set_charger_power(11)
    sim.set_sunroof_percent(50)
    sim.set_sentry_mode_state(3)  # Armed
    sim.set_charge_port_latch(3)  # Engaged

    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: manager.charge_state and manager.closures_state)
    for _ in range(3):
        manager._vehicle.charge_state_poll()
        await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)

    power_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charger_power")
    assert hass.states.get(power_id).attributes["charger_max_current"] == 16
    assert hass.states.get(power_id).attributes["charger_phases"] == 2
    assert hass.states.get(power_id).attributes["reported_power_w"] == 11000
    assert float(hass.states.get(power_id).state) == (11184 if has_estimator else 11000)
    if has_estimator:
        assert hass.states.get(power_id).attributes["effective_phases"] == 3
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_parking_brake") == "on"
    assert state_of(hass, "switch", f"{VIN}_switch_sentry_mode") == "on"
    assert state_of(hass, "lock", f"{VIN}_lock_charge_port_latch") == "locked"

    # Disabled-by-default entities still exist in the registry
    registry = er.async_get(hass)
    await hass.async_block_till_done()
    sunroof_id = registry.async_get_entity_id("cover", DOMAIN, f"{VIN}_cover_sunroof")
    assert hass.states.get(sunroof_id).attributes["current_position"] == 50
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charge_current_request")
    assert registry.async_get_entity_id("button", DOMAIN, f"{VIN}_button_regenerate_key")


async def test_multiple_vehicles(hass: HomeAssistant, monkeypatch, hass_storage) -> None:
    """Two vehicles coexist: separate connections, devices and entities."""
    sim1 = tesla_ble.SimulatedVehicle(VIN)
    sim1.set_battery_level(55)
    sim2 = tesla_ble.SimulatedVehicle(VIN2)
    sim2.set_battery_level(70)

    clients = {ADDRESS: FakeGattClient(sim1), ADDRESS2: FakeGattClient(sim2)}

    async def establish(_class, device, _name, **kwargs):
        client = clients[device.address]
        client.is_connected = True
        client._on_disconnect = kwargs["disconnected_callback"]
        return client

    from homeassistant.components import bluetooth

    monkeypatch.setattr(
        bluetooth,
        "async_ble_device_from_address",
        lambda _hass, address, **kw: SimpleNamespace(address=address, name="Tesla"),
    )
    monkeypatch.setattr(ble_module, "establish_connection", establish)

    entries = []
    for vin, address in ((VIN, ADDRESS), (VIN2, ADDRESS2)):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_VIN: vin, CONF_ADDRESS: address}, unique_id=vin)
        key = TEST_PRIVATE_KEY_PEM.encode() + b"\x00"
        hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
            "version": 1,
            "data": {"private_key": base64.b64encode(key).decode()},
        }
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        entries.append(entry)

    for entry in entries:
        entry.runtime_data._next_vcsec_poll = 0

    await settle_until(
        hass,
        lambda: entries[0].runtime_data.charge_state and entries[1].runtime_data.charge_state,
    )

    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55"
    assert state_of(hass, "sensor", f"{VIN2}_sensor_battery_level") == "70"
    assert entries[0].runtime_data.connected
    assert entries[1].runtime_data.connected

    # Each vehicle has its own device in the registry
    from homeassistant.helpers import device_registry as dr

    devices = dr.async_get(hass)
    for entry, vin in ((entries[0], VIN), (entries[1], VIN2)):
        assert devices.async_get_device_by_identifier((DOMAIN, vin), entry.entry_id) is not None


async def test_slow_connect_has_one_tick_and_unload_joins_services(hass, sim, monkeypatch, hass_storage):
    from homeassistant.exceptions import HomeAssistantError

    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow_connect(*args, **kwargs):
        nonlocal calls
        calls += 1
        client._on_disconnect = kwargs["disconnected_callback"]
        entered.set()
        await release.wait()
        return client

    monkeypatch.setattr(ble_module, "establish_connection", slow_connect)
    tick = asyncio.create_task(manager._async_tick(None))
    await entered.wait()
    await asyncio.gather(*(manager._async_tick(None) for _ in range(12)))
    service = asyncio.create_task(manager.async_wake())
    await asyncio.sleep(0)
    unload = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
    while not manager._stopped:
        await asyncio.sleep(0)
    second_shutdown = asyncio.create_task(manager.async_shutdown())
    await asyncio.sleep(0)
    release.set()
    assert await unload
    await second_shutdown
    await asyncio.gather(tick, service, return_exceptions=True)
    assert tick.cancelled() and service.cancelled()
    assert calls == 1 and not manager.connected and not client.is_connected
    assert manager._vehicle is None and manager._transport._notify_callback is None
    await manager._async_tick(None)
    with pytest.raises(HomeAssistantError, match="unloaded"):
        await manager.async_wake()
    assert calls == 1


async def test_monotonic_wrap_and_stale_telemetry(hass, sim, monkeypatch, hass_storage):
    from homeassistant.components import bluetooth

    from custom_components.tesla_ble import manager as manager_module

    clock = SimpleNamespace(monotonic=lambda: (2**32 + 123_000) / 1000)
    monkeypatch.setattr(manager_module, "time", clock)
    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state))
    await manager.async_force_update()
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager_module.monotonic_ms() == 123_000
    await client.disconnect()
    monkeypatch.setattr(bluetooth, "async_ble_device_from_address", lambda *a, **kw: None)
    clock.monotonic = lambda: (2**32 + 123_000) / 1000 + 200
    await manager._async_tick(None)
    # The vehicle status is stale, so the car is out of range: everything
    # expires instead of showing day-old values.
    assert state_of(hass, "lock", f"{VIN}_lock_doors") == "unavailable"
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"
    clock.monotonic = lambda: (2**32 + 123_000) / 1000 + 1400
    await manager._async_tick(None)
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_connection") == "off"
    pair_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{VIN}_button_pair")
    assert er.async_get(hass).async_get(pair_id).disabled_by == er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.parametrize("asleep", [False, True])
@pytest.mark.parametrize("status_fresh", [False, True])
@pytest.mark.parametrize("polling", [False, True])
async def test_sleep_and_reachability_availability(hass, sim, monkeypatch, hass_storage, asleep, status_fresh, polling):
    """Every live data group follows the matrix; local meters and diagnostics do not."""
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state))
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55"

    # One representative entity per vehicle data group.
    groups = {
        "charge_state": ("sensor", f"{VIN}_sensor_battery_level"),
        "climate_state": ("sensor", f"{VIN}_sensor_outside_temp"),
        "closures_state": ("switch", f"{VIN}_switch_sentry_mode"),
        "drive_state": ("sensor", f"{VIN}_sensor_odometer"),
        "software_update_state": ("update", f"{VIN}_update_software_update"),
        "tire_pressure_state": ("sensor", f"{VIN}_sensor_tpms_front_left"),
    }
    for state in groups:
        manager._state_received_at[state] = time.monotonic() - 3600
        manager.state_observed_at[state] = dt_util.utcnow()
    manager.vehicle_status = {**manager.vehicle_status, "asleep": asleep}
    manager.polling = polling
    manager._state_received_at["vehicle_status"] = time.monotonic() - (0 if status_fresh else 3600)
    manager.rssi = None
    manager._notify()

    kept = status_fresh
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == ("55" if kept else "unavailable")
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_asleep") == (
        ("on" if asleep else "off") if status_fresh else "unavailable"
    )
    assert state_of(hass, "button", f"{VIN}_button_wake") == ("unknown" if status_fresh else "unavailable")
    for state, (domain, unique_id) in groups.items():
        # Infotainment stays visible while status is live; firmware also needs a
        # current observation, so it only falls back to cache while asleep.
        kept_here = kept if state != "software_update_state" else asleep and kept
        assert (state_of(hass, domain, unique_id) == "unavailable") is not kept_here, state

    # Local meters, the Bluetooth link, and presence are not car telemetry.
    for domain, unique_id in (
        ("sensor", f"{VIN}_sensor_charge_energy"),
        ("binary_sensor", f"{VIN}_binary_connection"),
        ("device_tracker", f"{VIN}_tracker"),
    ):
        assert state_of(hass, domain, unique_id) != "unavailable"


async def test_infotainment_reports_stale_and_hides_unobserved_groups(hass, sim, monkeypatch, hass_storage):
    """Old readings stay visible with a stale marker; never-read groups stay unavailable."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state))
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_battery_level")

    assert hass.states.get(entity_id).attributes["stale"] is False
    manager._state_received_at["charge_state"] = time.monotonic() - 3600
    manager._notify()
    state = hass.states.get(entity_id)
    assert state.state == "55"
    assert state.attributes["raw_soc"] == 55
    assert state.attributes["stale"] is True

    manager._state_received_at.pop("charge_state")
    manager.state_observed_at.pop("charge_state")
    manager.vehicle_status = {**manager.vehicle_status, "asleep": False}
    manager._notify()
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"


async def test_read_only_window_sensor_keeps_window_attributes_and_stale_flag(hass, sim, monkeypatch, hass_storage):
    """A read-only windows sensor keeps its grouped attributes plus the stale flag."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage, role="VEHICLE_MONITOR")
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.closures_state))
    manager._on_closures_state({**manager.closures_state, "window_open_driver_front": False})
    entity_id = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{VIN}_binary_windows_open")
    state = hass.states.get(entity_id)
    assert state.attributes["Driver Front"] == "Closed"
    assert state.attributes["stale"] is False


async def test_cached_telemetry_survives_reload_without_restoring_reachability(hass, sim, monkeypatch, hass_storage):
    """Cached readings come back after a restart without pretending the car is reachable."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"
    await settle_until(
        hass, lambda: manager.charge_state and manager.drive_state and manager._vehicle.pending_command_count == 0
    )
    await manager.async_set_polling(False)

    manager._on_charge_state({**manager.charge_state, "minutes_to_full_charge": 60})
    completion = state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge")
    assert completion != "unknown"

    sim.set_battery_level(51)
    sim.set_sleeping(True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"

    await manager.async_set_polling(True)
    await settle_until(
        hass,
        lambda: (
            state_of(hass, "binary_sensor", f"{VIN}_binary_asleep") == "on"
            and manager._vehicle.pending_command_count == 0
        ),
    )
    # Status confirms sleep without waking the car or refreshing cached values.
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55"
    assert state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge") == completion
    assert distance_in_miles(hass, "sensor", f"{VIN}_sensor_odometer") == pytest.approx(1234.5, abs=0.1)
    assert distance_in_miles(hass, "sensor", f"{VIN}_sensor_battery_range") == pytest.approx(210.5)

    sim.set_sleeping(False)
    await manager.async_force_update()
    await settle_until(hass, lambda: state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "51")


@pytest.mark.parametrize(
    "observation",
    [
        {"data": [], "observed_at": "2026-10-17T00:00:00+00:00"},
        {"data": {"battery_level": 55}, "observed_at": "not-a-timestamp"},
    ],
    ids=["invalid-data", "invalid-timestamp"],
)
async def test_corrupt_telemetry_does_not_block_setup(hass, sim, monkeypatch, hass_storage, observation):
    """Bad cached readings are discarded; fresh telemetry still recovers normally."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    await entry.runtime_data.async_set_polling(False)
    entry.runtime_data._store.save("telemetry", json.dumps({"charge_state": observation}).encode())

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"
    await entry.runtime_data.async_set_polling(True)
    # Reloading must not bypass the passive probe budget, even for bad caches.
    await entry.runtime_data.async_force_update()
    await settle_until(hass, lambda: state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55")


async def test_telemetry_collects_while_sensor_disabled(hass, sim, monkeypatch, hass_storage):
    """Disabling the entity must not stop collection; re-enabling shows the reading received meanwhile."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: manager.charge_state and manager._vehicle.pending_command_count == 0)
    await manager.async_set_polling(False)
    registry = er.async_get(hass)
    battery_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_battery_level")

    registry.async_update_entity(battery_id, disabled_by=er.RegistryEntryDisabler.USER)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(battery_id) is None
    manager = entry.runtime_data
    sim.set_battery_level(51)
    await manager.async_force_update()
    await settle_until(
        hass, lambda: manager.charge_state.get("battery_level") == 51 and manager._vehicle.pending_command_count == 0
    )
    sim.set_battery_level(49)  # Never received: the car sleeps before the next poll.
    sim.set_sleeping(True)
    registry.async_update_entity(battery_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "unavailable"
    await entry.runtime_data.async_set_polling(True)
    await settle_until(hass, lambda: state_of(hass, "binary_sensor", f"{VIN}_binary_asleep") == "on")
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "51"


async def test_presence_tracker_follows_reachability(hass, sim, monkeypatch, hass_storage):
    """Departure mid-frame cancels the control; return refreshes without replay."""
    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    assert state_of(hass, "device_tracker", f"{VIN}_tracker") == "home"
    original_amps = manager.charge_state["charging_amps"]
    key = manager._store.load("private_key")
    await manager.async_set_polling(False)
    write = client.write_gatt_char
    chunks = 0

    async def depart_mid_frame(uuid, chunk, response=False):
        nonlocal chunks
        chunks += 1
        if chunks == 2:
            raise ConnectionError("vehicle left range")
        await write(uuid, chunk, response)

    monkeypatch.setattr(client, "write_gatt_char", depart_mid_frame)
    await manager.async_set_charging_amps(11)
    for _ in range(20):
        await manager._async_tick(None)
        if not manager.connected:
            break
    assert chunks == 2 and not manager.connected
    assert manager._vehicle.pending_command_count == 0
    assert "outcome unknown" in manager.last_command

    # The car leaves: no status, no adverts.
    manager._state_received_at["vehicle_status"] = time.monotonic() - 3600
    manager.rssi = None
    manager._notify()
    assert state_of(hass, "device_tracker", f"{VIN}_tracker") == "not_home"

    returned_client = FakeGattClient(sim)

    async def reconnect(_class, _device, _name, **kwargs):
        returned_client._on_disconnect = kwargs["disconnected_callback"]
        return returned_client

    monkeypatch.setattr(ble_module, "establish_connection", reconnect)
    await manager.async_set_polling(True)
    sim.set_battery_level(51)
    await manager.async_force_update()
    await settle_until(
        hass, lambda: manager.charge_state.get("battery_level") == 51 and manager._vehicle.pending_command_count == 0
    )
    assert state_of(hass, "device_tracker", f"{VIN}_tracker") == "home"
    assert manager.charge_state["charging_amps"] == original_amps
    assert manager._store.load("private_key") == key and manager.paired


async def test_number_limits_follow_vehicle(hass, sim, monkeypatch, hass_storage):
    """Both number ranges come from the vehicle, not from a config option."""
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state))

    manager.charge_state = {
        **manager.charge_state,
        "charge_limit_soc": 80,
        "charge_limit_soc_min": 50,
        "charge_limit_soc_max": 90,
        "charge_current_request_max": 16,
        "charging_amps": 12,
    }
    manager._notify()

    limit = hass.states.get("number.tesla_789abc_charge_limit")
    amps = hass.states.get("number.tesla_789abc_charging_amps")
    assert limit.state == "80"
    assert limit.attributes["min"] == 50
    assert limit.attributes["max"] == 90
    assert amps.state == "12"
    assert amps.attributes["max"] == 16


async def test_fleet_style_entities_and_attributes(hass, sim, monkeypatch, hass_storage):
    """Aggregate sensors and grouped attributes mirror the fleet integration."""
    sim.set_charger_voltage(230)
    sim.set_charger_actual_current(10)
    sim.set_charger_phases(3)
    sim.set_scheduled_charging_mode(1)
    sim.set_door_open("driver_front", True)

    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    manager._next_vcsec_poll = 0
    await settle_until(hass, lambda: bool(manager.charge_state) and bool(manager.closures_state))

    doors = hass.states.get("binary_sensor.tesla_789abc_doors")
    assert doors.state == "on"
    assert doors.attributes["Driver Front"] == "Open"
    assert doors.attributes["Driver Rear"] == "Closed"

    assert state_of(hass, "binary_sensor", f"{VIN}_binary_scheduled_charging") == "on"

    power = hass.states.get(er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charger_power"))
    assert power.attributes["charger_volts"] == 230
    assert power.attributes["charger_phases"] == 3
    assert power.attributes["charger_amps_actual"] == 10

    manager._on_vehicle_status({"closures_raw": {"front_driver_door": 0}})
    doors = hass.states.get("binary_sensor.tesla_789abc_doors")
    assert doors.state == "unknown"
    assert doors.attributes["Driver Rear"] == "Unknown"
    manager._on_closures_state({"window_open_driver_front": False})
    windows_id = er.async_get(hass).async_get_entity_id("cover", DOMAIN, f"{VIN}_cover_windows")
    windows = hass.states.get(windows_id)
    assert windows.state == "unknown"
    assert windows.attributes["stale"] is False
    assert windows.attributes["Driver Rear"] == "Unknown"
    manager._on_closures_state({"window_open_driver_front": True})
    assert hass.states.get(windows_id).state == "open"


@pytest.mark.parametrize(
    ("raw", "doors", "trunk"),
    [
        (0, "off", "closed"),
        (1, "on", "open"),
        (2, "on", "open"),
        (5, "on", "open"),
        (6, "off", "closed"),
        (3, "unknown", "unknown"),
        (4, "unknown", "unknown"),
    ],
    ids=["closed", "open", "ajar", "opening", "closing", "unknown", "failed-unlatch"],
)
async def test_closure_states_never_read_unknown_as_closed(hass, sim, monkeypatch, hass_storage, raw, doors, trunk):
    """Only known VCSEC closure tags map to open/closed; others stay unknown."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    doors_raw = {
        key: raw for key in ("front_driver_door", "rear_driver_door", "front_passenger_door", "rear_passenger_door")
    }
    manager._on_vehicle_status({"closures_raw": {**doors_raw, "rear_trunk": raw}})

    assert state_of(hass, "binary_sensor", f"{VIN}_binary_doors") == doors
    assert state_of(hass, "cover", f"{VIN}_cover_trunk") == trunk


async def test_software_update_entity(hass, sim, monkeypatch, hass_storage):
    """The update entity reports availability without inventing firmware versions."""
    sim.set_software_update_state(4)  # Available
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_force_update()
    await settle_until(hass, lambda: bool(manager.software_update_state))
    update_id = er.async_get(hass).async_get_entity_id("update", DOMAIN, f"{VIN}_update_software_update")
    update = hass.states.get(update_id)
    assert update.state == "on"
    assert update.attributes["installed_version"] == "Unknown"
    assert update.attributes["status"] == "Available"

    # No update pending (tag 1) reads as up to date, like the Fleet integration.
    sim.set_software_update_state(1)
    await manager.async_force_update()
    await settle_until(hass, lambda: manager.software_update_state.get("status") == 1)
    assert hass.states.get(update_id).state == "off"
    assert hass.states.get(update_id).attributes["status"] == "Up to date"

    sim.set_software_update_state(0)
    await manager.async_force_update()
    await settle_until(hass, lambda: manager.software_update_state.get("status") == 0)
    assert hass.states.get(update_id).state == "unknown"
    assert hass.states.get(update_id).attributes["status"] == "Unknown"

    for status, field in ((2, "install_perc"), (5, "download_perc"), (6, "download_perc")):
        manager._on_software_update_state({"status": status, "version": "2026.40.1", field: 42.5})
        update = hass.states.get(update_id)
        assert update.state == "on"
        assert update.attributes["in_progress"] is True
        assert update.attributes["update_percentage"] == 42.5
        assert update.attributes["supported_features"] == 4


async def test_entity_cleanup_and_defaults_preserve_existing_power_entity(hass, sim, monkeypatch, hass_storage):
    from homeassistant.helpers.icon import async_get_icons

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    registry = er.async_get(hass)
    power_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charger_power")
    registry.async_update_entity(power_id, name="My charging power")
    registry.async_update_entity_options(power_id, "sensor", {"unit_of_measurement": "kW"})
    retired = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{VIN}_sensor_charger_power_estimated",
        config_entry=entry,
        suggested_object_id="old_power_estimate",
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get(retired.entity_id) is None
    assert registry.async_get(power_id).name == "My charging power"
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charger_power") == power_id
    enabled = [s for s in hass.states.async_all("sensor") if s.attributes.get("device_class") in ("power", "energy")]
    assert sorted(s.attributes["device_class"] for s in enabled) == ["energy", "energy", "power"]
    for key in ("button_pair", "button_regenerate_key"):
        entity_id = registry.async_get_entity_id("button", DOMAIN, f"{VIN}_{key}")
        assert registry.async_get(entity_id).disabled_by == er.RegistryEntryDisabler.INTEGRATION
        assert registry.async_get(entity_id).entity_category == EntityCategory.DIAGNOSTIC
    for key in (
        "evse_max_current",
        "vehicle_max_charge_current",
        "charge_current_request",
        "charger_phases",
        "tpms_front_left",
        "tpms_front_right",
        "tpms_rear_left",
        "tpms_rear_right",
    ):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_{key}")
        assert registry.async_get(entity_id).disabled_by is None
        assert registry.async_get(entity_id).entity_category is None
        assert hass.states.get(entity_id) is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charge_limit_soc") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_software_update") is None
    for key in ("door_driver_front", "window_driver_front"):
        assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{VIN}_binary_{key}") is None
    assert hass.states.get(power_id).attributes["unit_of_measurement"] == "kW"
    for state in hass.states.async_all("sensor"):
        assert state.attributes.get("icon")
    tracker_id = registry.async_get_entity_id("device_tracker", DOMAIN, f"{VIN}_tracker")
    assert hass.states.get(tracker_id).attributes["icon"] == "mdi:car-electric"
    assert hass.states.get(tracker_id).attributes["friendly_name"].endswith(" Location")
    for key in ("iec61851_state", "charge_limit_reason", "charger_voltage", "charger_actual_current"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_{key}")
        assert registry.async_get(entity_id).disabled_by is None
        assert registry.async_get(entity_id).entity_category is None
        assert hass.states.get(entity_id) is not None
    for domain, key, name in (("switch", "polling", "Polling"), ("update", "software_update", "Firmware")):
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{VIN}_{domain}_{key}")
        assert hass.states.get(entity_id).attributes["friendly_name"].endswith(f" {name}")
    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]
    assert icons["button"]["wake"]["default"] == "mdi:sleep-off"
    assert icons["lock"]["doors"]["state"]["unlocked"] == "mdi:car-door-lock-open"


async def test_power_unit_migration_resets_legacy_kw(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    registry = er.async_get(hass)
    power_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charger_power")
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity_options(power_id, "sensor", {"unit_of_measurement": "kW"})
    hass.config_entries.async_update_entry(entry, minor_version=1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 2
    assert hass.states.get(power_id).attributes["unit_of_measurement"] == "W"


async def test_energy_accumulates_observed_sessions_and_survives_reload(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_set_polling(False)
    energy_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charge_energy_added")
    manager._on_charge_state({"charge_energy_added": 7.5})
    assert float(hass.states.get(energy_id).state) == 0
    started = hass.states.get(energy_id).attributes["tracking_since"]
    for value in (8.5, 8.5, 8.48, 8.5, float("nan"), -1, None):
        manager._on_charge_state({"charge_energy_added": value})
    assert float(hass.states.get(energy_id).state) == 1
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    assert float(hass.states.get(energy_id).state) == 1
    assert hass.states.get(energy_id).attributes["tracking_since"] == started
    for value in (9.5, 0, 2.25, 2.25):
        manager._on_charge_state({"charge_energy_added": value})
    assert float(hass.states.get(energy_id).state) == 4.25
    assert hass.states.get(energy_id).attributes["session_energy_kwh"] == 2.25


async def test_energy_meter_revisions_are_not_new_sessions(hass, sim, monkeypatch, hass_storage):
    """Synthetic downward revisions do not represent a new charging session."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_set_polling(False)
    for value in (10.00, 9.99, 9.97, 9.95, 9.85, 9.83, 9.81):
        manager._on_charge_state({"charge_energy_added": value})
    assert manager.energy_total == 0
    for value in (0.05, 0.4, 1.2):
        manager._on_charge_state({"charge_energy_added": value})
    assert manager.energy_total == 1.2


async def test_ac_energy_integrates_power_and_survives_reload(hass, sim, monkeypatch, hass_storage):
    """AC energy integrates power samples; only the start of any gap is trusted."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_set_polling(False)
    monkeypatch.setattr(manager, "disconnect_delay", 10**9)
    clock = SimpleNamespace(value=1_000_000.0)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    manager.ac_energy_total = 0.0
    manager._ac_energy_last_power = None
    manager._ac_energy_last_time = 0.0
    energy_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_sensor_charge_energy")
    charging = {"charger_power_w": 2300, "charger_is_ac": True, "charging_state": "Charging"}
    manager._on_charge_state(charging)
    assert float(hass.states.get(energy_id).state) == 0
    clock.value += 600
    manager._on_charge_state(charging)
    # Both samples report charging, but the gap is longer than the trusted window.
    assert float(hass.states.get(energy_id).state) == pytest.approx(2.3 * 300 / 3600, abs=0.001)
    clock.value += 3600
    manager._on_charge_state(dict(charging, charging_state="Complete"))
    assert float(hass.states.get(energy_id).state) == pytest.approx(2 * 2.3 * 300 / 3600, abs=0.001)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get(energy_id).state) == pytest.approx(2 * 2.3 * 300 / 3600, abs=0.01)


@pytest.mark.parametrize(
    "interruption",
    [
        {"charger_power_w": 80000, "charger_is_ac": False},
        {"charger_power_w": 11184, "charger_is_ac": None},
        {"charger_power_w": None, "charger_power": 11, "charger_is_ac": True},
        {"charger_voltage": 233, "charger_actual_current": 16, "charger_phases": 2, "fast_charger_present": False},
    ],
    ids=["dc", "unknown-type", "missing-power", "legacy-missing-power"],
)
async def test_ac_energy_does_not_bridge_unobserved_intervals(hass, sim, monkeypatch, hass_storage, interruption):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_set_polling(False)
    monkeypatch.setattr(manager, "disconnect_delay", 10**9)
    clock = SimpleNamespace(value=1_000_000.0)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    manager.ac_energy_total = 0
    manager._ac_energy_last_power = None
    state = {"charger_power_w": 11184, "charger_is_ac": True}
    manager._on_charge_state(state)
    clock.value += 60
    manager._on_charge_state(state)
    assert manager.ac_energy_total == pytest.approx(0.1864)
    clock.value += 60
    manager._on_charge_state(interruption)
    assert manager.ac_energy_total == pytest.approx(0.1864)
    clock.value += 60
    manager._on_charge_state(state)
    assert manager.ac_energy_total == pytest.approx(0.1864)
    clock.value += 60
    manager._on_charge_state(state)
    assert manager.ac_energy_total == pytest.approx(0.3728)


@pytest.mark.parametrize("sleeping", [False, True])
@pytest.mark.parametrize("reconnect", [False, True])
async def test_return_home_refreshes_without_waiting_or_waking(
    hass, sim, monkeypatch, hass_storage, sleeping, reconnect
):
    from homeassistant.components import bluetooth

    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    if reconnect:
        await manager._async_disconnect()
    clock = SimpleNamespace(value=time.monotonic() + 1000)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    start = clock.value - 1000
    utcnow = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: utcnow + timedelta(seconds=clock.value - start))
    # A proven absence, not a GATT cycle or a startup advertisement.
    monkeypatch.setattr(bluetooth, "async_last_service_info", lambda *a, **kw: None)
    manager.rssi = None
    manager._state_received_at.clear()
    manager._update_rssi()
    clock.value += 600
    monkeypatch.setattr(
        bluetooth, "async_last_service_info", lambda *a, **kw: SimpleNamespace(rssi=-64, time=clock.value)
    )
    sim.set_battery_level(61)
    sim.set_sleeping(sleeping)
    manager._next_vcsec_poll = time.monotonic() + 3600
    manager._poll_policy.on_poll(manager_module.monotonic_ms())
    manager._connect_blocked_until = time.monotonic() + 3600
    assert not manager.reachable
    manager._update_rssi()
    assert manager.reachable
    await manager._async_handle_polls()
    assert manager._vehicle.pending_command_count == 0
    manager.polling = True
    await manager._async_run_tick()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.state_fresh("vehicle_status")
    assert manager.vehicle_status["asleep"] is sleeping
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.charge_state["battery_level"] == (55 if sleeping else 61)
    if sleeping:
        assert not manager.polling_diagnostics["probe_window"]
    else:
        # Production regression: no activity, idle policy already exhausted,
        # but the bounded arrival window must still refresh beyond 120 seconds.
        for step in range(1, 6):
            clock.value += 30
            sim.set_battery_level(61 + step)
            manager.polling = True
            await manager._async_handle_polls()
            manager.polling = False
            await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
            assert manager.charge_state["battery_level"] == 61 + step
            assert manager.state_available("charge_state")
        clock.value += 121
        manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
        assert not manager.state_fresh("charge_state")
        # A live status keeps the last observation visible between the slower polls.
        assert manager.state_available("charge_state")
        manager._infotainment_poll_decision(manager_module.monotonic_ms())
        assert manager.polling_diagnostics["decision"]["effective_interval_seconds"] == 660
        manager._on_vehicle_status(dict(manager.vehicle_status, asleep=True))
        assert not manager.state_fresh("charge_state")
        assert manager.state_available("charge_state")
    manager._next_vcsec_poll = time.monotonic() + 3600
    monkeypatch.setattr(bluetooth, "async_last_service_info", lambda *a, **kw: None)
    manager._state_received_at.clear()
    manager._update_rssi()
    assert not manager.reachable


@pytest.mark.parametrize("signal", ["awake", "presence", "door", "driving", "control", "charging", "sentry"])
async def test_idle_resumption_requires_live_activity(hass, sim, monkeypatch, hass_storage, signal):
    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    clock = SimpleNamespace(value=time.monotonic() + 1000)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    # Cached/restored values do not count. Only new callbacks can establish activity.
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=True))
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False, user_present=signal in ("presence", "door")))
    if signal == "door":
        manager._on_vehicle_status(
            dict(manager.vehicle_status, closures=dict(manager.vehicle_status["closures"], front_driver_door="open"))
        )
    if signal == "driving":
        manager._on_drive_state({"shift_state": "D"})
    if signal == "charging":
        manager._on_charge_state({"charging_state": "Charging"})
    if signal == "sentry":
        manager._on_closures_state({"sentry_mode_state": 3})
    if signal == "control":
        await manager.async_lock_doors(False)
        await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    manager._infotainment_poll_decision(manager_module.monotonic_ms())
    interval = manager.polling_diagnostics["decision"]["effective_interval_seconds"]
    assert interval == (660 if signal in ("awake", "presence") else 10 if signal in ("charging", "sentry") else 30)
    # Ending activity starts a finite idle window, not a permanent fast cadence.
    manager._on_vehicle_status(dict(manager.vehicle_status, user_present=False))
    manager._on_drive_state({"shift_state": "P"})
    manager._on_charge_state({"charging_state": "Stopped"})
    manager._on_closures_state({"sentry_mode_state": 0})
    clock.value += 661
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
    manager._infotainment_poll_decision(manager_module.monotonic_ms())
    assert manager.polling_diagnostics["decision"]["effective_interval_seconds"] == 660


async def test_reconnects_adverts_and_reload_do_not_renew_refresh_budget(hass, sim, monkeypatch, hass_storage):
    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    observed = manager.state_observed_at["charge_state"]
    for _ in range(3):
        await manager._async_disconnect()
        await manager.async_ensure_connected()
        manager.rssi = None
        manager._state_received_at.pop("vehicle_status", None)
        manager._update_rssi()
        assert not manager._refresh_pending
        assert not manager.polling_diagnostics["probe_window"]
    sim.set_battery_level(91)
    await manager.async_set_polling(True)
    await manager._store.async_flush()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    await settle_until(
        hass, lambda: manager.state_fresh("vehicle_status") and manager._vehicle.pending_command_count == 0
    )
    assert manager.charge_state["battery_level"] == 55
    assert manager.state_observed_at["charge_state"] == observed
    assert not manager.state_fresh("charge_state")
    assert not manager.polling_diagnostics["probe_window"]


async def test_partial_arrival_failure_preserves_age_and_bounds_retries(hass, sim, monkeypatch, hass_storage):
    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.climate_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    clock = SimpleNamespace(value=time.monotonic() + 1000)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
    manager._poll_policy.begin_probe_window(manager_module.monotonic_ms(), 180000)
    climate_observed = manager.state_observed_at["climate_state"]
    original_write = manager._ble_adapter.write
    failed = False

    def fail_climate_once(data):
        nonlocal failed
        if not failed and manager.charge_state.get("battery_level") == 61:
            failed = True
            return False
        return original_write(data)

    monkeypatch.setattr(manager._ble_adapter, "write", fail_climate_once)
    sim.set_battery_level(61)
    sim.set_outside_temp(19)
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert failed
    assert manager.charge_state["battery_level"] == 61
    assert manager.state_observed_at["climate_state"] == climate_observed
    assert not manager.state_fresh("climate_state")
    diagnostics = manager.polling_diagnostics
    assert diagnostics["groups"]["climate_state"]["poll"]["outcome"] == "failed"
    assert diagnostics["groups"]["charge_state"]["poll"]["outcome"] == "success"
    assert diagnostics["groups"]["climate_state"]["observation_age_seconds"] is not None
    for _ in range(5):
        clock.value += 30
        manager.polling = True
        await manager._async_handle_polls()
        manager.polling = False
        await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.climate_state["outside_temp_celsius"] == 19
    assert manager.polling_diagnostics["probe_window"]
    clock.value += 30
    sim.set_battery_level(92)
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.charge_state["battery_level"] == 61
    assert manager.polling_diagnostics["decision"]["effective_interval_seconds"] == 660


@pytest.mark.parametrize("event,sleeping", [("reconnect", False), ("reconnect", True), ("wake", False)])
async def test_probe_requires_fresh_status_and_cancels_lease(hass, sim, monkeypatch, hass_storage, event, sleeping):
    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    clock = SimpleNamespace(value=time.monotonic() + 1000)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    utcnow = dt_util.utcnow() + timedelta(seconds=1000)
    monkeypatch.setattr(dt_util, "utcnow", lambda: utcnow)
    manager._poll_policy.begin_probe_window(manager_module.monotonic_ms(), 180000)
    assert manager.vehicle_status["asleep"] is False
    if event == "reconnect":
        await manager._async_disconnect()
        assert not manager.state_fresh("vehicle_status")
    else:
        manager._on_vehicle_status(dict(manager.vehicle_status, asleep=True))
        manager._next_vcsec_poll = 0
    assert not manager.polling_diagnostics["probe_window"]
    sim.set_sleeping(sleeping)
    sim.set_battery_level(77)
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.vehicle_status["asleep"] is sleeping
    assert manager.polling_diagnostics["probe_window"] is not sleeping
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.charge_state["battery_level"] == (55 if sleeping else 77)
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=True))
    assert not manager.polling_diagnostics["probe_window"]
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
    assert not manager.polling_diagnostics["probe_window"]


async def test_stale_status_cancels_pending_probe_refresh(hass, sim, monkeypatch, hass_storage):
    sim.set_charging_state(tesla_ble.charging_state_tag("Stopped"))
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    clock = SimpleNamespace(value=time.monotonic() + 1000)
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    utcnow = dt_util.utcnow() + timedelta(seconds=1000)
    monkeypatch.setattr(dt_util, "utcnow", lambda: utcnow)
    manager._poll_policy.on_poll(manager_module.monotonic_ms())
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=True))
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
    assert manager.polling_diagnostics["probe_window"]
    clock.value += 121
    manager._next_vcsec_poll = clock.value + 3600
    manager.polling = True
    await manager._async_handle_polls()
    assert not manager.polling_diagnostics["probe_window"]
    sim.set_battery_level(77)
    manager._on_vehicle_status(dict(manager.vehicle_status, asleep=False))
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.charge_state["battery_level"] == 55


async def test_automatic_poll_does_not_wake_car_with_stale_awake_telemetry(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    await manager.async_set_polling(False)
    sim.set_sleeping(True)
    manager._vehicle.vcsec_poll()
    await manager._transport.async_flush()
    await settle_until(
        hass, lambda: manager.vehicle_status.get("asleep") and manager._vehicle.pending_command_count == 0
    )
    manager.vehicle_status = dict(manager.vehicle_status, asleep=False)
    manager._poll_policy.set_active_interval_ms(0)
    manager._poll_policy.set_awake_interval_ms(0)
    manager._next_vcsec_poll = time.monotonic() + 3600
    manager.polling = True
    await manager._async_handle_polls()
    manager.polling = False
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    manager._vehicle.vcsec_poll()
    await manager._transport.async_flush()
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.vehicle_status["asleep"] is True


async def test_charge_completion_time_is_anchored_to_telemetry(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state))
    state = dict(manager.charge_state, minutes_to_full_charge=60)
    manager._on_charge_state(state)
    initial = state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge")
    assert (
        initial
        == (manager.state_observed_at["charge_state"] + timedelta(minutes=60)).replace(microsecond=0).isoformat()
    )
    later = dt_util.utcnow() + timedelta(minutes=10)
    with monkeypatch.context() as patches:
        patches.setattr(dt_util, "utcnow", lambda: later)
        manager._notify()
        assert state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge") == initial
        manager._on_charge_state(state)
        assert (
            state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge")
            == (later + timedelta(minutes=60)).replace(microsecond=0).isoformat()
        )
    manager._on_charge_state(dict(state, minutes_to_full_charge=0))
    assert state_of(hass, "sensor", f"{VIN}_sensor_minutes_to_full_charge") == "unknown"


async def test_optional_controls_detect_capabilities_and_follow_reported_state(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    registry = er.async_get(hass)
    await settle_until(hass, lambda: bool(manager.climate_state) and manager._vehicle.pending_command_count == 0)
    assert registry.async_get_entity_id("cover", DOMAIN, f"{VIN}_cover_sunroof") is None
    assert registry.async_get_entity_id("switch", DOMAIN, f"{VIN}_switch_steering_wheel_heat") is None
    assert not hass.states.async_all("select")
    sim.set_seat_heater(tesla_ble.SeatPosition.FRONT_LEFT, 0)
    sim.set_seat_cooler(tesla_ble.SeatPosition.FRONT_LEFT, 0)
    sim.set_auto_seat_climate(tesla_ble.SeatPosition.FRONT_LEFT, False)
    sim.set_steering_wheel_heat(False)
    sim.set_cabin_overheat_protection(0)
    sim.set_cabin_overheat_protection_temp(1)
    sim.set_sunroof_percent(0)
    await manager.async_force_update()
    await settle_until(
        hass, lambda: "seat_heater_left" in manager.climate_state and manager._vehicle.pending_command_count == 0
    )
    await hass.async_block_till_done()

    heat_id = registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_seat_climate_left")
    roof_id = registry.async_get_entity_id("cover", DOMAIN, f"{VIN}_cover_sunroof")
    assert state_of(hass, "select", f"{VIN}_select_seat_climate_left") == "Off"
    assert registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_seat_climate_right") is None
    assert registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_seat_fan_front_left") is None
    assert registry.async_get_entity_id("switch", DOMAIN, f"{VIN}_switch_auto_seat_climate_left") is None
    assert hass.states.get(heat_id).attributes["options"] == [
        "Off",
        "Low heat",
        "Medium heat",
        "High heat",
        "Low cool",
        "Medium cool",
        "High cool",
        "Auto",
    ]
    assert hass.states.get(heat_id).attributes["icon"] == "mdi:car-seat"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": heat_id, "option": "High heat"}, blocking=True
    )
    await hass.services.async_call("select", "select_option", {"entity_id": heat_id, "option": "Off"}, blocking=True)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    assert manager.climate_state["seat_heater_left"] == 0
    await hass.services.async_call("select", "select_option", {"entity_id": heat_id, "option": "Auto"}, blocking=True)
    await settle_until(hass, lambda: hass.states.get(heat_id).state == "Auto")
    assert manager.climate_state["auto_seat_climate_left"] is True
    await hass.services.async_call(
        "select", "select_option", {"entity_id": heat_id, "option": "High heat"}, blocking=True
    )
    await settle_until(hass, lambda: hass.states.get(heat_id).state == "High heat")
    assert manager.climate_state["auto_seat_climate_left"] is False
    assert hass.states.get(heat_id).attributes["icon"] == "mdi:car-seat-heater"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": heat_id, "option": "Medium cool"}, blocking=True
    )
    await settle_until(hass, lambda: hass.states.get(heat_id).state == "Medium cool")
    assert manager.climate_state["seat_heater_left"] == 0
    assert hass.states.get(heat_id).attributes["icon"] == "mdi:car-seat-cooler"
    await hass.services.async_call("select", "select_option", {"entity_id": heat_id, "option": "Off"}, blocking=True)
    await settle_until(hass, lambda: hass.states.get(heat_id).state == "Off")
    assert manager.climate_state["seat_fan_front_left"] == 0
    cop_id = registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_cabin_overheat_protection")
    assert hass.states.get(cop_id).attributes["options"] == ["Off", "On"]
    assert hass.states.get(cop_id).attributes["stale"] is False
    await hass.services.async_call("select", "select_option", {"entity_id": cop_id, "option": "On"}, blocking=True)
    await settle_until(hass, lambda: hass.states.get(cop_id).state == "On")
    temp_id = registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_cop_activation_temperature")
    await hass.services.async_call("select", "select_option", {"entity_id": temp_id, "option": "High"}, blocking=True)
    await settle_until(hass, lambda: hass.states.get(temp_id).state == "High")
    await hass.services.async_call("cover", "set_cover_position", {"entity_id": roof_id, "position": 42}, blocking=True)
    await settle_until(hass, lambda: hass.states.get(roof_id).attributes.get("current_position") == 42)
    await manager.async_set_polling(False)
    remembered = set(manager.capabilities)
    manager._on_climate_state({"inside_temp_celsius": 22})
    assert registry.async_get(heat_id) is not None
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert remembered <= entry.runtime_data.capabilities
    assert registry.async_get_entity_id("select", DOMAIN, f"{VIN}_select_seat_climate_left") == heat_id
    assert hass.states.get(heat_id).state == "unavailable"


def test_software_update_release_url():
    """A known update version links to its release announcement."""
    manager = SimpleNamespace(
        vin=VIN,
        device_name="Tesla",
        address=ADDRESS,
        software_update_state={"status": 4, "version": "2026.40.1 abc123"},
    )
    entity = TeslaFirmwareUpdate(manager)
    assert entity.latest_version == "2026.40.1 abc123"
    assert entity.release_url == ("https://www.notateslaapp.com/software-updates/version/2026.40.1/release-notes")
    manager.software_update_state = {}
    assert entity.release_url is None


async def test_software_update_install_and_cancel(hass, sim, monkeypatch, hass_storage):
    """One update entity owns installation and cancellation, with state guards."""
    sim.set_software_update_state(4)  # Available
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_force_update()
    await settle_until(hass, lambda: manager.software_update_state.get("status") == 4)

    registry = er.async_get(hass)
    update_id = registry.async_get_entity_id("update", DOMAIN, f"{VIN}_update_software_update")
    assert update_id
    assert hass.states.get(update_id).attributes["can_cancel"] is False
    with pytest.raises(HomeAssistantError, match="cancellable"):
        await hass.services.async_call(DOMAIN, "cancel_software_update", {"entity_id": update_id}, blocking=True)

    await hass.services.async_call("update", "install", {"entity_id": update_id}, blocking=True)
    await settle_until(hass, lambda: manager.software_update_state.get("status") == 3)
    assert hass.states.get(update_id).attributes["status"] == "Scheduled"
    assert hass.states.get(update_id).attributes["can_cancel"] is True

    await hass.services.async_call(DOMAIN, "cancel_software_update", {"entity_id": update_id}, blocking=True)
    await settle_until(hass, lambda: manager.software_update_state.get("status") == 4)
    assert hass.states.get(update_id).attributes["status"] == "Available"
    manager._state_received_at["software_update_state"] = time.monotonic() - 86400
    with pytest.raises(HomeAssistantError, match="freshly reported"):
        await manager.async_install_software_update()


async def test_polling_switch_pauses_and_persists(hass, sim, monkeypatch, hass_storage):
    """The polling switch pauses polling, keeps values and survives a reload."""
    entry, _client = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)

    switch_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{VIN}_switch_polling")
    assert switch_id
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch_id}, blocking=True)
    assert manager.polling is False
    assert manager._store.load("polling") == b"0"

    await settle(hass, 3)
    assert manager._vehicle.pending_command_count == 0, "paused polling must not enqueue commands"
    assert state_of(hass, "sensor", f"{VIN}_sensor_battery_level") == "55", "paused polling keeps last values"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.polling is False

    switch_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{VIN}_switch_polling")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch_id}, blocking=True)
    assert entry.runtime_data.polling is True
    assert entry.runtime_data._store.load("polling") == b"1"


async def test_periodic_polls_do_not_fill_queue_behind_existing_work(hass, sim, monkeypatch, hass_storage):
    from custom_components.tesla_ble import manager as manager_module

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await manager.async_force_update()
    pending = manager._vehicle.pending_command_count
    assert pending > 0
    monkeypatch.setattr(manager_module, "time", SimpleNamespace(monotonic=lambda: 1_000_000.0))
    manager._next_vcsec_poll = 0
    await manager._async_tick(None)
    assert manager._vehicle.pending_command_count <= pending


@pytest.mark.parametrize("write_fails", [False, True])
async def test_pair_waits_for_durable_key_and_aborts_on_disk_error(hass, sim, monkeypatch, hass_storage, write_fails):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    manager = entry.runtime_data
    entered, release = asyncio.Event(), asyncio.Event()
    original = Store._async_write_data

    async def blocked_write(store, data):
        entered.set()
        await release.wait()
        if write_fails:
            raise WriteError("disk full")
        await original(store, data)

    with monkeypatch.context() as patches:
        patches.setattr(Store, "_async_write_data", blocked_write)
        pair = asyncio.create_task(manager.async_pair())
        await entered.wait()
        assert not manager.connected and not client.frames
        release.set()
        if write_fails:
            with pytest.raises(HomeAssistantError, match="persist"):
                await pair
            assert not manager.connected and not client.frames
        else:
            await pair
            assert manager.connected
            assert "private_key" in hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("retry", [False, True])
async def test_repair_deleted_vehicle_key_preserves_credentials_and_energy(hass, sim, monkeypatch, hass_storage, retry):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: manager.paired and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    key = manager._store.load("private_key").rstrip(b"\n\x00")
    manager.energy_total = 12.5
    manager.ac_energy_total = 1.25
    manager._save_energy()
    manager._save_ac_energy()
    sim.set_paired(False)
    await manager._async_disconnect()
    manager._next_vcsec_poll = 0.0
    manager.polling = True
    await settle_until(hass, lambda: manager._key_rejected)
    manager.polling = False
    assert not manager.paired
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_pairing_required") == "on"
    assert not manager.state_available("charge_state")
    manager._store.save("paired_key", manager._key_id())
    assert await hass.config_entries.async_reload(entry.entry_id)
    manager = entry.runtime_data
    assert manager._key_rejected and not manager.paired
    with pytest.raises(HomeAssistantError, match="Reauthenticate"):
        await manager.async_force_update()
    flows = [
        flow for flow in hass.config_entries.flow.async_progress() if flow["context"].get("entry_id") == entry.entry_id
    ]
    assert len(flows) == 1 and flows[0]["context"]["source"] == "reauth"
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["step_id"] == "reauth_pair"
    if retry:
        while not manager._pairing_pending:
            await asyncio.sleep(0)
        async with manager._work():
            await manager._async_disconnect()
        manager.polling = True
        manager._next_vcsec_poll = 0.0
        await settle_until(hass, lambda: manager._key_rejected)
        manager.polling = False
        result = await hass.config_entries.flow.async_configure(flow_id)
        assert result["step_id"] == "reauth_confirm" and result["errors"] == {"base": "pairing_failed"}
        assert manager._key_rejected and not manager.paired
        result = await hass.config_entries.flow.async_configure(flow_id, {})
        assert result["step_id"] == "reauth_pair"
    await settle_until(hass, lambda: manager.last_command == "Pair: ok")
    await asyncio.sleep(0.2)
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] == "abort" and result["reason"] == "reauth_successful"
    assert manager._store.load("private_key").rstrip(b"\n\x00") == key
    assert await hass.config_entries.async_reload(entry.entry_id)
    manager = entry.runtime_data
    assert manager.paired and not manager._key_rejected
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_pairing_required") == "off"
    assert manager._store.load("private_key").rstrip(b"\n\x00") == key
    assert manager.energy_total == 12.5 and manager.ac_energy_total == 1.25


async def test_reauth_finds_existing_key_without_new_pairing_request(hass, sim, monkeypatch, hass_storage):
    """The car already accepts the key, so no whitelist request or key-card tap is needed."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: manager.paired and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    manager._next_vcsec_poll = 0.0
    sim.set_paired(False)
    await manager._async_disconnect()
    manager.polling = True
    await settle_until(hass, lambda: manager._key_rejected and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    flows = [
        flow for flow in hass.config_entries.flow.async_progress() if flow["context"].get("entry_id") == entry.entry_id
    ]
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "reauth_confirm"

    pair_requests = 0

    async def pair_still_pending() -> None:
        nonlocal pair_requests
        pair_requests += 1
        manager._pairing_pending = True
        raise HomeAssistantError("Pairing is already waiting for key-card approval")

    monkeypatch.setattr(manager, "async_pair", pair_still_pending)
    sim.set_paired(True)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["step_id"] == "reauth_pair"
    manager.polling = True
    manager._next_vcsec_poll = 0.0
    await settle_until(hass, lambda: manager.paired, max_ticks=400)
    await asyncio.sleep(0.2)
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] == "abort" and result["reason"] == "reauth_successful"
    assert pair_requests == 0
    assert manager._store.load("paired_key") == manager._key_id()
    assert state_of(hass, "binary_sensor", f"{VIN}_binary_pairing_required") == "off"


async def test_reauth_pairs_when_car_never_answers_the_probe(hass, sim, monkeypatch, hass_storage):
    """An unreachable car gets a pairing request instead of an endless probe."""
    from custom_components.tesla_ble import ble as ble_module
    from custom_components.tesla_ble import config_flow as config_flow_module

    monkeypatch.setattr(config_flow_module, "PAIRING_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(config_flow_module, "PAIRING_CONFIRMATION_TIMEOUT", 0.5)
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: manager.paired and manager._vehicle.pending_command_count == 0)
    manager.polling = False
    manager._next_vcsec_poll = 0.0
    sim.set_paired(False)
    await manager._async_disconnect()
    manager.polling = True
    await settle_until(hass, lambda: manager._key_rejected and manager._vehicle.pending_command_count == 0)
    manager.polling = False

    async def unreachable(*args, **kwargs):
        raise HomeAssistantError("test: vehicle not reachable")

    monkeypatch.setattr(ble_module, "establish_connection", unreachable)
    await manager._async_disconnect()

    flows = [
        flow for flow in hass.config_entries.flow.async_progress() if flow["context"].get("entry_id") == entry.entry_id
    ]
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "reauth_confirm"

    pair_requests = 0

    async def never_answers() -> None:
        nonlocal pair_requests
        pair_requests += 1
        manager._pairing_pending = True

    monkeypatch.setattr(manager, "async_pair", never_answers)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["step_id"] == "reauth_pair"
    await asyncio.sleep(1)
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "reauth_confirm" and result["errors"] == {"base": "pairing_failed"}
    assert pair_requests == 1


async def test_failed_pair_and_regenerated_key_stay_unpaired_on_reload(hass, sim, monkeypatch, hass_storage):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.tesla_ble.const import ISSUE_PAIRING_REQUIRED

    entry, client = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    manager = entry.runtime_data
    await manager.async_pair()
    await manager._async_disconnect()
    assert manager.last_command.startswith("Pair: failed") and not manager.paired
    key = manager._store.load("private_key")
    assert await hass.config_entries.async_reload(entry.entry_id)
    manager = entry.runtime_data
    assert manager._store.load("private_key") == key and not manager.paired
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{entry.entry_id}")
    await manager.async_regenerate_key()
    assert manager._store.load("private_key") != key and not manager.paired
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert not entry.runtime_data.paired


@pytest.mark.parametrize("reply_lands_late", [False, True], ids=["failure_first", "failure_after_confirmation"])
async def test_timed_out_pair_reply_never_reports_failure_once_the_car_enrolled_the_key(
    hass, sim, monkeypatch, hass_storage, reply_lands_late
):
    """A Pair reply lost in transit must not leave a failure in Last command once the car accepts the key."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.tesla_ble.const import ISSUE_PAIRING_REQUIRED

    timed_out = SimpleNamespace(
        success=False,
        skipped=False,
        error_message="Max retries exceeded for Whitelist Add Key",
        may_have_succeeded=True,
    )
    replies = []

    def pair(vehicle, role, callback):
        if reply_lands_late:
            replies.append(callback)
        else:
            callback(timed_out)

    monkeypatch.setattr(tesla_ble.Vehicle, "pair", pair)
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    manager = entry.runtime_data
    await manager.async_pair()

    sim.set_paired(True)  # the car enrolls the key; the Pair reply is what goes missing
    await settle_until(hass, lambda: manager.paired)
    for callback in replies:
        callback(timed_out)

    assert manager.paired
    assert manager.last_command == "Pair: ok (confirmed by the vehicle)"
    assert not ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{entry.entry_id}")


async def test_regeneration_does_not_acknowledge_a_failed_save(hass, sim, monkeypatch, hass_storage):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data

    async def fail_write(*args):
        raise WriteError("disk full")

    with monkeypatch.context() as patches:
        patches.setattr(Store, "_async_write_data", fail_write)
        with pytest.raises(HomeAssistantError, match="persist"):
            await manager.async_regenerate_key()
    assert manager.last_command == "Regenerate Key: failed (credentials not persisted)"
    assert not manager.paired
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pairing_issues_are_entry_scoped_and_removal_deletes_credentials(hass, sim, monkeypatch, hass_storage):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.tesla_ble.const import ISSUE_PAIRING_REQUIRED

    first, _ = await setup_entry(hass, sim, monkeypatch, hass_storage, with_key=False)
    second = MockConfigEntry(domain=DOMAIN, data={CONF_VIN: VIN2, CONF_ADDRESS: ADDRESS2}, unique_id=VIN2)
    key = TEST_PRIVATE_KEY_PEM.encode() + b"\0"
    hass_storage[f"{DOMAIN}.{second.entry_id}"] = {
        "version": 1,
        "data": {
            "private_key": base64.b64encode(key).decode(),
            "paired_key": base64.b64encode(hashlib.sha256(key).hexdigest().encode()).decode(),
        },
    }
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{first.entry_id}")
    assert registry.async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{second.entry_id}") is None
    assert await hass.config_entries.async_remove(second.entry_id)
    assert f"{DOMAIN}.{second.entry_id}" not in hass_storage
    assert registry.async_get_issue(DOMAIN, f"{ISSUE_PAIRING_REQUIRED}_{first.entry_id}")


async def test_diagnostics_redact_identifiers(hass, sim, monkeypatch, hass_storage):
    from custom_components.tesla_ble.diagnostics import async_get_config_entry_diagnostics

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"]["data"]["vin"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["address"] == "**REDACTED**"
    assert diagnostics["connection"]["address"] == "**REDACTED**"


async def test_signal_jitter_is_sampled_not_recorded_each_tick(hass, sim, monkeypatch, hass_storage):
    from homeassistant.components import bluetooth

    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    advert = SimpleNamespace(rssi=-60, time=time.monotonic())
    monkeypatch.setattr(bluetooth, "async_last_service_info", lambda *a, **kw: advert)
    manager.rssi, manager._rssi_at = None, 0.0
    manager._update_rssi()
    advert.rssi = -62
    manager._update_rssi()
    assert manager.rssi == -60
    manager._rssi_at -= RSSI_SAMPLE_SECONDS
    manager._update_rssi()
    assert manager.rssi == -62
    advert.time -= 3600  # gone: reported at once, not after the sample interval
    manager._update_rssi()
    assert manager.rssi is None


async def test_unchanged_tracker_is_not_rewritten_on_ticks(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    await settle(hass)
    entity_id = er.async_get(hass).async_get_entity_id("device_tracker", DOMAIN, f"{VIN}_tracker")
    before = hass.states.get(entity_id).last_updated
    entry.runtime_data._notify()
    assert hass.states.get(entity_id).last_updated == before
