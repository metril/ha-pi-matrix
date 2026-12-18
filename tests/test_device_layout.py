"""Living Window sub-device, stable unique ids and default-disabled entities."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .test_coordinator import fast_backoff  # noqa: F401
from .test_living_window import start

UNIT = "unit-0001"

# Unique ids as shipped before the sub-device split; they must never change,
# or existing entities lose their ids and history.
LW_UNIQUE_IDS = {
    ("switch", "living_window"),
    ("switch", "lw_adaptive_floor"),
    ("switch", "lw_night_mode"),
    ("select", "lw_world"),
    ("select", "lw_temp_unit"),
    ("select", "lw_media_player"),
    ("number", "lw_lux_low"),
    ("number", "lw_lux_high"),
    ("button", "lw_gallery_reset"),
    ("select", "lw_gallery_look"),
    ("select", "lw_clock_colon"),
    ("switch", "lw_clock_h12"),
    ("switch", "lw_clock_lead0"),
    ("switch", "lw_clock_seconds"),
    ("time", "lw_night_start"),
    ("time", "lw_night_end"),
    ("number", "lw_night_brightness"),
    ("number", "lw_dryer_typical_min"),
    ("number", "lw_pause_minutes"),
    ("number", "lw_ride_ftp_w"),
    ("button", "lw_next_scene"),
    ("button", "lw_test_card"),
    ("button", "lw_pause_events"),
    ("button", "lw_resume_events"),
    *(
        ("select", f"lw_gallery_{k}")
        for k in (
            "landscape",
            "bar_fill",
            "focus",
            "dither",
            "motion",
            "crop_aspect",
            "style",
            "downscale",
            "tone_map",
        )
    ),
    *(
        ("number", f"lw_gallery_{k}")
        for k in (
            "landscape_threshold",
            "bar_darken",
            "dither_strength",
            "min_hold_s",
            "motion_speed",
            "brightness",
            "contrast",
            "saturation",
            "warmth",
            "tint",
            "sharpen",
            "colors",
            "auto_levels_strength",
            "highlight_rolloff",
            "display_black_l",
            "reflectance",
            "peak",
        )
    ),
}
MAIN_UNIQUE_IDS = {
    ("select", "playlist"),
    ("light", "panel"),
    ("number", "brightness_cap"),
    ("switch", "auto_update"),
    ("button", "reboot"),
}
DISABLED = (
    {
        ("select", "lw_clock_colon"),
        ("switch", "lw_clock_h12"),
        ("switch", "lw_clock_lead0"),
        ("switch", "lw_clock_seconds"),
        ("number", "lw_dryer_typical_min"),
    }
    | {
        ("select", f"lw_gallery_{k}")
        for k in ("downscale", "tone_map", "dither", "crop_aspect")
    }
    | {
        ("number", f"lw_gallery_{k}")
        for k in (
            "landscape_threshold",
            "bar_darken",
            "dither_strength",
            "min_hold_s",
            "motion_speed",
            "contrast",
            "saturation",
            "warmth",
            "tint",
            "sharpen",
            "colors",
            "auto_levels_strength",
            "highlight_rolloff",
            "display_black_l",
            "reflectance",
            "peak",
        )
    }
)
ENABLED = {
    ("switch", "living_window"),
    ("switch", "lw_night_mode"),
    ("select", "lw_world"),
    ("select", "lw_gallery_style"),
    ("select", "lw_gallery_motion"),
    ("select", "lw_gallery_look"),
    ("time", "lw_night_start"),
    ("number", "lw_night_brightness"),
    ("number", "lw_ride_ftp_w"),
    ("button", "lw_next_scene"),
    ("button", "lw_pause_events"),
    ("number", "lw_gallery_brightness"),
    ("button", "lw_gallery_reset"),
}


def by_unique_id(hass, entry):
    reg = er.async_get(hass)
    return {
        (e.domain, e.unique_id): e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
    }


async def test_unique_ids_are_stable(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    for domain, key in LW_UNIQUE_IDS | MAIN_UNIQUE_IDS:
        assert (domain, f"{UNIT}_{key}") in found, (domain, key)


async def test_lw_entities_on_sub_device(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    devices = dr.async_get(hass)
    main = devices.async_get_device_by_identifier(("pi_matrix", UNIT), entry.entry_id)
    lw = devices.async_get_device_by_identifier(
        ("pi_matrix", f"{UNIT}_living_window"), entry.entry_id
    )
    assert main is not None and lw is not None
    assert lw.name == "Matrix Living Window"
    assert lw.via_device_id == main.id
    for domain, key in LW_UNIQUE_IDS:
        assert found[(domain, f"{UNIT}_{key}")].device_id == lw.id, key
    for domain, key in MAIN_UNIQUE_IDS:
        assert found[(domain, f"{UNIT}_{key}")].device_id == main.id, key


async def test_niche_photo_controls_disabled_by_default(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    for domain, key in DISABLED:
        e = found[(domain, f"{UNIT}_{key}")]
        assert e.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
    for domain, key in ENABLED:
        assert found[(domain, f"{UNIT}_{key}")].disabled_by is None, key
    assert len(DISABLED) == 25
