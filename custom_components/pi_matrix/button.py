"""Reboot and shut down buttons."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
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
    entities: list[ButtonEntity] = [
        RebootButton(entry.runtime_data.coordinator),
        ShutdownButton(entry.runtime_data.coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        entities.append(GalleryResetButton(entry.runtime_data.coordinator))
    async_add_entities(entities)


class RebootButton(PiMatrixEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.reboot())


class ShutdownButton(PiMatrixEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "shutdown")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.shutdown())


class GalleryResetButton(PiMatrixEntity, ButtonEntity):
    """Put every gallery setting back to its default."""

    _lw_device = True

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_gallery_reset")

    @property
    def available(self) -> bool:
        lw = self.coordinator.config_entry.runtime_data.living_window
        return super().available and bool(lw.enabled)

    async def async_press(self) -> None:
        lw = self.coordinator.config_entry.runtime_data.living_window
        await self._send(lw.async_reset_gallery())
