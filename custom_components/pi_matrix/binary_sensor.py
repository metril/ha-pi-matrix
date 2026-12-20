"""Problem binary sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity
from .sensor import fan_reading

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PiMatrixBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[Any], bool | None]
    available_fn: Callable[[Any], bool] = lambda data: True
    keys: frozenset[str] = frozenset({"stats"})


def _stat(key: str) -> Callable[[Any], bool | None]:
    return lambda data: (data.get("stats") or {}).get(key)


def _fan_fault(index: int) -> Callable[[Any], bool | None]:
    def fn(data: Any) -> bool | None:
        reading = fan_reading(data, index)
        return reading.get("fault") if reading else None

    return fn


def _fans_present(data: Any) -> bool:
    return data.get("fans") is not None


def _uv_active(data: Any) -> bool | None:
    uv = (data.get("stats") or {}).get("undervoltage")
    return uv.get("active") if uv else None


def _uv_present(data: Any) -> bool:
    return bool((data.get("stats") or {}).get("undervoltage"))


def _paused(data: Any) -> bool:
    return bool((data.get("display") or {}).get("paused"))


BINARY_SENSORS: tuple[PiMatrixBinaryDescription, ...] = (
    PiMatrixBinaryDescription(
        key="paused",
        translation_key="paused",
        value_fn=_paused,
        keys=frozenset({"display"}),
    ),
    PiMatrixBinaryDescription(
        key="under_voltage",
        translation_key="under_voltage",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=_stat("under_voltage_now"),
    ),
    PiMatrixBinaryDescription(
        key="supply_dip",
        translation_key="supply_dip",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_uv_active,
        available_fn=_uv_present,
    ),
    PiMatrixBinaryDescription(
        key="throttled",
        translation_key="throttled",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_stat("throttled_now"),
    ),
    PiMatrixBinaryDescription(
        key="fan_1_problem",
        translation_key="fan_1_problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=_fan_fault(0),
        available_fn=_fans_present,
        keys=frozenset({"fans"}),
    ),
    PiMatrixBinaryDescription(
        key="fan_2_problem",
        translation_key="fan_2_problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=_fan_fault(1),
        available_fn=_fans_present,
        keys=frozenset({"fans"}),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    c = entry.runtime_data.coordinator
    async_add_entities(PiMatrixBinarySensor(c, d) for d in BINARY_SENSORS)


class PiMatrixBinarySensor(PiMatrixEntity, BinarySensorEntity):
    entity_description: PiMatrixBinaryDescription

    def __init__(
        self, coordinator: PiMatrixCoordinator, description: PiMatrixBinaryDescription
    ) -> None:
        self._data_keys = description.keys
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        return super().available and self.entity_description.available_fn(
            self.coordinator.data
        )

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.coordinator.data)
