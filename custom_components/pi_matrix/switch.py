"""Config switches."""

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
    coordinator = entry.runtime_data.coordinator
    entities: list[SwitchEntity] = [
        AutoUpdateSwitch(coordinator),
        PowerLimiterSwitch(coordinator),
        PanelReinitSwitch(coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        entities.append(LivingWindowSwitch(coordinator))
    async_add_entities(entities)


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


class PowerLimiterSwitch(PiMatrixEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "power_limiter")

    @property
    def is_on(self) -> bool | None:
        return (self.coordinator.data.get("power_settings") or {}).get(
            "limiter_enabled", True
        )

    async def _set(self, on: bool) -> None:
        settings = dict(self.coordinator.data.get("power_settings") or {})
        settings["limiter_enabled"] = on
        await self._put_settings(
            "power_settings",
            self.coordinator.client.put_power(settings),  # type: ignore[arg-type]
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class PanelReinitSwitch(PiMatrixEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:refresh-auto"

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "panel_reinit")

    @property
    def is_on(self) -> bool | None:
        return (self.coordinator.data.get("power_settings") or {}).get(
            "panel_reinit", True
        )

    async def _set(self, on: bool) -> None:
        settings = dict(self.coordinator.data.get("power_settings") or {})
        settings["panel_reinit"] = on
        await self._put_settings(
            "power_settings",
            self.coordinator.client.put_power(settings),  # type: ignore[arg-type]
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class LivingWindowSwitch(PiMatrixEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:window-open-variant"

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "living_window")

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    @property
    def is_on(self) -> bool | None:
        return self._lw.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_enabled(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_enabled(False))
