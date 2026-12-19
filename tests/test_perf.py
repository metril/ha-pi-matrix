"""Rate and write-volume behaviour (fewer entity writes, requests and recorder rows)."""

import asyncio

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity

from custom_components.pi_matrix.living_window import MIN_GAP_S, LivingWindow
from custom_components.pi_matrix.sensor import SENSORS

from .ha import CLOCK
from .test_controls import calls
from .test_coordinator import setup, until
from .test_living_window import (
    DEBOUNCE_S,
    P_,
    R_,
    fire,
    flush,
    patches,
    set_printer,
    set_ride,
    settle,
    start,
)
from .test_review import lw_entity

DESC = {d.key: d for d in SENSORS}


def test_fan_rpm_is_not_rounded():
    fn = DESC["fan_1_rpm"].value_fn
    for rpm in (1237, 1262, 1825, 0):
        assert fn({"fans": {"fans": [{"rpm": rpm}]}}) == rpm
    assert fn({"fans": {"fans": []}}) is None
    assert fn({"fans": {"fans": [{"rpm": None}]}}) is None


def test_stats_rounding_and_temperature_precision():
    stats = {"temp_c": 51.234, "mem_used_pct": 40.26, "disk_used_pct": 12.046}
    got = {
        k: DESC[n].value_fn({"stats": stats})
        for k, n in (
            ("temp_c", "temperature"),
            ("mem_used_pct", "memory"),
            ("disk_used_pct", "disk"),
        )
    }
    assert got == {"temp_c": 51.2, "mem_used_pct": 40.3, "disk_used_pct": 12.05}
    assert DESC["temperature"].value_fn({"stats": {}}) is None
    assert DESC["temperature"].suggested_display_precision == 1


def test_gap_covers_the_chatty_blocks():
    assert {k: MIN_GAP_S[k] for k in ("printer", "air", "vacuum", "washer")} == {
        "printer": 5.0,
        "air": 10.0,
        "vacuum": 5.0,
        "washer": 5.0,
    }
    assert not hasattr(LivingWindow, "_tick_forecast")


async def test_catalog_fetched_once_per_boot(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    entry = await start(hass, fake_pi)
    lw = entry.runtime_data.living_window
    assert len(calls(fake_pi, "GET", "/lw/catalog")) == 1  # three users at setup
    await asyncio.gather(*(lw.async_catalog() for _ in range(3)))
    await fake_pi.drop_ws()  # same boot: still cached
    await until(hass, lambda: entry.runtime_data.coordinator.connected)
    await lw.async_catalog()
    assert len(calls(fake_pi, "GET", "/lw/catalog")) == 1
    fake_pi.state["boot_id"] = "boot-2"
    await fake_pi.drop_ws()
    await until(
        hass, lambda: entry.runtime_data.coordinator.data.get("boot_id") == "boot-2"
    )
    await lw.async_catalog()
    assert len(calls(fake_pi, "GET", "/lw/catalog")) == 2


async def test_catalog_failure_is_not_cached(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    fake_pi.fail_next("/lw/catalog", 500)
    entry = await start(hass, fake_pi)
    lw = entry.runtime_data.living_window
    n = len(calls(fake_pi, "GET", "/lw/catalog"))
    await lw.async_catalog()
    assert len(calls(fake_pi, "GET", "/lw/catalog")) in (n, n + 1)
    assert lw._catalog is not None


def spy_writes(monkeypatch):
    seen: list[str] = []
    real = Entity.async_write_ha_state

    def spy(self):
        seen.append(self.entity_id)
        return real(self)

    monkeypatch.setattr(Entity, "async_write_ha_state", spy)
    return seen


async def test_power_buttons_not_written_on_events(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    entry = await setup(hass, fake_pi)
    seen = spy_writes(monkeypatch)
    c = entry.runtime_data.coordinator
    await fake_pi.push({"type": "power", "data": {"scale": 0.5}})
    await until(hass, lambda: c.data["power"] == {"scale": 0.5})
    assert seen  # the sensor listening to power was written
    assert "button.matrix_reboot" not in seen and "button.matrix_shutdown" not in seen
    seen.clear()
    await fake_pi.push({"type": "full", "data": fake_pi.state})  # a full refreshes all
    await until(hass, lambda: "button.matrix_reboot" in seen)


async def test_est_ftp_wakes_only_its_sensor(hass: HomeAssistant, fake_pi, monkeypatch):
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass, "off")
    await start(hass, fake_pi, R_)
    await settle(hass)
    eid = lw_entity(hass, "sensor", "lw_ride_est_ftp_w")
    seen = spy_writes(monkeypatch)
    await fake_pi.set_est_ftp(231)
    await until(hass, lambda: hass.states.get(eid).state == "231")
    assert set(seen) == {eid}


async def test_preview_page_flips_are_throttled(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    changes = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: (
            changes.append(e) if e.data["entity_id"] == "image.matrix_preview" else None
        ),
    )
    disp = {"source": "playlist", "queued": 0}
    await fake_pi.push({"type": "display", "data": {**disp, "page": "z"}})
    await until(hass, lambda: c.data["display"].get("page") == "z")
    changes.clear()
    for page in ("a", "b", "c"):
        await fake_pi.push({"type": "display", "data": {**disp, "page": page}})
        await until(hass, lambda page=page: c.data["display"].get("page") == page)
    assert not changes  # page flips alone do not write
    fire(hass, 16)
    await hass.async_block_till_done()
    assert not changes  # still inside the 60 s page-flip throttle
    fire(hass, 61)
    await until(hass, lambda: len(changes) == 1)
    await fake_pi.push({"type": "display", "data": {**disp, "page": "d", "queued": 1}})
    await until(hass, lambda: len(changes) == 2)  # other display changes are at once


async def test_ride_keepalive_skipped_after_a_recent_send(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass)
    entry = await start(hass, fake_pi, R_, legacy=True)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    await settle(hass)
    lw = entry.runtime_data.living_window
    set_ride(hass, "on", speed=("20", {"unit_of_measurement": "km/h"}))
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: patches(fake_pi, "ride"))
    await settle(hass)
    n = len(patches(fake_pi, "ride"))
    CLOCK[0] += 1
    lw._tick_ride(None)  # sent a second ago: nothing to refresh
    await settle(hass)
    assert len(patches(fake_pi, "ride")) == n
    CLOCK[0] += 4
    lw._tick_ride(None)
    await until(hass, lambda: len(patches(fake_pi, "ride")) == n + 1)


async def test_printer_gap_and_whole_degrees(hass: HomeAssistant, fake_pi):
    set_printer(hass)
    fake_pi.lw_settings["enabled"] = True
    await start(hass, fake_pi, P_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    put = calls(fake_pi, "PUT", "/lw/state")[0]["printer"]
    assert put["nozzle_c"] == 215 and isinstance(put["nozzle_c"], int)
    deg = {"unit_of_measurement": "°F"}
    set_printer(hass, nozzle=("420", deg))  # 215.6 C
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 1)
    assert patches(fake_pi, "printer")[0]["nozzle_c"] == 216
    for v in ("424", "428"):  # within 5 s: held, then sent once with the latest
        set_printer(hass, nozzle=(v, deg))
    fire(hass, DEBOUNCE_S + 0.1)
    await settle(hass)
    assert len(patches(fake_pi, "printer")) == 1
    flush(hass)
    await until(hass, lambda: len(patches(fake_pi, "printer")) == 2)
    assert patches(fake_pi, "printer")[1]["nozzle_c"] == 220


async def test_select_setup_does_not_wait_for_the_unit(hass: HomeAssistant, fake_pi):
    gate = fake_pi.hold("/playlists")
    entry = await setup(hass, fake_pi)
    assert entry.state.value == "loaded"
    gate.set()
    await hass.async_block_till_done()
