"""Pi stats and fan sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .const import CONF_LW_RIDE_ACTIVE
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, PiMatrixLwEntity

PARALLEL_UPDATES = 0


def fan_reading(data: Any, index: int) -> dict[str, Any] | None:
    """Return fan `index` reading, or None when fans are unreported."""
    fans = (data.get("fans") or {}).get("fans") or []
    return fans[index] if index < len(fans) else None


def _fan_rpm(index: int) -> Callable[[Any], StateType]:
    def fn(data: Any) -> StateType:
        reading = fan_reading(data, index)
        rpm = reading.get("rpm") if reading else None
        return rpm

    return fn


def _stat(
    key: str, ndigits: int | None = None, zero_unknown: bool = False
) -> Callable[[Any], StateType]:
    def fn(data: Any) -> StateType:
        value = (data.get("stats") or {}).get(key)
        if zero_unknown and not value:
            return None
        if value is not None and ndigits is not None:
            return round(value, ndigits)
        return value

    return fn


def _power_limit(data: Any) -> StateType:
    scale = (data.get("power") or {}).get("scale")
    return None if scale is None else round(scale * 100, 1)


@dataclass(frozen=True, kw_only=True)
class PiMatrixSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Any], StateType]
    keys: frozenset[str] = frozenset({"stats"})


SENSORS: tuple[PiMatrixSensorDescription, ...] = (
    PiMatrixSensorDescription(
        key="fan_1_rpm",
        translation_key="fan_1_rpm",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_fan_rpm(0),
        keys=frozenset({"fans"}),
    ),
    PiMatrixSensorDescription(
        key="fan_2_rpm",
        translation_key="fan_2_rpm",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_fan_rpm(1),
        keys=frozenset({"fans"}),
    ),
    PiMatrixSensorDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_stat("temp_c", 1),
    ),
    PiMatrixSensorDescription(
        key="clock",
        translation_key="clock",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit_of_measurement=UnitOfFrequency.MEGAHERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_stat("clock_mhz", zero_unknown=True),
    ),
    PiMatrixSensorDescription(
        key="core_voltage",
        translation_key="core_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_stat("core_volts"),
    ),
    PiMatrixSensorDescription(
        key="load",
        translation_key="load",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=_stat("load_1m", 2),
    ),
    PiMatrixSensorDescription(
        key="memory",
        translation_key="memory",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_stat("mem_used_pct", 1),
    ),
    PiMatrixSensorDescription(
        key="disk",
        translation_key="disk",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_stat("disk_used_pct", 2),
    ),
    PiMatrixSensorDescription(
        key="power_limit",
        translation_key="power_limit",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_power_limit,
        keys=frozenset({"power"}),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    c = entry.runtime_data.coordinator
    entities: list[SensorEntity] = [PiMatrixSensor(c, d) for d in SENSORS]
    entities.append(TimeSourceSensor(c))
    entities.append(CurrentItemSensor(c))
    if entry.runtime_data.living_window is not None:
        entities.append(LwEventsPausedUntilSensor(c))
    if entry.runtime_data.living_window is not None and entry.options.get(
        CONF_LW_RIDE_ACTIVE
    ):
        entities.append(LwEstFtpSensor(c))
    async_add_entities(entities)


class PiMatrixSensor(PiMatrixEntity, SensorEntity):
    entity_description: PiMatrixSensorDescription

    def __init__(
        self, coordinator: PiMatrixCoordinator, description: PiMatrixSensorDescription
    ) -> None:
        self._data_keys = description.keys
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self.coordinator.data)


class TimeSourceSensor(PiMatrixEntity, SensorEntity):
    """What disciplines the unit's clock; unavailable on an OS without PTP support."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _data_keys = frozenset({"time"})

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "time_source")
        self._attr_options = ["ntp", "ptp", "none"]

    @property
    def _time(self) -> dict[str, Any]:
        return self.coordinator.data.get("time") or {}

    @property
    def _ptp(self) -> dict[str, Any]:
        return self._time.get("ptp") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._ptp.get("available"))

    @property
    def native_value(self) -> StateType:
        src = self._time.get("source")
        return src if src in ("ntp", "ptp", "none") else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        p = self._ptp
        return {
            "ptp_state": p.get("state"),
            "port_state": p.get("port_state"),
            "gm_identity": p.get("gm_identity"),
        }


def current_item(data: Any) -> str | None:
    """What the panel shows now: a notification, a Living Window scene or a playlist page."""
    d = data.get("display") or {}
    source = d.get("source")
    if source == "notification":
        return "Notification"
    playlist = d.get("playlist")
    if playlist and playlist.startswith("lw-") and source == "playlist":
        lw = data.get("lw") or {}
        parts = ["Living Window"]
        if world := lw.get("world"):
            parts.append(world)
        if (i := lw.get("loop_index")) is not None and (n := lw.get("loop_len")):
            parts.append(f"scene {i + 1}/{n}")
        return " \u00b7 ".join(parts)
    if playlist and (i := d.get("page_index")) is not None:
        return f"{playlist} \u00b7 page {i + 1}/{d.get('page_count')}"
    if source == "page":
        return d.get("page")
    return None


class CurrentItemSensor(PiMatrixEntity, SensorEntity):
    """The notification, scene or page the panel shows."""

    _data_keys = frozenset({"display", "lw"})

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "current_item")

    @property
    def native_value(self) -> StateType:
        return current_item(self.coordinator.data)


class LwEstFtpSensor(PiMatrixLwEntity, SensorEntity):
    """Estimated FTP of the current or last ride (best 20 minutes times 0.95), from the unit."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    # Availability follows the settings ("lw"); the estimate has its own key.
    _data_keys = frozenset({"lw", "lw_est_ftp"})

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_ride_est_ftp_w")

    @property
    def native_value(self) -> StateType:
        return self._lw.est_ftp_w


class LwEventsPausedUntilSensor(PiMatrixLwEntity, SensorEntity):
    """When the timed Living Window event pause ends; unknown while events are not paused.

    A time in the past never shows (a missed event, a reconnect or clock skew would
    otherwise leave a stale value): the state is rewritten the moment the pause ends.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _data_keys = frozenset({"lw"})

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_events_paused_until")
        self._unsub_expiry: CALLBACK_TYPE | None = None

    def _until(self) -> datetime | None:
        ts = (self.coordinator.data.get("lw") or {}).get("events_paused_until")
        if ts is None:
            return None
        until = datetime.fromtimestamp(ts, UTC)
        return until if until > dt_util.utcnow() else None

    @property
    def native_value(self) -> datetime | None:
        return self._until()

    def _arm(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None
        until = self._until() if self.coordinator.data else None
        if until is not None:
            self._unsub_expiry = async_track_point_in_utc_time(
                self.hass, self._expired, until
            )

    @callback
    def _expired(self, _now: datetime) -> None:
        self._unsub_expiry = None
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._arm()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._arm()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None
        await super().async_will_remove_from_hass()
