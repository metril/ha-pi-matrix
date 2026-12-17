"""Panel brightness cap."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import LIGHT_LUX, PERCENTAGE, EntityCategory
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
    coordinator = entry.runtime_data.coordinator
    entities: list[NumberEntity] = [BrightnessCapNumber(coordinator)]
    if entry.runtime_data.living_window is not None:
        entities += [
            LwLuxNumber(coordinator, "lux_low", 5.0),
            LwLuxNumber(coordinator, "lux_high", 400.0),
        ]
    async_add_entities(entities)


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
        body = {**await self._fresh("panel"), "brightness_cap": int(value)}
        await self._put_settings("panel", self.coordinator.client.put_panel(body))  # type: ignore[arg-type]


class LwLuxNumber(PiMatrixEntity, NumberEntity):
    """Lux at which the adaptive Living Window floor reaches its night or day value."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0.1
    _attr_native_max_value = 100000
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PiMatrixCoordinator, field: str, default: float):
        super().__init__(coordinator, f"lw_{field}")
        self._field = field
        self._default = default

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    @property
    def native_value(self) -> float | None:
        return self._lw.floor.get(self._field, self._default)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(self._lw.async_update_floor(**{self._field: value}))
