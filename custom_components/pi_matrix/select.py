"""Playlist selector."""

from datetime import datetime

from homeassistant.components.select import SelectEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .api import PiMatrixError
from .api_models import Playlist
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1
DEBOUNCE_S = 2.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([PlaylistSelect(entry.runtime_data.coordinator)])


class PlaylistSelect(PiMatrixEntity, SelectEntity):
    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "playlist")
        self._labels: dict[str, str] = {}  # playlist id -> option label
        self._revision: int | None = None
        self._loading = False
        self._timer: CALLBACK_TYPE | None = None
        self._lw_on: bool | None = None

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._refresh()

    async def async_will_remove_from_hass(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def _schedule(self) -> None:
        """Coalesce a burst of library events into one refresh."""
        if self._timer is None:
            self._timer = async_call_later(self.hass, DEBOUNCE_S, self._fire)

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
        try:
            revision = self.coordinator.data["library_revision"]
            try:
                playlists = await self.coordinator.client.playlists()
            except PiMatrixError:
                return  # retried on the next coordinator update
        finally:
            self._loading = False
        lw_on = bool(self._lw and self._lw.enabled)
        extra: list[Playlist] = []
        if lw_on:
            try:
                cat = await self.coordinator.client.lw_catalog()
                extra = [
                    {"id": p["id"], "name": p["name"], "items": []}
                    for p in cat.get("playlists", [])
                ]
            except PiMatrixError:
                pass
        self._lw_on = lw_on
        # Built-in lw-* playlists are only offered while Living Window is on.
        playlists = [p for p in playlists if lw_on or not p.get("builtin")]
        have = {p["id"] for p in playlists}
        self._revision = revision
        self._labels = _labels(playlists + [p for p in extra if p["id"] not in have])
        self.async_write_ha_state()
        if self.coordinator.data["library_revision"] != revision:
            self._schedule()  # changed while loading

    @callback
    def _handle_coordinator_update(self) -> None:
        lw_on = bool(self._lw and self._lw.enabled)
        if (
            self.coordinator.data["library_revision"] != self._revision
            or lw_on != self._lw_on
        ):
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
        pid = next((i for i, label in self._labels.items() if label == option), None)
        if pid is None:
            raise ServiceValidationError(f"Unknown playlist: {option}")
        body = dict(self.coordinator.data["panel"])
        body["content"] = {"type": "playlist", "id": pid}
        await self._put_settings("panel", self.coordinator.client.put_panel(body))  # type: ignore[arg-type]


def _labels(playlists: list[Playlist]) -> dict[str, str]:
    counts: dict[str, int] = {}
    for p in playlists:
        counts[p["name"]] = counts.get(p["name"], 0) + 1
    return {
        p["id"]: p["name"] if counts[p["name"]] == 1 else f"{p['name']} ({p['id']})"
        for p in playlists
    }
