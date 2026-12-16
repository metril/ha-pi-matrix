"""Panel brightness cap."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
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
    async_add_entities([BrightnessCapNumber(entry.runtime_data.coordinator)])


class BrightnessCapNumber(PiMatrixEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "brightness_cap")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data["panel"].get("brightness_cap")

    async def async_set_native_value(self, value: float) -> None:
        body = {**self.coordinator.data["panel"], "brightness_cap": int(value)}
        await self._put_settings("panel", self.coordinator.client.put_panel(body))  # type: ignore[arg-type]
