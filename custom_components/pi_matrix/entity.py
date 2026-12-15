"""Base entity."""

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_PORT, DOMAIN
from .coordinator import PiMatrixCoordinator


class PiMatrixEntity(CoordinatorEntity[PiMatrixCoordinator]):
    """Entity bound to the coordinator; unavailable while the socket is down."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PiMatrixCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unit_id}_{key}"
        self._attr_translation_key = key

    @property
    def device_info(self) -> DeviceInfo:
        c = self.coordinator
        data = c.config_entry.data
        host, port = data.get(CONF_HOST), data.get(CONF_PORT, DEFAULT_PORT)
        return DeviceInfo(
            identifiers={(DOMAIN, c.unit_id)},
            name=c.config_entry.title,
            manufacturer="pi-matrix",
            model="HUB75 controller",
            sw_version=((c.data or {}).get("update") or {}).get("installed"),
            configuration_url=f"http://{host}:{port}/",
        )
