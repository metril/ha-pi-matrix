"""Status entity tests against the fake Pi."""

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from .test_controls import calls, svc
from .test_coordinator import fast_backoff, setup, until  # noqa: F401

STATS = {
    "clock_mhz": 1500.0,
    "core_volts": 0.85,
    "disk_used_pct": 40.5,
    "load_1m": 0.456,
    "mem_used_pct": 25.0,
    "temp_c": 51.2,
    "throttled_now": False,
    "under_voltage_now": True,
    "uptime_s": 10,
}


def s(hass, eid):
    return hass.states.get(eid)


async def test_sensors(hass: HomeAssistant, fake_pi):
    fake_pi.state["stats"] = dict(STATS)
    fake_pi.state["power"] = {"scale": 0.625}
    await setup(hass, fake_pi)
    expect = {
        "brightness_limit": "62.5",
        "fan_1_speed": "900",
        "fan_2_speed": "900",
        "temperature": "51.2",
        "cpu_clock": "1500.0",
        "core_voltage": "0.85",
        "load": "0.46",
        "memory_used": "25.0",
        "disk_used": "40.5",
    }
    for name, val in expect.items():
        assert s(hass, f"sensor.matrix_{name}").state == val, name
    assert s(hass, "binary_sensor.matrix_under_voltage").state == "on"
    assert s(hass, "binary_sensor.matrix_throttled").state == "off"
    assert s(hass, "binary_sensor.matrix_supply_dip").state == "unavailable"


async def test_supply_dip(hass: HomeAssistant, fake_pi):
    uv = {"active": True, "count": 2}
    fake_pi.state["stats"] = {**STATS, "undervoltage": uv}
    await setup(hass, fake_pi)
    assert s(hass, "binary_sensor.matrix_supply_dip").state == "on"


async def test_null_temp_and_stats_event(hass: HomeAssistant, fake_pi):
    fake_pi.state["stats"] = {**STATS, "temp_c": None}
    await setup(hass, fake_pi)
    assert s(hass, "sensor.matrix_temperature").state == "unknown"
    await fake_pi.push({"type": "stats", "data": {**STATS, "temp_c": 60.0}})
    await until(hass, lambda: s(hass, "sensor.matrix_temperature").state == "60.0")


async def test_fan_fault_and_null_fans(hass: HomeAssistant, fake_pi):
    fake_pi.state["fans"]["fans"][0]["fault"] = True
    await setup(hass, fake_pi)
    assert s(hass, "binary_sensor.matrix_fan_1_problem").state == "on"
    assert s(hass, "binary_sensor.matrix_fan_2_problem").state == "off"
    await fake_pi.push({"type": "fans", "data": None})
    await until(
        hass,
        lambda: s(hass, "binary_sensor.matrix_fan_1_problem").state == "unavailable",
    )


async def test_preview(hass: HomeAssistant, fake_pi, hass_client):
    await setup(hass, fake_pi)
    client = await hass_client()
    st = s(hass, "image.matrix_preview")
    resp = await client.get(st.attributes["entity_picture"])
    assert resp.status == 200 and await resp.read() == b"\x89PNG"
    first = st.state
    n = len(calls(fake_pi, "GET", "/preview"))
    await client.get(st.attributes["entity_picture"])
    assert len(calls(fake_pi, "GET", "/preview")) == n  # cached
    await fake_pi.push({"type": "display", "data": {"queued": 0, "source": "page"}})
    await until(hass, lambda: s(hass, "image.matrix_preview").state != first)
    st = s(hass, "image.matrix_preview")
    await client.get(st.attributes["entity_picture"])
    assert len(calls(fake_pi, "GET", "/preview")) == n + 1


async def test_update_available_and_install(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        "auto": False,
        "state": "idle",
        "installed": "0.2.0",
        "latest": "0.3.0",
    }
    entry = await setup(hass, fake_pi)
    st = s(hass, "update.matrix_os")
    assert st.state == "on"
    assert st.attributes["installed_version"] == "0.2.0"
    assert st.attributes["latest_version"] == "0.3.0"
    assert st.attributes["release_url"].endswith("/releases/tag/os-v0.3.0")
    await svc(hass, "update", "install", "update.matrix_os")
    assert len(calls(fake_pi, "POST", "/system/update")) == 1
    await fake_pi.push(
        {
            "type": "update",
            "data": {**fake_pi.state["update"], "state": "installing"},
        }
    )
    await until(hass, lambda: s(hass, "update.matrix_os").attributes["in_progress"])
    # installed version change refreshes the device sw_version
    await fake_pi.push(
        {
            "type": "update",
            "data": {
                "auto": False,
                "state": "idle",
                "installed": "0.3.0",
                "latest": None,
            },
        }
    )
    await until(hass, lambda: s(hass, "update.matrix_os").state == "off")
    dev = dr.async_get(hass).async_get_device_by_identifier(
        ("pi_matrix", "unit-0001"), entry.entry_id
    )
    assert dev.sw_version == "0.3.0"


async def test_update_failed_and_unsupported(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        "auto": False,
        "state": "idle",
        "installed": "0.2.0",
        "latest": None,
        "failed": "0.3.0",
    }
    await setup(hass, fake_pi)
    st = s(hass, "update.matrix_os")
    assert st.state == "off"
    assert st.attributes["release_summary"] == "v0.3.0 rolled back"
    assert st.attributes["latest_version"] == "0.2.0"
    await fake_pi.push(
        {"type": "update", "data": {"auto": False, "state": "unsupported"}}
    )
    await until(hass, lambda: s(hass, "update.matrix_os").state == "unavailable")


async def test_install_conflict_message(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        "auto": False,
        "state": "idle",
        "installed": "0.2.0",
        "latest": "0.3.0",
    }
    await setup(hass, fake_pi)
    fake_pi.fail_next(
        "/system/update", 409, {"error": "previous update not yet confirmed"}
    )
    with pytest.raises(HomeAssistantError, match="not yet confirmed"):
        await svc(hass, "update", "install", "update.matrix_os")


async def test_update_error_in_summary(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        "auto": False,
        "state": "idle",
        "installed": "0.2.0",
        "latest": "0.3.0",
        "error": "timed out",
    }
    await setup(hass, fake_pi)
    summary = s(hass, "update.matrix_os").attributes["release_summary"]
    assert "timed out" in summary


NESTED = {
    "auto": False,
    "app": {"state": "idle", "installed": "0.2.0", "latest": "0.2.1"},
    "os": {"state": "idle", "installed": "0.2.0", "latest": "0.3.0"},
}


async def test_app_and_os_entities(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = NESTED
    entry = await setup(hass, fake_pi)
    app, os_ = s(hass, "update.matrix_app"), s(hass, "update.matrix_os")
    assert app.state == os_.state == "on"
    assert app.attributes["latest_version"] == "0.2.1"
    assert app.attributes["release_url"].endswith("/releases/tag/v0.2.1")
    assert os_.attributes["latest_version"] == "0.3.0"
    assert os_.attributes["release_url"].endswith("/releases/tag/os-v0.3.0")
    # the OS entity keeps the id the old "firmware" entity had
    reg = er.async_get(hass)
    assert reg.async_get("update.matrix_os").unique_id.endswith("_firmware")
    assert reg.async_get("update.matrix_app").unique_id.endswith("_app")
    await svc(hass, "update", "install", "update.matrix_app")
    await svc(hass, "update", "install", "update.matrix_os")
    assert calls(fake_pi, "POST", "/system/update") == [
        {"target": "app"},
        {"target": "os"},
    ]
    await fake_pi.push(
        {
            "type": "update",
            "data": {**NESTED, "app": {**NESTED["app"], "state": "installing"}},
        }
    )
    await until(hass, lambda: s(hass, "update.matrix_app").attributes["in_progress"])
    assert not s(hass, "update.matrix_os").attributes["in_progress"]
    dev = dr.async_get(hass).async_get_device_by_identifier(
        ("pi_matrix", "unit-0001"), entry.entry_id
    )
    assert dev.sw_version == "0.2.0"


async def test_app_unsupported_does_not_hide_os(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        **NESTED,
        "app": {"state": "unsupported", "installed": "0.2.0"},
    }
    await setup(hass, fake_pi)
    assert s(hass, "update.matrix_app").state == "unavailable"
    assert s(hass, "update.matrix_os").state == "on"


async def test_flat_status_from_older_unit_is_the_os(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {
        "auto": False,
        "state": "idle",
        "installed": "0.1.6",
        "latest": "0.2.0",
    }
    await setup(hass, fake_pi)
    assert s(hass, "update.matrix_os").state == "on"
    assert s(hass, "update.matrix_os").attributes["installed_version"] == "0.1.6"
    assert s(hass, "update.matrix_app").state == "unavailable"


async def test_clock_zero_is_unknown(hass: HomeAssistant, fake_pi):
    fake_pi.state["stats"] = {**STATS, "clock_mhz": 0.0}
    await setup(hass, fake_pi)
    assert s(hass, "sensor.matrix_cpu_clock").state == "unknown"


async def test_preview_refreshes_on_library_change(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    first = s(hass, "image.matrix_preview").state
    await fake_pi.push({"type": "library", "data": {"revision": 2}})
    await until(
        hass,
        lambda: (
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))
            or s(hass, "image.matrix_preview").state != first
        ),
    )


async def test_time_source_sensor(hass: HomeAssistant, fake_pi):
    eid = "sensor.matrix_time_source"
    await setup(hass, fake_pi)  # no ptp support reported: unavailable
    assert hass.states.get(eid).state == "unavailable"
    ptp = {
        "enabled": True,
        "available": True,
        "state": "ptp",
        "port_state": "slave",
        "offset_ns": -120,
        "gm_identity": "aa.bb",
    }
    fake_pi.state["time"] = {"source": "ptp", "synced": True, "ptp": ptp}
    await fake_pi.push({"type": "full", "data": fake_pi.state})
    await until(hass, lambda: hass.states.get(eid).state == "ptp")
    a = hass.states.get(eid).attributes
    assert a["ptp_state"] == "ptp" and a["offset_ns"] == -120
    assert a["gm_identity"] == "aa.bb" and a["port_state"] == "slave"
    fake_pi.state["time"] = {
        "source": "ntp",
        "ptp": {**ptp, "state": "no_master", "port_state": None},
    }
    await fake_pi.push({"type": "full", "data": fake_pi.state})
    await until(hass, lambda: hass.states.get(eid).state == "ntp")
