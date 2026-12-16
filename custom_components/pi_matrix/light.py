"""Panel and strip lights."""

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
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
    c = entry.runtime_data.coordinator
    async_add_entities([PanelLight(c), StripLight(c)])


class PanelLight(PiMatrixEntity, LightEntity):
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "panel")
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data["panel"].get("on")

    @property
    def brightness(self) -> int | None:
        p = self.coordinator.data["panel"].get("brightness")
        return None if p is None else round(p * 255 / 100)

    async def async_turn_on(self, **kwargs: Any) -> None:
        body = dict(self.coordinator.data["panel"])
        body["on"] = True
        body.pop("brightness_cap", None)
        if ATTR_BRIGHTNESS in kwargs:
            body["brightness"] = max(1, round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
        await self._put_settings("panel", self.coordinator.client.put_panel(body))  # type: ignore[arg-type]

    async def async_turn_off(self, **kwargs: Any) -> None:
        body = dict(self.coordinator.data["panel"])
        body["on"] = False
        body.pop("brightness_cap", None)
        await self._put_settings("panel", self.coordinator.client.put_panel(body))  # type: ignore[arg-type]


class StripLight(PiMatrixEntity, LightEntity):
    _attr_color_mode = ColorMode.RGB
    _attr_supported_features = LightEntityFeature.EFFECT

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "strip")
        self._attr_supported_color_modes = {ColorMode.RGB}
        self._attr_effect_list = list(coordinator.capabilities["strip_effects"])

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data["strip"].get("on")

    @property
    def brightness(self) -> int | None:
        return self.coordinator.data["strip"].get("brightness")

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        c = self.coordinator.data["strip"].get("color")
        return None if c is None else (c["r"], c["g"], c["b"])

    @property
    def effect(self) -> str | None:
        return self.coordinator.data["strip"].get("effect")

    async def async_turn_on(self, **kwargs: Any) -> None:
        body = dict(self.coordinator.data["strip"])
        body["on"] = True
        body.pop("brightness_cap", None)
        if ATTR_BRIGHTNESS in kwargs:
            body["brightness"] = kwargs[ATTR_BRIGHTNESS]
        if ATTR_RGB_COLOR in kwargs:
            r, g, b = kwargs[ATTR_RGB_COLOR]
            body["color"] = {"r": r, "g": g, "b": b}
        if ATTR_EFFECT in kwargs:
            body["effect"] = kwargs[ATTR_EFFECT]
        await self._put_settings("strip", self.coordinator.client.put_strip(body))  # type: ignore[arg-type]

    async def async_turn_off(self, **kwargs: Any) -> None:
        body = dict(self.coordinator.data["strip"])
        body["on"] = False
        await self._put_settings("strip", self.coordinator.client.put_strip(body))  # type: ignore[arg-type]
