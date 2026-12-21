"""Living Window sub-device, stable unique ids and default-disabled entities."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .test_coordinator import fast_backoff  # noqa: F401
from .test_living_window import start

UNIT = "unit-0001"

# Unique ids as shipped; they must never change, or existing entities lose their ids and history.
LW_UNIQUE_IDS = {
    ("switch", "living_window"),
    ("switch", "lw_night_mode"),
    ("select", "lw_world"),
    ("time", "lw_night_start"),
    ("time", "lw_night_end"),
    ("number", "lw_night_brightness"),
}
MAIN_UNIQUE_IDS = {
    ("select", "playlist"),
    ("light", "panel"),
    ("button", "reboot"),
    ("button", "pause"),
    ("button", "resume"),
    ("number", "pause_length"),
    ("binary_sensor", "paused"),
    ("sensor", "paused_until"),
}
# The exact entity set per platform (translation keys).
EXPECTED = {
    "light": {"panel", "strip"},
    "fan": {"fan_1", "fan_2"},
    "select": {"playlist", "lw_world"},
    "switch": {"living_window", "lw_night_mode"},
    "button": {
        "next",
        "pause",
        "previous",
        "reboot",
        "resume",
        "shutdown",
    },
    "number": {"lw_night_brightness", "pause_length"},
    "time": {"lw_night_start", "lw_night_end"},
    "sensor": {
        "clock",
        "core_voltage",
        "current_item",
        "disk",
        "fan_1_rpm",
        "fan_2_rpm",
        "load",
        "lw_ride_est_ftp_w",
        "memory",
        "paused_until",
        "power_limit",
        "temperature",
        "time_source",
    },
    "binary_sensor": {
        "under_voltage",
        "supply_dip",
        "throttled",
        "fan_1_problem",
        "fan_2_problem",
        "paused",
    },
    "camera": {"preview"},
    "update": {"app", "firmware"},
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


async def test_exact_entity_set_per_platform(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found: dict[str, set[str]] = {}
    for domain, uid in by_unique_id(hass, entry):
        found.setdefault(domain, set()).add(uid.removeprefix(f"{UNIT}_"))
    # The FTP estimate sensor exists only once a ride role is configured.
    expected = {**EXPECTED, "sensor": EXPECTED["sensor"] - {"lw_ride_est_ftp_w"}}
    assert found == expected
    assert sum(len(v) for v in EXPECTED.values()) == 40


async def test_retired_entities_are_removed_from_the_registry(
    hass: HomeAssistant, fake_pi
):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.pi_matrix.const import REMOVED_ENTITY_KEYS

    from .test_coordinator import make_entry

    fake_pi.api_version = 2
    fake_pi.state["boot_id"] = "boot-1"
    entry = make_entry(hass, port=fake_pi.port)
    other = make_entry(hass, port=fake_pi.port)
    ents = er.async_get(hass)
    stale = [
        ents.async_get_or_create(
            platform, "pi_matrix", f"{UNIT}_{key}", config_entry=entry
        ).entity_id
        for platform, keys in REMOVED_ENTITY_KEYS.items()
        for key in keys
    ]
    assert len(stale) == 55
    # Another entry's entity with a removed key, a user-owned lookalike and a kept key stay.
    foreign = ents.async_get_or_create(
        "number", "pi_matrix", "unit-0002_brightness_cap", config_entry=other
    ).entity_id
    unknown = ents.async_get_or_create(
        "number", "pi_matrix", f"{UNIT}_something_else", config_entry=entry
    ).entity_id
    other_platform = ents.async_get_or_create(
        "sensor", "pi_matrix", f"{UNIT}_brightness_cap", config_entry=entry
    ).entity_id
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert all(ents.async_get(e) is None for e in stale)
    assert ents.async_get(foreign) is not None
    assert ents.async_get(unknown) is not None
    assert ents.async_get(other_platform) is not None
    assert ents.async_get("light.matrix_panel") is not None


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


async def test_pause_entities_are_on_the_main_device_with_plain_ids(
    hass: HomeAssistant, fake_pi
):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    ids = {
        key: found[(dom, f"{UNIT}_{key}")].entity_id
        for dom, key in MAIN_UNIQUE_IDS
        if key in {"pause", "resume", "pause_length", "paused", "paused_until"}
    }
    assert ids == {
        "pause": "button.matrix_pause",
        "resume": "button.matrix_resume",
        "pause_length": "number.matrix_pause_length",
        "paused": "binary_sensor.matrix_paused",
        "paused_until": "sensor.matrix_paused_until",
    }


async def test_lw_entity_ids_carry_unit_prefix(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    found = by_unique_id(hass, entry)
    for domain, key in LW_UNIQUE_IDS:
        eid = found[(domain, f"{UNIT}_{key}")].entity_id
        assert eid.split(".", 1)[1].startswith("matrix_living_window_"), eid
    for domain, key in MAIN_UNIQUE_IDS:
        eid = found[(domain, f"{UNIT}_{key}")].entity_id
        assert "living_window" not in eid, eid
