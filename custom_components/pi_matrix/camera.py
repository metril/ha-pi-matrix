"""Live preview of the panel."""

from aiohttp import web
from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import PiMatrixError
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([PreviewCamera(entry.runtime_data.coordinator)])


class PreviewCamera(PiMatrixEntity, Camera):
    """The panel as a still image and a live MJPEG stream pushed by the unit."""

    # The picture is fetched on demand; state never changes with the display.
    _data_keys = frozenset()

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        PiMatrixEntity.__init__(self, coordinator, "preview")
        Camera.__init__(self)
        self.content_type = "image/png"

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        try:
            return await self.coordinator.client.preview()
        except PiMatrixError:
            return None

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse | None:
        try:
            async with self.coordinator.client.preview_stream() as resp:
                if resp is not None:
                    return await async_aiohttp_proxy_stream(
                        self.hass,
                        request,
                        resp.content,
                        resp.headers.get("Content-Type"),
                    )
        except PiMatrixError:
            pass
        # No stream slot or an unreachable unit: poll stills instead.
        return await super().handle_async_mjpeg_stream(request)
