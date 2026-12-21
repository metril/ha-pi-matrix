"""Test helpers."""

from datetime import datetime

from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.common import async_fire_time_changed as _fire

# The integration's monotonic clock under test (see the `mono_clock` fixture): it moves
# at the time HA fires (an absolute target, not summed deltas), so `_mono` gates line up
# with timer time.
CLOCK = [1000.0]
T0: list[datetime] = [dt_util.utcnow()]


def async_fire_time_changed(hass, datetime_: datetime | None = None, fire_all=False):
    if datetime_ is not None:
        CLOCK[0] = max(CLOCK[0], 1000.0 + (datetime_ - T0[0]).total_seconds())
    return _fire(hass, datetime_, fire_all)


__all__ = ["CLOCK", "T0", "MockConfigEntry", "async_fire_time_changed"]


FINGERPRINTS: dict[
    int, str
] = {}  # fake unit port -> its certificate fingerprint (set by fake_pi)
