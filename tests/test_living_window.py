"""Living Window integration tests (no real timers)."""

import asyncio
from datetime import datetime, timedelta

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix.api import PiMatrixError
from custom_components.pi_matrix.living_window import (
    CALENDAR_EVERY,
    DEBOUNCE_S,
    FULL_EVERY,
    KEEPALIVE_EVERY,
    RIDE_END_READ_S,
    RIDE_KEEPALIVE_EVERY,
)
from custom_components.pi_matrix.lw_blocks import (
    art_key,
    assign_labels,
    calendar_block,
    default_initials,
    default_label,
    energy_block,
    house_block,
    lights_value,
    lux_block,
    media_block,
    pick_player,
    printer_block,
    ride_block,
    vacuum_block,
    washer_block,
    weather_block,
)

from .ha import CLOCK, MockConfigEntry, async_fire_time_changed
from .test_controls import calls
from .test_coordinator import fast_backoff, make_entry, until  # noqa: F401

WX = "weather.test_home"
LIGHTS = "light.test_porch"
NOW = datetime(2030, 6, 15, 12, 0, tzinfo=dt_util.UTC)


def fire(hass, secs):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=secs))


def flush(hass, gap=5.0):
    """Fire past a held change's gap and then its debounce."""
    fire(hass, gap + 0.1)
    fire(hass, gap + DEBOUNCE_S + 0.2)


def wx_state(state="rainy", **attrs):
    base = {
        "temperature": 54.0,
        "temperature_unit": "°F",
        "wind_speed": 10.0,
        "wind_speed_unit": "km/h",
        "wind_bearing": "S",
    }
    return State(WX, state, {**base, **attrs})


def test_weather_normalization():
    daily = [
        {"datetime": "2030-06-15T12:00:00+00:00", "temperature": 70, "templow": 50},
        {
            "datetime": "2030-06-16T12:00:00+00:00",
            "condition": "sunny",
            "temperature": 60,
        },
    ]
    hourly = [
        {"datetime": "2030-06-15T08:00:00+00:00", "temperature": 1},  # past
        *[
            {
                "datetime": f"2030-06-15T{12 + i:02d}:00:00+00:00",
                "condition": "cloudy",
                "temperature": 50,
                "wind_speed": 16.09344,
                "precipitation_probability": 40,
            }
            for i in range(10)
        ],
    ]
    b = weather_block(wx_state(), hourly, daily, "°C", NOW)
    assert b["condition"] == "rainy"
    assert b["temp_c"] == 12.2
    assert b["wind_mph"] == 6.2 and b["wind_bearing"] == 180.0
    assert b["today"] == {"hi_c": 21.1, "lo_c": 10.0}
    assert b["tomorrow"] == {"condition": "sunny", "hi_c": 15.6}
    assert len(b["hourly"]) == 8 and b["hourly"][0]["temp_c"] == 10.0
    assert b["hourly"][0]["wind_mph"] == 10.0 and b["hourly"][0]["precip_prob"] == 40


def test_unknown_values_are_null():
    assert weather_block(None, [], [], "°C", NOW) is None
    assert weather_block(State(WX, "unavailable"), [], [], "°C", NOW) is None
    b = weather_block(wx_state(temperature=None, wind_bearing=None), [], [], "°C", NOW)
    assert b["temp_c"] is None and b["wind_bearing"] is None
    assert "hourly" not in b
    assert lights_value(State(LIGHTS, "on")) is True
    assert lights_value(State(LIGHTS, "off")) is False
    assert lights_value(State(LIGHTS, "unavailable")) is None
    assert lights_value(None) is None


@pytest.fixture
def forecasts(hass):
    seen = []

    async def handler(call):
        seen.append(call.data["type"])
        if call.data["type"] == "hourly":
            f = [
                {
                    "datetime": dt_util.utcnow().isoformat(),
                    "condition": "cloudy",
                    "temperature": 20,
                }
            ]
        else:
            f = []
        return {call.data["entity_id"]: {"forecast": f}}

    hass.services.async_register(
        "weather", "get_forecasts", handler, supports_response="only"
    )
    return seen


async def enable_disabled(hass, entry):
    """Turn on the entities that are disabled by default, then reload."""
    reg = er.async_get(hass)
    for e in er.async_entries_for_config_entry(reg, entry.entry_id):
        if e.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
            reg.async_update_entity(e.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def catalog_loaded(hass, entry):
    """The selects load the catalog in the background; wait for it."""
    lw = entry.runtime_data.living_window
    if lw is not None:
        for _ in range(500):
            if lw._catalog is not None or (lw.settings and not lw.enabled):
                break
            await asyncio.sleep(0.01)
            await hass.async_block_till_done()
        await hass.async_block_till_done()


async def start(hass, fake_pi, options=None, api=2, enable=False, legacy=False):
    """Set up the entry; `legacy` makes the fake an older unit (no `settings_patch`)."""
    fake_pi.settings_patch = not legacy
    fake_pi.api_version = api
    fake_pi.state["boot_id"] = "boot-1"
    entry = make_entry(hass, port=fake_pi.port)
    hass.config_entries.async_update_entry(entry, options=options or {})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await catalog_loaded(hass, entry)
    if enable:
        await enable_disabled(hass, entry)
        await catalog_loaded(hass, entry)
    return entry


async def settle(hass):
    """Wait until the forwarder has no task in flight."""
    await hass.async_block_till_done()
    lw = hass.config_entries.async_entries("pi_matrix")[0].runtime_data.living_window
    for _ in range(50):
        if not lw._tasks:
            break
        await asyncio.wait(list(lw._tasks), timeout=0.2)
    assert not lw._tasks, [t.get_coro() for t in lw._tasks]
    await hass.async_block_till_done()


async def goto(hass, entry, *path):
    """Open the options flow and follow menu choices down to a step."""
    res = await hass.config_entries.options.async_init(entry.entry_id)
    for nxt in path:
        res = await hass.config_entries.options.async_configure(
            res["flow_id"], {"next_step_id": nxt}
        )
    return res


async def save(hass, res):
    """From any menu level, go back to the top menu and save."""
    if res["step_id"] == "living_window":
        res = await hass.config_entries.options.async_configure(
            res["flow_id"], {"next_step_id": "init"}
        )
    assert res["type"] == "menu" and res["step_id"] == "init", res
    return await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "save"}
    )


OPTS = {"lw_weather": WX, "lw_lights": LIGHTS}


async def test_full_put_on_setup_and_debounced_patch(
    hass: HomeAssistant, fake_pi, forecasts
):
    hass.states.async_set(WX, "sunny", {"temperature": 20, "temperature_unit": "°C"})
    hass.states.async_set(LIGHTS, "on")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, OPTS)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]
    assert put["lights_on"] is True and put["weather"]["condition"] == "sunny"
    assert put["weather"]["hourly"][0]["condition"] == "cloudy"
    assert "site" in put
    assert put["units"] == {"temp": "c"}
    assert "temp_unit" not in fake_pi.lw_settings

    hass.states.async_set(LIGHTS, "off")
    hass.states.async_set(LIGHTS, "on")
    hass.states.async_set(LIGHTS, "off")
    await hass.async_block_till_done()
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: calls(fake_pi, "PATCH", "/lw/state"))
    assert calls(fake_pi, "PATCH", "/lw/state") == [{"lights_on": False}]

    hass.states.async_set(LIGHTS, "unavailable")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(calls(fake_pi, "PATCH", "/lw/state")) == 2)
    assert calls(fake_pi, "PATCH", "/lw/state")[1] == {"lights_on": None}
    assert "lights_on" not in fake_pi.lw_state


async def test_periodic_and_boot_id_pushes(hass: HomeAssistant, fake_pi, forecasts):
    fake_pi.lw_settings["enabled"] = True
    hass.states.async_set(WX, "sunny")
    entry = await start(hass, fake_pi, {"lw_weather": WX})
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) == 1)
    n = len(forecasts)
    fire(hass, FULL_EVERY.total_seconds() + 1)  # the one refresh path: the full push
    await until(hass, lambda: len(forecasts) > n)
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) == 2)
    # The refreshed forecast is unchanged, so nothing is re-sent.
    await settle(hass)
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    fire(hass, 3 * FULL_EVERY.total_seconds() + 5)
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) == 3)

    # same boot_id on reconnect: no extra full push
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.ws_attempts >= 2)
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "PUT", "/lw/state")) == 3
    # new boot_id: full push
    fake_pi.state["boot_id"] = "boot-2"
    await fake_pi.drop_ws()
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) == 4)
    assert entry.runtime_data.living_window is not None


async def test_not_started_on_old_api(hass: HomeAssistant, fake_pi, forecasts):
    hass.states.async_set(WX, "sunny")
    entry = await start(hass, fake_pi, OPTS, api=1)
    assert entry.runtime_data.living_window is None
    assert not [c for c in fake_pi.calls if c[1].startswith("/lw/")]
    assert hass.states.get("switch.matrix_living_window_enabled") is None


async def test_no_forwarder_without_entities(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    entry = await start(hass, fake_pi)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]
    assert "weather" not in put and "lights_on" not in put
    # A current unit sends its settings in the `full` event: nothing to read.
    assert entry.runtime_data.living_window.enabled is True
    assert not calls(fake_pi, "GET", "/lw/settings")


async def test_no_forwarder_without_entities_legacy_unit_reads_settings(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings["enabled"] = True
    entry = await start(hass, fake_pi, legacy=True)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    assert entry.runtime_data.living_window.enabled is True
    assert calls(fake_pi, "GET", "/lw/settings")


async def test_switch_and_select(hass: HomeAssistant, fake_pi, forecasts):
    await start(hass, fake_pi)
    sw = "switch.matrix_living_window_enabled"
    assert hass.states.get(sw).state == "off"
    sel = "select.matrix_playlist"
    assert "Living Window" not in hass.states.get(sel).attributes["options"]
    fake_pi.lw_settings["extra"] = 1  # preserved by read-modify-write
    # disabled: site/unit are not written
    assert calls(fake_pi, "PUT", "/lw/settings") == []
    assert "temp_unit" not in fake_pi.lw_settings
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": sw}, blocking=True
    )
    assert fake_pi.lw_settings["enabled"] is True and fake_pi.lw_settings["extra"] == 1
    assert "temp_unit" not in fake_pi.lw_settings
    await until(hass, lambda: hass.states.get(sw).state == "on")
    fire(hass, 3)
    await until(
        hass, lambda: "Living Window" in hass.states.get(sel).attributes["options"]
    )
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": sw}, blocking=True
    )
    fire(hass, 3)
    await until(
        hass, lambda: "Living Window" not in hass.states.get(sel).attributes["options"]
    )


async def test_options_flow_time_servers(hass: HomeAssistant, fake_pi, forecasts):
    fake_pi.lw_settings = {
        "enabled": False,
        "time": {"primary": ["a.test"], "backup": [], "dhcp_backups": True},
    }
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "system")
    assert res["type"] == "form" and res["step_id"] == "system"
    keys = {str(k) for k in res["data_schema"].schema}
    assert keys == {"lw_time_primary", "lw_time_backup", "lw_dhcp_backups"}

    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_time_primary": list("abcde")}
    )
    assert res["errors"] == {"lw_time_primary": "too_many_primary"}

    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            "lw_time_primary": ["n1.test"],
            "lw_time_backup": ["n2.test", "n3.test"],
            "lw_dhcp_backups": False,
        },
    )
    assert res["type"] == "menu" and res["step_id"] == "init"
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "living_window"}
    )
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "lw_basics"}
    )
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_weather": WX}
    )
    assert res["step_id"] == "living_window"
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    assert res["data"] == {"lw_weather": WX, "lw_media_players": []}
    assert fake_pi.lw_settings["time"] == {
        "primary": ["n1.test"],
        "backup": ["n2.test", "n3.test"],
        "dhcp_backups": False,
    }
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()


async def test_options_flow_mosaic_gallery_round_trip(
    hass: HomeAssistant, fake_pi, forecasts
):
    fake_pi.lw_settings = {
        "enabled": True,
        "time": {"primary": [], "backup": [], "dhcp_backups": True},
    }
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "living_window", "lw_mosaic")
    keys = {str(k) for k in res["data_schema"].schema}
    assert {
        "lw_mosaic_url",
        "lw_mosaic_group",
        "lw_mosaic_endpoint",
        "lw_mosaic_key",
        "lw_gallery_palette",
        "lw_gallery_dither",
        "lw_gallery_portrait",
        "lw_gallery_auto_levels",
        "lw_image_hosts",
    } <= keys
    # The key field is a password selector.
    sel = next(
        v for k, v in res["data_schema"].schema.items() if str(k) == "lw_mosaic_key"
    )
    assert sel.config["type"] == "password"
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_image_hosts": list("abcdefghi")}
    )
    assert res["errors"] == {"lw_image_hosts": "too_many_hosts"}
    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            "lw_mosaic_url": "http://mosaic.invalid:8000/",
            "lw_mosaic_group": "grp1",
            "lw_mosaic_endpoint": "pi-matrix",
            "lw_mosaic_key": "sk_secret_value",
            "lw_gallery_palette": "fixed",
            "lw_gallery_dither": "floyd_steinberg",
            "lw_gallery_portrait": "skip",
            "lw_gallery_auto_levels": False,
            "lw_image_hosts": ["cdn.invalid"],
        },
    )
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    # Neither the key nor the unit-side settings are kept in the entry options.
    assert "sk_secret_value" not in str(res["data"])
    assert not any(k.startswith(("lw_mosaic", "lw_gallery")) for k in res["data"])
    s = fake_pi.lw_settings
    assert s["enabled"] is True
    assert s["mosaic"] == {
        "base_url": "http://mosaic.invalid:8000",
        "group_id": "grp1",
        "endpoint_id": "pi-matrix",
        "has_api_key": True,
    }
    assert fake_pi.lw_key == "sk_secret_value"
    assert s["gallery"] == {
        "palette": "fixed",
        "dither": "floyd_steinberg",
        "portrait": "skip",
        "auto_levels": False,
    }
    assert s["images"]["allowed_hosts"] == ["cdn.invalid"]
    await hass.async_block_till_done()

    # Reopen: current values are the defaults, a blank key keeps the stored one, no write.
    res = await goto(hass, entry, "living_window", "lw_mosaic")
    defaults = {
        str(k): k.default()
        for k in res["data_schema"].schema
        if k.default is not vol.UNDEFINED
    }
    assert defaults["lw_mosaic_group"] == "grp1"
    assert defaults["lw_gallery_palette"] == "fixed"
    assert defaults["lw_gallery_portrait"] == "skip"
    assert defaults["lw_gallery_auto_levels"] is False
    n = len([c for c in fake_pi.calls if c[0] == "PUT" and c[1] == "/lw/settings"])
    res = await hass.config_entries.options.async_configure(res["flow_id"], {})
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    assert (
        len([c for c in fake_pi.calls if c[0] == "PUT" and c[1] == "/lw/settings"]) == n
    )
    assert fake_pi.lw_key == "sk_secret_value"
    # A new key replaces it; the endpoint name is editable.
    res = await goto(hass, entry, "living_window", "lw_mosaic")
    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {"lw_mosaic_key": "sk_new", "lw_mosaic_endpoint": "kitchen"},
    )
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    assert fake_pi.lw_key == "sk_new"
    assert fake_pi.lw_settings["mosaic"]["endpoint_id"] == "kitchen"
    await hass.async_block_till_done()


async def test_options_flow_mosaic_sends_nothing_while_disabled(
    hass: HomeAssistant, fake_pi, forecasts
):
    entry = await start(hass, fake_pi)  # enabled is False
    res = await goto(hass, entry, "living_window")
    assert res["type"] == "menu"
    assert "lw_mosaic" not in res["menu_options"]
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    assert "mosaic" not in fake_pi.lw_settings
    assert fake_pi.lw_key == ""
    await hass.async_block_till_done()


async def test_options_flow_invalid_server(hass: HomeAssistant, fake_pi, forecasts):
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "system")
    orig = fake_pi._lw

    def boom(path, method, body):
        if method == "PUT":
            import aiohttp.web as w

            return w.json_response(
                {"field": "time.primary", "message": "bad"}, status=422
            )
        return orig(path, method, body)

    fake_pi._lw = boom
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_time_primary": ["bad host"]}
    )
    assert res["errors"] == {"base": "invalid_time_server"}


async def test_units_follow_core_config(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    await hass.config.async_update(unit_system="us_customary")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(
        hass, lambda: {"units": {"temp": "f"}} in calls(fake_pi, "PATCH", "/lw/state")
    )


async def test_world_and_unit_selects(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {
        "enabled": True,
        "rotation": {"mode": "season", "pool": ["x"]},
    }
    await start(hass, fake_pi)
    world, unit = "select.matrix_living_window_world", None
    unit = "select.matrix_living_window_temperature_unit"
    await until(hass, lambda: hass.states.get(world).attributes.get("options"))
    assert hass.states.get(world).attributes["options"] == [
        "rotation",
        "lakeside",
        "harbor",
    ]
    assert hass.states.get(world).state == "rotation"
    assert hass.states.get(unit).state == "auto"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": world, "option": "harbor"},
        blocking=True,
    )
    assert fake_pi.lw_settings["rotation"] == {
        "mode": "fixed",
        "fixed_world": "harbor",
        "pool": ["x"],
    }
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": world, "option": "rotation"},
        blocking=True,
    )
    assert fake_pi.lw_settings["rotation"]["mode"] == "season"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": unit, "option": "f"}, blocking=True
    )
    assert fake_pi.lw_settings["temp_unit"] == "f"
    fake_pi.lw_settings["enabled"] = False
    await hass.services.async_call(
        "select", "select_option", {"entity_id": unit, "option": "c"}, blocking=True
    )


async def test_media_players_option_and_primary_select(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "living_window", "lw_basics")
    assert "lw_media_players" in {str(k) for k in res["data_schema"].schema}
    hass.config_entries.async_update_entry(
        entry, options={"lw_media_players": ["media_player.a", "media_player.b"]}
    )
    sel = "select.matrix_living_window_media_player"
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": sel, "option": "media_player.b"},
        blocking=True,
    )
    assert entry.options["lw_media_players"] == ["media_player.b", "media_player.a"]


async def test_no_push_while_disabled(hass: HomeAssistant, fake_pi):
    await start(hass, fake_pi)
    await hass.async_block_till_done()
    assert fake_pi.lw_settings.get("enabled") in (None, False)
    n = len(calls(fake_pi, "PUT", "/lw/state"))
    fire(hass, 2 * FULL_EVERY.total_seconds() + 5)
    await hass.config.async_update(unit_system="us_customary")
    fire(hass, DEBOUNCE_S + 0.1)
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "PUT", "/lw/state")) == n
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.matrix_living_window_enabled"},
        blocking=True,
    )
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) > n)
    fire(hass, 2 * FULL_EVERY.total_seconds() + 5)
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) > n + 1)


async def test_world_select_reflects_fixed_world(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {
        "enabled": True,
        "rotation": {"mode": "fixed", "fixed_world": "harbor"},
    }
    await start(hass, fake_pi)
    world = "select.matrix_living_window_world"
    await until(hass, lambda: hass.states.get(world).attributes.get("options"))
    assert hass.states.get(world).state == "harbor"


async def test_options_flow_rotation(hass: HomeAssistant, fake_pi, forecasts):
    fake_pi.lw_settings = {
        "enabled": False,
        "rotation": {
            "mode": "fixed",
            "fixed_world": "lakeside",
            "pool": ["lakeside", "harbor"],
            "seasons": {"winter": ["harbor"], "spring": [], "summer": [], "autumn": []},
        },
    }
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "living_window", "rotation")
    assert res["step_id"] == "rotation"
    keys = {str(k) for k in res["data_schema"].schema}
    assert {"rotation_mode", "rotation_pool", "rotation_autumn"} <= keys
    base = {
        "rotation_mode": "fixed",
        "rotation_fixed_world": "lakeside",
        "rotation_pool": ["lakeside", "harbor"],
        "rotation_winter": ["harbor"],
        "rotation_spring": [],
        "rotation_summer": [],
        "rotation_autumn": [],
    }
    puts = lambda: [
        c for c in fake_pi.calls if c[0] == "PUT" and c[1] == "/lw/settings"
    ]
    n = len(puts())
    res2 = await hass.config_entries.options.async_configure(
        res["flow_id"], {**base, "rotation_pool": ["harbor"] * 21}
    )
    assert res2["errors"] == {"rotation_pool": "too_many_worlds"}
    res2 = await hass.config_entries.options.async_configure(res["flow_id"], base)
    assert res2["step_id"] == "living_window"
    assert len(puts()) == n  # unchanged: no write
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()

    res = await goto(hass, entry, "living_window", "rotation")
    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            **base,
            "rotation_mode": "season",
            "rotation_spring": ["harbor"],
            "rotation_summer": ["harbor"],
            "rotation_autumn": ["lakeside"],
        },
    )
    assert res["step_id"] == "living_window"
    rot = fake_pi.lw_settings["rotation"]
    assert rot["mode"] == "season" and rot["seasons"]["summer"] == ["harbor"]
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()


async def test_options_flow_rotation_fetch_error_returns_to_menu(
    hass: HomeAssistant, fake_pi, forecasts, monkeypatch
):
    entry = await start(hass, fake_pi)
    res = await goto(hass, entry, "living_window")

    async def boom():
        raise PiMatrixError("down")

    monkeypatch.setattr(entry.runtime_data.client, "lw_catalog", boom)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "rotation"}
    )
    assert res["type"] == "menu" and res["step_id"] == "living_window"
    res = await save(hass, res)
    assert res["type"] == "create_entry"
    await hass.async_block_till_done()


ROLES = {
    "lw_washer_state": "sensor.test_washer_state",
    "lw_washer_program": "sensor.test_washer_program",
    "lw_washer_elapsed": "sensor.test_washer_elapsed",
    "lw_washer_remaining": "sensor.test_washer_remaining",
    "lw_dryer": "input_boolean.test_dryer",
    "lw_air_indoor": "sensor.test_pm_in",
    "lw_air_outdoor": "sensor.test_pm_out",
    "lw_air_fan": "fan.test_purifier",
    "lw_house_w": "sensor.test_house_w",
    "lw_circuits": ["sensor.test_circuit_a"],
    "lw_ups": ["sensor.test_ups_a", "sensor.test_ups_b"],
    "lw_leaks": ["binary_sensor.test_leak"],
    "lw_garage": ["cover.test_garage"],
    "lw_windows": ["binary_sensor.test_window"],
    "lw_alarm": "alarm_control_panel.test_alarm",
    "lw_calendars": ["calendar.test_cal"],
}


def set_role_states(hass):
    s = hass.states.async_set
    s("sensor.test_washer_state", "running")
    s("sensor.test_washer_program", "off")
    s("sensor.test_washer_elapsed", "7", {"unit_of_measurement": "min"})
    s("sensor.test_washer_remaining", "unknown")
    s("input_boolean.test_dryer", "on")
    s("sensor.test_pm_in", "8")
    s("sensor.test_pm_out", "unavailable")
    s("fan.test_purifier", "on", {"percentage": 66, "preset_mode": "Auto"})
    s("sensor.test_house_w", "1247")
    s("sensor.test_circuit_a", "542", {"friendly_name": "Server rack"})
    s("sensor.test_ups_a", "OL", {"friendly_name": "Alpha"})
    s("sensor.test_ups_b", "OB DISCHRG", {"friendly_name": "Beta"})
    s("binary_sensor.test_leak", "off", {"friendly_name": "Sink"})
    s("cover.test_garage", "open", {"friendly_name": "Garage"})
    s("binary_sensor.test_window", "on", {"friendly_name": "bedroom"})
    s("alarm_control_panel.test_alarm", "disarmed")


@pytest.fixture
def calendar_events(hass):
    seen = []

    async def handler(call):
        seen.append(call.data)
        return {
            "calendar.test_cal": {
                "events": [
                    {
                        "summary": "Later",
                        "start": "2030-06-16",
                        "end": "2030-06-17",
                    },
                    {
                        "summary": "Dentist",
                        "start": "2030-06-15T09:00:00+00:00",
                        "end": "2030-06-15T10:00:00+00:00",
                    },
                ]
            }
        }

    hass.services.async_register(
        "calendar", "get_events", handler, supports_response="only"
    )
    return seen


async def test_role_blocks_full_put_and_patch(
    hass: HomeAssistant, fake_pi, forecasts, calendar_events
):
    set_role_states(hass)
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, ROLES)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]
    assert put["washer"] == {
        "state": "running",
        "program": "off",
        "elapsed_s": 420.0,
        "time_remaining_min": None,
        "total_min": None,
    }
    assert put["dryer"]["running"] is True and put["dryer"]["since"]
    assert put["air"]["fan_pct"] == 66 and put["air"]["preset"] == "Auto"
    assert put["air"]["indoor_pm25"] == 8 and put["air"]["outdoor_pm25"] is None
    e = put["energy"]
    assert e["house_w"] == 1247 and e["circuits"][0]["label"] == "SRV"
    assert [u["on_battery"] for u in e["ups"]] == [False, True]
    assert e["on_battery_any"] is True
    h = put["house"]
    assert h["alarm"] == "disarmed" and h["leaks"] == [{"label": "Sink", "wet": False}]
    assert h["garage"][0]["open"] is True and h["garage"][0]["since"]
    assert h["windows"] == [{"label": "bedroom", "initial": "B", "open": True}]
    assert [ev["title"] for ev in put["calendar"]["events"]] == ["Dentist", "Later"]
    assert put["calendar"]["events"][1]["all_day"] is True
    assert calendar_events and calendar_events[0]["entity_id"] == ["calendar.test_cal"]
    c0 = calendar_events[0]
    assert c0["end_date_time"] - c0["start_date_time"] == timedelta(hours=24)

    hass.states.async_set("input_boolean.test_dryer", "off")
    hass.states.async_set("sensor.test_house_w", "9")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: calls(fake_pi, "PATCH", "/lw/state"))
    patch = calls(fake_pi, "PATCH", "/lw/state")[-1]
    assert set(patch) == {"dryer", "energy"}
    assert patch["dryer"] == {"running": False, "since": None}

    n = len(calendar_events)
    fire(hass, CALENDAR_EVERY.total_seconds() + 1)
    await until(hass, lambda: len(calendar_events) > n)
    fire(hass, DEBOUNCE_S + 0.1)
    # The refreshed calendar is unchanged, so it is not sent again.
    await settle(hass)
    assert "calendar" not in calls(fake_pi, "PATCH", "/lw/state")[-1]


async def test_role_unknown_is_null_and_fan_off(hass: HomeAssistant, fake_pi):
    set_role_states(hass)
    hass.states.async_set("sensor.test_house_w", "unknown")
    hass.states.async_set("fan.test_purifier", "off", {"percentage": 0})
    hass.states.async_set("input_boolean.test_dryer", "unavailable")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, ROLES)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]
    assert put["energy"]["house_w"] is None
    assert put["air"]["fan_pct"] == 0
    assert put["dryer"] == {"running": None, "since": None}


async def test_disabled_forwards_nothing(
    hass: HomeAssistant, fake_pi, forecasts, calendar_events
):
    set_role_states(hass)
    fake_pi.lw_settings["enabled"] = False
    await start(hass, fake_pi, {**ROLES, **OPTS})
    await hass.async_block_till_done()
    hass.states.async_set("sensor.test_house_w", "5")
    fire(hass, DEBOUNCE_S + 0.1)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PUT", "/lw/state") == []
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    assert [c for c in fake_pi.calls if c[0] == "PUT" and c[1] == "/lw/settings"] == []
    assert calendar_events == []


async def test_options_flow_roles(hass: HomeAssistant, fake_pi, forecasts):
    entry = await start(hass, fake_pi, {"lw_alarm": "alarm_control_panel.test_old"})
    res = await goto(hass, entry, "living_window", "lw_roles")
    assert res["step_id"] == "lw_roles"
    keys = {str(k) for k in res["data_schema"].schema}
    assert {"lw_washer_state", "lw_circuits", "lw_calendars"} <= keys
    res2 = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_circuits": ["sensor.x"] * 9}
    )
    assert res2["errors"] == {"lw_circuits": "too_many_entities_role"}
    res2 = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            "lw_dryer": "input_boolean.test_dryer",
            "lw_ups": ["sensor.test_ups_a"],
            "lw_circuits": [],
        },
    )
    assert res2["step_id"] == "lw_labels"
    assert [str(k) for k in res2["data_schema"].schema] == ["sensor.test_ups_a"]
    res3 = await hass.config_entries.options.async_configure(
        res2["flow_id"], {"sensor.test_ups_a": "toolong"}
    )
    assert res3["errors"] == {"sensor.test_ups_a": "label_too_long"}
    res2 = await hass.config_entries.options.async_configure(
        res3["flow_id"], {"sensor.test_ups_a": " rk "}
    )
    assert res2["step_id"] == "living_window", res2.get("errors")
    res2 = await save(hass, res2)
    assert res2["type"] == "create_entry"
    assert res2["data"]["lw_labels"] == {"sensor.test_ups_a": "RK"}
    assert res2["data"]["lw_dryer"] == "input_boolean.test_dryer"
    assert res2["data"]["lw_ups"] == ["sensor.test_ups_a"]
    assert "lw_alarm" not in res2["data"]  # cleared
    await hass.async_block_till_done()


async def test_options_flow_keeps_roles_without_edit(
    hass: HomeAssistant, fake_pi, forecasts
):
    entry = await start(hass, fake_pi, {"lw_dryer": "input_boolean.test_dryer"})
    res = await goto(hass, entry, "save")
    assert res["data"]["lw_dryer"] == "input_boolean.test_dryer"
    await hass.async_block_till_done()


async def test_energy_house_keepalive_and_washer_program(hass: HomeAssistant, fake_pi):
    hass.states.async_set("sensor.test_ups_a", "OL")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, {"lw_ups": ["sensor.test_ups_a"]})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await until(hass, lambda: calls(fake_pi, "PATCH", "/lw/state"))
    assert set(calls(fake_pi, "PATCH", "/lw/state")[-1]) == {"energy"}


def test_washer_program_off_explicit_unknown_null():
    s = lambda v: State("sensor.p", v)
    assert washer_block(None, s("off"), None, None, None)["program"] == "off"
    assert washer_block(None, s("unavailable"), None, None, None)["program"] is None


def test_default_labels():
    assert default_label("Servers 1 Electric Consumption W") == "SRV1"
    assert default_label("Desktop 2 Electric Consumption W") == "DSK2"
    assert default_label("APC Back-UPS") == "APC"
    assert default_label("TV Power") == "TV"
    assert default_initials("Bedroom Left") == "BL"
    assert default_initials("Garage") == "G"


def test_labels_unique_and_overrides():
    ents = [
        (f"sensor.test_{i}", State(f"sensor.test_{i}", "1", {"friendly_name": n}))
        for i, n in enumerate(["Server rack", "Server room", "Desk"])
    ]
    assert assign_labels(ents, {}, default_label, 5) == ["SRV", "SRV2", "DSK"]
    assert assign_labels(ents, {"sensor.test_0": "rk"}, default_label, 5) == [
        "RK",
        "SRV",
        "DSK",
    ]
    wins = [
        (
            f"binary_sensor.test_{i}",
            State(f"binary_sensor.test_{i}", "off", {"friendly_name": "Bedroom Left"}),
        )
        for i in range(2)
    ]
    h = house_block(None, [], [], wins, None)
    assert [w["initial"] for w in h["windows"]] == ["BL", "B2"]
    h = house_block(None, [], [], wins, None, {"binary_sensor.test_1": "x"})
    assert [w["initial"] for w in h["windows"]] == ["BL", "X"]


async def test_ups_sibling_sensors(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(domain="test_nut")
    entry.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test_nut", "u1")}
    )
    reg = er.async_get(hass)
    for dom, uid, oid, name in [
        ("sensor", "st", "test_ups_status", "Status"),
        ("sensor", "ch", "test_ups_battery_charge", "Battery Charge"),
        ("sensor", "ld", "test_ups_load", "Load"),
        ("sensor", "rt", "test_ups_battery_runtime", "Battery Runtime"),
        ("sensor", "other", "test_ups_temperature", "Temperature"),
    ]:
        reg.async_get_or_create(
            dom,
            "test_nut",
            uid,
            suggested_object_id=oid,
            device_id=dev.id,
            original_name=name,
        )
    s = hass.states.async_set
    s("sensor.test_ups_status", "OL", {"friendly_name": "APC Status"})
    s("sensor.test_ups_battery_charge", "100", {"unit_of_measurement": "%"})
    s("sensor.test_ups_load", "23", {"unit_of_measurement": "%"})
    s("sensor.test_ups_battery_runtime", "1800", {"unit_of_measurement": "s"})
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, {"lw_ups": ["sensor.test_ups_status"]})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    ups = calls(fake_pi, "PUT", "/lw/state")[0]["energy"]["ups"][0]
    assert ups == {
        "name": "APC",
        "charge_pct": 100.0,
        "load_pct": 23.0,
        "runtime_min": 30.0,
        "on_battery": False,
    }
    s("sensor.test_ups_battery_charge", "90", {"unit_of_measurement": "%"})
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: calls(fake_pi, "PATCH", "/lw/state"))
    patch = calls(fake_pi, "PATCH", "/lw/state")[-1]
    assert patch["energy"]["ups"][0]["charge_pct"] == 90.0


async def _nut(hass, fake_pi, status, rt, rt_unit, load=True):
    entry = MockConfigEntry(domain="test_nut")
    entry.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test_nut", "u2")}
    )
    reg = er.async_get(hass)
    rows = [
        ("st", "test_ups_status", "Status", None),
        ("ch", "test_ups_battery_level", "Battery level", "battery"),
        ("rt", "test_ups_runtime_remaining", "Runtime remaining", "duration"),
    ]
    if load:
        rows.append(("ld", "test_ups_load", "Load", None))
    for uid, oid, name, dc in rows:
        reg.async_get_or_create(
            "sensor",
            "test_nut",
            uid,
            suggested_object_id=oid,
            device_id=dev.id,
            original_name=name,
            original_device_class=dc,
        )
    s = hass.states.async_set
    s("sensor.test_ups_status", status, {"friendly_name": "APC Status"})
    s("sensor.test_ups_battery_level", "80", {"unit_of_measurement": "%"})
    s("sensor.test_ups_runtime_remaining", rt, {"unit_of_measurement": rt_unit})
    if load:
        s("sensor.test_ups_load", "12", {"unit_of_measurement": "%"})
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, {"lw_ups": ["sensor.test_ups_status"]})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    return calls(fake_pi, "PUT", "/lw/state")[0]["energy"]["ups"][0]


async def test_ups_nut_real_names_seconds(hass: HomeAssistant, fake_pi):
    ups = await _nut(hass, fake_pi, "OL", "1800", "s")
    assert ups["charge_pct"] == 80.0
    assert ups["runtime_min"] == 30.0
    assert ups["load_pct"] == 12.0


async def test_ups_nut_runtime_minutes(hass: HomeAssistant, fake_pi):
    ups = await _nut(hass, fake_pi, "OL", "25", "min")
    assert ups["runtime_min"] == 25.0


async def test_ups_nut_online_zero_runtime_null(hass: HomeAssistant, fake_pi):
    ups = await _nut(hass, fake_pi, "OL", "0", "s")
    assert ups["runtime_min"] is None


async def test_ups_nut_battery_zero_runtime_kept(hass: HomeAssistant, fake_pi):
    ups = await _nut(hass, fake_pi, "OB DISCHRG", "0", "s")
    assert ups["runtime_min"] == 0.0


async def test_ups_nut_no_load_sensor(hass: HomeAssistant, fake_pi):
    ups = await _nut(hass, fake_pi, "OL", "600", "s", load=False)
    assert ups["load_pct"] is None
    assert ups["charge_pct"] == 80.0


def test_ups_attribute_fallback():
    st = State(
        "sensor.test_u",
        "OB",
        {"battery_charge": 50, "ups_load": 10, "battery_runtime": 600},
    )
    e = energy_block(None, [], [("sensor.test_u", st)], None)
    assert e["ups"][0]["charge_pct"] == 50 and e["ups"][0]["runtime_min"] == 10.0
    assert e["on_battery_any"] is True


def test_calendar_realistic_response_shapes():
    res = {
        "calendar.test_a": {
            "events": [
                {
                    "start": "2030-06-15 18:30:00-04:00",
                    "end": "2030-06-15 19:30:00-04:00",
                    "summary": "Dinner",
                    "description": "x",
                    "location": "y",
                },
                {"start": "2030-06-16", "end": "2030-06-17", "summary": "Holiday"},
            ]
        },
        "calendar.test_b": {
            "events": [
                {
                    "start": "2030-06-15T08:00:00+00:00",
                    "end": "2030-06-15T09:00:00+00:00",
                    "summary": "Standup",
                },
                {"start": None, "end": "bad", "summary": "Broken"},
            ]
        },
    }
    events = [e for ent in res.values() for e in ent["events"]]
    out = calendar_block(events)["events"]
    assert [e["title"] for e in out] == ["Standup", "Dinner", "Holiday"]
    assert [e["all_day"] for e in out] == [False, False, True]
    assert out[2]["start"] == "2030-06-16"


LUX = "sensor.test_lux"


def test_lux_block_skips_bad_states():
    assert lux_block(State(LUX, "120.54")) == {"lux": 120.5}
    assert lux_block(State(LUX, "-3")) == {"lux": 0.0}
    for bad in ("unavailable", "unknown", "abc", "nan", "inf", ""):
        assert lux_block(State(LUX, bad)) is None
    assert lux_block(None) is None


async def test_lux_forward_rate_limited_and_keepalive(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(
        "custom_components.pi_matrix.living_window._mono", lambda: clock[0]
    )
    hass.states.async_set(LUX, "50")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, {"lw_lux_sensor": LUX})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    assert calls(fake_pi, "PUT", "/lw/state")[0]["ambient"] == {"lux": 50.0}
    patches = lambda: [
        c for c in calls(fake_pi, "PATCH", "/lw/state") if "ambient" in c
    ]

    hass.states.async_set(LUX, "60")  # first change: forwarded at once
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(patches()) == 1)
    assert patches()[0]["ambient"] == {"lux": 60.0}

    clock[0] += 5
    hass.states.async_set(LUX, "70")  # within 30 s: held
    hass.states.async_set(LUX, "80")
    fire(hass, DEBOUNCE_S + 0.1)
    await hass.async_block_till_done()
    assert len(patches()) == 1

    clock[0] += 25
    fire(hass, 25 + 0.1)  # the held change is due; it sends the latest value
    fire(hass, 25 + DEBOUNCE_S + 0.2)
    await until(hass, lambda: len(patches()) == 2)
    assert patches()[1]["ambient"] == {"lux": 80.0}

    hass.states.async_set(LUX, "unavailable")  # skipped
    fire(hass, 200)
    await hass.async_block_till_done()
    assert len(patches()) == 2
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)  # keepalive skips bad state too
    await hass.async_block_till_done()
    assert len(patches()) == 2

    hass.states.async_set(LUX, "90")
    clock[0] += 100
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await until(hass, lambda: len(patches()) == 3)
    assert patches()[2]["ambient"] == {"lux": 90.0}


async def test_lux_nothing_while_disabled(hass: HomeAssistant, fake_pi):
    hass.states.async_set(LUX, "50")
    fake_pi.lw_settings["enabled"] = False
    await start(hass, fake_pi, {"lw_lux_sensor": LUX})
    hass.states.async_set(LUX, "70")
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PUT", "/lw/state") == []
    assert calls(fake_pi, "PATCH", "/lw/state") == []


async def test_options_flow_lux_sensor_selector(
    hass: HomeAssistant, fake_pi, forecasts
):
    entry = await start(hass, fake_pi, {})
    res = await goto(hass, entry, "living_window", "lw_roles")
    key = next(k for k in res["data_schema"].schema if str(k) == "lw_lux_sensor")
    cfg = res["data_schema"].schema[key].config
    assert cfg["domain"] == ["sensor"] and cfg["device_class"] == ["illuminance"]
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"lw_lux_sensor": LUX}
    )
    res = await save(hass, res)
    assert res["data"]["lw_lux_sensor"] == LUX
    await hass.async_block_till_done()


async def test_adaptive_floor_entities_get_before_put(
    hass: HomeAssistant, fake_pi, forecasts
):
    fake_pi.lw_settings["floor"] = {"day": 0.4}
    await start(hass, fake_pi)
    sw = "switch.matrix_living_window_adaptive_floor"
    lo, hi = (
        "number.matrix_living_window_night_floor_lux",
        "number.matrix_living_window_day_floor_lux",
    )
    assert hass.states.get(sw).state == "off"
    assert float(hass.states.get(lo).state) == 3.0
    assert float(hass.states.get(hi).state) == 25.0
    fake_pi.lw_settings["extra"] = 1  # changed on the unit since the last read
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": sw}, blocking=True
    )
    assert fake_pi.lw_settings["floor"] == {"day": 0.4, "adaptive": True}
    assert fake_pi.lw_settings["extra"] == 1
    await hass.services.async_call(
        "number", "set_value", {"entity_id": hi, "value": 800}, blocking=True
    )
    assert fake_pi.lw_settings["floor"]["lux_high"] == 800
    assert fake_pi.lw_settings["floor"]["adaptive"] is True
    await until(hass, lambda: hass.states.get(sw).state == "on")
    await until(hass, lambda: float(hass.states.get(hi).state) == 800.0)


async def test_ptp_switch_get_before_put(hass: HomeAssistant, fake_pi, forecasts):
    fake_pi.lw_settings["time"] = {
        "primary": ["ntp.example"],
        "ptp": {"enabled": False, "domain": 4, "transport": "l2"},
    }
    await start(hass, fake_pi)
    sw = "switch.matrix_living_window_precision_time_ptp"
    assert hass.states.get(sw).state == "off"
    fake_pi.lw_settings["extra"] = 1  # changed on the unit since the last read
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": sw}, blocking=True
    )
    t = fake_pi.lw_settings["time"]
    assert t["ptp"] == {"enabled": True, "domain": 4, "transport": "l2"}
    assert t["primary"] == ["ntp.example"]
    assert fake_pi.lw_settings["extra"] == 1
    await until(hass, lambda: hass.states.get(sw).state == "on")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": sw}, blocking=True
    )
    assert fake_pi.lw_settings["time"]["ptp"]["enabled"] is False
    await until(hass, lambda: hass.states.get(sw).state == "off")


PA, PB = "media_player.test_a", "media_player.test_b"


def player(state="playing", title="Song", pic="h1", **attrs):
    base = {
        "media_title": title,
        "media_artist": "Artist",
        "media_album_name": "Album",
        "media_duration": 200,
        "media_position": 30,
        "media_position_updated_at": dt_util.utcnow(),
        "media_image_hash": pic,
        "volume_level": 0.5,
    }
    return state, {**base, **attrs}


class StubEntity:
    def __init__(self, data=b"ART"):
        self.data, self.calls = data, 0

    async def async_get_media_image(self):
        self.calls += 1
        return self.data, "image/png"


def media_calls(fake_pi):
    return [c for c in calls(fake_pi, "PATCH", "/lw/state") if "media" in c]


def test_pick_player_and_media_block():
    a, b = State(PA, "paused", {}), State(PB, "playing", {})
    assert pick_player([a, b]) is b
    assert pick_player([State(PA, "unavailable"), a]) is a
    assert pick_player([State(PA, "unknown"), None]) is None
    blk = media_block(
        State(PB, "playing", player()[1] | {"media_title": "x" * 80}), art_rev=3
    )
    assert blk["state"] == "playing" and len(blk["title"]) == 64
    assert blk["artist"] == "Artist" and blk["album"] == "Album"
    assert blk["duration_s"] == 200 and blk["position_s"] == 30 and blk["art_rev"] == 3
    assert blk["position_at"].endswith("Z")
    assert "art_rev" not in media_block(a, None) and media_block(None, 1) is None
    assert art_key(a) is None and art_key(State(PB, "playing", {})) is None


async def test_media_priority_art_and_debounced_patch(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    ent = StubEntity()
    monkeypatch.setattr(
        "custom_components.pi_matrix.living_window.LivingWindow._player_entity",
        lambda self, eid: ent if eid == PB else None,
    )
    hass.states.async_set(PA, "paused", player("paused")[1])
    hass.states.async_set(PB, *player())
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, {"lw_media_players": [PA, PB]})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["media"]
    assert put["state"] == "playing" and put["title"] == "Song" and put["art_rev"] == 1
    assert fake_pi.lw_images == {"now_playing": b"ART"} and ent.calls == 1

    # Attributes that are not shown change nothing.
    hass.states.async_set(PB, *player(volume_level=0.9))
    fire(hass, DEBOUNCE_S + 0.1)
    await hass.async_block_till_done()
    assert media_calls(fake_pi) == []

    # A new track with new art: one upload, one patch.
    hass.states.async_set(PB, *player(title="Next", pic="h2"))
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: media_calls(fake_pi))
    m = media_calls(fake_pi)[0]["media"]
    assert m["title"] == "Next" and m["art_rev"] == 2 and ent.calls == 2

    # A seek is forwarded.
    hass.states.async_set(PB, *player(title="Next", pic="h2", media_position=150))
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(media_calls(fake_pi)) == 2)
    assert media_calls(fake_pi)[1]["media"]["position_s"] == 150
    assert ent.calls == 2, "same art is not uploaded again"

    # The higher-priority player starts playing and wins; it has no art.
    hass.states.async_set(PA, *player(title="Mine", pic=None, entity_picture=None))
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(media_calls(fake_pi)) == 3)
    m = media_calls(fake_pi)[2]["media"]
    assert m["title"] == "Mine" and "art_rev" not in m

    # Everything stops being available: the block is cleared.
    hass.states.async_set(PA, "unavailable")
    hass.states.async_set(PB, "unavailable")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(media_calls(fake_pi)) == 4)
    assert media_calls(fake_pi)[3]["media"] is None


async def test_media_art_url_fallback_and_failed_upload(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    urls = []

    async def fetch(_hass, url):
        urls.append(url)
        return b"URLART"

    monkeypatch.setattr("custom_components.pi_matrix.living_window.fetch_image", fetch)
    hass.states.async_set(
        PA, *player(pic=None, entity_picture="http://art.invalid/a.png")
    )
    fake_pi.lw_settings["enabled"] = True
    fake_pi._fail["/lw/images/now_playing"] = [(500, {"error": "boom"})]
    await start(hass, fake_pi, {"lw_media_players": [PA]})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    # The upload failed: the block carries no art_rev (placeholder on the panel).
    assert "art_rev" not in calls(fake_pi, "PUT", "/lw/state")[0]["media"]
    assert urls == ["http://art.invalid/a.png"] and fake_pi.lw_images == {}


async def test_media_nothing_while_disabled(hass: HomeAssistant, fake_pi, monkeypatch):
    monkeypatch.setattr(
        "custom_components.pi_matrix.living_window.LivingWindow._player_entity",
        lambda self, eid: StubEntity(),
    )
    hass.states.async_set(PA, *player())
    fake_pi.lw_settings["enabled"] = False
    await start(hass, fake_pi, {"lw_media_players": [PA]})
    hass.states.async_set(PA, *player(title="Other", pic="h9"))
    fire(hass, DEBOUNCE_S + 0.1)
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PUT", "/lw/state") == []
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    assert [c for c in fake_pi.calls if c[1].startswith("/lw/images")] == []


async def test_gallery_selects_numbers_and_reset(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {"enabled": True}
    await start(hass, fake_pi, enable=True)
    motion = "select.matrix_living_window_photo_motion"
    speed = "number.matrix_living_window_motion_speed"
    hold = "number.matrix_living_window_minimum_hold"
    assert hass.states.get(motion).state == "off"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": motion, "option": "ken_burns"},
        blocking=True,
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": speed, "value": 2.0}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": hold, "value": 30}, blocking=True
    )
    g = fake_pi.lw_settings["gallery"]
    assert (g["motion"], g["motion_speed"], g["min_hold_s"]) == ("ken_burns", 2.0, 30)
    assert isinstance(g["min_hold_s"], int)
    assert hass.states.get(motion).state == "ken_burns"
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.matrix_living_window_reset_photo_settings"},
        blocking=True,
    )
    assert "gallery" not in fake_pi.lw_settings
    assert hass.states.get(motion).state == "off"


async def test_gallery_fine_tuning_sliders_read_modify_write_and_reset(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings = {"enabled": True, "gallery": {"motion": "ken_burns"}}
    await start(hass, fake_pi, enable=True)
    bright = "number.matrix_living_window_photo_brightness"
    colors = "number.matrix_living_window_palette_colours"
    sharp = "number.matrix_living_window_photo_sharpening"
    assert float(hass.states.get(bright).state) == 0.0
    assert float(hass.states.get(sharp).state) == 0.3
    assert hass.states.get(bright).attributes["mode"] == "slider"
    assert hass.states.get(colors).attributes["max"] == 64
    await hass.services.async_call(
        "number", "set_value", {"entity_id": bright, "value": 0.1}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": colors, "value": 32}, blocking=True
    )
    g = fake_pi.lw_settings["gallery"]
    assert (g["brightness"], g["colors"], g["motion"]) == (0.1, 32, "ken_burns")
    assert isinstance(g["colors"], int)
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.matrix_living_window_reset_photo_settings"},
        blocking=True,
    )
    assert "gallery" not in fake_pi.lw_settings
    assert float(hass.states.get(bright).state) == 0.0
    assert float(hass.states.get(colors).state) == 24


async def test_gallery_style_controls_read_modify_write_and_reset(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings = {"enabled": True, "gallery": {"motion": "ken_burns"}}
    await start(hass, fake_pi, enable=True)
    style = "select.matrix_living_window_photo_style"
    tone = "select.matrix_living_window_tone_curve"
    dither = "select.matrix_living_window_dither"
    black = "number.matrix_living_window_panel_black_level"
    assert hass.states.get(style).state == "pixel_art"
    assert hass.states.get(tone).state == "mantiuk_simple"
    assert "blue_noise" in hass.states.get(dither).attributes["options"]
    assert float(hass.states.get(black).state) == 0.12
    for eid, opt in ((style, "faithful"), (tone, "hable"), (dither, "blue_noise")):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": eid, "option": opt},
            blocking=True,
        )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": black, "value": 0.2}, blocking=True
    )
    g = fake_pi.lw_settings["gallery"]
    assert (g["style"], g["tone_map"], g["dither"]) == (
        "faithful",
        "hable",
        "blue_noise",
    )
    assert (g["display_black_l"], g["motion"]) == (0.2, "ken_burns")
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.matrix_living_window_reset_photo_settings"},
        blocking=True,
    )
    assert "gallery" not in fake_pi.lw_settings
    assert hass.states.get(style).state == "pixel_art"
    assert float(hass.states.get(black).state) == 0.12


async def test_look_night_clock_and_tools(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {"enabled": True}
    await start(hass, fake_pi, enable=True)
    look = "select.matrix_living_window_photo_look"
    assert hass.states.get(look).state == "pixel_art"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": look, "option": "vivid"}, blocking=True
    )
    assert fake_pi.lw_settings["gallery"]["look"] == "vivid"
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": "time.matrix_living_window_night_starts", "time": "22:15:00"},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.matrix_living_window_night_brightness", "value": 30},
        blocking=True,
    )
    assert fake_pi.lw_settings["night"] == {"start": "22:15", "brightness_pct": 30}
    assert hass.states.get("time.matrix_living_window_night_starts").state == "22:15:00"
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.matrix_living_window_pause_events_length", "value": 45},
        blocking=True,
    )
    for b in ("next_scene", "show_test_card", "pause_events"):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": f"button.matrix_living_window_{b}"},
            blocking=True,
        )
    assert fake_pi.lw_control == [
        {"action": "next_scene"},
        {"action": "test_card", "id": "seam"},
        {"action": "pause_events", "on": True, "minutes": 45},
    ]


# M6: printer and vacuum (generic ids) -----------------------------------------

P_ = {
    "lw_printer_state": "sensor.test_pr_state",
    "lw_printer_stage": "sensor.test_pr_stage",
    "lw_printer_progress": "sensor.test_pr_progress",
    "lw_printer_remaining": "sensor.test_pr_remaining",
    "lw_printer_layer": "sensor.test_pr_layer",
    "lw_printer_layers": "sensor.test_pr_layers",
    "lw_printer_nozzle": "sensor.test_pr_nozzle",
    "lw_printer_bed": "sensor.test_pr_bed",
    "lw_printer_error": "sensor.test_pr_error",
    "lw_printer_thumbnail": "image.test_pr_thumb",
}
V_ = {
    "lw_vacuum": "vacuum.test_vac",
    "lw_vacuum_status": "sensor.test_vac_status",
    "lw_vacuum_battery": "sensor.test_vac_battery",
    "lw_vacuum_area": "sensor.test_vac_area",
    "lw_vacuum_time": "sensor.test_vac_time",
    "lw_vacuum_progress": "sensor.test_vac_progress",
    "lw_vacuum_room": "sensor.test_vac_room",
    "lw_vacuum_error": "sensor.test_vac_error",
    "lw_vacuum_dock_error": "sensor.test_vac_dock_error",
}


def S(eid, state, **attrs):
    return State(eid, state, attrs)


def printer_states(state="running", **over):
    cfg = {
        "state": (state, {}),
        "stage": ("Printing", {}),
        "progress": ("62", {}),
        "remaining": ("90", {"unit_of_measurement": "min"}),
        "layer": ("142", {}),
        "layers": ("310", {}),
        "nozzle": ("419", {"unit_of_measurement": "°F"}),
        "bed": ("140", {"unit_of_measurement": "°F"}),
        "error": ("none", {}),
    }
    cfg.update(over)
    return {k: S(f"sensor.test_pr_{k}", v[0], **v[1]) for k, v in cfg.items()}


def printer_of(st, default="°C", rev=None):
    return printer_block(
        st["state"],
        st["stage"],
        st["progress"],
        st["remaining"],
        st["layer"],
        st["layers"],
        st["nozzle"],
        st["bed"],
        st["error"],
        default,
        rev,
    )


def test_printer_block_conversions():
    blk = printer_of(printer_states(), rev=4)
    assert blk == {
        "state": "printing",
        "progress_pct": 62.0,
        "eta_s": 5400.0,
        "layer": 142.0,
        "layers": 310.0,
        "nozzle_c": 215.0,
        "bed_c": 60.0,
        "stage": "Printing",
        "error": None,
        "thumb_rev": 4,
    }
    # The unit of the sensor decides, not the unit system; a missing unit uses the system's.
    st = printer_states(
        nozzle=("215", {"unit_of_measurement": "°C"}),
        bed=("140", {}),
        remaining=("2", {"unit_of_measurement": "h"}),
    )
    blk = printer_of(st, default="°F")
    assert (blk["nozzle_c"], blk["bed_c"], blk["eta_s"]) == (215.0, 60.0, 7200.0)
    assert "thumb_rev" not in blk
    # Free text is cut to 64; a real error reads through, "none" does not.
    st = printer_states(error=("Filament ran out " * 6, {}), stage=("S" * 90, {}))
    blk = printer_of(st)
    assert len(blk["error"]) == 64 and len(blk["stage"]) == 64


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("prepare", "prepare"),
        ("slicing", "prepare"),
        ("running", "printing"),
        ("pause", "paused"),
        ("finish", "finish"),
        ("printing", "printing"),
        ("paused", "paused"),
        ("finished", "finish"),
        ("error", "failed"),
        ("failed", "failed"),
        ("idle", None),
        ("unknown", None),
        ("unavailable", None),
        ("weird", None),
    ],
)
def test_printer_state_mapping(raw, want):
    blk = printer_of(printer_states(raw))
    assert (blk["state"] if blk else None) == want


def test_printer_unknown_and_unavailable_become_null_not_zero():
    st = printer_states(
        progress=("unknown", {}),
        remaining=("unavailable", {"unit_of_measurement": "min"}),
        layer=("unknown", {}),
        nozzle=("unavailable", {"unit_of_measurement": "°F"}),
        stage=("unknown", {}),
    )
    blk = printer_of(st)
    assert blk["progress_pct"] is None and blk["eta_s"] is None
    assert blk["layer"] is None and blk["nozzle_c"] is None and blk["stage"] is None
    assert printer_block(None, *[None] * 8, "°C") is None


def vac_of(**over):
    cfg = {
        "vacuum": S("vacuum.test_vac", "cleaning", battery_level=55),
        "status": S("sensor.test_vac_status", "segment_cleaning"),
        "battery": S("sensor.test_vac_battery", "80"),
        "area": S("sensor.test_vac_area", "21.5", unit_of_measurement="m²"),
        "time": S("sensor.test_vac_time", "26.4", unit_of_measurement="min"),
        "progress": S("sensor.test_vac_progress", "58"),
        "room": S("sensor.test_vac_room", "Kitchen"),
        "error": S("sensor.test_vac_error", "none"),
        "dock_error": S("sensor.test_vac_dock_error", "ok"),
    }
    cfg.update(over)
    return vacuum_block(*cfg.values())


def test_vacuum_block():
    assert vac_of() == {
        "state": "cleaning",
        "activity": "segment",
        "battery_pct": 80.0,
        "area_m2": 21.5,
        "clean_min": 26.4,
        "progress_pct": 58.0,
        "room": "Kitchen",
        "error": None,
    }
    # Dock activity comes from the status enum; the vacuum itself reads docked.
    for status, act in [
        ("emptying_the_bin", "emptying"),
        ("washing_the_mop", "washing_mop"),
        ("going_to_wash_the_mop", "going_wash"),
        ("charging", "charging"),
        ("returning_home", None),
        ("something_new", None),
    ]:
        blk = vac_of(
            vacuum=S("vacuum.test_vac", "docked"),
            status=S("sensor.test_vac_status", status),
        )
        assert blk["state"] == "docked" and blk["activity"] == act, status
    # Units convert; a real error and a real dock error read through, none and ok do not.
    blk = vac_of(
        area=S("sensor.test_vac_area", "215", unit_of_measurement="ft²"),
        time=S("sensor.test_vac_time", "5400", unit_of_measurement="s"),
        error=S("sensor.test_vac_error", "Main brush jammed"),
    )
    assert blk["area_m2"] == 20.0 and blk["clean_min"] == 90.0
    assert blk["error"] == "Main brush jammed"
    blk = vac_of(dock_error=S("sensor.test_vac_dock_error", "water_empty"))
    assert blk["error"] == "water_empty"
    # The battery sensor missing: the vacuum's own attribute.
    assert vac_of(battery=None)["battery_pct"] == 55.0
    # A vacuum blip falls back to the status sensor; both gone: no block.
    assert vac_of(vacuum=S("vacuum.test_vac", "unavailable"))["state"] == "cleaning"
    assert (
        vac_of(
            vacuum=S("vacuum.test_vac", "unavailable"),
            status=S("sensor.test_vac_status", "unavailable"),
        )
        is None
    )
    assert vac_of(vacuum=S("vacuum.test_vac", "mystery")) is None
    assert (
        vac_of(progress=S("sensor.test_vac_progress", "unknown"))["progress_pct"]
        is None
    )


def set_printer(hass, state="running", **over):
    for st in printer_states(state, **over).values():
        hass.states.async_set(st.entity_id, st.state, st.attributes)


def patches(fake_pi, block):
    return [c[block] for c in calls(fake_pi, "PATCH", "/lw/state") if block in c]


async def test_printer_finish_then_unavailable_sends_null(hass: HomeAssistant, fake_pi):
    set_printer(hass)
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, P_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["printer"]
    assert put["state"] == "printing" and put["nozzle_c"] == 215.0

    set_printer(hass, "finish", progress=("100", {}))
    flush(hass)
    await until(hass, lambda: patches(fake_pi, "printer"))
    assert patches(fake_pi, "printer")[-1]["state"] == "finish"

    # Roughly four minutes later every entity goes unavailable: the block is cleared.
    for st in printer_states("unavailable").values():
        hass.states.async_set(st.entity_id, "unavailable")
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 2)
    assert patches(fake_pi, "printer")[-1] is None
    # A repeated null is not sent again; idle between jobs is a null after a job.
    set_printer(hass, "idle")
    flush(hass)
    await settle(hass)
    assert len(patches(fake_pi, "printer")) == 2
    set_printer(hass)
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 3)
    set_printer(hass, "idle")
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 4)
    assert patches(fake_pi, "printer")[-1] is None


async def test_vacuum_forwards_and_clears(hass: HomeAssistant, fake_pi):
    hass.states.async_set("vacuum.test_vac", "docked")
    hass.states.async_set("sensor.test_vac_status", "charging")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, V_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["vacuum"]
    assert (put["state"], put["activity"]) == ("docked", "charging")
    hass.states.async_set("sensor.test_vac_status", "emptying_the_bin")
    flush(hass)
    await until(hass, lambda: patches(fake_pi, "vacuum"))
    assert patches(fake_pi, "vacuum")[-1]["activity"] == "emptying"
    hass.states.async_set("vacuum.test_vac", "unavailable")
    hass.states.async_set("sensor.test_vac_status", "unavailable")
    flush(hass)
    await until(hass, lambda: patches(fake_pi, "vacuum")[-1] is None)
    assert patches(fake_pi, "vacuum")[-1] is None


class StubImage:
    def __init__(self, data=b"THUMB"):
        self.data, self.calls = data, 0

    async def async_image(self):
        self.calls += 1
        return self.data


def stub_images(monkeypatch, ents):
    monkeypatch.setattr(
        "custom_components.pi_matrix.living_window.LivingWindow._image_entity",
        lambda self, eid: ents.get(eid),
    )


async def test_printer_thumbnail_put_and_revision(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    ent = StubImage()
    stub_images(monkeypatch, {"image.test_pr_thumb": ent})
    set_printer(hass)
    hass.states.async_set("image.test_pr_thumb", "2030-06-15T12:00:00+00:00")
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, P_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["printer"]
    assert put["thumb_rev"] == 1 and fake_pi.lw_images == {"printer": b"THUMB"}
    assert ent.calls == 1

    # Progress changes do not upload it again.
    set_printer(hass, progress=("63", {}))
    flush(hass)
    await until(hass, lambda: patches(fake_pi, "printer"))
    assert patches(fake_pi, "printer")[-1]["thumb_rev"] == 1 and ent.calls == 1

    # A new image: uploaded once, the revision follows.
    hass.states.async_set("image.test_pr_thumb", "2030-06-15T13:00:00+00:00")
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 2)
    assert patches(fake_pi, "printer")[-1]["thumb_rev"] == 2 and ent.calls == 2

    # No job: no thumbnail is quoted.
    set_printer(hass, "idle")
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 3)
    assert patches(fake_pi, "printer")[-1] is None and ent.calls == 2


async def test_printer_thumbnail_failed_upload_keeps_block(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    stub_images(monkeypatch, {"image.test_pr_thumb": StubImage()})
    set_printer(hass)
    hass.states.async_set("image.test_pr_thumb", "2030-06-15T12:00:00+00:00")
    fake_pi.lw_settings["enabled"] = True
    fake_pi._fail["/lw/images/printer"] = [(500, {"error": "boom"})]
    await start(hass, fake_pi, P_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["printer"]
    assert put["state"] == "printing" and "thumb_rev" not in put
    assert fake_pi.lw_images == {}


async def test_printer_and_vacuum_nothing_while_disabled(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    ent = StubImage()
    stub_images(monkeypatch, {"image.test_pr_thumb": ent})
    set_printer(hass)
    hass.states.async_set("image.test_pr_thumb", "2030-06-15T12:00:00+00:00")
    hass.states.async_set("vacuum.test_vac", "cleaning")
    fake_pi.lw_settings["enabled"] = False
    await start(hass, fake_pi, {**P_, **V_})
    set_printer(hass, "finish")
    hass.states.async_set("vacuum.test_vac", "docked")
    fire(hass, DEBOUNCE_S + 0.1)
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PUT", "/lw/state") == []
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    assert [c for c in fake_pi.calls if c[1].startswith("/lw/images")] == []
    assert ent.calls == 0


async def test_options_flow_printer_and_vacuum_roles(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi, {})
    res = await goto(hass, entry, "living_window", "lw_roles")
    schema = res["data_schema"].schema
    keys = {str(k): v for k, v in schema.items()}
    assert set(P_) | set(V_) <= set(keys)
    assert keys["lw_printer_thumbnail"].config["domain"] == ["image"]
    assert keys["lw_vacuum"].config["domain"] == ["vacuum"]
    assert keys["lw_printer_state"].config["domain"] == ["sensor"]
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {**P_, **V_}
    )
    res = await save(hass, res)
    assert res["data"]["lw_printer_thumbnail"] == "image.test_pr_thumb"
    assert res["data"]["lw_vacuum_dock_error"] == "sensor.test_vac_dock_error"
    await hass.async_block_till_done()


# M6: ride (generic ids) ---------------------------------------------------------

R_ = {
    "lw_ride_active": "input_boolean.test_riding",
    "lw_ride_power": "sensor.test_bike_power",
    "lw_ride_cadence": "sensor.test_bike_cadence",
    "lw_ride_speed": "sensor.test_bike_speed",
    "lw_ride_distance": "sensor.test_bike_distance",
    "lw_ride_calories": "sensor.test_bike_calories",
    "lw_ride_started": "input_datetime.test_ride_started",
    "lw_ride_peak": "sensor.test_bike_peak",
    "lw_ride_final_distance": "input_number.test_final_distance",
    "lw_ride_final_calories": "input_number.test_final_calories",
}


def ride_states(active="on", **over):
    cfg = {
        "active": (active, {}),
        "power": ("212", {"unit_of_measurement": "W"}),
        "cadence": ("90", {"unit_of_measurement": "rpm"}),
        "speed": ("20.1", {"unit_of_measurement": "mph"}),
        "distance": ("13.2", {"unit_of_measurement": "mi"}),
        "calories": ("340", {"unit_of_measurement": "kcal"}),
        "started": ("2030-06-15 11:00:00", {}),
        "peak": ("401", {"unit_of_measurement": "W"}),
        "final_distance": ("0", {"unit_of_measurement": "mi"}),
        "final_calories": ("0", {}),
    }
    cfg.update(over)
    return {k: S(R_[f"lw_ride_{k}"], v[0], **v[1]) for k, v in cfg.items()}


def ride_of(st):
    return ride_block(
        *(
            st[k]
            for k in (
                "active",
                "power",
                "cadence",
                "speed",
                "distance",
                "calories",
                "started",
                "peak",
                "final_distance",
                "final_calories",
            )
        )
    )


def test_ride_block_converts_units_and_reads_started_only_while_active():
    blk = ride_of(ride_states())
    assert blk["active"] is True
    assert (blk["watts"], blk["cadence_rpm"], blk["kcal"], blk["peak_w"]) == (
        212.0,
        90.0,
        340.0,
        401.0,
    )
    # mph and mi are converted by the entity's unit, not assumed.
    assert blk["speed_kph"] == 32.3 and blk["distance_km"] == 21.2
    want = dt_util.as_utc(dt_util.parse_datetime("2030-06-15 11:00:00"))
    assert blk["started"] == want.strftime("%Y-%m-%dT%H:%M:%SZ")
    # Metric sensors pass through.
    km = ride_states(
        speed=("30", {"unit_of_measurement": "km/h"}),
        distance=("5", {"unit_of_measurement": "km"}),
    )
    blk = ride_of(km)
    assert (blk["speed_kph"], blk["distance_km"]) == (30.0, 5.0)
    # Off: the never-reset start is not sent.
    assert "started" not in ride_of(ride_states("off"))


def test_ride_unknown_and_unavailable_become_null_not_zero():
    idle = ride_states(
        "off",
        power=("unknown", {}),
        cadence=("unavailable", {}),
        speed=("unknown", {"unit_of_measurement": "mph"}),
        distance=("unknown", {"unit_of_measurement": "mi"}),
        calories=("unknown", {}),
        peak=("unknown", {}),
    )
    blk = ride_of(idle)
    assert blk == {
        "active": False,
        "watts": None,
        "cadence_rpm": None,
        "speed_kph": None,
        "distance_km": None,
        "kcal": None,
        "peak_w": None,
    }


def test_ride_active_comes_only_from_the_flag():
    # Power flowing while the flag is off is not a ride; the flag on with no power is.
    assert ride_of(ride_states("off"))["active"] is False
    assert ride_of(ride_states("on", power=("unknown", {})))["active"] is True
    assert ride_of(ride_states("unavailable")) is None
    assert ride_of(ride_states("unknown")) is None
    none = {k: None for k in ride_states()}
    assert ride_of(none) is None


def test_ride_finals_replace_live_values_when_the_flag_goes_off():
    st = ride_states(
        "off",
        distance=("unknown", {"unit_of_measurement": "mi"}),
        calories=("unknown", {}),
        final_distance=("13.2", {"unit_of_measurement": "mi"}),
        final_calories=("612", {}),
    )
    blk = ride_of(st)
    assert (blk["distance_km"], blk["kcal"]) == (21.2, 612.0)
    # The final distance borrows the live sensor's unit when it has none.
    st = ride_states("off", final_distance=("13.2", {}), final_calories=("0", {}))
    assert ride_of(st)["distance_km"] == 21.2
    # Zero means not set yet: the live values stay.
    assert ride_of(ride_states("off"))["kcal"] == 340.0
    # While riding the finals are ignored.
    st = ride_states("on", final_calories=("612", {}))
    assert ride_of(st)["kcal"] == 340.0


def set_ride(hass, active="on", **over):
    for st in ride_states(active, **over).values():
        hass.states.async_set(st.entity_id, st.state, st.attributes)


async def test_ride_keepalive_every_4_s_while_active_and_est_ftp_sensor(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass)
    await start(hass, fake_pi, R_, legacy=True)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["ride"]
    assert put["active"] is True and put["speed_kph"] == 32.3
    n = len(patches(fake_pi, "ride"))
    for i in range(1, 4):
        fire(hass, RIDE_KEEPALIVE_EVERY.total_seconds() * i + 0.1)
        await until(hass, lambda i=i: len(patches(fake_pi, "ride")) >= n + i)
    assert all(b["active"] is True for b in patches(fake_pi, "ride")[n:])

    # The estimate is read when the ride ends and shows on the sensor.
    fake_pi.lw_est_ftp = 214
    set_ride(
        hass,
        "off",
        power=("unknown", {}),
        distance=("unknown", {"unit_of_measurement": "mi"}),
        final_distance=("13.2", {"unit_of_measurement": "mi"}),
        final_calories=("612", {}),
    )
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: patches(fake_pi, "ride")[-1]["active"] is False)
    last = patches(fake_pi, "ride")[-1]
    assert (last["distance_km"], last["kcal"]) == (21.2, 612.0)
    fire(hass, DEBOUNCE_S + RIDE_END_READ_S + 0.5)
    await until(hass, lambda: calls(fake_pi, "GET", "/lw/state"))
    reg = er.async_get(hass)
    eid = reg.async_get_entity_id("sensor", "pi_matrix", "unit-0001_lw_ride_est_ftp_w")
    assert eid
    await until(hass, lambda: hass.states.get(eid).state == "214")

    # No more keepalives once the flag is off.
    k = len(patches(fake_pi, "ride"))
    fire(hass, 3 * RIDE_KEEPALIVE_EVERY.total_seconds())
    await hass.async_block_till_done()
    assert len(patches(fake_pi, "ride")) == k


async def test_ride_keepalive_on_every_4_s_tick_with_send_latency(
    hass: HomeAssistant, fake_pi
):
    """The keepalive's own send must not make the next tick skip (the unit drops it at 10 s)."""
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass)
    entry = await start(hass, fake_pi, R_, legacy=True)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    await settle(hass)
    lw = entry.runtime_data.living_window
    real = lw._client.patch_lw_state

    async def slow(patch):
        CLOCK[0] += 0.3  # a realistic send latency
        return await real(patch)

    lw._client.patch_lw_state = slow
    n = len(patches(fake_pi, "ride"))
    step = RIDE_KEEPALIVE_EVERY.total_seconds()
    for i in range(1, 6):
        fire(hass, step * i + 0.1)
        await until(hass, lambda i=i: len(patches(fake_pi, "ride")) == n + i)
        await settle(hass)
    assert len(patches(fake_pi, "ride")) == n + 5


async def test_ride_nothing_while_disabled(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = False
    set_ride(hass)
    await start(hass, fake_pi, R_)
    set_ride(hass, "off")
    fire(hass, DEBOUNCE_S + 0.1)
    fire(hass, RIDE_KEEPALIVE_EVERY.total_seconds() + 1)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PUT", "/lw/state") == []
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    assert calls(fake_pi, "GET", "/lw/state") == []


async def test_ride_ftp_number_writes_the_ride_setting(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    entry = await start(hass, fake_pi, {})
    reg = er.async_get(hass)
    eid = reg.async_get_entity_id("number", "pi_matrix", "unit-0001_lw_ride_ftp_w")
    assert eid and hass.states.get(eid).state == "200"
    assert reg.async_get(eid).disabled_by is None
    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid, "value": 245}, blocking=True
    )
    assert fake_pi.lw_settings["ride"] == {"ftp_w": 245}
    assert entry.runtime_data.living_window.block("ride")["ftp_w"] == 245


async def test_options_flow_ride_roles(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi, {})
    res = await goto(hass, entry, "living_window", "lw_roles")
    keys = {str(k): v for k, v in res["data_schema"].schema.items()}
    assert set(R_) <= set(keys)
    assert keys["lw_ride_active"].config["domain"] == ["input_boolean", "binary_sensor"]
    assert keys["lw_ride_started"].config["domain"] == ["input_datetime"]
    assert keys["lw_ride_final_distance"].config["domain"] == ["input_number"]
    assert keys["lw_ride_power"].config["domain"] == ["sensor"]
    res = await hass.config_entries.options.async_configure(res["flow_id"], R_)
    res = await save(hass, res)
    assert res["data"]["lw_ride_active"] == "input_boolean.test_riding"
    await hass.async_block_till_done()


async def test_ride_est_read_only_on_the_true_to_false_transition(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass, "off")
    await start(hass, fake_pi, R_, legacy=True)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    await settle(hass)
    base = len(calls(fake_pi, "GET", "/lw/state"))
    # Inactive PATCHes (finals changing) without a ride before them: no read-back.
    set_ride(hass, "off", final_calories=("500", {}))
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: patches(fake_pi, "ride"))
    fire(hass, DEBOUNCE_S + RIDE_END_READ_S + 0.5)
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "GET", "/lw/state")) == base
    # A ride that ends: exactly one read.
    set_ride(hass, "on")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: patches(fake_pi, "ride")[-1]["active"] is True)
    set_ride(hass, "off")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: patches(fake_pi, "ride")[-1]["active"] is False)
    fire(hass, DEBOUNCE_S + RIDE_END_READ_S + 0.5)
    await until(hass, lambda: len(calls(fake_pi, "GET", "/lw/state")) == base + 1)
    # More inactive PATCHes after it: still one.
    set_ride(hass, "off", final_calories=("600", {}))
    fire(hass, DEBOUNCE_S + 0.1)
    fire(hass, DEBOUNCE_S + RIDE_END_READ_S + 0.5)
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "GET", "/lw/state")) == base + 1


async def test_night_mode_switch(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi, {})
    eid = "switch.matrix_living_window_night_mode"
    assert hass.states.get(eid).state == "unavailable"  # Living Window is off
    fake_pi.lw_settings["enabled"] = True
    await entry.runtime_data.living_window.async_refresh_settings()
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "on"
    reg = er.async_get(hass)
    assert reg.async_get(eid).disabled_by is None
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": eid}, blocking=True
    )
    assert fake_pi.lw_settings["night"]["enabled"] is False
    assert hass.states.get(eid).state == "off"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": eid}, blocking=True
    )
    assert fake_pi.lw_settings["night"]["enabled"] is True


async def test_new_lw_entity_ids_include_unit_name(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi)
    ents = er.async_get(hass)
    ids = [
        e.entity_id
        for e in er.async_entries_for_config_entry(ents, entry.entry_id)
        if "living_window" in e.entity_id
    ]
    assert "switch.matrix_living_window_enabled" in ids
    assert all(i.split(".")[1].startswith("matrix_living_window_") for i in ids)


async def test_existing_lw_entity_id_not_renamed(hass: HomeAssistant, fake_pi):
    fake_pi.api_version = 2
    entry = make_entry(hass, port=fake_pi.port)
    ents = er.async_get(hass)
    ents.async_get_or_create(
        "switch",
        "pi_matrix",
        "unit-0001_living_window",
        config_entry=entry,
        suggested_object_id="custom_name",
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        ents.async_get_entity_id("switch", "pi_matrix", "unit-0001_living_window")
        == "switch.custom_name"
    )


async def test_unit_side_settings_change_is_picked_up(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    from custom_components.pi_matrix import living_window as lwmod

    now = [1000.0]
    monkeypatch.setattr(lwmod, "_mono", lambda: now[0])
    entry = await start(hass, fake_pi, legacy=True)
    await settle(hass)  # the first settings read has finished
    sw = "switch.matrix_living_window_enabled"
    assert hass.states.get(sw).state == "off"
    fake_pi.lw_settings["enabled"] = True  # changed on the unit
    coord = entry.runtime_data.coordinator
    # inside the throttle window: nothing is read
    now[0] += lwmod.SETTINGS_REFRESH_S - 1
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(sw).state == "off"
    now[0] += 2
    coord.async_update_listeners()
    await until(hass, lambda: hass.states.get(sw).state == "on")
    # a failing read keeps the last value
    fake_pi.lw_settings["enabled"] = False
    now[0] += lwmod.SETTINGS_REFRESH_S + 1

    async def boom():
        raise PiMatrixError("down")

    monkeypatch.setattr(entry.runtime_data.living_window._client, "lw_settings", boom)
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(sw).state == "on"


async def test_enabled_from_elsewhere_resets_slots_and_pushes(
    hass: HomeAssistant, fake_pi
):
    entry = await start(hass, fake_pi)
    lw = entry.runtime_data.living_window
    await until(hass, lambda: lw.enabled is False)
    n = len(calls(fake_pi, "PUT", "/lw/state"))
    lw._last_sent = {"stale": 1}
    lw._art.key, lw._art.rev = ("k", "v"), 3
    lw._thumb.key, lw._thumb.rev = ("k", "v"), 4
    fake_pi.lw_settings["enabled"] = True
    await fake_pi.push({"type": "lw_settings", "data": dict(fake_pi.lw_settings)})
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) > n)
    assert "stale" not in lw._last_sent
    assert lw._art.rev is None and lw._thumb.rev is None
