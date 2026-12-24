"""Media player entity: the car's audio, as reported over Bluetooth.

The car has a single play/pause toggle, so play and pause read the playback
status from the car to decide whether to send it. There is no command to choose a
source; the current one is shown read-only.
"""

from __future__ import annotations

import asyncio

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import TeslaBLEConfigEntry
from .entity import TeslaBLEEntity
from .manager import MEDIA_STATE, MEDIA_VOLUME_COMMAND_MAX, TeslaBLEManager

# CarServer.MediaPlaybackStatus
PLAYING = 1
PLAYBACK_STATES = {
    0: MediaPlayerState.IDLE,  # Stopped
    1: MediaPlayerState.PLAYING,
    2: MediaPlayerState.PAUSED,
}

# CarServer.MediaSourceType, named after the enum; 0 (None) and unknown values
# show no source.
SOURCES = {
    1: "AM",
    2: "FM",
    3: "XM",
    5: "Slacker",
    6: "Local files",
    7: "iPod",
    8: "Bluetooth",
    9: "AUX in",
    10: "DAB",
    11: "Rdio",
    12: "Spotify",
    13: "US radio",
    14: "EU radio",
    16: "Media file",
    17: "TuneIn",
    18: "Stingray",
    19: "SiriusXM",
    20: "Tidal",
    21: "QQ Music",
    22: "QQ Music 2",
    23: "Ximalaya",
    24: "Online radio",
    25: "Online radio 2",
    26: "NetEase Music",
    28: "Browser",
    29: "Theater",
    30: "Game",
    31: "Tutorial",
    32: "Toybox",
    33: "Recents and favorites",
    34: "Home apps",
    35: "Search",
}

CONTROL_FEATURES = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TeslaBLEConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    manager: TeslaBLEManager = entry.runtime_data
    async_add_entities([TeslaMediaPlayer(manager)])


class TeslaMediaPlayer(TeslaBLEEntity, MediaPlayerEntity):
    """Read-only keys see what is playing; Vehicle controls keys can also control it."""

    _attr_translation_key = "media"
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_media_content_type = MediaType.MUSIC

    def __init__(self, manager: TeslaBLEManager) -> None:
        super().__init__(manager, "media_player", MEDIA_STATE)
        self._playback_lock = asyncio.Lock()
        self._attr_supported_features = CONTROL_FEATURES if manager.can_control_vehicle else MediaPlayerEntityFeature(0)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Disabled entities are never added, so they never cost a media read.
        self.async_on_remove(self.manager.async_enable_media_reads())

    @property
    def _volume_max(self) -> float:
        reported = self.manager.media_state.get("audio_volume_max")
        return reported if isinstance(reported, (int, float)) and reported > 0 else MEDIA_VOLUME_COMMAND_MAX

    @property
    def state(self) -> MediaPlayerState | None:
        if self.manager.vehicle_status.get("asleep") is True:
            return MediaPlayerState.OFF
        return PLAYBACK_STATES.get(self.manager.media_state.get("media_playback_status"))

    @property
    def volume_level(self) -> float | None:
        volume = self.manager.media_state.get("audio_volume")
        if not isinstance(volume, (int, float)):
            return None
        return min(max(volume / self._volume_max, 0.0), 1.0)

    @property
    def source(self) -> str | None:
        return SOURCES.get(self.manager.media_state.get("now_playing_source"))

    @property
    def media_title(self) -> str | None:
        return self.manager.media_state.get("now_playing_title") or None

    @property
    def media_artist(self) -> str | None:
        return self.manager.media_state.get("now_playing_artist") or None

    async def _async_playback_status(self) -> int | None:
        """Read the playback status now; someone in the car may just have changed it."""
        await self.manager.async_read_media_state()
        return self.manager.media_state.get("media_playback_status")

    async def async_media_play(self) -> None:
        # The lock makes a second press read after the first one's toggle.
        async with self._playback_lock:
            # A sleeping car is not playing; the toggle wakes it and starts audio.
            if self.manager.vehicle_status.get("asleep") is True or await self._async_playback_status() != PLAYING:
                await self.manager.async_media_toggle_playback()

    async def async_media_pause(self) -> None:
        async with self._playback_lock:
            # Toggling anything but known playback could start the audio instead.
            if self.manager.vehicle_status.get("asleep") is not True and await self._async_playback_status() == PLAYING:
                await self.manager.async_media_toggle_playback()

    async def async_media_next_track(self) -> None:
        await self.manager.async_media_next_track()

    async def async_media_previous_track(self) -> None:
        await self.manager.async_media_previous_track()

    async def async_volume_up(self) -> None:
        await self.manager.async_media_volume_up()

    async def async_volume_down(self) -> None:
        await self.manager.async_media_volume_down()

    async def async_set_volume_level(self, volume: float) -> None:
        # The car may report a maximum just above what the command accepts.
        level = min(volume * self._volume_max, MEDIA_VOLUME_COMMAND_MAX)
        await self.manager.async_set_media_volume(round(level, 2))
