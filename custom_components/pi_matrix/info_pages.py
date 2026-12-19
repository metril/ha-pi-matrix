"""Push Home Assistant entity values to Value pages in the `ha` playlist."""

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .api import Conflict, InvalidField, PiMatrixError, QuotaFull
from .const import DOMAIN
from .coordinator import PiMatrixCoordinator

_LOGGER = logging.getLogger(__name__)

type Page = dict[str, Any]

PLAYLIST_ID = "ha"
PLAYLIST_NAME = "Home Assistant"
SAVE_DELAY_S = 5
PREFIX = "ha_"
_mono = time.monotonic
RATE_S = 5.0  # floor between pushes for the page on screen
OFFSCREEN_S = 30.0  # pages not on screen are coalesced this long
VALUE_LEN = 16
_BAD = re.compile(r"[^a-z0-9_-]")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, list[str]]]:
    return Store(hass, 1, f"pi_matrix.info_pages.{entry_id}")


async def async_load_created(hass: HomeAssistant, entry_id: str) -> set[str]:
    data = await _store(hass, entry_id).async_load()
    return set((data or {}).get("pages", []))


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()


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
    }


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
        self._sent_at: dict[
            str, float
        ] = {}  # page id -> monotonic time of its last send
        self.value_rev = 0  # bumped when an on-screen value reached the unit
        self._pages: dict[str, Page] = {}  # entity_id -> last sent page
        self._warned_full = False
        self._existing: set[str] = set()
        self._patch_locks: dict[str, asyncio.Lock] = {}
        self._store = _store(hass, coordinator.config_entry.entry_id)
        self._created: set[str] | None = None  # page ids this integration made
        self._store_dirty = False
        self._issue_id = f"storage_full_{coordinator.config_entry.entry_id}"

    @property
    def _client(self):
        return self._c.client

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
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
        self._unsubs.append(
            self._c.async_add_listener(self._on_display, frozenset({"display"}))
        )
        # The entities may not exist yet at boot; sync once HA has started.
        self._unsubs.append(async_at_started(self.hass, self._started))

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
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
        if self._store_dirty and self._created is not None:
            self._store_dirty = False
            await self._store.async_save({"pages": sorted(self._created)})
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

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
            if not self._warned_full:
                ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    async def _track_load(self) -> None:
        if self._created is None:
            self._created = await async_load_created(
                self.hass, self._c.config_entry.entry_id
            )

    async def _track(self, pid: str, add: bool) -> None:
        await self._track_load()
        assert self._created is not None
        if (pid in self._created) == add:
            return
        self._created.add(pid) if add else self._created.discard(pid)
        self._store_dirty = True
        self._store.async_delay_save(self._store_data, SAVE_DELAY_S)

    def _store_data(self) -> dict[str, list[str]]:
        self._store_dirty = False
        return {"pages": sorted(self._created or ())}

    def _state(self, entity_id: str) -> State:
        return self.hass.states.get(entity_id) or State(entity_id, "unavailable")

    async def _put_page(self, entity_id: str, current: Page | None = None) -> bool:
        """PUT one page unless the unit already has it. False when skipped (storage full or rejected)."""
        for _ in range(2):
            page = page_for(self._state(entity_id))
            await self._track(page["id"], True)
            if current is not None and all(
                current.get(k) == v for k, v in page.items()
            ):
                self._pages[entity_id] = page
                return True
            only_value = current is not None and all(
                current.get(k) == v for k, v in page.items() if k != "value"
            )
            current = None
            try:
                if only_value:
                    try:  # no full rewrite (and SD write) for a stale value
                        await self._client.patch_page_data(
                            page["id"], {"value": page["value"]}
                        )
                    except PiMatrixError:
                        await self._client.put_page(page)
                else:
                    await self._client.put_page(page)
            except QuotaFull:
                if not self._warned_full:
                    self._warned_full = True
                    _LOGGER.warning("pi-matrix storage is full; info pages not added")
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        self._issue_id,
                        is_fixable=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="storage_full",
                        translation_placeholders={"name": self._c.config_entry.title},
                    )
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
        await self._track_load()
        owned |= self._created or set()
        have = {p.get("id"): p for p in await self._client.pages()}
        existing = set(have)
        self._existing = existing
        self._pages = {}
        ids: list[str] = []
        for eid in self._ids:
            pid = page_id(eid)
            if pid not in existing and self._warned_full:
                continue  # storage full: only update pages already there
            if await self._put_page(eid, have.get(pid)) and eid in self._pages:
                ids.append(pid)
        if not self._ids:
            await self._delete_playlist()
        elif ids and not (
            prev is not None
            and prev.get("name") == PLAYLIST_NAME
            and [i["page"] for i in prev.get("items", [])] == ids
        ):
            await self._client.put_playlist(
                {
                    "id": PLAYLIST_ID,
                    "name": PLAYLIST_NAME,
                    "items": [{"page": pid} for pid in ids],
                }
            )
        await self._sweep(owned, {page_id(e) for e in self._ids})

    async def _sweep(self, known: set[str], keep: set[str]) -> None:
        """Best-effort delete of pages we made; failures stay stored for retry."""
        for pid in sorted(known - keep):
            try:
                await self._client.delete_page(pid)  # 404 counts as deleted
                await self._track(pid, False)
            except Conflict:
                _LOGGER.debug("Info page %s still in use; will retry", pid)
            except PiMatrixError as err:
                _LOGGER.debug("Could not remove info page %s: %s", pid, err)

    async def _delete_playlist(self) -> None:
        try:
            await self._client.delete_playlist(PLAYLIST_ID)
        except Conflict:
            await self._client.patch_settings("panel", {"content": {"type": "blank"}})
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
            if not self._rate_elapsed(pid):
                self._pending[pid] = value
                return
            # On screen with its rate floor passed (the cooldown was armed while off screen).
            self._timers.pop(pid)()
            self._pending.pop(pid, None)
        if value == self._pages[eid]["value"]:
            return
        self._send(eid, pid, value)

    def _rate_elapsed(self, pid: str) -> bool:
        sent = self._sent_at.get(pid)
        return (
            pid == self._on_screen() and sent is not None and _mono() - sent >= RATE_S
        )

    def _send(self, eid: str, pid: str, value: str) -> None:
        self._sent_at[pid] = _mono()
        self._spawn(self._patch(eid, pid, value))
        self._arm(eid, pid, RATE_S if pid == self._on_screen() else OFFSCREEN_S)

    def _arm(self, eid: str, pid: str, gap: float) -> None:
        @callback
        def _cooldown(_: Any) -> None:
            self._timers.pop(pid, None)
            pending = self._pending.pop(pid, None)
            if pending is not None and eid in self._pages:
                self._push_value(eid, pid, pending)

        self._timers[pid] = async_call_later(self.hass, gap, _cooldown)

    def _on_screen(self) -> str | None:
        return ((self._c.data or {}).get("display") or {}).get("page")

    @callback
    def _on_display(self) -> None:
        """A page that just came on screen gets its held value at once."""
        pid = self._on_screen()
        if pid is None:
            return
        eid = next((e for e, p in self._pages.items() if p["id"] == pid), None)
        if eid is None:
            return
        if pid not in self._pending:
            if (cancel := self._timers.get(pid)) and pid in self._sent_at:
                # An off-screen cooldown (up to 30 s) is cut to the on-screen floor.
                cancel()
                left = max(0.0, RATE_S - (_mono() - self._sent_at[pid]))
                self._arm(eid, pid, left)
            return
        if cancel := self._timers.pop(pid, None):
            cancel()
        self._push_value(eid, pid, self._pending.pop(pid))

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
        if pid == self._on_screen():
            self.value_rev += 1
            self._c.async_notify("info_value")


async def async_cleanup(client: Any, created: set[str] | None = None) -> None:
    """Best-effort removal of the `ha` playlist and its ha_ pages from the Pi."""
    try:
        playlists = await client.playlists()
        prev = next((p for p in playlists if p.get("id") == PLAYLIST_ID), None)
        owned = [
            i["page"]
            for i in (prev or {}).get("items", [])
            if i["page"].startswith(PREFIX)
        ]
        owned += sorted(created - set(owned)) if created else []
        if prev is not None:
            try:
                await client.delete_playlist(PLAYLIST_ID)
            except Conflict:
                await client.patch_settings("panel", {"content": {"type": "blank"}})
                await client.delete_playlist(PLAYLIST_ID)
        for pid in owned:
            try:
                await client.delete_page(pid)
            except PiMatrixError:
                pass
    except (PiMatrixError, TimeoutError, OSError) as err:
        _LOGGER.debug("Could not clean up info pages: %s", err)
