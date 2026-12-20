"""Reboot and shut down buttons."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Conflict, PiMatrixError
from .api_models import StepDir
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, to_ha_error
from .errors import ha_error

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    entities: list[ButtonEntity] = [
        RebootButton(entry.runtime_data.coordinator),
        ShutdownButton(entry.runtime_data.coordinator),
        StepButton(entry.runtime_data.coordinator, "previous", "prev"),
        StepButton(entry.runtime_data.coordinator, "next", "next"),
        PauseButton(entry.runtime_data.coordinator, "pause", True),
        PauseButton(entry.runtime_data.coordinator, "resume", False),
    ]
    async_add_entities(entities)


class RebootButton(PiMatrixEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    _attr_entity_category = EntityCategory.CONFIG
    _data_keys = frozenset()

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "reboot")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.reboot())


class ShutdownButton(PiMatrixEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _data_keys = frozenset()

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "shutdown")

    async def async_press(self) -> None:
        await self._send(self.coordinator.client.shutdown())


class StepButton(PiMatrixEntity, ButtonEntity):
    """Previous / next: a playlist page, a Living Window scene, or dismiss a notification."""

    _data_keys = frozenset()

    def __init__(
        self, coordinator: PiMatrixCoordinator, key: str, direction: StepDir
    ) -> None:
        super().__init__(coordinator, key)
        self._direction = direction

    async def async_press(self) -> None:
        try:
            await self.coordinator.client.display_step(self._direction)
        except Conflict as err:
            raise ha_error("nothing_to_step") from err
        except PiMatrixError as err:
            raise to_ha_error(err, self.coordinator) from err


class PauseButton(PiMatrixEntity, ButtonEntity):
    """Pause or resume the whole display (`POST /display/pause`)."""

    _data_keys = frozenset()

    def __init__(self, coordinator: PiMatrixCoordinator, key: str, on: bool) -> None:
        super().__init__(coordinator, key)
        self._on = on

    async def async_press(self) -> None:
        await self._send(
            self.coordinator.client.display_pause(
                self._on, self.coordinator.pause_minutes
            )
        )
