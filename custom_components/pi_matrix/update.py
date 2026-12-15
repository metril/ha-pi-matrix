"""Firmware update entity."""

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import AuthError, Conflict, PiMatrixError
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1
RELEASE_URL = "https://github.com/metril/pi-matrix/releases/tag/v{}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([FirmwareUpdate(entry.runtime_data.coordinator)])


class FirmwareUpdate(PiMatrixEntity, UpdateEntity):
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "firmware")

    @property
    def _upd(self) -> dict[str, Any]:
        return self.coordinator.data.get("update") or {}

    @property
    def available(self) -> bool:
        return super().available and self._upd.get("state") != "unsupported"

    @property
    def installed_version(self) -> str | None:
        return self._upd.get("installed")

    @property
    def latest_version(self) -> str | None:
        latest = self._upd.get("latest")
        if not latest or latest == self._upd.get("failed"):
            return self.installed_version  # a rolled-back version is not offered
        return latest

    @property
    def in_progress(self) -> bool:
        return self._upd.get("state") == "installing"

    @property
    def release_url(self) -> str | None:
        latest = self.latest_version
        return RELEASE_URL.format(latest) if latest else None

    @property
    def release_summary(self) -> str | None:
        parts = []
        if failed := self._upd.get("failed"):
            parts.append(f"v{failed} rolled back")
        if error := self._upd.get("error"):
            parts.append(f"Last install failed: {error}")
        return "; ".join(parts) or None

    @callback
    def _handle_coordinator_update(self) -> None:
        # The device's sw_version is only set at registration; keep it current.
        version = self.installed_version
        if version and self.registry_entry and self.registry_entry.device_id:
            registry = dr.async_get(self.hass)
            device = registry.async_get(self.registry_entry.device_id)
            if device and device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)
        super()._handle_coordinator_update()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        try:
            await self.coordinator.client.install_update()
        except AuthError as err:
            self.coordinator.request_reauth()
            raise HomeAssistantError("pi-matrix rejected the token") from err
        except Conflict as err:
            body = err.body if isinstance(err.body, dict) else {}
            msg = body.get("error") or "update refused"
            raise HomeAssistantError(f"pi-matrix: {msg}") from err
        except PiMatrixError as err:
            raise HomeAssistantError(f"pi-matrix request failed: {err}") from err
