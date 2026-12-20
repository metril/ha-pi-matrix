"""Pause length and Living Window night brightness."""

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, PiMatrixLwEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[NumberEntity] = [PauseLengthNumber(coordinator)]
    if entry.runtime_data.living_window is not None:
        entities.append(LwNightBrightnessNumber(coordinator))
    async_add_entities(entities)


class LwNightBrightnessNumber(PiMatrixLwEntity, NumberEntity):
    """How dim scenes get during the night window."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_night_brightness")

    @property
    def native_value(self) -> float | None:
        return self._lw.block("night").get("brightness_pct", 15)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(
            self._lw.async_patch_settings({"night": {"brightness_pct": int(value)}})
        )


class PauseLengthNumber(PiMatrixEntity, RestoreNumber):
    """Length of the next Pause press; 0 means no limit. Lives in Home Assistant only."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 1440
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX
    _data_keys = frozenset()

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "pause_length")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.coordinator.pause_minutes = int(last.native_value)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.pause_minutes

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.pause_minutes = int(value)
        self.async_write_ha_state()
