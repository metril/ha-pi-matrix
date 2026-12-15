"""Auto-update switch."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    async_add_entities([AutoUpdateSwitch(entry.runtime_data.coordinator)])


class AutoUpdateSwitch(PiMatrixEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "auto_update")

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data["update"].get("auto")

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self.coordinator.client.put_update(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self.coordinator.client.put_update(False))
