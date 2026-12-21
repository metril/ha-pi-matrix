"""Options flow: one page per group, and the entity filters."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import InvalidData

from custom_components.pi_matrix import config_flow as cf
from custom_components.pi_matrix.lw_blocks import LW_ROLES

from .test_coordinator import fast_backoff  # noqa: F401
from .test_living_window import goto, save, start

PAGES = {
    "lw_basics": {"lw_weather", "lw_lights", "lw_media_players", "lw_lux_sensor"},
    "lw_laundry": {
        "lw_washer_state",
        "lw_washer_program",
        "lw_washer_elapsed",
        "lw_washer_remaining",
        "lw_washer_total",
        "lw_dryer",
    },
    "lw_air": {"lw_air_indoor", "lw_air_outdoor", "lw_air_fan"},
    "lw_energy": {"lw_house_w", "lw_circuits", "lw_ups", "lw_on_battery"},
    "lw_house": {
        "lw_alarm",
        "lw_leaks",
        "lw_garage",
        "lw_windows",
        "lw_hvac",
        "lw_calendars",
    },
    "lw_printer": {k for k in LW_ROLES if k.startswith("lw_printer_")},
    "lw_vacuum": {k for k in LW_ROLES if k.startswith("lw_vacuum")},
    "lw_ride": {k for k in LW_ROLES if k.startswith("lw_ride_")},
}

STORED = {
    "info_entities": ["sensor.a"],
    "lw_weather": "weather.w",
    "lw_dryer": "switch.d",
    "lw_house_w": "sensor.house",
    "lw_circuits": ["sensor.c1"],
    "lw_windows": ["binary_sensor.w1"],
    "lw_labels": {"sensor.c1": "C1", "binary_sensor.w1": "W1"},
}


async def configure(hass, res, data):
    return await hass.config_entries.options.async_configure(res["flow_id"], data)


async def open_page(hass, res, step):
    return await configure(hass, res, {"next_step_id": step})


def fields(res):
    return {str(k): v for k, v in res["data_schema"].schema.items()}


def suggested(res):
    return {
        str(k): k.description["suggested_value"]
        for k in res["data_schema"].schema
        if k.description
    }


def test_pages_cover_every_role_once():
    keys = [k for page in cf.LW_PAGES.values() for k in page]
    assert len(keys) == len(set(keys))
    assert set(LW_ROLES) <= set(keys)


async def test_menu_and_removed_steps(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry)
    assert res["menu_options"] == ["pages", *PAGES, "save"]
    flow = cf.PiMatrixOptionsFlow
    for step in ("living_window", "lw_mosaic", "rotation", "system", "lw_roles"):
        assert not hasattr(flow, f"async_step_{step}")


@pytest.mark.parametrize("step", PAGES)
async def test_page_fields_and_saves_only_its_keys(hass: HomeAssistant, fake_pi, step):
    entry = await start(hass, fake_pi, STORED)
    res = await goto(hass, entry, step)
    assert set(fields(res)) == PAGES[step]
    # Submitting an empty form clears this page's single fields and nothing else.
    empty = {k: [] for k, v in fields(res).items() if v.config["multiple"]}
    res = await configure(hass, res, empty)
    assert res["type"] == "menu" and res["step_id"] == "init", res
    data = (await save(hass, res))["data"]
    for key, value in STORED.items():
        if key == "lw_labels":
            continue
        if key in PAGES[step]:
            assert not data.get(key), key
        else:
            assert data[key] == value, key
    labels = dict(STORED["lw_labels"])
    if step == "lw_energy":
        del labels["sensor.c1"]
    if step == "lw_house":
        del labels["binary_sensor.w1"]
    assert data["lw_labels"] == labels
    await hass.async_block_till_done()


async def test_labels_asked_per_page(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi, STORED)
    res = await goto(hass, entry, "lw_energy")
    res = await configure(
        hass,
        res,
        {
            "lw_circuits": ["sensor.c1"],
            "lw_ups": ["sensor.u"],
            "lw_house_w": "sensor.h",
        },
    )
    assert res["step_id"] == "lw_labels"
    assert set(fields(res)) == {"sensor.c1", "sensor.u"}
    assert suggested(res)["sensor.c1"] == "C1"
    res = await configure(hass, res, {"sensor.c1": "x" * 6})
    assert res["errors"] == {"sensor.c1": "label_too_long"}
    res = await configure(hass, res, {"sensor.c1": "c9", "sensor.u": " rk "})
    assert res["step_id"] == "init"
    res = await open_page(hass, res, "lw_house")
    res = await configure(hass, res, {"lw_windows": ["binary_sensor.w1"]})
    assert set(fields(res)) == {"binary_sensor.w1"}
    res = await configure(hass, res, {})
    data = (await save(hass, res))["data"]
    assert data["lw_labels"] == {"sensor.c1": "C9", "sensor.u": "RK"}
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("step", "key"),
    [
        ("lw_energy", "lw_circuits"),
        ("lw_energy", "lw_ups"),
        ("lw_house", "lw_leaks"),
        ("lw_house", "lw_calendars"),
    ],
)
async def test_too_many_entities(hass: HomeAssistant, fake_pi, step, key):
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, step)
    domain = LW_ROLES[key][0][0]
    res = await configure(hass, res, {key: [f"{domain}.x{i}" for i in range(9)]})
    assert res["step_id"] == step
    assert res["errors"] == {key: "too_many_entities_role"}


async def test_stored_entity_outside_filter_is_kept(hass: HomeAssistant, fake_pi):
    # No device class and no unit: no filter matches these.
    opts = {"lw_house_w": "sensor.plain", "lw_leaks": ["binary_sensor.plain"]}
    hass.states.async_set("sensor.plain", "5")
    hass.states.async_set("binary_sensor.plain", "off")
    entry = await start(hass, fake_pi, opts)
    for step, key in (("lw_energy", "lw_house_w"), ("lw_house", "lw_leaks")):
        res = await goto(hass, entry, step)
        res = await configure(hass, res, {key: opts[key]})
        assert res["step_id"] == "init"
        assert (await save(hass, res))["data"][key] == opts[key]
        await hass.async_block_till_done()
    res = await goto(hass, entry, "lw_energy")
    with pytest.raises(InvalidData):
        await configure(hass, res, {"lw_house_w": "light.nope"})


def sensor(**match):
    return {"domain": ["sensor"], **match}


POWER = [sensor(device_class=["power"]), sensor(unit_of_measurement=["W"])]
TEMP = [
    sensor(device_class=["temperature"]),
    sensor(unit_of_measurement=["K", "°C", "°F"]),
]
DURATION = [
    sensor(device_class=["duration"]),
    sensor(unit_of_measurement=["d", "h", "min", "ms", "s", "w", "μs"]),
]
PM25 = [
    sensor(device_class=["pm25"]),
    sensor(unit_of_measurement=["μg/m³", "µg/m³"]),
]
FILTERED = {
    "lw_house_w": POWER,
    "lw_circuits": POWER,
    "lw_ride_power": POWER,
    "lw_ride_peak": POWER,
    "lw_printer_nozzle": TEMP,
    "lw_printer_bed": TEMP,
    "lw_washer_elapsed": DURATION,
    "lw_washer_remaining": DURATION,
    "lw_washer_total": DURATION,
    "lw_printer_remaining": DURATION,
    "lw_vacuum_time": DURATION,
    "lw_air_indoor": PM25,
    "lw_air_outdoor": PM25,
    "lw_vacuum_battery": [sensor(device_class=["battery"])],
    "lw_lux_sensor": [sensor(device_class=["illuminance"])],
    "lw_leaks": [{"domain": ["binary_sensor"], "device_class": ["moisture"]}],
    "lw_windows": [
        {
            "domain": ["binary_sensor"],
            "device_class": ["window", "door", "opening", "garage_door"],
        },
        {"domain": ["cover"], "device_class": ["window", "door"]},
    ],
    "lw_garage": [
        {"domain": ["cover"], "device_class": ["garage", "gate"]},
        {"domain": ["binary_sensor"], "device_class": ["garage_door"]},
    ],
}
# key -> (device class, a unit that must be offered)
UNITS = {
    "lw_vacuum_area": ("area", "ft²"),
    "lw_ride_speed": ("speed", "mph"),
    "lw_ride_distance": ("distance", "mi"),
}


async def test_filters(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    got = {}
    for step in PAGES:
        res = await goto(hass, entry, step)
        got.update({k: v.config for k, v in fields(res).items()})
    for key, cfg in got.items():
        if key in FILTERED:
            assert cfg["filter"] == FILTERED[key], key
        elif key in UNITS:
            cls, unit = UNITS[key]
            by_class, by_unit = cfg["filter"]
            assert by_class == sensor(device_class=[cls]), key
            assert unit in by_unit["unit_of_measurement"], key
        else:
            assert "filter" not in cfg, key
        # The top-level domain stays: it is what the server validates.
        assert cfg["domain"], key
