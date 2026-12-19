"""Test helpers: pytest-homeassistant (HA >= 2026.12), else the custom-component fork (older HA)."""

from datetime import datetime

from homeassistant.util import dt as dt_util

try:
    from pytest_homeassistant.common import MockConfigEntry
    from pytest_homeassistant.common import async_fire_time_changed as _fire
except ImportError:  # pragma: no cover - the minimum-HA CI job
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        MockConfigEntry,
    )
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        async_fire_time_changed as _fire,
    )

# The integration's monotonic clock under test (see the `mono_clock` fixture): it moves
# with every fired time jump, so rate limits behave as they would in real time.
CLOCK = [1000.0]


def async_fire_time_changed(hass, datetime_: datetime | None = None, fire_all=False):
    if datetime_ is not None:
        CLOCK[0] += max(0.0, (datetime_ - dt_util.utcnow()).total_seconds())
    return _fire(hass, datetime_, fire_all)


__all__ = ["CLOCK", "MockConfigEntry", "async_fire_time_changed"]
