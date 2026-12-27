"""When precondition schedules next have the cabin ready."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util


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


def pin_one_time_schedules(
    schedules: list[dict[str, Any]], previous: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """Give each enabled one-time schedule the single ready-by time it stands for.

    The car can keep listing a one-time schedule as enabled long after it ran, and the
    schedule carries no date. Its time is therefore fixed when it is first seen, instead of
    moving to the same weekday a week later.
    """
    known = {schedule.get("id"): schedule for schedule in previous}
    pinned = []
    for schedule in schedules:
        if schedule.get("one_time") and schedule.get("enabled"):
            old = known.get(schedule.get("id"), {})
            due = old.get("one_time_due")
            if due is None or any(old.get(key) != schedule.get(key) for key in ("days_of_week", "precondition_time")):
                at = next_occurrence(schedule, now)
                due = at.isoformat() if at else None
            schedule = {**schedule, "one_time_due": due}
        pinned.append(schedule)
    return pinned


def next_ready(schedule: dict[str, Any], now: datetime) -> datetime | None:
    """Next time an enabled schedule has the cabin ready; None once a one-time schedule has passed."""
    if not schedule.get("enabled"):
        return None
    if not schedule.get("one_time"):
        return next_occurrence(schedule, now)
    due = dt_util.parse_datetime(schedule.get("one_time_due") or "")
    return due if due is not None and due > now else None
