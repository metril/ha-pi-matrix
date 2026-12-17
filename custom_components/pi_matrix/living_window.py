"""Living Window: settings access and the HA -> unit state forwarder."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter

from .api import PiMatrixError
from .const import CONF_LW_LIGHTS, CONF_LW_MEDIA_PLAYERS, CONF_LW_WEATHER, LW_MIN_API
from .coordinator import PiMatrixCoordinator

_LOGGER = logging.getLogger(__name__)

DEBOUNCE_S = 1.0
FULL_EVERY = timedelta(minutes=15)
FORECAST_EVERY = timedelta(minutes=30)
HOURLY_MAX = 8
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN, None, "")
_COMPASS = {
    name: i * 22.5
    for i, name in enumerate(
        [
            "N",
            "NNE",
            "NE",
            "ENE",
            "E",
            "ESE",
            "SE",
            "SSE",
            "S",
            "SSW",
            "SW",
            "WSW",
            "W",
            "WNW",
            "NW",
            "NNW",
        ]
    )
}


def supported(coordinator: PiMatrixCoordinator) -> bool:
    return int(coordinator.capabilities.get("api_version") or 0) >= LW_MIN_API


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except TypeError, ValueError:
        return None


def _conv(conv: Any, v: Any, unit: str | None, to: str) -> float | None:
    n = _num(v)
    if n is None:
        return None
    if unit and unit != to:
        try:
            n = conv.convert(n, unit, to)
        except HomeAssistantError, ValueError:
            return None
    return round(n, 1)


def _bearing(v: Any) -> float | None:
    if isinstance(v, str):
        return _COMPASS.get(v.upper())
    return _num(v)


def _units(attrs: Any, default_temp: str) -> tuple[str, str]:
    return (
        attrs.get("temperature_unit") or default_temp,
        attrs.get("wind_speed_unit") or UnitOfSpeed.KILOMETERS_PER_HOUR,
    )


def _cond(v: Any) -> str | None:
    return None if v in _BAD else str(v)[:64]


def hourly_item(f: dict[str, Any], t_unit: str, w_unit: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "condition": _cond(f.get("condition")),
        "temp_c": _conv(
            TemperatureConverter,
            f.get("temperature"),
            t_unit,
            UnitOfTemperature.CELSIUS,
        ),
        "wind_mph": _conv(
            SpeedConverter, f.get("wind_speed"), w_unit, UnitOfSpeed.MILES_PER_HOUR
        ),
        "precip_prob": _num(f.get("precipitation_probability")),
    }
    if isinstance(f.get("datetime"), str):
        item["t"] = f["datetime"]
    return item


def _local_date(f: dict[str, Any]):
    dt = dt_util.parse_datetime(f["datetime"]) if f.get("datetime") else None
    return dt_util.as_local(dt).date() if dt else None


def weather_block(
    state: State | None,
    hourly: list[dict[str, Any]],
    daily: list[dict[str, Any]],
    default_temp: str,
    now: datetime,
) -> dict[str, Any] | None:
    """Normalize a weather entity (+ cached forecasts) to the unit's block."""
    if state is None or state.state in _BAD:
        return None
    a = state.attributes
    t_unit, w_unit = _units(a, default_temp)
    to_c = lambda v: _conv(TemperatureConverter, v, t_unit, UnitOfTemperature.CELSIUS)
    block: dict[str, Any] = {
        "condition": _cond(state.state),
        "temp_c": to_c(a.get("temperature")),
        "wind_mph": _conv(
            SpeedConverter, a.get("wind_speed"), w_unit, UnitOfSpeed.MILES_PER_HOUR
        ),
        "wind_bearing": _bearing(a.get("wind_bearing")),
    }
    today = dt_util.as_local(now).date()
    by_day = {d: f for f in daily if (d := _local_date(f)) is not None}
    if (t := by_day.get(today)) is not None:
        block["today"] = {
            "hi_c": to_c(t.get("temperature")),
            "lo_c": to_c(t.get("templow")),
        }
    if (tm := by_day.get(today + timedelta(days=1))) is not None:
        block["tomorrow"] = {
            "condition": _cond(tm.get("condition")),
            "hi_c": to_c(tm.get("temperature")),
        }
    cutoff = now - timedelta(hours=1)
    items = []
    for f in hourly:
        dt = dt_util.parse_datetime(f["datetime"]) if f.get("datetime") else None
        if dt is None or dt < cutoff:
            continue
        items.append(hourly_item(f, t_unit, w_unit))
        if len(items) >= HOURLY_MAX:
            break
    if items:
        block["hourly"] = items
    return block


def lights_value(state: State | None) -> bool | None:
    if state is None:
        return None
    return {STATE_ON: True, STATE_OFF: False}.get(state.state)


class LivingWindow:
    """LwSettings cache plus the forwarder (only when entities are configured)."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: PiMatrixCoordinator,
        options: dict[str, Any],
    ) -> None:
        self.hass = hass
        self._c = coordinator
        self.weather_id: str | None = options.get(CONF_LW_WEATHER) or None
        self.lights_id: str | None = options.get(CONF_LW_LIGHTS) or None
        self.settings: dict[str, Any] = {}
        self._boot_id: str | None = None
        self._lock = asyncio.Lock()
        self._unsubs: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task] = set()
        self._timer: Callable[[], None] | None = None
        self._dirty: set[str] = set()
        self._hourly: list[dict[str, Any]] = []
        self._daily: list[dict[str, Any]] = []
        self._last_condition: str | None = None

    @property
    def _client(self):
        return self._c.client

    @property
    def enabled(self) -> bool | None:
        return self.settings.get("enabled") if self.settings else None

    @property
    def forwarding(self) -> bool:
        return True  # at least the site and units are always forwarded

    @property
    def media_players(self) -> list[str]:
        """Ordered media players; the first one playing wins.

        TODO(M5): forward the winning player's state; only stored for now.
        """
        entry = self._c.config_entry
        return list(entry.options.get(CONF_LW_MEDIA_PLAYERS) or [])

    @property
    def temp_unit(self) -> str:
        """HA's unit system, pushed to the device so `auto` can follow it."""
        return (
            "f"
            if self.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
            else "c"
        )

    def _spawn(self, coro) -> None:
        task = self.hass.async_create_background_task(coro, "pi_matrix living window")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def async_start(self) -> None:
        self._unsubs.append(self._c.async_add_full_listener(self._on_full))
        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._on_core_config)
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._tick_full, FULL_EVERY)
        )
        ids = [i for i in (self.weather_id, self.lights_id) if i]
        if ids:
            self._unsubs.append(
                async_track_state_change_event(self.hass, ids, self._on_state_change)
            )
            if self.weather_id:
                self._unsubs.append(
                    async_track_time_interval(
                        self.hass, self._tick_forecast, FORECAST_EVERY
                    )
                )
        self._on_full()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._timer:
            self._timer()
            self._timer = None
        self._dirty.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # settings ---------------------------------------------------------------

    async def async_refresh_settings(self) -> dict[str, Any]:
        self.settings = dict(await self._client.lw_settings())
        self._c.async_update_listeners()
        return self.settings

    async def async_update_settings(self, **changes: Any) -> None:
        """Read-modify-write the full LwSettings."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            cur.update(changes)
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    async def async_set_enabled(self, on: bool) -> None:
        changes: dict[str, Any] = {"enabled": on}
        if on:
            changes.update(self._site_want())
        await self.async_update_settings(**changes)
        if on:
            self._spawn(self._push_full())

    def time_settings(self) -> dict[str, Any]:
        t = self.settings.get("time") or {}
        return {
            "primary": list(t.get("primary") or []),
            "backup": list(t.get("backup") or []),
            "dhcp_backups": bool(t.get("dhcp_backups", True)),
        }

    async def async_set_time(
        self, primary: list[str], backup: list[str], dhcp_backups: bool
    ) -> None:
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            t = dict(cur.get("time") or {})
            t.update(primary=primary, backup=backup, dhcp_backups=dhcp_backups)
            cur["time"] = t
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]

    def _site_want(self) -> dict[str, Any]:
        cfg = self.hass.config
        want: dict[str, Any] = {}
        if cfg.latitude or cfg.longitude:
            want["site"] = {"lat": cfg.latitude, "lon": cfg.longitude}
        return want

    async def _sync_site_unit(self) -> None:
        """Seed the site from hass.config (only while enabled)."""
        if not self.settings.get("enabled"):
            return
        want = self._site_want()
        if any(self.settings.get(k) != v for k, v in want.items()):
            await self.async_update_settings(**want)

    # forwarding -------------------------------------------------------------

    @callback
    def _on_full(self) -> None:
        self._spawn(self._full_sync())

    async def _full_sync(self) -> None:
        boot = (self._c.data or {}).get("boot_id")
        changed = boot != self._boot_id
        self._boot_id = boot
        try:
            await self.async_refresh_settings()
            if changed:
                await self._sync_site_unit()
        except PiMatrixError as err:
            _LOGGER.debug("Living Window settings sync failed: %s", err)
        if changed and self.forwarding:
            await self._push_full(refresh_forecast=True)

    @callback
    def _tick_full(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._push_full())

    @callback
    def _tick_forecast(self, _now: datetime) -> None:
        self._spawn(self._refresh_forecast(mark=True))

    async def _fetch_forecast(self, kind: str) -> list[dict[str, Any]]:
        try:
            res = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": self.weather_id, "type": kind},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("No %s forecast from %s: %s", kind, self.weather_id, err)
            return []
        entry = (res or {}).get(self.weather_id) or {}
        return list(entry.get("forecast") or [])

    async def _refresh_forecast(self, mark: bool) -> None:
        if not self.weather_id:
            return
        self._hourly = await self._fetch_forecast("hourly")
        self._daily = await self._fetch_forecast("daily")
        if mark:
            self._mark("weather")

    def snapshot(self) -> dict[str, Any]:
        cfg = self.hass.config
        snap: dict[str, Any] = {"units": {"temp": self.temp_unit}}
        if cfg.latitude or cfg.longitude:
            snap["site"] = {"lat": cfg.latitude, "lon": cfg.longitude}
        for block in ("weather", "lights_on"):
            if self._has(block):
                snap[block] = self._block(block)
        return snap

    def _has(self, block: str) -> bool:
        if block == "units":
            return True
        return bool(self.weather_id if block == "weather" else self.lights_id)

    def _block(self, block: str) -> Any:
        if block == "units":
            return {"temp": self.temp_unit}
        if block == "weather":
            return weather_block(
                self.hass.states.get(self.weather_id or ""),
                self._hourly,
                self._daily,
                self.hass.config.units.temperature_unit,
                dt_util.utcnow(),
            )
        return lights_value(self.hass.states.get(self.lights_id or ""))

    async def _push_full(self, refresh_forecast: bool = True) -> None:
        if refresh_forecast:
            await self._refresh_forecast(mark=False)
        try:
            await self._client.put_lw_state(self.snapshot())  # type: ignore[arg-type]
        except PiMatrixError as err:
            _LOGGER.debug("Living Window full push failed: %s", err)

    @callback
    def _on_core_config(self, _event: Event) -> None:
        if self.enabled is False:
            return
        self._mark("units")

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        if eid == self.lights_id:
            old = lights_value(event.data["old_state"])
            if old != lights_value(event.data["new_state"]):
                self._mark("lights_on")
        if eid == self.weather_id:
            self._mark("weather")
            new = event.data["new_state"]
            cond = new.state if new else None
            if cond != self._last_condition:
                self._last_condition = cond
                self._spawn(self._refresh_forecast(mark=True))

    def _mark(self, block: str) -> None:
        self._dirty.add(block)
        if self._timer is None:
            self._timer = async_call_later(self.hass, DEBOUNCE_S, self._flush)

    async def _flush(self, _now: datetime) -> None:
        self._timer = None
        blocks, self._dirty = self._dirty, set()
        patch = {b: self._block(b) for b in sorted(blocks) if self._has(b)}
        if not patch:
            return
        try:
            await self._client.patch_lw_state(patch)  # type: ignore[arg-type]
        except PiMatrixError as err:
            _LOGGER.debug("Living Window update failed: %s", err)
