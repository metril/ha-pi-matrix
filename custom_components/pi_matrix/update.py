"""Firmware update entity."""

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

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
        return self._upd.get("latest") or self.installed_version

    @property
    def in_progress(self) -> bool:
        return self._upd.get("state") == "installing"

    @property
    def release_url(self) -> str | None:
        latest = self._upd.get("latest")
        return RELEASE_URL.format(latest) if latest else None

    @property
    def release_summary(self) -> str | None:
        failed = self._upd.get("failed")
        return f"v{failed} rolled back" if failed else None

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
        await self._send(self.coordinator.client.install_update())
