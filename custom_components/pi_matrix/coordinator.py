"""Push coordinator: one WebSocket listener, no polling."""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthError, PiMatrixClient, PiMatrixError
from .api_models import Capabilities
from .const import DOMAIN

if TYPE_CHECKING:
    from .info_pages import InfoPages
    from .living_window import LivingWindow

_LOGGER = logging.getLogger(__name__)

# Reconnect delays in seconds; the last one repeats. Patched in tests.
BACKOFF = (1, 2, 4, 8, 16, 30)

# Seconds of continuous outage tolerated quietly (covers an app restart)
# before entities go unavailable. Patched in tests.
OUTAGE_GRACE = 60

_KEYED = {
    "panel",
    "strip",
    "fans",
    "stats",
    "power",
    "power_settings",
    "display",
    "update",
    "time",
    "lw_settings",
    "lw_ride",
}


@dataclass
class PiMatrixRuntime:
    coordinator: PiMatrixCoordinator
    client: PiMatrixClient
    info_pages: InfoPages | None = None
    living_window: LivingWindow | None = None


def _stable(caps: Mapping[str, Any]) -> dict[str, Any]:
    """Capabilities without the figures that change on their own (media usage)."""
    return {k: v for k, v in dict(caps).items() if k != "media_used"}


def _failed(err: Exception) -> UpdateFailed:
    """Wrap an error so the coordinator log line is never blank."""
    return UpdateFailed(f"{type(err).__name__}: {err}".rstrip(": "))


type PiMatrixConfigEntry = ConfigEntry[PiMatrixRuntime]


class PiMatrixCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the Pi state, fed by WebSocket events."""

    config_entry: PiMatrixConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PiMatrixConfigEntry,
        client: PiMatrixClient,
        capabilities: Capabilities,
    ) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None
        )
        self.client = client
        self.capabilities = capabilities
        self.unit_id: str = capabilities["unit_id"]
        # A current unit takes partial settings bodies and pushes `lw_settings`/`lw_ride`
        # events; an older one needs read-modify-write and polling. One flag covers both.
        self.settings_patch = bool(dict(capabilities).get("settings_patch"))
        self.connected = False
        self._boot_id: str | None = None
        self._changed: set[str] | None = None
        self.got_first_full = asyncio.Event()
        self.auth_failed = False
        self.setup_done = False
        self._reauth_started = False
        self._task: asyncio.Task | None = None
        self._full_listeners: list[Callable[[], None]] = []
        # Own registry (the base class's `_listeners` is private): id -> (callback, keys).
        self._subs: dict[int, tuple[CALLBACK_TYPE, frozenset[str] | None]] = {}
        self._sub_seq = 0
        self._proved = False  # re-proved before every connection
        self._proof_supported = (
            False  # the unit answered a challenge once: never downgrade
        )

    def async_add_full_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call `cb` on every `full` event (first connect and each reconnect)."""
        self._full_listeners.append(cb)
        return lambda: self._full_listeners.remove(cb)

    @callback
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Register a listener, keyed by `context` (a frozenset of state keys) or for all."""
        self._sub_seq += 1
        sid = self._sub_seq
        self._subs[sid] = (
            update_callback,
            context if isinstance(context, frozenset) else None,
        )

        @callback
        def remove() -> None:
            self._subs.pop(sid, None)

        return remove

    @callback
    def async_update_listeners(self) -> None:
        """Notify the listeners whose keys changed (all of them after a `full` or an error)."""
        changed, self._changed = self._changed, None
        for update_callback, keys in list(self._subs.values()):
            if changed is None or keys is None or keys & changed:
                try:
                    update_callback()
                except Exception:
                    self.logger.exception("Unexpected error notifying listener")

    @callback
    def _publish(self, data: dict[str, Any], changed: set[str] | None) -> None:
        self._changed = changed
        self.async_set_updated_data(data)

    @callback
    def async_notify(self, *keys: str) -> None:
        """Wake the listeners of `keys` without changing the data."""
        self._changed = set(keys)
        self.async_update_listeners()

    @callback
    def async_set_key(self, key: str, value: Any) -> None:
        """Store a reply (such as a PUT result) ahead of the push that follows it."""
        if self.data is None or self.data.get(key) == value:
            return
        if not self.last_update_success:
            # Unavailable: keep the value for when the link returns, publish nothing.
            self.data = {**self.data, key: value}
            return
        self._publish({**self.data, key: value}, {key})

    def apply(self, event: Mapping[str, Any]) -> None:
        """Merge one event into the state and notify the listeners of what changed."""
        kind = event["type"]
        if kind == "full":
            self._publish(dict(event["data"]), None)
            for cb in list(self._full_listeners):
                cb()
            return
        if self.data is None:
            return
        if kind in _KEYED:
            key, value = kind, event["data"]
        elif kind == "library":
            key, value = "library_revision", event["data"]["revision"]
        else:
            return
        if self.last_update_success and self.data.get(key) == value:
            return
        self._publish({**self.data, key: value}, {key})

    @callback
    def request_reauth(self) -> None:
        """Start reauth once per setup."""
        if not self._reauth_started:
            self._reauth_started = True
            self.config_entry.async_start_reauth(self.hass)

    def async_start(self) -> None:
        self._task = self.config_entry.async_create_background_task(
            self.hass, self._listen(), f"{DOMAIN} events"
        )

    async def async_stop(self) -> None:
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _check_restart(self, event: Mapping[str, Any]) -> None:
        """A new boot id means the unit restarted, maybe with a new software version: read
        its capabilities again and reload the entry if the settings protocol changed."""
        boot_id = event["data"].get("boot_id")
        previous, self._boot_id = self._boot_id, boot_id
        if previous is None or boot_id is None or boot_id == previous:
            return
        try:
            caps = await self.client.capabilities()
        except PiMatrixError as err:
            _LOGGER.debug("Capabilities after restart unreadable: %s", err)
            return
        if _stable(caps) != _stable(self.capabilities):
            _LOGGER.info("Unit capabilities changed after a restart, reloading")
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    async def _listen(self) -> None:
        step = 0
        outage_start: float | None = None
        reported = False
        while True:
            err: Exception | None = None
            try:
                if not self._proved:
                    held = await self.client.holds_token()
                    if held is None and not self._proof_supported:
                        pass  # an older unit without the endpoint
                    elif not held:
                        raise PiMatrixError("host did not prove it holds the token")
                    else:
                        self._proof_supported = True
                    self._proved = True
                async with contextlib.aclosing(self.client.events()) as stream:
                    async for event in stream:
                        if event["type"] == "full":
                            step = 0
                            outage_start = None
                            reported = False
                            self.connected = True
                        self.apply(event)
                        if event["type"] == "full":
                            await self._check_restart(event)
                            self.got_first_full.set()
            except AuthError as exc:
                self.connected = False
                self.auth_failed = True
                self.got_first_full.set()
                self.async_set_update_error(_failed(exc))
                if self.setup_done:
                    self.request_reauth()
                return
            except PiMatrixError as exc:
                err = exc
            except Exception as exc:
                _LOGGER.exception("Bad event from the Pi, reconnecting")
                err = exc
            self.connected = False
            self._proved = False
            err = err or PiMatrixError("event stream closed")
            now = time.monotonic()
            if outage_start is None:
                outage_start = now
            if not reported and now - outage_start >= OUTAGE_GRACE:
                reported = True
                self.async_set_update_error(_failed(err))
            else:
                _LOGGER.debug("Event stream down, reconnecting: %s", err)
            await asyncio.sleep(BACKOFF[min(step, len(BACKOFF) - 1)])
            step += 1
