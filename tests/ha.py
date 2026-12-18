"""Test helpers: pytest-homeassistant (HA >= 2026.12), else the custom-component fork (older HA)."""

try:
    from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
except ImportError:  # pragma: no cover - the minimum-HA CI job
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        MockConfigEntry,
        async_fire_time_changed,
    )

__all__ = ["MockConfigEntry", "async_fire_time_changed"]
