"""Living Window switches."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import LwEntity, PiMatrixLwEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        [LivingWindowSwitch(coordinator), LwNightModeSwitch(coordinator)]
    )


class LivingWindowSwitch(LwEntity, SwitchEntity):
    """Main feature of the Living Window device: named after the device."""

    _attr_name = None
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "living_window")

    @property
    def is_on(self) -> bool | None:
        return self._lw.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_enabled(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_enabled(False))


class LwNightModeSwitch(PiMatrixLwEntity, SwitchEntity):
    """Night mode on or off; off keeps the panel in day mode (an explicit night force still applies)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_night_mode")

    @property
    def is_on(self) -> bool:
        return bool(self._lw.block("night").get("enabled", True))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_patch_settings({"night": {"enabled": True}}))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_patch_settings({"night": {"enabled": False}}))
