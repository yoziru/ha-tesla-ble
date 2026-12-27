"""Media player: media state reads, playback and volume commands.

The simulated car answers media state reads with an empty state and does not
implement media actions, so readings are injected through the manager's
callback and commands are checked at the library call they make.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_manager import VIN, settle, settle_until, setup_entry

from custom_components.tesla_ble.const import DOMAIN
from custom_components.tesla_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_ble.manager import MEDIA_STATE, monotonic_ms

PLAYING = {
    "audio_volume": 5.0,
    "audio_volume_increment": 0.333,
    "audio_volume_max": 10.333,
    "now_playing_source": 12,
    "media_playback_status": 1,
    "now_playing_title": "Song",
    "now_playing_artist": "Artist",
}


def media_entity_id(hass) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("media_player", DOMAIN, f"{VIN}_media_player")
    assert entity_id
    return entity_id


class RecordingVehicle:
    """Stands in for the library Vehicle while a command's action runs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, args[:-1]))  # the last argument is the result callback

        return call


def answer_media_reads(manager, monkeypatch, playback) -> None:
    """Answer direct media reads with the status playback() gives when each one is sent."""

    async def read():
        status = playback()
        await asyncio.sleep(0)  # like the real read, let other calls run before the answer
        manager._on_media_state({**PLAYING, "media_playback_status": status})

    monkeypatch.setattr(manager, "async_read_media_state", read)


def record_commands(manager, monkeypatch) -> RecordingVehicle:
    vehicle = RecordingVehicle()

    async def command(name, action, **kwargs):
        assert kwargs.get("refresh_media") is True, name
        real, manager._vehicle = manager._vehicle, vehicle
        try:
            action(lambda result: None)
        finally:
            manager._vehicle = real

    monkeypatch.setattr(manager, "async_command", command)
    return vehicle


async def test_media_is_read_with_infotainment_polls(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    entity_id = media_entity_id(hass)
    assert manager._poll_attempts[MEDIA_STATE]["outcome"] == "success"

    manager._on_media_state(dict(PLAYING))
    state = hass.states.get(entity_id)
    assert state.state == "playing"
    assert state.attributes["volume_level"] == pytest.approx(5.0 / 10.333)
    assert state.attributes["source"] == "Spotify"
    assert state.attributes["media_title"] == "Song"
    assert state.attributes["media_artist"] == "Artist"
    assert state.attributes["stale"] is False
    assert state.attributes["supported_features"] == (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
    )

    manager._on_media_state({"media_playback_status": 2, "now_playing_source": 99, "audio_volume": 12.0})
    state = hass.states.get(entity_id)
    assert state.state == "paused"
    assert "source" not in state.attributes  # unknown source
    assert state.attributes["volume_level"] == 1.0  # clamped; no maximum reported

    manager._on_media_state({"media_playback_status": 0})
    assert hass.states.get(entity_id).state == "idle"

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["state"]["media_state"] == {"media_playback_status": 0}
    manager._on_media_state(dict(PLAYING))
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["state"]["media_state"]["now_playing_title"] == "**REDACTED**"
    assert diagnostics["state"]["media_state"]["now_playing_artist"] == "**REDACTED**"
    assert diagnostics["polling"]["groups"][MEDIA_STATE]["available"] is True


async def test_media_is_not_read_while_entity_is_disabled(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    registry = er.async_get(hass)
    registry.async_update_entity(media_entity_id(hass), disabled_by=er.RegistryEntryDisabler.USER)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data

    await settle_until(hass, lambda: bool(manager.charge_state) and manager._vehicle.pending_command_count == 0)
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": registry.async_get_entity_id("button", DOMAIN, f"{VIN}_button_force_update")},
        blocking=True,
    )
    await settle(hass, 10)
    assert MEDIA_STATE not in manager._poll_attempts
    assert MEDIA_STATE not in manager.state_observed_at


async def test_sleeping_car_is_off(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    manager._on_media_state(dict(PLAYING))

    sim.set_sleeping(True)
    manager._vehicle.vcsec_poll()
    await manager._transport.async_flush()
    await settle_until(hass, lambda: manager.vehicle_status.get("asleep") is True)
    assert hass.states.get(media_entity_id(hass)).state == "off"


@pytest.mark.parametrize(
    ("service", "data", "playback", "expected"),
    [
        ("media_play", {}, 2, [("media_toggle_playback", ())]),
        ("media_play", {}, 0, [("media_toggle_playback", ())]),
        ("media_play", {}, 1, []),
        ("media_pause", {}, 1, [("media_toggle_playback", ())]),
        ("media_pause", {}, 2, []),
        ("media_pause", {}, 0, []),
        ("media_play", {}, "asleep", [("media_toggle_playback", ())]),
        ("media_pause", {}, "asleep", []),
        ("media_next_track", {}, 1, [("media_next_track", ())]),
        ("media_previous_track", {}, 1, [("media_previous_track", ())]),
        ("volume_up", {}, 1, [("media_volume_up", ())]),
        ("volume_down", {}, 1, [("media_volume_down", ())]),
        ("volume_set", {"volume_level": 0.5}, 1, [("set_media_volume", (5.17,))]),
        # The car reports a maximum above what the absolute command accepts.
        ("volume_set", {"volume_level": 1.0}, 1, [("set_media_volume", (10.0,))]),
    ],
)
async def test_media_commands(hass, sim, monkeypatch, hass_storage, service, data, playback, expected):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    if playback == "asleep":
        manager.vehicle_status = {**manager.vehicle_status, "asleep": True}
        playback = 1
    manager._on_media_state({**PLAYING, "media_playback_status": playback})
    answer_media_reads(manager, monkeypatch, lambda: playback)
    vehicle = record_commands(manager, monkeypatch)

    await hass.services.async_call("media_player", service, {"entity_id": media_entity_id(hass), **data}, blocking=True)
    assert vehicle.calls == expected


@pytest.mark.parametrize("polling", [True, False])
@pytest.mark.parametrize("success", [True, False], ids=["success", "outcome_unknown"])
async def test_media_command_reads_state_back(hass, sim, monkeypatch, hass_storage, polling, success):
    """Also after a failure that may have reached the car."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    await manager.async_set_polling(polling)
    manager._on_media_state(dict(PLAYING))
    manager._poll_policy.on_poll(monotonic_ms())  # no infotainment poll (which also reads media) for a while

    result = SimpleNamespace(
        success=success, skipped=False, error_message="" if success else "Timed out", may_have_succeeded=not success
    )
    manager._make_result_callback("Lock")(result)
    await settle(hass, 4)
    assert manager.media_state == PLAYING  # an ordinary command does not read media
    assert manager.state_fresh(MEDIA_STATE)

    # Read back even while polling is paused; until then the old reading is not current.
    manager._make_result_callback("Media Play/Pause", refresh_media=True)(result)
    assert not manager.state_fresh(MEDIA_STATE)
    await settle_until(hass, lambda: manager.media_state == {})  # the simulated car reports no media
    assert manager.state_fresh(MEDIA_STATE)


async def test_pause_reads_the_car_even_if_the_last_reading_is_fresh(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    await settle_until(hass, lambda: manager._vehicle.pending_command_count == 0)
    manager._on_media_state(dict(PLAYING))
    assert manager.state_fresh(MEDIA_STATE)
    vehicle = record_commands(manager, monkeypatch)

    # The last reading says playing; the car (simulated) now reports nothing playing.
    await hass.services.async_call("media_player", "media_pause", {"entity_id": media_entity_id(hass)}, blocking=True)
    assert vehicle.calls == []
    assert manager.media_state == {}
    assert manager.state_fresh(MEDIA_STATE)


async def test_pressing_pause_twice_does_not_restart_the_audio(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    vehicle = record_commands(manager, monkeypatch)
    answer_media_reads(manager, monkeypatch, lambda: 2 if vehicle.calls else 1)  # the first toggle pauses it

    pause = ("media_player", "media_pause", {"entity_id": media_entity_id(hass)})
    await asyncio.gather(*(hass.services.async_call(*pause, blocking=True) for _ in range(2)))
    assert vehicle.calls == [("media_toggle_playback", ())]


async def test_media_command_refused_while_nobody_is_inside(hass, sim, monkeypatch, hass_storage):
    """Seen on a 2020 Model 3: media commands fail with user_not_present in an empty car."""
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    manager._on_media_state(dict(PLAYING))
    result = SimpleNamespace(
        success=False,
        skipped=False,
        error_message="Infotainment action failed: user_not_present",
        may_have_succeeded=False,
    )
    manager._make_result_callback("Set Volume", refresh_media=True)(result)
    assert manager.last_command == "Set Volume: failed (The car accepts this only while someone is inside)"
    assert manager.state_fresh(MEDIA_STATE)  # nothing changed, so the reading still holds


async def test_media_reading_is_not_restored_after_restart(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    manager = entry.runtime_data
    await settle_until(hass, lambda: bool(manager.charge_state) and MEDIA_STATE in manager.state_observed_at)
    manager._on_media_state(dict(PLAYING))
    saved = json.loads(manager._store.load("telemetry"))
    assert "charge_state" in saved
    assert MEDIA_STATE not in saved


async def test_absolute_volume_is_range_checked(hass, sim, monkeypatch, hass_storage):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage)
    with pytest.raises(HomeAssistantError, match="between 0 and 10"):
        await entry.runtime_data.async_set_media_volume(10.5)


@pytest.mark.parametrize("role", ["CHARGING_MANAGER", "VEHICLE_MONITOR"])
async def test_restricted_keys_see_media_without_controls(hass, sim, monkeypatch, hass_storage, role):
    entry, _ = await setup_entry(hass, sim, monkeypatch, hass_storage, role=role)
    manager = entry.runtime_data
    await settle_until(hass, lambda: MEDIA_STATE in manager.state_observed_at)
    manager._on_media_state(dict(PLAYING))

    state = hass.states.get(media_entity_id(hass))
    assert state.state == "playing"
    assert state.attributes["supported_features"] == 0
    with pytest.raises(HomeAssistantError, match="not allowed"):
        await manager.async_media_toggle_playback()
