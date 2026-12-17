"""Push coordinator: one WebSocket listener, no polling."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthError, PiMatrixClient, PiMatrixError
from .api_models import Capabilities, Event, FullState
from .const import DOMAIN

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
}


@dataclass
class PiMatrixRuntime:
    coordinator: PiMatrixCoordinator
    client: PiMatrixClient
    info_pages: Any = None
    living_window: Any = None


def _failed(err: Exception) -> UpdateFailed:
    """Wrap an error so the coordinator log line is never blank."""
    return UpdateFailed(f"{type(err).__name__}: {err}".rstrip(": "))


type PiMatrixConfigEntry = ConfigEntry[PiMatrixRuntime]


class PiMatrixCoordinator(DataUpdateCoordinator[FullState]):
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
        self.got_first_full = asyncio.Event()
        self.auth_failed = False
        self.setup_done = False
        self._reauth_started = False
        self._task: asyncio.Task | None = None
        self._full_listeners: list[Callable[[], None]] = []

    def async_add_full_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call `cb` on every `full` event (first connect and each reconnect)."""
        self._full_listeners.append(cb)
        return lambda: self._full_listeners.remove(cb)

    def apply(self, event: Event) -> None:
        """Merge one event into the state and notify listeners."""
        kind = event["type"]
        if kind == "full":
            data: FullState = dict(event["data"])  # type: ignore[assignment]
        elif self.data is None:
            return
        else:
            data = dict(self.data)  # type: ignore[assignment]
            if kind in _KEYED:
                data[kind] = event["data"]  # type: ignore[literal-required]
            elif kind == "library":
                data["library_revision"] = event["data"]["revision"]  # type: ignore[typeddict-item]
            else:
                return
        self.async_set_updated_data(data)
        if kind == "full":
            for cb in list(self._full_listeners):
                cb()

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

    async def _listen(self) -> None:
        step = 0
        outage_start: float | None = None
        reported = False
        while True:
            err: Exception | None = None
            try:
                async for event in self.client.events():
                    if event["type"] == "full":
                        step = 0
                        outage_start = None
                        reported = False
                    self.apply(event)
                    if event["type"] == "full":
                        self.got_first_full.set()
            except AuthError as exc:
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
