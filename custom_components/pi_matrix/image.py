"""Live preview of the panel."""

import time
from datetime import datetime
from typing import Any

from homeassistant.components.image import Image, ImageEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import PiMatrixError
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1
LIBRARY_REFRESH_S = 15.0
PAGE_FLIP_MIN_S = 60.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([PreviewImage(hass, entry.runtime_data.coordinator)])


class PreviewImage(PiMatrixEntity, ImageEntity):
    """PNG of the panel; refetched only after a display or panel change."""

    _attr_content_type = "image/png"
    _data_keys = frozenset({"display", "panel", "library_revision", "info_value"})

    def __init__(self, hass: HomeAssistant, coordinator: PiMatrixCoordinator) -> None:
        PiMatrixEntity.__init__(self, coordinator, "preview")
        ImageEntity.__init__(self, hass)
        self._seen: tuple[Any, Any] = self._signature()
        self._library = (self.coordinator.data or {}).get("library_revision")
        self._page = self._page_now()
        self._info_rev = self._info_now()
        self._timer: CALLBACK_TYPE | None = None
        self._flip_at = time.monotonic()
        self._attr_image_last_updated: datetime | None = dt_util.utcnow()

    async def async_will_remove_from_hass(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def _flip_due(self) -> None:
        """Arm the throttle timer for a plain page flip, at least 60 s after the last one."""
        if self._timer is None:
            delay = max(
                LIBRARY_REFRESH_S,
                PAGE_FLIP_MIN_S - (time.monotonic() - self._flip_at),
            )
            self._timer = async_call_later(self.hass, delay, self._library_due)

    @callback
    def _invalidate(self) -> None:
        self._cached_image = None
        self._attr_image_last_updated = dt_util.utcnow()

    @callback
    def _library_due(self, _now: datetime) -> None:
        self._timer = None
        self._library = (self.coordinator.data or {}).get("library_revision")
        self._page = self._page_now()
        self._info_rev = self._info_now()
        self._flip_at = time.monotonic()
        self._invalidate()
        self.async_write_ha_state()

    def _info_now(self) -> int:
        pages = getattr(self.coordinator.config_entry.runtime_data, "info_pages", None)
        return pages.value_rev if pages is not None else 0

    def _page_now(self) -> Any:
        return ((self.coordinator.data or {}).get("display") or {}).get("page")

    def _signature(self) -> tuple[Any, Any]:
        data = self.coordinator.data or {}
        display = {k: v for k, v in (data.get("display") or {}).items() if k != "page"}
        return (display, data.get("panel"))

    @callback
    def _handle_coordinator_update(self) -> None:
        sig = self._signature()
        if sig != self._seen:
            self._seen = sig
            self._page = self._page_now()
            self._flip_at = time.monotonic()
            self._invalidate()
        elif self._timer is None and (
            (self.coordinator.data or {}).get("library_revision") != self._library
            or self._page_now() != self._page
            or self._info_now() != self._info_rev
        ):
            # Library changes and info value pushes wait 15 s; plain page flips 60 s.
            if (self.coordinator.data or {}).get(
                "library_revision"
            ) != self._library or self._info_now() != self._info_rev:
                self._timer = async_call_later(
                    self.hass, LIBRARY_REFRESH_S, self._library_due
                )
            else:
                self._flip_due()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        if self._cached_image is None:
            try:
                data = await self.coordinator.client.preview()
            except PiMatrixError:
                return None
            self._cached_image = Image(self.content_type, data)
        return self._cached_image.content
