"""Diagnostics: what the unit reports and what the integration holds, secrets removed."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import PiMatrixConfigEntry

TO_REDACT = {
    "token",
    "host",
    "unit_id",
    "hostname",
    "boot_id",
    "site",
    "lat",
    "lon",
    "mosaic",
    "api_key",
    "allowed_hosts",
    "gm_identity",
    "base_url",
    "primary",
    "backup",
    "text",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PiMatrixConfigEntry
) -> dict[str, Any]:
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return {
            "entry": async_redact_data(dict(entry.data), TO_REDACT),
            "options": sorted(entry.options),
            "loaded": False,
        }
    lw = runtime.living_window
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        # Option values are entity ids and labels from the user's installation: keys only.
        "options": sorted(entry.options),
        "capabilities": async_redact_data(
            dict(runtime.coordinator.capabilities), TO_REDACT
        ),
        "settings_patch": runtime.coordinator.settings_patch,
        "connected": runtime.coordinator.connected,
        "data": async_redact_data(runtime.coordinator.data or {}, TO_REDACT),
        "living_window": async_redact_data(lw.settings, TO_REDACT) if lw else None,
    }
