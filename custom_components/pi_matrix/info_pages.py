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

from .api import Conflict, InvalidField, PiMatrixError, QuotaFull
from .api_models import Page
from .coordinator import PiMatrixCoordinator

_LOGGER = logging.getLogger(__name__)

PLAYLIST_ID = "ha"
PLAYLIST_NAME = "Home Assistant"
PREFIX = "ha_"
RATE_S = 1.0
VALUE_LEN = 16
_BAD = re.compile(r"[^a-z0-9_-]")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _clean(text: str) -> str:
    return _CTRL.sub(" ", text)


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
    state = _clean(state)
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
    return f"{num:.8g}"


def page_for(state: State) -> Page:
    name = _clean(str(state.attributes.get("friendly_name") or state.entity_id))
    return {
        "id": page_id(state.entity_id),
        "name": name[:32],
        "type": "value",
        "label": name[:32],
        "value": format_value(state.state),
        "unit": _clean(str(state.attributes.get("unit_of_measurement") or ""))[:8],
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
        self._existing: set[str] = set()
        self._patch_locks: dict[str, asyncio.Lock] = {}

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
        """PUT one page. False when skipped (storage full or rejected)."""
        for _ in range(2):
            page = page_for(self._state(entity_id))
            try:
                await self._client.put_page(page)
            except QuotaFull:
                if not self._warned_full:
                    self._warned_full = True
                    _LOGGER.warning("pi-matrix storage is full; info pages not added")
                if page["id"] in self._existing:
                    # Already on the Pi: keep it (stale), only new pages are skipped.
                    self._pages.setdefault(entity_id, page)
                    return True
                return False
            except InvalidField as err:
                _LOGGER.warning("Info page %s rejected: %s", page["id"], err)
                self._pages.pop(entity_id, None)
                return False
            self._pages[entity_id] = page
            # A state change during the PUT was ignored; catch up.
            cur = page_for(self._state(entity_id))
            if (cur["label"], cur["unit"]) != (page["label"], page["unit"]):
                continue
            if cur["value"] != page["value"]:
                self._push_value(entity_id, page["id"], cur["value"])
            break
        return True

    async def _reconcile(self) -> None:
        playlists = await self._client.playlists()
        prev = next((p for p in playlists if p.get("id") == PLAYLIST_ID), None)
        owned = {
            i["page"]
            for i in (prev or {}).get("items", [])
            if i["page"].startswith(PREFIX)
        }
        owned |= {p["id"] for p in self._pages.values()}
        existing = {p.get("id") for p in await self._client.pages()}
        self._existing = existing
        self._pages = {}
        ids: list[str] = []
        for eid in self._ids:
            pid = page_id(eid)
            if pid not in existing and self._warned_full:
                continue  # storage full: only update pages already there
            if await self._put_page(eid) and eid in self._pages:
                ids.append(pid)
        if not self._ids:
            await self._delete_playlist()
        elif ids:
            await self._client.put_playlist(
                {
                    "id": PLAYLIST_ID,
                    "name": PLAYLIST_NAME,
                    "items": [{"page": pid} for pid in ids],
                }
            )
        await self._sweep(owned | existing, {page_id(e) for e in self._ids})

    async def _sweep(self, known: set[str | None], keep: set[str]) -> None:
        """Best-effort delete of stale ha_ pages; failures retry next sync."""
        for pid in sorted(p for p in known if p and p.startswith(PREFIX)):
            if pid in keep:
                continue
            try:
                await self._client.delete_page(pid)
            except Conflict:
                _LOGGER.debug("Info page %s still in use; will retry", pid)
            except PiMatrixError as err:
                _LOGGER.debug("Could not remove info page %s: %s", pid, err)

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
        self._spawn(self._patch(eid, pid, value))

        async def _cooldown(_: Any) -> None:
            self._timers.pop(pid, None)
            pending = self._pending.pop(pid, None)
            if pending is not None and eid in self._pages:
                self._push_value(eid, pid, pending)

        self._timers[pid] = async_call_later(self.hass, RATE_S, _cooldown)

    async def _patch(self, eid: str, pid: str, value: str) -> None:
        lock = self._patch_locks.setdefault(pid, asyncio.Lock())
        async with lock:
            try:
                await self._client.patch_page_data(pid, {"value": value})
            except PiMatrixError as err:
                _LOGGER.debug("Could not update info page %s: %s", pid, err)
                return
            if eid in self._pages:
                self._pages[eid]["value"] = value


async def async_cleanup(client: Any) -> None:
    """Best-effort removal of the `ha` playlist and its ha_ pages from the Pi."""
    try:
        playlists = await client.playlists()
        prev = next((p for p in playlists if p.get("id") == PLAYLIST_ID), None)
        owned = [
            i["page"]
            for i in (prev or {}).get("items", [])
            if i["page"].startswith(PREFIX)
        ]
        if prev is not None:
            try:
                await client.delete_playlist(PLAYLIST_ID)
            except Conflict:
                panel = dict((await client.state()).get("panel") or {})
                panel["content"] = {"type": "blank"}
                await client.put_panel(panel)
                await client.delete_playlist(PLAYLIST_ID)
        for pid in owned:
            try:
                await client.delete_page(pid)
            except PiMatrixError:
                pass
    except (PiMatrixError, TimeoutError, OSError) as err:
        _LOGGER.debug("Could not clean up info pages: %s", err)
