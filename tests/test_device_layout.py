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
    ("switch", "lw_ptp"),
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
    ("select", "strip_sample_region"),
    ("select", "strip_sample_method"),
    ("number", "strip_saturation"),
    ("number", "strip_smoothing"),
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
    lw = devices.async_get_child_device_by_identifier(
        ("pi_matrix", f"{UNIT}_living_window"), entry.entry_id
    )
    assert main is not None and lw is not None
    assert lw.name == "Living Window"
    assert lw.parent_device_id == main.id
    # A child device, not a main device, and only one of it.
    assert (
        devices.async_get_device_by_identifier(
            ("pi_matrix", f"{UNIT}_living_window"), entry.entry_id
        )
        is None
    )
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


async def test_via_device_sub_device_migrates_to_a_child_in_place(
    hass: HomeAssistant, fake_pi
):
    """An install from before child devices keeps its device id, entities, area and name."""
    from homeassistant.helpers import area_registry as ar

    from .test_coordinator import make_entry

    fake_pi.api_version = 2
    fake_pi.state["boot_id"] = "boot-1"
    entry = make_entry(hass, port=fake_pi.port)
    devices, ents = dr.async_get(hass), er.async_get(hass)
    main = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("pi_matrix", UNIT)},
        name="Matrix",
    )
    old = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("pi_matrix", f"{UNIT}_living_window")},
        name="Matrix Living Window",
        manufacturer="pi-matrix",
        model="Living Window",
        via_device_id=main.id,
    )
    area = ar.async_get(hass).async_create("Office")
    devices.async_update_device(old.id, area_id=area.id, name_by_user="My window")
    pre = ents.async_get_or_create(
        "switch",
        "pi_matrix",
        f"{UNIT}_living_window",
        config_entry=entry,
        device_id=old.id,
        suggested_object_id="matrix_living_window_enabled",
    )
    # A device from a previous HA run is not "live" in this one.
    devices._live_device_ids.clear()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    ident = ("pi_matrix", f"{UNIT}_living_window")
    child = devices.async_get_child_device_by_identifier(ident, entry.entry_id)
    assert child is not None and child.id == old.id
    assert child.parent_device_id == main.id
    assert (child.area_id, child.name_by_user) == (area.id, "My window")
    assert child.name == "Living Window"
    # No main-device twin, and no second device with this identifier.
    assert devices.async_get_device_by_identifier(ident, entry.entry_id) is None
    assert [d.id for d in devices.devices if ident in d.identifiers] == []
    assert [d.id for d in devices.child_devices if ident in d.identifiers] == [old.id]
    # The entity keeps its unique id, entity id and device.
    again = ents.async_get(pre.entity_id)
    assert again.unique_id == pre.unique_id and again.device_id == old.id
    for domain, key in LW_UNIQUE_IDS:
        assert by_unique_id(hass, entry)[(domain, f"{UNIT}_{key}")].device_id == old.id


async def test_lw_entity_ids_carry_unit_prefix(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    for domain, key in LW_UNIQUE_IDS:
        eid = found[(domain, f"{UNIT}_{key}")].entity_id
        assert eid.split(".", 1)[1].startswith("matrix_living_window_"), eid
    for domain, key in MAIN_UNIQUE_IDS:
        eid = found[(domain, f"{UNIT}_{key}")].entity_id
        assert "living_window" not in eid, eid
