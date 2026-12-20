"""Playlist selector."""

from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from .api import PiMatrixError
from .api_models import Playlist
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, PiMatrixLwEntity
from .errors import ha_error, invalid

if TYPE_CHECKING:
    from .living_window import LivingWindow

PARALLEL_UPDATES = 1
# Older units bump the library revision on every info-page value push; a unit with
# `settings_patch` does not (its page data patches are RAM-only).
DEBOUNCE_S = 30.0
DEBOUNCE_FAST_S = 2.0
LW_TOGGLE_S = 2.0  # Living Window turned on or off: its playlists come and go


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[SelectEntity] = [
        PlaylistSelect(coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        entities.append(LwWorldSelect(coordinator))
    async_add_entities(entities)


class PlaylistSelect(PiMatrixEntity, SelectEntity):
    _data_keys = frozenset({"panel", "library_revision", "lw"})

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "playlist")
        self._labels: dict[str, str] = {}  # playlist id -> option label
        self._revision: int | None = None
        self._loading = False
        self._loaded = False  # options known (otherwise unavailable, not "unknown")
        self._timer: CALLBACK_TYPE | None = None
        self._lw_on: bool | None = None

    @property
    def _lw(self) -> LivingWindow | None:
        return self.coordinator.config_entry.runtime_data.living_window

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._refresh(), "pi_matrix playlists"
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    @property
    def available(self) -> bool:
        return super().available and self._loaded

    @callback
    def _schedule(self, delay: float | None = None) -> None:
        """Coalesce a burst of library events into one refresh."""
        if delay is None:
            delay = DEBOUNCE_FAST_S if self.coordinator.settings_patch else DEBOUNCE_S
        if self._timer is None:
            self._timer = async_call_later(self.hass, delay, self._fire)

    @callback
    def _fire(self, _now: datetime) -> None:
        self._timer = None
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._refresh(), "pi_matrix playlists"
        )

    async def _refresh(self) -> None:
        if self._loading:
            return
        self._loading = True
        revision = self.coordinator.data["library_revision"]
        lw_on = bool(self._lw and self._lw.enabled)
        # Marked as seen now: updates while this read is in flight must not queue another.
        self._revision, self._lw_on = revision, lw_on
        try:
            try:
                playlists = await self.coordinator.client.playlists()
            except PiMatrixError:
                self._revision = self._lw_on = None
                return  # retried on the next coordinator update
        finally:
            self._loading = False
        extra: list[Playlist] = []
        if lw_on:
            try:
                assert self._lw is not None
                cat = await self._lw.async_catalog()
                extra = [
                    {"id": p["id"], "name": p["name"], "items": []}
                    for p in cat.get("playlists", [])
                ]
            except PiMatrixError:
                pass
        # Built-in lw-* playlists are only offered while Living Window is on.
        playlists = [p for p in playlists if lw_on or not p.get("builtin")]
        have = {p["id"] for p in playlists}
        self._labels = _labels(playlists + [p for p in extra if p["id"] not in have])
        self._loaded = True
        self.async_write_ha_state()
        if self.coordinator.data["library_revision"] != revision:
            self._schedule()  # changed while loading

    @callback
    def _handle_coordinator_update(self) -> None:
        lw_on = bool(self._lw and self._lw.enabled)
        if lw_on != self._lw_on:
            if self._timer:
                self._timer()
                self._timer = None
            self._schedule(LW_TOGGLE_S)
        elif self.coordinator.data["library_revision"] != self._revision:
            self._schedule()
        super()._handle_coordinator_update()

    @property
    def options(self) -> list[str]:
        return list(self._labels.values())

    @property
    def current_option(self) -> str | None:
        content = self.coordinator.data["panel"].get("content") or {}
        if content.get("type") != "playlist":
            return None
        return self._labels.get(content["id"])

    async def async_select_option(self, option: str) -> None:
        if not self._loaded:
            raise ha_error("options_loading")
        pid = next((i for i, label in self._labels.items() if label == option), None)
        if pid is None:
            raise invalid("unknown_playlist", option=option)
        await self._patch("panel", {"content": {"type": "playlist", "id": pid}})


def _labels(playlists: list[Playlist]) -> dict[str, str]:
    counts: dict[str, int] = {}
    for p in playlists:
        counts[p["name"]] = counts.get(p["name"], 0) + 1
    return {
        p["id"]: p["name"] if counts[p["name"]] == 1 else f"{p['name']} ({p['id']})"
        for p in playlists
    }


ROTATION = "rotation"
DEFAULT_ROTATION_MODE = "daily_shuffle"


class _LwSelect(PiMatrixLwEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG


class LwWorldSelect(_LwSelect, RestoreEntity):
    """Pin a world, or hand control back to the rotation."""

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_world")
        self._worlds: list[str] = []
        self._prev_mode = DEFAULT_ROTATION_MODE
        self._loading = False
        self._loaded = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._prev_mode = last.attributes.get("previous_mode") or self._prev_mode
        self._lw_note_mode()
        if self._lw.enabled:
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._load(), "pi_matrix lw worlds"
            )

    def _lw_note_mode(self) -> None:
        mode = (self._lw.settings.get("rotation") or {}).get("mode")
        if mode and mode != "fixed":
            self._prev_mode = mode

    async def _load(self) -> None:
        self._loading = True
        try:
            cat = await self._lw.async_catalog()
            self._worlds = [w["id"] for w in cat.get("worlds", [])]
        except PiMatrixError:
            return
        finally:
            self._loading = False
        self._loaded = True
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return super().available and self._loaded

    @callback
    def _handle_coordinator_update(self) -> None:
        self._lw_note_mode()
        if self._lw.enabled and not self._worlds and not self._loading:
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._load(), "pi_matrix lw worlds"
            )
        super()._handle_coordinator_update()

    @property
    def options(self) -> list[str]:
        return [ROTATION, *self._worlds]

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {"previous_mode": self._prev_mode}

    @property
    def current_option(self) -> str | None:
        rot = self._lw.settings.get("rotation") or {}
        if rot.get("mode", "fixed") == "fixed":
            world = rot.get("fixed_world", "skyline")
            if world in self._worlds:
                return world
        return ROTATION

    async def async_select_option(self, option: str) -> None:
        if not self._loaded:
            raise ha_error("options_loading")
        if option not in self.options:
            raise invalid("unknown_world", option=option)
        rot = (
            {"mode": self._prev_mode}
            if option == ROTATION
            else {"mode": "fixed", "fixed_world": option}
        )
        await self._send(self._lw.async_patch_settings({"rotation": rot}))
