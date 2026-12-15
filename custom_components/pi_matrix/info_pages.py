"""Push Home Assistant entity values to Value pages in the `ha` playlist."""

import asyncio
import hashlib
import logging
import re
from collections.abc import Callable
from typing import Any

from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .api import Conflict, PiMatrixError, QuotaFull
from .api_models import Page
from .coordinator import PiMatrixCoordinator

_LOGGER = logging.getLogger(__name__)

PLAYLIST_ID = "ha"
PLAYLIST_NAME = "Home Assistant"
PREFIX = "ha_"
MAX_ENTITIES = 64
RATE_S = 1.0
VALUE_LEN = 16
_BAD = re.compile(r"[^a-z0-9_-]")


def page_id(entity_id: str) -> str:
    """Stable page id (<= 32 chars, `[a-z0-9_-]`) for an entity."""
    base = _BAD.sub("_", entity_id.replace(".", "_").lower())
    if len(PREFIX + base) <= 32:
        return PREFIX + base
    digest = hashlib.sha1(entity_id.encode()).hexdigest()[:8]
    return f"{PREFIX}{base[:20]}_{digest}"


def format_value(state: str) -> str:
    """Fit a state into the 16-char value field."""
    if state in ("unavailable", "unknown"):
        return "--"
    if len(state) <= VALUE_LEN:
        return state
    try:
        num = float(state)
    except ValueError:
        return state[:VALUE_LEN]
    for decimals in range(VALUE_LEN - 1, -1, -1):
        out = f"{num:.{decimals}f}"
        if len(out) <= VALUE_LEN:
            return out
    return state[:VALUE_LEN]


def page_for(state: State) -> Page:
    name = state.attributes.get("friendly_name") or state.entity_id
    return {
        "id": page_id(state.entity_id),
        "name": str(name)[:32],
        "type": "value",
        "label": str(name)[:32],
        "value": format_value(state.state),
        "unit": str(state.attributes.get("unit_of_measurement") or "")[:8],
        "color": {"r": 255, "g": 255, "b": 255},
        "duration_s": 10,
    }  # type: ignore[return-value]


class InfoPages:
    """Keeps the integration-owned `ha` playlist and its pages in sync."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: PiMatrixCoordinator,
        entity_ids: list[str],
    ) -> None:
        self.hass = hass
        self._c = coordinator
        self._ids = list(dict.fromkeys(entity_ids))
        self._lock = asyncio.Lock()
        self._unsubs: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task] = set()
        self._timers: dict[str, Callable[[], None]] = {}
        self._pending: dict[str, str] = {}
        self._pages: dict[str, Page] = {}  # entity_id -> last sent page
        self._warned_full = False

    @property
    def _client(self):
        return self._c.client

    def _spawn(self, coro) -> None:
        task = self.hass.async_create_background_task(coro, "pi_matrix info pages")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def async_start(self) -> None:
        if self._ids:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, self._ids, self._on_state_change
                )
            )
        self._unsubs.append(self._c.async_add_full_listener(self._on_full))
        self._on_full()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._pending.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @callback
    def _on_full(self) -> None:
        self._spawn(self.async_reconcile())

    async def async_reconcile(self) -> None:
        async with self._lock:
            self._warned_full = False
            try:
                await self._reconcile()
            except PiMatrixError as err:
                _LOGGER.warning("Could not sync info pages: %s", err)

    def _state(self, entity_id: str) -> State:
        return self.hass.states.get(entity_id) or State(entity_id, "unavailable")

    async def _put_page(self, entity_id: str) -> bool:
        """PUT one page; False when the Pi is out of storage."""
        page = page_for(self._state(entity_id))
        try:
            await self._client.put_page(page)
        except QuotaFull:
            if not self._warned_full:
                self._warned_full = True
                _LOGGER.warning("pi-matrix storage is full; info pages not added")
            return False
        except PiMatrixError as err:
            _LOGGER.warning("Could not write info page %s: %s", page["id"], err)
            self._pages.pop(entity_id, None)
            return True
        self._pages[entity_id] = page
        return True

    async def _reconcile(self) -> None:
        self._pages = {}
        ids: list[str] = []
        for eid in self._ids:
            if not await self._put_page(eid):
                break
            if eid in self._pages:
                ids.append(self._pages[eid]["id"])
        if ids:
            await self._client.put_playlist(
                {
                    "id": PLAYLIST_ID,
                    "name": PLAYLIST_NAME,
                    "items": [{"page": pid} for pid in ids],
                }
            )
        else:
            await self._delete_playlist()
        for page in await self._client.pages():
            pid = page.get("id", "")
            if pid.startswith(PREFIX) and pid not in ids:
                try:
                    await self._client.delete_page(pid)
                except PiMatrixError as err:
                    _LOGGER.warning("Could not remove info page %s: %s", pid, err)

    async def _delete_playlist(self) -> None:
        try:
            await self._client.delete_playlist(PLAYLIST_ID)
        except Conflict:
            panel = dict((self._c.data or {}).get("panel") or {})
            panel["content"] = {"type": "blank"}
            await self._client.put_panel(panel)  # type: ignore[arg-type]
            await self._client.delete_playlist(PLAYLIST_ID)

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        if eid not in self._pages:
            return
        new = event.data["new_state"] or State(eid, "unavailable")
        page = page_for(new)
        old = self._pages[eid]
        if (page["label"], page["unit"]) != (old["label"], old["unit"]):
            self._spawn(self._relabel(eid))
        else:
            self._push_value(eid, page["id"], page["value"])

    async def _relabel(self, eid: str) -> None:
        async with self._lock:
            if eid in self._pages:
                await self._put_page(eid)

    def _push_value(self, eid: str, pid: str, value: str) -> None:
        if pid in self._timers:
            self._pending[pid] = value
            return
        if value == self._pages[eid]["value"]:
            return
        self._send(eid, pid, value)

    def _send(self, eid: str, pid: str, value: str) -> None:
        self._pages[eid]["value"] = value
        self._spawn(self._patch(pid, value))

        async def _cooldown(_: Any) -> None:
            self._timers.pop(pid, None)
            pending = self._pending.pop(pid, None)
            if pending is not None and eid in self._pages:
                self._push_value(eid, pid, pending)

        self._timers[pid] = async_call_later(self.hass, RATE_S, _cooldown)

    async def _patch(self, pid: str, value: str) -> None:
        try:
            await self._client.patch_page_data(pid, {"value": value})
        except PiMatrixError as err:
            _LOGGER.debug("Could not update info page %s: %s", pid, err)
