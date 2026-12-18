"""Config switches."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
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
    entities: list[SwitchEntity] = [
        AutoUpdateSwitch(coordinator),
        PowerLimiterSwitch(coordinator),
        PanelReinitSwitch(coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        entities += [
            LivingWindowSwitch(coordinator),
            LwAdaptiveFloorSwitch(coordinator),
            LwPtpSwitch(coordinator),
            LwNightModeSwitch(coordinator),
            *(LwClockSwitch(coordinator, f, d) for f, d in CLOCK_SWITCHES),
        ]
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
        settings = await self._fresh("power_settings")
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
        settings = await self._fresh("power_settings")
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
    _lw_device = True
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


class LwAdaptiveFloorSwitch(PiMatrixEntity, SwitchEntity):
    """Drive the Living Window floor from the illuminance sensor instead of the clock."""

    _lw_device = True

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:brightness-auto"

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_adaptive_floor")

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    @property
    def is_on(self) -> bool | None:
        return bool(self._lw.floor.get("adaptive", False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_floor(adaptive=True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_floor(adaptive=False))


class LwPtpSwitch(PiMatrixEntity, SwitchEntity):
    """Precision time (PTP) from a grandmaster on the wired network; NTP stays as the fallback."""

    _lw_device = True

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_ptp")

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    @property
    def is_on(self) -> bool | None:
        return bool(self._lw.ptp.get("enabled", False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_ptp(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_set_ptp(False))


# field, default
CLOCK_SWITCHES = [("h12", True), ("lead0", False), ("seconds", False)]


class LwClockSwitch(PiMatrixLwEntity, SwitchEntity):
    """One clock format option (off by default on new installs)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: PiMatrixCoordinator, field: str, default: bool
    ) -> None:
        super().__init__(coordinator, f"lw_clock_{field}")
        self._field = field
        self._default = default

    @property
    def is_on(self) -> bool:
        return bool(self._lw.block("clock").get(self._field, self._default))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_block("clock", **{self._field: True}))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_block("clock", **{self._field: False}))


class LwNightModeSwitch(PiMatrixLwEntity, SwitchEntity):
    """Night mode on or off; off keeps the panel in day mode (an explicit night force still applies)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:weather-night"

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_night_mode")

    @property
    def is_on(self) -> bool:
        return bool(self._lw.block("night").get("enabled", True))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_block("night", enabled=True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(self._lw.async_update_block("night", enabled=False))
