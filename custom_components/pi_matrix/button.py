"""Reboot and shut down buttons."""

from typing import Any

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, PiMatrixLwEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    entities: list[ButtonEntity] = [
        RebootButton(entry.runtime_data.coordinator),
        ShutdownButton(entry.runtime_data.coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        c = entry.runtime_data.coordinator
        entities += [
            GalleryResetButton(c),
            *(LwControlButton(c, *a) for a in CONTROL_BUTTONS),
        ]
    async_add_entities(entities)


class RebootButton(PiMatrixEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.reboot())


class ShutdownButton(PiMatrixEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "shutdown")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.shutdown())


class GalleryResetButton(PiMatrixEntity, ButtonEntity):
    """Put every gallery setting back to its default."""

    _lw_device = True

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_gallery_reset")

    @property
    def available(self) -> bool:
        lw = self.coordinator.config_entry.runtime_data.living_window
        return super().available and bool(lw.enabled)

    async def async_press(self) -> None:
        lw = self.coordinator.config_entry.runtime_data.living_window
        await self._send(lw.async_reset_gallery())


# key, action, default enabled
CONTROL_BUTTONS = [
    ("lw_next_scene", "next_scene", True),
    ("lw_test_card", "test_card", True),
    ("lw_pause_events", "pause_events", True),
    ("lw_resume_events", "resume_events", True),
]
TEST_CARD = "seam"  # panel seam alignment card


class LwControlButton(PiMatrixLwEntity, ButtonEntity):
    """Next scene, test card and event pause/resume (`POST /lw/control`)."""

    def __init__(
        self, coordinator: PiMatrixCoordinator, key: str, action: str, enabled: bool
    ) -> None:
        super().__init__(coordinator, key)
        self._action = action
        self._attr_entity_registry_enabled_default = enabled

    def _body(self) -> dict[str, Any]:
        match self._action:
            case "test_card":
                return {"action": "test_card", "id": TEST_CARD}
            case "pause_events":
                return {
                    "action": "pause_events",
                    "on": True,
                    "minutes": self._lw.pause_minutes,
                }
            case "resume_events":
                return {"action": "pause_events", "on": False}
        return {"action": self._action}

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.lw_control(self._body()))
