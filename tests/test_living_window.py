"""Living Window integration tests (no real timers)."""

from datetime import datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.pi_matrix.api import PiMatrixError
from custom_components.pi_matrix.living_window import (
    DEBOUNCE_S,
    FORECAST_EVERY,
    FULL_EVERY,
    lights_value,
    weather_block,
)

from .test_controls import calls
from .test_coordinator import fast_backoff, make_entry, until  # noqa: F401

WX = "weather.test_home"
LIGHTS = "light.test_porch"
NOW = datetime(2030, 6, 15, 12, 0, tzinfo=dt_util.UTC)


def fire(hass, secs):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=secs))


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


async def start(hass, fake_pi, options=None, api=2):
    fake_pi.api_version = api
    fake_pi.state["boot_id"] = "boot-1"
    entry = make_entry(hass, port=fake_pi.port)
    hass.config_entries.async_update_entry(entry, options=options or {})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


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
    fire(hass, FORECAST_EVERY.total_seconds() + 1)  # also past the 15 min mark
    await until(hass, lambda: len(forecasts) > n)
    await until(hass, lambda: len(calls(fake_pi, "PUT", "/lw/state")) == 2)
    await until(hass, lambda: calls(fake_pi, "PATCH", "/lw/state"))
    fire(hass, 2 * FULL_EVERY.total_seconds() + 5)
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
    assert hass.states.get("switch.matrix_living_window") is None


async def test_no_forwarder_without_entities(hass: HomeAssistant, fake_pi):
    await start(hass, fake_pi)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]
    assert "weather" not in put and "lights_on" not in put
    assert calls(fake_pi, "GET", "/lw/settings")


async def test_switch_and_select(hass: HomeAssistant, fake_pi, forecasts):
    await start(hass, fake_pi)
    sw = "switch.matrix_living_window"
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
    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert res["type"] == "form"
    keys = {str(k) for k in res["data_schema"].schema}
    assert {"lw_weather", "lw_lights", "lw_time_primary", "lw_dhcp_backups"} <= keys

    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {"info_entities": [], "lw_time_primary": list("abcde")},
    )
    assert res["errors"] == {"lw_time_primary": "too_many_primary"}

    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {
            "info_entities": [],
            "lw_weather": WX,
            "lw_time_primary": ["n1.test"],
            "lw_time_backup": ["n2.test", "n3.test"],
            "lw_dhcp_backups": False,
        },
    )
    assert res["type"] == "create_entry"
    assert res["data"] == {
        "info_entities": [],
        "lw_weather": WX,
        "lw_media_players": [],
    }
    assert fake_pi.lw_settings["time"] == {
        "primary": ["n1.test"],
        "backup": ["n2.test", "n3.test"],
        "dhcp_backups": False,
    }
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()


async def test_options_flow_invalid_server(hass: HomeAssistant, fake_pi, forecasts):
    entry = await start(hass, fake_pi)
    res = await hass.config_entries.options.async_init(entry.entry_id)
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
        res["flow_id"], {"info_entities": [], "lw_time_primary": ["bad host"]}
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
    res = await hass.config_entries.options.async_init(entry.entry_id)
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
        {"entity_id": "switch.matrix_living_window"},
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
    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"info_entities": [], "lw_edit_rotation": True}
    )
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
    assert res2["type"] == "create_entry"
    assert len(puts()) == n  # unchanged: no write
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()

    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"info_entities": [], "lw_edit_rotation": True}
    )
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
    assert res["type"] == "create_entry"
    rot = fake_pi.lw_settings["rotation"]
    assert rot["mode"] == "season" and rot["seasons"]["summer"] == ["harbor"]
    assert fake_pi.lw_settings["enabled"] is False
    await hass.async_block_till_done()


async def test_options_flow_rotation_fetch_error_keeps_init(
    hass: HomeAssistant, fake_pi, forecasts, monkeypatch
):
    entry = await start(hass, fake_pi)
    res = await hass.config_entries.options.async_init(entry.entry_id)

    async def boom():
        raise PiMatrixError("down")

    monkeypatch.setattr(entry.runtime_data.client, "lw_catalog", boom)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"],
        {"info_entities": ["sensor.x"], "lw_edit_rotation": True},
    )
    assert res["type"] == "create_entry"
    assert res["data"]["info_entities"] == ["sensor.x"]
    await hass.async_block_till_done()
