"""Living Window night window (start and end)."""

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixLwEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if entry.runtime_data.living_window is not None:
        c = entry.runtime_data.coordinator
        async_add_entities(
            [LwNightTime(c, "start", "21:30"), LwNightTime(c, "end", "07:00")]
        )


class LwNightTime(PiMatrixLwEntity, TimeEntity):
    """Start or end of the time the Living Window treats as night."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: PiMatrixCoordinator, field: str, default: str
    ) -> None:
        super().__init__(coordinator, f"lw_night_{field}")
        self._field = field
        self._default = default

    @property
    def native_value(self) -> time | None:
        v = self._lw.block("night").get(self._field, self._default)
        try:
            return time.fromisoformat(v)
        except TypeError, ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await self._send(
            self._lw.async_patch_settings(
                {"night": {self._field: value.strftime("%H:%M")}}
            )
        )
