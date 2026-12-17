"""The only place that reads the time. Everything else receives a Clock.

Times are local to the business and carry no time zone, as in seed.yaml and scenarios.yaml.
"""

import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def business_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("BUSINESS_TZ") or "America/Chicago")


class Clock:
    """The current time in BUSINESS_TZ, or always the same time when `frozen` is given."""

    def __init__(self, frozen: datetime | None = None):
        if frozen and frozen.tzinfo:
            raise ValueError("frozen must be a local time without a time zone")
        self._frozen = frozen
        self._tz = business_tz()

    def now(self) -> datetime:
        return self._frozen or datetime.now(self._tz).replace(tzinfo=None, microsecond=0)


def business_day(today: date, offset: int) -> date:
    """The seed's day rule: day 0 is today, or the next Monday on a weekend."""
    while today.weekday() > 4:
        today += timedelta(days=1)
    step = 1 if offset > 0 else -1
    for _ in range(abs(offset)):
        today += timedelta(days=step)
        while today.weekday() > 4:
            today += timedelta(days=step)
    return today
