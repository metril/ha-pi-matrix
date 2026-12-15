"""Live preview of the panel."""

from datetime import datetime

from homeassistant.components.image import Image, ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import PiMatrixError
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([PreviewImage(hass, entry.runtime_data.coordinator)])


class PreviewImage(PiMatrixEntity, ImageEntity):
    """PNG of the panel; refetched only after a display or panel change."""

    _attr_content_type = "image/png"

    def __init__(self, hass: HomeAssistant, coordinator: PiMatrixCoordinator) -> None:
        PiMatrixEntity.__init__(self, coordinator, "preview")
        ImageEntity.__init__(self, hass)
        self._seen = self._signature()
        self._attr_image_last_updated: datetime | None = dt_util.utcnow()

    def _signature(self) -> tuple:
        data = self.coordinator.data or {}
        return (
            repr(data.get("display")),
            repr(data.get("panel")),
            data.get("library_revision"),
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        sig = self._signature()
        if sig != self._seen:
            self._seen = sig
            self._cached_image = None
            self._attr_image_last_updated = dt_util.utcnow()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        if self._cached_image is None:
            try:
                data = await self.coordinator.client.preview()
            except PiMatrixError:
                return None
            self._cached_image = Image(self.content_type, data)
        return self._cached_image.content
