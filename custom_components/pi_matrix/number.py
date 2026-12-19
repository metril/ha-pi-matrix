"""Panel brightness cap."""

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.const import (
    LIGHT_LUX,
    PERCENTAGE,
    EntityCategory,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import LwEntity, PiMatrixEntity, PiMatrixLwEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[NumberEntity] = [
        BrightnessCapNumber(coordinator),
        StripSaturationNumber(coordinator),
        StripSmoothingNumber(coordinator),
    ]
    if entry.runtime_data.living_window is not None:
        entities += [
            LwNightBrightnessNumber(coordinator),
            LwDryerTypicalNumber(coordinator),
            LwFtpNumber(coordinator),
            LwPauseMinutesNumber(coordinator),
            LwLuxNumber(coordinator, "lux_low", 3.0),
            LwLuxNumber(coordinator, "lux_high", 25.0),
            *(LwGalleryNumber(coordinator, *a) for a in GALLERY_NUMBERS),
        ]
    async_add_entities(entities)


class BrightnessCapNumber(PiMatrixEntity, NumberEntity):
    _data_keys = frozenset({"panel"})
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "brightness_cap")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data["panel"].get("brightness_cap")

    async def async_set_native_value(self, value: float) -> None:
        await self._patch("panel", {"brightness_cap": int(value)})


class StripSaturationNumber(PiMatrixEntity, NumberEntity):
    """Colour boost for the strip's scene effect (1.0 = as sampled)."""

    _data_keys = frozenset({"strip"})
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0.0
    _attr_native_max_value = 2.0
    _attr_native_step = 0.05
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "strip_saturation")

    @property
    def available(self) -> bool:
        return super().available and "saturation" in self.coordinator.data["strip"]

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data["strip"].get("saturation")

    async def async_set_native_value(self, value: float) -> None:
        await self._patch("strip", {"saturation": float(value)})


class StripSmoothingNumber(PiMatrixEntity, NumberEntity):
    """How slowly the strip's scene effect follows the display."""

    _data_keys = frozenset({"strip"})
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 2000
    _attr_native_step = 50
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "strip_smoothing")

    @property
    def available(self) -> bool:
        return super().available and "smoothing_ms" in self.coordinator.data["strip"]

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data["strip"].get("smoothing_ms")

    async def async_set_native_value(self, value: float) -> None:
        await self._patch("strip", {"smoothing_ms": int(value)})


class LwLuxNumber(LwEntity, NumberEntity):
    """Lux at which the adaptive Living Window floor reaches its night or day value."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0.1
    _attr_native_max_value = 100000
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PiMatrixCoordinator, field: str, default: float):
        super().__init__(coordinator, f"lw_{field}")
        self._field = field
        self._default = default

    @property
    def native_value(self) -> float | None:
        return self._lw.floor.get(self._field, self._default)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(self._lw.async_patch_settings({"floor": {self._field: value}}))


# field, min, max, step, default, unit
GALLERY_NUMBERS = [
    ("landscape_threshold", 1.0, 2.0, 0.05, 1.2, None),
    ("bar_darken", 0, 80, 1, 40, PERCENTAGE),
    ("dither_strength", 0.0, 1.0, 0.05, 1.0, None),
    ("min_hold_s", 0, 3600, 1, 0, UnitOfTime.SECONDS),
    ("motion_speed", 0.25, 4.0, 0.05, 1.0, None),
    ("brightness", -0.2, 0.2, 0.01, 0.0, None),
    ("contrast", 0.5, 1.5, 0.05, 1.0, None),
    ("saturation", 0.0, 2.0, 0.05, 1.0, None),
    ("warmth", -1.0, 1.0, 0.05, 0.0, None),
    ("tint", -1.0, 1.0, 0.05, 0.0, None),
    ("sharpen", 0.0, 1.0, 0.05, 0.3, None),
    ("colors", 8, 64, 1, 24, None),
    ("auto_levels_strength", 0.0, 1.0, 0.05, 1.0, None),
    ("highlight_rolloff", 0.0, 1.0, 0.05, 0.0, None),
    ("display_black_l", 0.0, 0.4, 0.01, 0.12, None),
    ("reflectance", 0.0, 0.3, 0.01, 0.05, None),
    ("peak", 0.3, 1.0, 0.05, 1.0, None),
]
# Everything else is a niche control: off by default on new installs.
ENABLED_NUMBERS = {"brightness"}
# Photo fine-tuning fields are sliders; the rest are boxes.
SLIDERS = {a[0] for a in GALLERY_NUMBERS[5:]}


class LwGalleryNumber(PiMatrixLwEntity, NumberEntity):
    """One number in the gallery settings group."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: PiMatrixCoordinator,
        field: str,
        lo: float,
        hi: float,
        step: float,
        default: float,
        unit: str | None,
    ) -> None:
        super().__init__(coordinator, f"lw_gallery_{field}")
        self._field = field
        self._default = default
        self._attr_native_min_value = lo
        self._attr_native_max_value = hi
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_entity_registry_enabled_default = field in ENABLED_NUMBERS
        self._int = isinstance(default, int)
        self._attr_mode = NumberMode.SLIDER if field in SLIDERS else NumberMode.BOX

    @property
    def native_value(self) -> float | None:
        return self._lw.gallery.get(self._field, self._default)

    async def async_set_native_value(self, value: float) -> None:
        v = int(value) if self._int else float(value)
        await self._send(self._lw.async_patch_settings({"gallery": {self._field: v}}))


class LwNightBrightnessNumber(PiMatrixLwEntity, NumberEntity):
    """How dim scenes get during the night window."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_night_brightness")

    @property
    def native_value(self) -> float | None:
        return self._lw.block("night").get("brightness_pct", 15)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(
            self._lw.async_patch_settings({"night": {"brightness_pct": int(value)}})
        )


class LwDryerTypicalNumber(PiMatrixLwEntity, NumberEntity):
    """Typical dryer run, used to estimate when it finishes (off by default)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_native_min_value = 1
    _attr_native_max_value = 600
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_dryer_typical_min")

    @property
    def native_value(self) -> float | None:
        return self._lw.settings.get("dryer_typical_min", 60)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(
            self._lw.async_patch_settings({"dryer_typical_min": int(value)})
        )


class LwFtpNumber(PiMatrixLwEntity, NumberEntity):
    """Functional threshold power: the Ride scene's power zones are fractions of it."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 50
    _attr_native_max_value = 1000
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_ride_ftp_w")

    @property
    def native_value(self) -> float | None:
        return self._lw.block("ride").get("ftp_w", 200)

    async def async_set_native_value(self, value: float) -> None:
        await self._send(self._lw.async_patch_settings({"ride": {"ftp_w": int(value)}}))


class LwPauseMinutesNumber(PiMatrixLwEntity, RestoreNumber):
    """Length of the next "pause events" press. Lives in Home Assistant only."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 1
    _attr_native_max_value = 1440
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PiMatrixCoordinator) -> None:
        super().__init__(coordinator, "lw_pause_minutes")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value:
            self._lw.pause_minutes = int(last.native_value)

    @property
    def native_value(self) -> float | None:
        return self._lw.pause_minutes

    async def async_set_native_value(self, value: float) -> None:
        self._lw.pause_minutes = int(value)
        self.async_write_ha_state()
