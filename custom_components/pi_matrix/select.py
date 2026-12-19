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
from .const import CONF_LW_MEDIA_PLAYERS
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import LwEntity, PiMatrixEntity, PiMatrixLwEntity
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
        StripSampleSelect(coordinator, "sample_region", SAMPLE_REGIONS),
        StripSampleSelect(coordinator, "sample_method", SAMPLE_METHODS),
    ]
    if entry.runtime_data.living_window is not None:
        entities += [
            LwWorldSelect(coordinator),
            LwTempUnitSelect(coordinator),
            LwMediaPlayerSelect(coordinator),
            LwLookSelect(coordinator),
            LwClockColonSelect(coordinator),
            *(LwGallerySelect(coordinator, *a) for a in GALLERY_SELECTS),
        ]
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


SAMPLE_REGIONS = ["auto", "bottom", "lower_third", "full"]
SAMPLE_METHODS = ["mean", "vivid", "dominant"]


class StripSampleSelect(PiMatrixEntity, SelectEntity):
    """Where on the display, and how, the strip's scene effect picks its colour."""

    _data_keys = frozenset({"strip"})
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: PiMatrixCoordinator,
        field: str,
        options: list[str],
    ) -> None:
        super().__init__(coordinator, f"strip_{field}")
        self._field = field
        self._attr_options = options

    @property
    def available(self) -> bool:
        return super().available and self._field in self.coordinator.data["strip"]

    @property
    def current_option(self) -> str | None:
        v = self.coordinator.data["strip"].get(self._field)
        return v if v in self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        await self._patch("strip", {self._field: option})


ROTATION = "rotation"
DEFAULT_ROTATION_MODE = "daily_shuffle"
TEMP_UNITS = ["auto", "c", "f"]
COLON_OPTIONS = ["steady", "blink"]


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


class LwTempUnitSelect(_LwSelect):
    _attr_options = TEMP_UNITS

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_temp_unit")

    @property
    def current_option(self) -> str:
        return self._lw.settings.get("temp_unit") or "auto"

    async def async_select_option(self, option: str) -> None:
        await self._send(self._lw.async_patch_settings({"temp_unit": option}))


class LwMediaPlayerSelect(LwEntity, SelectEntity):
    """Primary media player: moves it to the front of the configured list."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_media_player")

    @property
    def options(self) -> list[str]:
        return self._lw.media_players

    @property
    def current_option(self) -> str | None:
        players = self._lw.media_players
        return players[0] if players else None

    async def async_select_option(self, option: str) -> None:
        players = self._lw.media_players
        if option not in players:
            raise invalid("unknown_media_player", option=option)
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_LW_MEDIA_PLAYERS: [option, *[p for p in players if p != option]],
            },
        )
        self.async_write_ha_state()


GALLERY_SELECTS = [
    ("landscape", ["crop", "fit"], "crop"),
    ("bar_fill", ["blur", "solid_dominant", "black"], "blur"),
    ("focus", ["auto", "center", "top", "upper_third"], "auto"),
    ("style", ["pixel_art", "faithful"], "pixel_art"),
    ("downscale", ["area", "feature"], "area"),
    ("tone_map", ["mantiuk_simple", "reinhard", "aces", "hable"], "mantiuk_simple"),
    ("dither", ["bayer", "blue_noise", "floyd_steinberg", "none"], "bayer"),
    ("motion", ["off", "ken_burns", "follow_mosaic"], "off"),
    ("portrait_crop_aspect", ["1:1", "4:5", "3:4"], "1:1"),
]


# Niche photo controls: off by default on new installs (web has them under folds).
DISABLED_SELECTS = {"downscale", "tone_map", "dither", "portrait_crop_aspect"}


class LwGallerySelect(_LwSelect):
    """One choice in the gallery settings group."""

    def __init__(
        self,
        coordinator: PiMatrixCoordinator,
        field: str,
        options: list[str],
        default: str,
    ) -> None:
        key = "crop_aspect" if field == "portrait_crop_aspect" else field
        super().__init__(coordinator, f"lw_gallery_{key}")
        self._field = field
        self._default = default
        self._attr_options = options
        self._attr_entity_registry_enabled_default = field not in DISABLED_SELECTS

    @property
    def current_option(self) -> str:
        v = self._lw.gallery.get(self._field, self._default)
        return v if v in self._attr_options else self._default

    async def async_select_option(self, option: str) -> None:
        await self._send(
            self._lw.async_patch_settings({"gallery": {self._field: option}})
        )


class LwLookSelect(_LwSelect):
    """Photo look preset; the presets themselves come from the unit."""

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_gallery_look")
        self._looks: list[str] = []
        self._loading = False
        self._loaded = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._lw.enabled:
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._load(), "pi_matrix lw looks"
            )

    async def _load(self) -> None:
        self._loading = True
        try:
            cat = await self._lw.async_catalog()
            self._looks = [x["id"] for x in cat.get("looks", [])]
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
        if self._lw.enabled and not self._looks and not self._loading:
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._load(), "pi_matrix lw looks"
            )
        super()._handle_coordinator_update()

    @property
    def options(self) -> list[str]:
        return self._looks

    @property
    def current_option(self) -> str | None:
        look = self._lw.gallery.get("look", "pixel_art")
        return look if look in self._looks else None

    async def async_select_option(self, option: str) -> None:
        if not self._loaded:
            raise ha_error("options_loading")
        if option not in self._looks:
            raise invalid("unknown_look", option=option)
        await self._send(self._lw.async_patch_settings({"gallery": {"look": option}}))


class LwClockColonSelect(_LwSelect):
    _attr_options = COLON_OPTIONS
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_clock_colon")

    @property
    def current_option(self) -> str:
        return self._lw.block("clock").get("colon") or "steady"

    async def async_select_option(self, option: str) -> None:
        await self._send(self._lw.async_patch_settings({"clock": {"colon": option}}))
