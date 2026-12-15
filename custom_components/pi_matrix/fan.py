"""Fans: manual speed in 10 % steps, or the Pi's temperature curve."""

import math
from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api_models import FanReading
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1
AUTO = "auto"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    c = entry.runtime_data.coordinator
    async_add_entities(PiMatrixFan(c, n) for n in (1, 2))


class PiMatrixFan(PiMatrixEntity, FanEntity):
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )
    _attr_speed_count = 10

    def __init__(self, coordinator: PiMatrixCoordinator, n: int) -> None:
        super().__init__(coordinator, f"fan_{n}")
        self._n = n
        self._attr_preset_modes = [AUTO]

    @property
    def _reading(self) -> FanReading | None:
        fans = (self.coordinator.data.get("fans") or {}).get("fans") or []
        return fans[self._n - 1] if len(fans) >= self._n else None

    @property
    def available(self) -> bool:
        return super().available and self._reading is not None

    @property
    def is_on(self) -> bool | None:
        r = self._reading
        if r is None:
            return None
        return r["mode"]["mode"] == AUTO or r["percent"] > 0

    @property
    def percentage(self) -> int | None:
        r = self._reading
        return None if r is None else r["percent"]

    @property
    def preset_mode(self) -> str | None:
        r = self._reading
        return AUTO if r and r["mode"]["mode"] == AUTO else None

    async def _put(self, mode: dict[str, Any], keep_curve: bool = False) -> None:
        client = self.coordinator.client
        body: dict[str, Any] = {"mode": mode}
        if keep_curve:
            cur = await self._send(client.get_fan(self._n))
            if cur and cur.get("curve") is not None:
                body["curve"] = cur["curve"]
        await self._send(client.put_fan(self._n, body))  # type: ignore[arg-type]

    async def async_set_percentage(self, percentage: int) -> None:
        p = min(100, math.ceil(percentage / 10) * 10)
        await self._put({"mode": "manual", "percent": p}, keep_curve=True)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._put({"mode": AUTO}, keep_curve=True)

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        if percentage is not None:
            await self.async_set_percentage(percentage)
        else:
            await self.async_set_preset_mode(AUTO)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._put({"mode": "manual", "percent": 0}, keep_curve=True)
