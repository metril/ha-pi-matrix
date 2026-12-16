"""Reboot and shut down buttons."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(
        [
            RebootButton(entry.runtime_data.coordinator),
            ShutdownButton(entry.runtime_data.coordinator),
        ]
    )


class RebootButton(PiMatrixEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.reboot())


class ShutdownButton(PiMatrixEntity, ButtonEntity):
    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "shutdown")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.shutdown())
