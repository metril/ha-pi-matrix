"""Living Window: settings access and the HA -> unit state forwarder."""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast

from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    STATE_ON,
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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .api import PiMatrixClient, PiMatrixError, merge_patch
from .api_models import LwCatalog
from .const import (
    CONF_LW_LABELS,
    CONF_LW_LIGHTS,
    CONF_LW_MEDIA_PLAYERS,
    CONF_LW_PRINTER_STATE,
    CONF_LW_PRINTER_THUMB,
    CONF_LW_RIDE_ACTIVE,
    CONF_LW_UPS,
    CONF_LW_WEATHER,
    LW_MIN_API,
)
from .coordinator import PiMatrixCoordinator
from .lw_blocks import (
    BAD,
    BLOCK_ROLES,
    MAX_LIST,
    PRINTER_STATES,
    UPS_SIBLINGS,
    air_block,
    art_key,
    calendar_block,
    dryer_block,
    energy_block,
    house_block,
    lights_value,
    lux_block,
    media_block,
    num,
    pick_player,
    printer_block,
    ride_block,
    role_map,
    vacuum_block,
    washer_block,
    weather_block,
)
from .services import fetch_image

_LOGGER = logging.getLogger(__name__)
_mono = time.monotonic


def supported(coordinator: PiMatrixCoordinator) -> bool:
    return int(coordinator.capabilities.get("api_version") or 0) >= LW_MIN_API


DEBOUNCE_S = 1.0
FULL_EVERY = timedelta(minutes=15)
KEEPALIVE_EVERY = timedelta(seconds=60)
KEEPALIVE_BLOCKS = ("energy", "house", "ambient")
# The unit drops the ride block after 10 s, so it is refreshed every 4 s while a ride is on.
RIDE_KEEPALIVE_EVERY = timedelta(seconds=4)
# A ride block sent by a state change (not a keepalive) this recently already refreshed the
# unit's timeout. Keepalive sends never count: they would make the next tick skip (8 s gaps).
RIDE_FRESH_S = 4.0
# The FTP estimate is read back every 15th keepalive (a minute) during a ride, and 2 s after it ends.
RIDE_EST_EVERY = 15
RIDE_END_READ_S = 2.0
# Blocks whose changes are forwarded at most this often (seconds).
MIN_GAP_S = {
    "ambient": 30.0,
    "energy": 5.0,
    "printer": 5.0,
    "air": 10.0,
    "vacuum": 5.0,
    "washer": 5.0,
}
# An older unit sends no settings event, so settings edited on the unit are re-read at most
# this often (only used when the unit lacks the `settings_patch` capability).
SETTINGS_REFRESH_S = 45.0
CALENDAR_EVERY = timedelta(minutes=5)
CALENDAR_WINDOW = timedelta(hours=24)
ART_MAX = 4 << 20
ART_RETRY_S = 30.0
SEEK_S = 5.0

_SIMPLE: dict[str, Callable[..., Any]] = {
    "washer": washer_block,
    "dryer": dryer_block,
    "air": air_block,
    "vacuum": vacuum_block,
    "ride": ride_block,
    "ambient": lux_block,
}


@dataclass
class _Slot:
    """One image slot on the unit (`now_playing` art, the `printer` thumbnail)."""

    name: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    key: tuple[str, str] | None = None
    rev: int | None = None
    fail: tuple[tuple[str, str], float] | None = None

    def reset(self) -> None:
        self.key = self.rev = self.fail = None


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
        self.options = options
        self._roles = role_map(options)
        self._labels: dict[str, str] = dict(options.get(CONF_LW_LABELS) or {})
        self._ups_sib: dict[str, dict[str, str]] = {}
        self._by_entity: dict[str, list[str]] = {}
        self.settings: dict[str, Any] = {}
        self.pause_minutes = 30  # length of the next "pause events" press
        self._cal_events: list[dict[str, Any]] = []
        self._boot_id: str | None = None
        self._lock = asyncio.Lock()  # settings reads and writes
        self._send_lock = (
            asyncio.Lock()
        )  # one state write to the unit at a time, in order
        self._last_sent: dict[str, Any] = {}
        self._settings_at = -SETTINGS_REFRESH_S
        self._unsubs: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task] = set()
        self._timer: Callable[[], None] | None = None
        self._dirty: set[str] = set()
        self._hourly: list[dict[str, Any]] = []
        self._daily: list[dict[str, Any]] = []
        self._last_condition: str | None = None
        self._gap_last: dict[str, float] = {}
        self._gap_timers: dict[str, Callable[[], None]] = {}
        self._art = _Slot("now_playing")
        self._thumb = _Slot("printer")
        self._ride_ticks = 0
        self._ride_tick: Callable[[], None] | None = None
        self._ride_sent_active: bool | None = None
        self._ride_sent_at: float | None = None
        self._catalog: LwCatalog | None = None
        self._catalog_boot: str | None = None
        self._catalog_lock = asyncio.Lock()
        self._ride_read: Callable[[], None] | None = None
        # The unit's estimated FTP (W) of the current or last ride.
        self.est_ftp_w: int | None = None
        self._media_sig: tuple | None = None
        self._media_pos: tuple[float, datetime] | None = None
        self._custom: dict[str, Callable[[], Any]] = {
            "units": lambda: {"temp": self.temp_unit},
            "weather": self._weather,
            "energy": self._energy,
            "house": self._house,
            "calendar": lambda: calendar_block(self._cal_events),
            "printer": self._printer,
            "media": self._media,
            "lights_on": lambda: lights_value(
                self.hass.states.get(self.lights_id or "")
            ),
        }

    @property
    def push(self) -> bool:
        """The unit pushes `lw_settings` and `lw_ride` events (capability `settings_patch`).

        Without it, settings edited on the unit are polled and the FTP estimate is read back.
        """
        return self._c.settings_patch

    def _find_ups_siblings(self) -> dict[str, dict[str, str]]:
        """Charge/load/runtime sensors on the same device as each UPS entity."""
        reg = er.async_get(self.hass)
        out: dict[str, dict[str, str]] = {}
        for eid in self.options.get(CONF_LW_UPS) or []:
            ent = reg.async_get(eid) if eid else None
            if ent is None or not ent.device_id:
                continue
            found: dict[str, str] = {}
            for cand in er.async_entries_for_device(reg, ent.device_id):
                if cand.entity_id == eid or cand.domain != "sensor":
                    continue
                oid = cand.entity_id.split(".", 1)[1]
                oname = re.sub(r"\W+", "_", (cand.original_name or "").lower()).strip(
                    "_"
                )
                dclass = cand.device_class or cand.original_device_class
                if not dclass:
                    st = self.hass.states.get(cand.entity_id)
                    dclass = st.attributes.get("device_class") if st else None
                for kind, keys in UPS_SIBLINGS.items():
                    if kind in found:
                        continue
                    if (
                        kind == "charge"
                        and dclass == "battery"
                        or any(
                            cand.translation_key == k
                            or oname == k
                            or oid == k
                            or oid.endswith("_" + k)
                            for k in keys
                        )
                    ):
                        found[kind] = cand.entity_id
            if found:
                out[eid] = found
        return out

    def _ups_states(self) -> dict[str, dict[str, State | None]]:
        return {
            e: {k: self.hass.states.get(sid) for k, sid in sib.items()}
            for e, sib in self._ups_sib.items()
        }

    def _st(self, key: str) -> State | None:
        eid = self.options.get(key)
        return self.hass.states.get(eid) if eid else None

    def _sts(self, key: str) -> list[tuple[str, State | None]]:
        ids = [e for e in (self.options.get(key) or []) if e][:MAX_LIST]
        return [(e, self.hass.states.get(e)) for e in ids]

    @property
    def _client(self) -> PiMatrixClient:
        return self._c.client

    @property
    def enabled(self) -> bool | None:
        return self.settings.get("enabled") if self.settings else None

    @property
    def media_players(self) -> list[str]:
        """Ordered media players; the first one playing wins."""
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

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = self.hass.async_create_background_task(coro, "pi_matrix living window")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def async_start(self) -> None:
        self._unsubs.append(self._c.async_add_full_listener(self._on_full))
        self._unsubs.append(
            self._c.async_add_listener(
                self._on_coordinator,
                frozenset({"lw_settings", "lw_ride"}) if self.push else None,
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._on_core_config)
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._tick_full, FULL_EVERY)
        )
        if any(self._roles[b] for b in KEEPALIVE_BLOCKS):
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_keepalive, KEEPALIVE_EVERY
                )
            )
        self._ups_sib = self._find_ups_siblings()
        self._roles["energy"].extend(
            sid for sib in self._ups_sib.values() for sid in sib.values()
        )
        for block, ids in self._roles.items():
            for eid in ids:
                self._by_entity.setdefault(eid, []).append(block)
        ids = [
            i for i in (self.weather_id, self.lights_id, *sorted(self._by_entity)) if i
        ]
        if self._roles["calendar"]:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_calendar, CALENDAR_EVERY
                )
            )
        if ids:
            self._unsubs.append(
                async_track_state_change_event(self.hass, ids, self._on_state_change)
            )
        self._ride_sync()
        # Entities read the settings right away; only forwarding waits for HA to start.
        if self.push and "lw_settings" in (self._c.data or {}):
            self._ingest()
            _LOGGER.debug("Living Window settings seeded (enabled=%s)", self.enabled)
        else:
            self._spawn(self._background_refresh())
        # Source entities and the weather and calendar services may not exist yet at boot.
        self._unsubs.append(async_at_started(self.hass, self._started))

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self._on_full()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for cancel in (self._timer, self._ride_tick, self._ride_read):
            if cancel is not None:
                cancel()
        self._timer = self._ride_tick = self._ride_read = None
        for cancel in self._gap_timers.values():
            cancel()
        self._gap_timers.clear()
        self._dirty.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # settings ---------------------------------------------------------------

    @callback
    def _on_coordinator(self) -> None:
        """Pick up settings changed on the unit: from its events, else a throttled poll."""
        if self.push:
            self._ingest()
        elif (
            not self._lock.locked()
            and _mono() - self._settings_at >= SETTINGS_REFRESH_S
        ):
            self._settings_at = _mono()
            self._spawn(self._background_refresh())

    def _set_settings(self, new: dict[str, Any]) -> None:
        """Store the settings. Turned on from elsewhere (False to True): the unit dropped its
        images and forgot the blocks, so re-upload and send everything again."""
        turned_on = self.enabled is False and new.get("enabled") is True
        self.settings = new
        if turned_on:
            self._art.reset()
            self._thumb.reset()
            self._last_sent.clear()
            self._spawn(self._push_full())

    def _ingest(self) -> None:
        """Take the settings and the FTP estimate from the coordinator's pushed data."""
        data = self._c.data or {}
        changed = est_changed = False
        new = data.get("lw_settings")
        if isinstance(new, dict) and new != self.settings:
            self._set_settings(dict(new))
            changed = True
        ride = data.get("lw_ride")
        if isinstance(ride, dict) and ride.get("est_ftp_w") != self.est_ftp_w:
            self.est_ftp_w = ride.get("est_ftp_w")
            est_changed = True
        if changed:
            self._c.async_notify("lw")
        if est_changed:
            self._c.async_notify("lw_est_ftp")

    async def async_catalog(self) -> LwCatalog:
        """The unit's catalog, fetched once per boot."""
        boot = (self._c.data or {}).get("boot_id")
        async with self._catalog_lock:
            if self._catalog is None or self._catalog_boot != boot:
                self._catalog = await self._client.lw_catalog()
                self._catalog_boot = boot
            return self._catalog

    async def _background_refresh(self) -> None:
        try:
            async with self._lock:
                await self._refresh_locked()
        except PiMatrixError as err:
            _LOGGER.debug("Living Window settings refresh failed: %s", err)

    async def async_refresh_settings(self) -> dict[str, Any]:
        async with self._lock:
            return await self._refresh_locked()

    async def _refresh_locked(self) -> dict[str, Any]:
        new = dict(await self._client.lw_settings())
        self._settings_at = _mono()
        if new != self.settings:
            self._set_settings(new)
            self._c.async_notify("lw")
        return self.settings

    async def async_patch_settings(
        self, patch: dict[str, Any], *, require_enabled: bool = False
    ) -> bool:
        """Change some fields of the LwSettings (nested dicts merge, null deletes).

        A unit with `settings_patch` takes just the patch. An older one replaces everything
        on PUT, so the current settings are read, patched and written back under the lock.
        False when `require_enabled` and Living Window is off (nothing is sent).
        """
        async with self._lock:
            if self._c.settings_patch:
                if require_enabled and not self.settings.get("enabled"):
                    return False
                reply = await self._client.put_lw_settings(patch)
            else:
                cur = dict(await self._client.lw_settings())
                if require_enabled and not cur.get("enabled"):
                    return False
                body = merge_patch(cur, patch)
                if isinstance(body.get("mosaic"), dict):
                    body["mosaic"].pop("has_api_key", None)
                reply = await self._client.put_lw_settings(body)
            self._set_settings(dict(reply))
        self._c.async_notify("lw")
        return True

    async def async_reset_gallery(self) -> None:
        """Put every gallery setting back to its default."""
        async with self._lock:
            self._set_settings(dict(await self._client.reset_lw_gallery()))
        self._c.async_notify("lw")

    def block(self, name: str) -> dict[str, Any]:
        return self.settings.get(name) or {}

    @property
    def gallery(self) -> dict[str, Any]:
        return self.block("gallery")

    @property
    def floor(self) -> dict[str, Any]:
        return self.block("floor")

    async def async_set_enabled(self, on: bool) -> None:
        # The unit drops its images when disabled; upload again after enabling.
        self._art.reset()
        self._thumb.reset()
        was = self.enabled
        changes: dict[str, Any] = {"enabled": on}
        if on:
            changes.update(self._site_want())
        await self.async_patch_settings(changes)
        if on and was is not False:  # False to True is handled when the settings land
            self._spawn(self._push_full())

    def time_settings(self) -> dict[str, Any]:
        t = self.settings.get("time") or {}
        return {
            "primary": list(t.get("primary") or []),
            "backup": list(t.get("backup") or []),
            "dhcp_backups": bool(t.get("dhcp_backups", True)),
        }

    @property
    def ptp(self) -> dict[str, Any]:
        return (self.settings.get("time") or {}).get("ptp") or {}

    def mosaic_settings(self) -> dict[str, Any]:
        """Mosaic, gallery and image-host settings as the unit holds them (the key is never returned)."""
        m = self.settings.get("mosaic") or {}
        g = self.settings.get("gallery") or {}
        return {
            "base_url": m.get("base_url") or "",
            "group_id": m.get("group_id") or "",
            "endpoint_id": m.get("endpoint_id") or "pi-matrix",
            "has_api_key": bool(m.get("has_api_key")),
            "palette": g.get("palette") or "adaptive",
            "dither": g.get("dither") or "bayer",
            "portrait": g.get("portrait") or "crop_fit",
            "auto_levels": g.get("auto_levels", True),
            "hosts": list(
                (self.settings.get("images") or {}).get("allowed_hosts") or []
            ),
        }

    async def async_set_mosaic(
        self,
        mosaic: dict[str, Any],
        gallery: dict[str, Any],
        hosts: list[str],
        api_key: str = "",
    ) -> None:
        """Write the Mosaic client and gallery settings. Sends nothing while Living Window is
        disabled. A blank key keeps the stored one."""
        await self.async_patch_settings(
            {
                "mosaic": {**mosaic, **({"api_key": api_key} if api_key else {})},
                "gallery": gallery,
                "images": {"allowed_hosts": hosts},
            },
            require_enabled=True,
        )

    async def async_set_time(
        self, primary: list[str], backup: list[str], dhcp_backups: bool
    ) -> None:
        await self.async_patch_settings(
            {
                "time": {
                    "primary": primary,
                    "backup": backup,
                    "dhcp_backups": dhcp_backups,
                }
            }
        )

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
            await self.async_patch_settings(want)

    # forwarding -------------------------------------------------------------

    @callback
    def _on_full(self) -> None:
        self._spawn(self._full_sync())

    async def _full_sync(self) -> None:
        try:
            await self._full_sync_inner()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Living Window sync after connect failed")

    async def _full_sync_inner(self) -> None:
        data = self._c.data or {}
        _LOGGER.debug(
            "Living Window sync: push=%s, settings in data=%s",
            self.push,
            "lw_settings" in data,
        )
        boot = data.get("boot_id")
        changed = boot != self._boot_id
        self._boot_id = boot
        if changed:
            self._art.reset()
            self._thumb.reset()
        try:
            if self.push and "lw_settings" in data:
                self._ingest()
            else:
                await self.async_refresh_settings()
            if changed:
                await self._sync_site_unit()
        except PiMatrixError as err:
            _LOGGER.debug("Living Window settings sync failed: %s", err)
        if changed and self.enabled is not False:
            await self._push_full(refresh_forecast=True)
        if self.push and self._roles["ride"] and self.enabled is True:
            await (
                self._refresh_est()
            )  # once per connect; later changes arrive as events

    @callback
    def _tick_full(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._push_full())

    @callback
    def _tick_keepalive(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(
            self._send({b for b in KEEPALIVE_BLOCKS if self._has(b)}, keepalive=True)
        )

    def _ride_on(self) -> bool:
        st = self._st(CONF_LW_RIDE_ACTIVE)
        return st is not None and st.state == STATE_ON

    def _ride_sync(self) -> None:
        """Run the 4 s ride refresh only while a ride is on."""
        if self._ride_on():
            if self._ride_tick is None:
                self._ride_tick = async_track_time_interval(
                    self.hass, self._tick_ride, RIDE_KEEPALIVE_EVERY
                )
        elif self._ride_tick is not None:
            self._ride_tick()
            self._ride_tick = None
            self._ride_ticks = 0

    @callback
    def _tick_ride(self, _now: datetime) -> None:
        """While a ride is on, refresh the block every 4 s (it expires on the unit after 10 s)."""
        if self.enabled is not True or not self._ride_on():
            self._ride_ticks = 0
            return
        self._ride_ticks += 1
        fresh = (
            self._ride_sent_at is not None
            and _mono() - self._ride_sent_at < RIDE_FRESH_S
        )
        if not fresh:
            self._spawn(self._send({"ride"}, keepalive=True))
        if not self.push and self._ride_ticks % RIDE_EST_EVERY == 0:
            self._spawn(self._refresh_est())

    async def _refresh_est(self) -> None:
        """Reads the unit's FTP estimate (`ride.est_ftp_w` of /lw/state) for the sensor."""
        if self.enabled is not True or not self._roles["ride"]:
            return
        try:
            state = await self._client.lw_state()
        except PiMatrixError as err:
            _LOGGER.debug("Reading the FTP estimate failed: %s", err)
            return
        est = (state.get("ride") or {}).get("est_ftp_w")
        if est != self.est_ftp_w:
            self.est_ftp_w = est
            self._c.async_notify("lw_est_ftp")

    @callback
    def _ride_ended(self, _now: datetime) -> None:
        self._ride_read = None
        self._spawn(self._refresh_est())

    @callback
    def _tick_calendar(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._refresh_calendar(mark=True))

    async def _refresh_calendar(self, mark: bool) -> None:
        ids = self._roles["calendar"]
        if not ids:
            return
        start = dt_util.utcnow()
        try:
            res = await self.hass.services.async_call(
                "calendar",
                "get_events",
                {
                    "entity_id": ids,
                    "start_date_time": start,
                    "end_date_time": start + CALENDAR_WINDOW,
                },
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("No calendar events: %s", err)
            return
        events: list[dict[str, Any]] = []
        for ent in cast(dict[str, Any], res or {}).values():
            events.extend((ent or {}).get("events") or [])
        self._cal_events = events
        if mark:
            self._mark("calendar")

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
        entry = cast(dict[str, Any], res or {}).get(self.weather_id or "") or {}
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
        for block in ("weather", "lights_on", *self._roles):
            if self._has(block) and (value := self._block(block)) is not None:
                snap[block] = value
        return snap

    def _has(self, block: str) -> bool:
        if block == "units":
            return True
        if block in self._roles:
            return bool(self._roles[block])
        return bool(self.weather_id if block == "weather" else self.lights_id)

    def _args(self, block: str) -> list[State | None]:
        return [self._st(k) for k in BLOCK_ROLES[block]]

    def _block(self, block: str) -> Any:
        if (simple := _SIMPLE.get(block)) is not None:
            return simple(*self._args(block))
        return self._custom[block]()

    def _weather(self) -> dict[str, Any] | None:
        return weather_block(
            self.hass.states.get(self.weather_id or ""),
            self._hourly,
            self._daily,
            self.hass.config.units.temperature_unit,
            dt_util.utcnow(),
        )

    def _energy(self) -> dict[str, Any]:
        house, circuits, ups, on_battery = BLOCK_ROLES["energy"]
        return energy_block(
            self._st(house),
            self._sts(circuits),
            self._sts(ups),
            self._st(on_battery),
            self._labels,
            self._ups_states(),
        )

    def _house(self) -> dict[str, Any]:
        alarm, leaks, garage, windows, hvac = BLOCK_ROLES["house"]
        return house_block(
            self._st(alarm),
            self._sts(leaks),
            self._sts(garage),
            self._sts(windows),
            self._st(hvac),
            self._labels,
        )

    def _printer(self) -> dict[str, Any] | None:
        key = self._thumb_now()
        s = self._args("printer")  # the thumbnail role is not a builder argument
        return printer_block(
            s[0],
            s[1],
            s[2],
            s[3],
            s[4],
            s[5],
            s[6],
            s[7],
            s[8],
            self.hass.config.units.temperature_unit,
            self._thumb.rev if key is not None and key == self._thumb.key else None,
        )

    def _media(self) -> dict[str, Any] | None:
        st = self._picked()
        same = art_key(st) == self._art.key
        return media_block(st, self._art.rev if same else None)

    def _picked(self) -> State | None:
        ids = self.media_players[:MAX_LIST]
        return pick_player([self.hass.states.get(e) for e in ids])

    def _player_entity(self, eid: str) -> Any:
        comp = self.hass.data.get("media_player")
        return comp.get_entity(eid) if comp is not None else None

    async def _fetch_art(self, st: State) -> bytes | None:
        """Art bytes from the player itself (no URL fetch), else an absolute picture URL."""
        ent = self._player_entity(st.entity_id)
        if ent is not None:
            try:
                res = await ent.async_get_media_image()
            except (HomeAssistantError, OSError, TimeoutError) as err:
                _LOGGER.debug("No art from %s: %s", st.entity_id, err)
                res = None
            if res and res[0]:
                return bytes(res[0]) if len(res[0]) <= ART_MAX else None
        pic = st.attributes.get("entity_picture")
        if isinstance(pic, str) and pic.startswith(("http://", "https://")):
            try:
                return await fetch_image(self.hass, pic)
            except HomeAssistantError as err:
                _LOGGER.debug("Art download failed for %s: %s", st.entity_id, err)
        return None

    async def _sync_slot(
        self,
        slot: _Slot,
        resolve: Callable[[], tuple[tuple[str, str], Any] | None],
        fetch: Callable[[Any], Awaitable[bytes | None]],
    ) -> None:
        """Upload an image to its slot when what it shows changed; sets the revision quoted."""
        async with slot.lock:
            want = resolve()
            if want is None:
                slot.key = slot.rev = None
                return
            key, arg = want
            if key == slot.key and slot.rev is not None:
                return
            if (
                slot.fail
                and slot.fail[0] == key
                and _mono() - slot.fail[1] < ART_RETRY_S
            ):
                return
            if data := await fetch(arg):
                try:
                    ack = await self._client.put_lw_image(slot.name, data)
                except PiMatrixError as err:
                    _LOGGER.debug("Upload to %s failed: %s", slot.name, err)
                else:
                    slot.key, slot.rev = key, int(ack["rev"])
                    slot.fail = None
                    return
            slot.key, slot.rev = key, None
            slot.fail = (key, _mono())

    def _art_want(self) -> tuple[tuple[str, str], State] | None:
        st = self._picked()
        key = art_key(st)
        return (key, st) if st is not None and key is not None else None

    async def _sync_art(self) -> None:
        """Upload the art of the picked player when it changed."""
        if not self._roles["media"] or self.enabled is not True:
            return
        await self._sync_slot(self._art, self._art_want, self._fetch_art)

    def _thumb_want(self) -> tuple[tuple[str, str], str] | None:
        key = self._thumb_now()
        return (key, key[0]) if key is not None else None

    async def _sync_thumb(self) -> None:
        """Upload the job thumbnail when it changed."""
        if not self._roles["printer"] or self.enabled is not True:
            return
        if self.options.get(CONF_LW_PRINTER_THUMB) is None:
            return
        await self._sync_slot(self._thumb, self._thumb_want, self._fetch_thumb)

    def _thumb_now(self) -> tuple[str, str] | None:
        """Identity of the job thumbnail to show; None without a job or an image."""
        img = self._st(CONF_LW_PRINTER_THUMB)
        job = self._st(CONF_LW_PRINTER_STATE)
        if (
            img is None
            or img.state in BAD
            or job is None
            or PRINTER_STATES.get(job.state.lower()) is None
        ):
            return None
        return (img.entity_id, img.state)

    def _image_entity(self, eid: str) -> Any:
        comp = self.hass.data.get("image")
        return comp.get_entity(eid) if comp is not None else None

    async def _fetch_thumb(self, eid: str) -> bytes | None:
        ent = self._image_entity(eid)
        if ent is None:
            return None
        try:
            data = await ent.async_image()
        except (HomeAssistantError, OSError, TimeoutError) as err:
            _LOGGER.debug("No thumbnail from %s: %s", eid, err)
            return None
        return bytes(data) if data and len(data) <= ART_MAX else None

    def _remember_media(self) -> None:
        st = self._picked()
        a = st.attributes if st else {}
        self._media_sig = (
            st.entity_id if st else None,
            st.state if st else None,
            a.get("media_title"),
            a.get("media_artist"),
            a.get("media_album_name"),
            a.get("media_duration"),
            art_key(st),
        )
        pos = num(a.get("media_position"))
        at = a.get("media_position_updated_at")
        self._media_pos = (
            (pos, at) if pos is not None and isinstance(at, datetime) else None
        )

    def _on_media_change(self) -> None:
        """Forward `media` when what is shown changed or the position jumped (a seek)."""
        before, pos = self._media_sig, self._media_pos
        self._remember_media()
        changed = self._media_sig != before
        if not changed and pos and self._media_pos and self._media_sig:
            st = self._picked()
            if st is not None and st.state == "playing":
                want = pos[0] + (dt_util.utcnow() - pos[1]).total_seconds()
                now = self._media_pos
                got = now[0] + (dt_util.utcnow() - now[1]).total_seconds()
                changed = abs(got - want) > SEEK_S
        if changed:
            self._mark("media")
        else:
            self._media_pos = pos

    async def _push_full(self, refresh_forecast: bool = True) -> None:
        if refresh_forecast:
            await self._refresh_forecast(mark=False)
        await self._refresh_calendar(mark=False)
        await self._sync_art()
        await self._sync_thumb()
        async with self._send_lock:
            self._remember_media()
            snap = self.snapshot()
            try:
                await self._client.put_lw_state(snap)
            except PiMatrixError as err:
                _LOGGER.debug("Living Window full push failed: %s", err)
                return
            self._last_sent = dict(snap)
        if self._roles["ride"] and not self.push:
            await self._refresh_est()

    @callback
    def _on_core_config(self, _event: Event) -> None:
        if self.enabled is False:
            return
        self._mark("units")

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        if self.enabled is False:
            return
        for block in self._by_entity.get(eid, ()):
            if block == "calendar":
                continue
            if block == "media":
                self._on_media_change()
            elif block == "ambient":
                if lux_block(event.data["new_state"]) is not None:
                    self._mark_gapped(block)
            elif block in MIN_GAP_S:
                self._mark_gapped(block)
            else:
                self._mark(block)
        if eid == self._ride_id:
            self._ride_sync()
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

    @property
    def _ride_id(self) -> str | None:
        return self.options.get(CONF_LW_RIDE_ACTIVE) or None

    def _mark_gapped(self, block: str) -> None:
        """Forward `block` at most once per MIN_GAP_S[block]; a held change is sent when due."""
        if block in self._gap_timers:
            return
        last = self._gap_last.get(block)
        wait = MIN_GAP_S[block] - (_mono() - last) if last is not None else 0.0

        @callback
        def due(_now: datetime | None) -> None:
            self._gap_timers.pop(block, None)
            self._gap_last[block] = _mono()
            self._mark(block)

        if wait <= 0:
            due(None)
        else:
            self._gap_timers[block] = async_call_later(self.hass, wait, due)

    def _mark(self, block: str) -> None:
        self._dirty.add(block)
        if self._timer is None:
            self._timer = async_call_later(self.hass, DEBOUNCE_S, self._flush)

    @callback
    def _flush(self, _now: datetime) -> None:
        self._timer = None
        blocks, self._dirty = self._dirty, set()
        if self.enabled is False:
            return
        self._spawn(self._send(blocks))

    async def _send(self, blocks: set[str], *, keepalive: bool = False) -> None:
        """PATCH the blocks. Unchanged ones are skipped unless this is a keepalive."""
        if "media" in blocks:
            await self._sync_art()
        if "printer" in blocks:
            await self._sync_thumb()
        async with self._send_lock:
            patch = {b: self._block(b) for b in sorted(blocks) if self._has(b)}
            patch = {b: v for b, v in patch.items() if v is not None or b != "ambient"}
            if self.enabled is not True:
                patch.pop("ride", None)
            if not keepalive:
                patch = {b: v for b, v in patch.items() if self._last_sent.get(b) != v}
            if not patch:
                return
            try:
                await self._client.patch_lw_state(patch)
            except PiMatrixError as err:
                _LOGGER.debug("Living Window update failed: %s", err)
                return
            self._last_sent.update(patch)
            if "ride" in patch:
                if not keepalive:
                    self._ride_sent_at = _mono()
                ride = patch["ride"]
                was = self._ride_sent_active
                self._ride_sent_active = None if ride is None else ride.get("active")
            else:
                ride, was = None, None
        if (
            ride is not None
            and was is True
            and ride.get("active") is False
            and self._ride_read is None
            and not self.push
        ):
            # The unit has just closed the ride: read its FTP estimate once it has.
            self._ride_read = async_call_later(
                self.hass, RIDE_END_READ_S, self._ride_ended
            )
