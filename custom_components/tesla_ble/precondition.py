"""Precondition schedules (Tesla app → Schedule): next-run sensor and set/remove actions."""

from __future__ import annotations

from datetime import datetime, timedelta
from datetime import time as dt_time
from typing import Any

import voluptuous as vol
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.util import dt as dt_util

from .entity import TeslaBLEEntity
from .manager import TeslaBLEManager

STATE_KEY = "precondition_schedule_state"

# The car's weekday mask: Sunday = bit 0 … Saturday = bit 6.
DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")

SET_SCHEMA = {
    vol.Required("time"): cv.time,
    vol.Optional("days", default=list(DAYS)): vol.All(cv.ensure_list, [vol.In(DAYS)], vol.Length(min=1)),
    vol.Optional("one_time", default=False): cv.boolean,
    vol.Optional("enabled", default=True): cv.boolean,
    vol.Optional("schedule_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    vol.Inclusive("latitude", "location"): cv.latitude,
    vol.Inclusive("longitude", "location"): cv.longitude,
}
REMOVE_SCHEMA = {vol.Required("schedule_id"): vol.All(vol.Coerce(int), vol.Range(min=1))}


def days_to_mask(days: list[str]) -> int:
    return sum(1 << DAYS.index(day) for day in set(days))


def mask_to_days(mask: int) -> list[str]:
    return [day for bit, day in enumerate(DAYS) if mask & (1 << bit)]


def next_occurrence(schedule: dict[str, Any], now: datetime) -> datetime | None:
    """Next local ready-by time of a schedule, from its weekday mask and minutes after midnight."""
    minutes = schedule.get("precondition_time")
    mask = schedule.get("days_of_week") or 0
    if minutes is None or not 0 <= minutes < 24 * 60 or not mask & 0x7F:
        return None
    today = dt_util.as_local(now).date()
    for offset in range(8):
        day = today + timedelta(days=offset)
        # date.weekday() starts at Monday = 0; the car's mask starts at Sunday.
        if not mask & (1 << ((day.weekday() + 1) % 7)):
            continue
        at = dt_util.start_of_local_day(day).replace(hour=minutes // 60, minute=minutes % 60)
        if at > now:
            return at
    return None


def describe(schedule: dict[str, Any]) -> dict[str, Any]:
    minutes = schedule.get("precondition_time") or 0
    return {
        "schedule_id": schedule.get("id"),
        "name": schedule.get("name") or None,
        "time": f"{minutes // 60:02d}:{minutes % 60:02d}",
        "days": mask_to_days(schedule.get("days_of_week") or 0),
        "one_time": schedule.get("one_time"),
        "enabled": schedule.get("enabled"),
        "latitude": schedule.get("latitude"),
        "longitude": schedule.get("longitude"),
    }


def async_setup_precondition(manager: TeslaBLEManager) -> list[SensorEntity]:
    """Register the schedule actions on the sensor platform and return the sensor."""
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "set_precondition_schedule",
        SET_SCHEMA,
        "async_set_schedule",
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        "remove_precondition_schedule",
        REMOVE_SCHEMA,
        "async_remove_schedule",
        supports_response=SupportsResponse.OPTIONAL,
    )
    return [TeslaNextPreconditionSensor(manager)]


class TeslaNextPreconditionSensor(TeslaBLEEntity, SensorEntity):
    """When the car next has the cabin ready, with every schedule as attributes."""

    _attr_translation_key = "next_precondition"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:car-clock"
    # Schedules carry coordinates; keep them out of the recorder.
    _unrecorded_attributes = frozenset({"schedules"})

    def __init__(self, manager: TeslaBLEManager) -> None:
        super().__init__(manager, "sensor_next_precondition", STATE_KEY)

    @property
    def _schedules(self) -> list[dict[str, Any]]:
        return list(self.manager.precondition_schedule_state.get("schedules") or [])

    @property
    def native_value(self) -> datetime | None:
        now = dt_util.now()
        times = [
            at
            for schedule in self._schedules
            if schedule.get("enabled") and (at := next_occurrence(schedule, now)) is not None
        ]
        return min(times, default=None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "schedules": [describe(schedule) for schedule in self._schedules],
            "stale": not self.manager.state_fresh(STATE_KEY),
        }

    def _response(self, schedule_id: int, *, present: bool) -> ServiceResponse:
        schedules = self._schedules
        return {
            "schedule_id": schedule_id,
            "confirmed": any(s.get("id") == schedule_id for s in schedules) == present,
            "schedules": [describe(schedule) for schedule in schedules],
        }

    async def async_set_schedule(
        self,
        time: dt_time,
        days: list[str],
        one_time: bool,
        enabled: bool,
        schedule_id: int | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> ServiceResponse:
        if schedule_id is None:
            # The Tesla app uses creation time in epoch seconds as the id.
            schedule_id = int(dt_util.utcnow().timestamp())
        if latitude is None or longitude is None:
            latitude, longitude = self.hass.config.latitude, self.hass.config.longitude
        await self.manager.async_set_precondition_schedule(
            schedule_id=schedule_id,
            days_of_week=days_to_mask(days),
            precondition_time=time.hour * 60 + time.minute,
            latitude=latitude,
            longitude=longitude,
            one_time=one_time,
            enabled=enabled,
        )
        return self._response(schedule_id, present=True)

    async def async_remove_schedule(self, schedule_id: int) -> ServiceResponse:
        await self.manager.async_remove_precondition_schedule(schedule_id)
        return self._response(schedule_id, present=False)
