"""Fixes from the integration review: ordering, dedup, scoping, safety, repairs."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix import coordinator as coord_mod
from custom_components.pi_matrix import living_window as lwmod
from custom_components.pi_matrix.api import InvalidHost, QuotaFull, build_base, seg
from custom_components.pi_matrix.const import DOMAIN
from custom_components.pi_matrix.diagnostics import async_get_config_entry_diagnostics
from custom_components.pi_matrix.entity import to_ha_error

from .ha import async_fire_time_changed
from .test_controls import calls, svc
from .test_coordinator import fast_backoff, setup, until  # noqa: F401
from .test_info_pages import start as start_info
from .test_living_window import (
    DEBOUNCE_S,
    KEEPALIVE_EVERY,
    LIGHTS,
    R_,
    RIDE_KEEPALIVE_EVERY,
    WX,
    fire,
    set_ride,
    settle,
    start,
)

HOUSE_W = "sensor.test_house_w"


async def spin(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


async def poll(cond, tries=500):
    """Wait for `cond` without `async_block_till_done` (a parked request would block it)."""
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not met")


def lw_entity(hass, domain, key):
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"unit-0001_{key}")


# settings writes -------------------------------------------------------------


async def test_patch_mode_sends_only_the_changed_fields(hass: HomeAssistant, fake_pi):
    fake_pi.state["panel"] = {
        "on": False,
        "brightness": 50,
        "content": {"type": "blank"},
    }
    await setup(hass, fake_pi)
    await svc(hass, "light", "turn_on", "light.matrix_panel", brightness=255)
    assert calls(fake_pi, "PUT", "/panel") == [{"on": True, "brightness": 100}]
    assert not calls(fake_pi, "GET", "/state")  # no read-back per write


async def test_legacy_concurrent_writes_do_not_lose_updates(
    hass: HomeAssistant, fake_pi
):
    """Two light calls write the same panel object at once on a unit without patch."""
    fake_pi.settings_patch = False
    fake_pi.state["panel"] = {
        "on": False,
        "brightness": 50,
        "content": {"type": "blank"},
    }
    await setup(hass, fake_pi)
    gate = fake_pi.hold("/state")
    a = asyncio.create_task(
        svc(hass, "light", "turn_on", "light.matrix_panel", brightness=255)
    )
    b = asyncio.create_task(
        svc(hass, "light", "turn_on", "light.matrix_panel", brightness=128)
    )
    await poll(lambda: calls(fake_pi, "GET", "/state"))
    await spin()
    assert len(calls(fake_pi, "GET", "/state")) == 1  # the second writer waits its turn
    gate.set()
    await asyncio.gather(a, b)
    panel = fake_pi.state["panel"]
    assert panel["on"] is True and panel["brightness"] == 50
    assert panel["content"] == {"type": "blank"}


@pytest.mark.parametrize("legacy", [False, True])
async def test_world_select_does_not_clobber_rotation(
    hass: HomeAssistant, fake_pi, legacy
):
    fake_pi.lw_settings = {
        "enabled": True,
        "rotation": {"mode": "daily_shuffle", "pool": ["lakeside"]},
    }
    await start(hass, fake_pi, {}, legacy=legacy)
    await settle(hass)  # the first settings read has finished
    eid = lw_entity(hass, "select", "lw_world")
    # Edited on the unit after Home Assistant last looked: the cache is stale.
    fake_pi.lw_settings["rotation"]["pool"] = ["harbor", "lakeside"]
    await svc(hass, "select", "select_option", eid, option="harbor")
    assert fake_pi.lw_settings["rotation"] == {
        "mode": "fixed",
        "fixed_world": "harbor",
        "pool": ["harbor", "lakeside"],
    }
    if not legacy:
        body = calls(fake_pi, "PUT", "/lw/settings")[-1]
        assert body == {"rotation": {"mode": "fixed", "fixed_world": "harbor"}}


async def test_refresh_does_not_overwrite_a_newer_write(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {"enabled": True, "temp_unit": "c"}
    entry = await start(hass, fake_pi, {})
    lw = entry.runtime_data.living_window
    stale = dict(lw.settings)
    release = asyncio.Event()

    async def slow_get():
        await release.wait()
        return stale

    with patch.object(lw._client, "lw_settings", slow_get):
        refresh = asyncio.create_task(lw.async_refresh_settings())
        await spin()
        write = asyncio.create_task(lw.async_patch_settings({"temp_unit": "f"}))
        await spin()
        release.set()
        await asyncio.gather(refresh, write)
    assert lw.settings["temp_unit"] == "f"


async def test_set_time_notifies_listeners(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {"enabled": True}
    entry = await start(hass, fake_pi, {})
    seen = []
    entry.runtime_data.coordinator.async_add_listener(
        lambda: seen.append(1), frozenset({"lw"})
    )
    await entry.runtime_data.living_window.async_set_time(["a.example"], [], True)
    assert seen


# forwarder ---------------------------------------------------------------------


async def test_forwards_are_sent_in_order(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    hass.states.async_set(LIGHTS, "off")
    entry = await start(hass, fake_pi, {"lw_lights": LIGHTS})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    lw = entry.runtime_data.living_window
    gate = fake_pi.hold("/lw/state")
    hass.states.async_set(LIGHTS, "on")
    first = asyncio.create_task(lw._send({"lights_on"}))
    await poll(lambda: len(calls(fake_pi, "PATCH", "/lw/state")) == 1)
    hass.states.async_set(LIGHTS, "off")
    second = asyncio.create_task(lw._send({"lights_on"}))
    await spin()
    assert len(calls(fake_pi, "PATCH", "/lw/state")) == 1  # waits for the first
    gate.set()
    await asyncio.gather(first, second)
    assert calls(fake_pi, "PATCH", "/lw/state") == [
        {"lights_on": True},
        {"lights_on": False},
    ]


async def test_unchanged_blocks_are_skipped_but_keepalives_are_sent(
    hass: HomeAssistant, fake_pi
):
    fake_pi.lw_settings["enabled"] = True
    hass.states.async_set(HOUSE_W, "100")
    entry = await start(hass, fake_pi, {"lw_house_w": HOUSE_W})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    lw = entry.runtime_data.living_window
    await lw._send({"energy"})  # same as the full push
    hass.states.async_set(HOUSE_W, "100.4")  # rounds to the same watts
    await lw._send({"energy"})
    assert calls(fake_pi, "PATCH", "/lw/state") == []
    hass.states.async_set(HOUSE_W, "150")
    await lw._send({"energy"})
    assert [p["energy"]["house_w"] for p in calls(fake_pi, "PATCH", "/lw/state")] == [
        150
    ]
    fire(hass, KEEPALIVE_EVERY.total_seconds() + 1)
    await until(hass, lambda: len(calls(fake_pi, "PATCH", "/lw/state")) == 2)
    assert calls(fake_pi, "PATCH", "/lw/state")[1]["energy"]["house_w"] == 150


async def test_energy_has_a_minimum_gap(hass: HomeAssistant, fake_pi, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(lwmod, "_mono", lambda: now[0])
    fake_pi.lw_settings["enabled"] = True
    hass.states.async_set(HOUSE_W, "100")
    await start(hass, fake_pi, {"lw_house_w": HOUSE_W})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    hass.states.async_set(HOUSE_W, "200")
    fire(hass, DEBOUNCE_S + 0.1)
    await until(hass, lambda: len(calls(fake_pi, "PATCH", "/lw/state")) == 1)
    hass.states.async_set(HOUSE_W, "300")  # inside the gap: held
    fire(hass, DEBOUNCE_S + 0.1)
    await settle(hass)
    assert len(calls(fake_pi, "PATCH", "/lw/state")) == 1
    now[0] += lwmod.MIN_GAP_S["energy"]
    fire(hass, lwmod.MIN_GAP_S["energy"] + 0.1)  # the held change becomes due
    await hass.async_block_till_done()
    fire(hass, lwmod.MIN_GAP_S["energy"] + DEBOUNCE_S + 1)
    await until(hass, lambda: len(calls(fake_pi, "PATCH", "/lw/state")) == 2)
    assert calls(fake_pi, "PATCH", "/lw/state")[1]["energy"]["house_w"] == 300


async def test_unload_cancels_pending_forwards(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    hass.states.async_set(LIGHTS, "off")
    entry = await start(hass, fake_pi, {"lw_lights": LIGHTS})
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    lw = entry.runtime_data.living_window
    hass.states.async_set(LIGHTS, "on")  # debounce timer now pending
    assert lw._timer is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert lw._timer is None and not lw._tasks
    fire(hass, DEBOUNCE_S + 60)
    await hass.async_block_till_done()
    assert calls(fake_pi, "PATCH", "/lw/state") == []


async def test_unload_cancels_info_page_timers(hass: HomeAssistant, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start_info(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    pages = entry.runtime_data.info_pages
    hass.states.async_set("sensor.a", "2")
    await until(hass, lambda: calls(fake_pi, "PATCH", "/pages/ha_sensor_a/data"))
    hass.states.async_set("sensor.a", "3")  # held by the cooldown
    assert pages._timers
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not pages._timers and not pages._tasks
    fire(hass, 60)
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "PATCH", "/pages/ha_sensor_a/data")) == 1


async def test_info_pages_are_not_rewritten_on_reconnect(hass: HomeAssistant, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start_info(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    await entry.runtime_data.info_pages.async_reconcile()
    assert len(calls(fake_pi, "PUT", "/pages/ha_sensor_a")) == 1
    assert len(calls(fake_pi, "PUT", "/playlists/ha")) == 1


# push events ---------------------------------------------------------------------


async def test_settings_arrive_as_events_and_are_not_polled(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(lwmod, "_mono", lambda: now[0])
    entry = await start(hass, fake_pi, {})
    sw = "switch.matrix_living_window_enabled"
    assert hass.states.get(sw).state == "off"
    await fake_pi.push({"type": "lw_settings", "data": {"enabled": True}})
    await until(hass, lambda: hass.states.get(sw).state == "on")
    now[0] += 10 * lwmod.SETTINGS_REFRESH_S
    await fake_pi.push({"type": "stats", "data": {"cpu": 1}})
    await until(
        hass, lambda: entry.runtime_data.coordinator.data["stats"] == {"cpu": 1}
    )
    await settle(hass)
    assert not calls(fake_pi, "GET", "/lw/settings")


async def test_est_ftp_arrives_as_an_event(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings["enabled"] = True
    set_ride(hass, "off")
    await start(hass, fake_pi, R_)
    await until(hass, lambda: calls(fake_pi, "PUT", "/lw/state"))
    await until(hass, lambda: calls(fake_pi, "GET", "/lw/state"))
    await settle(hass)
    reads = len(calls(fake_pi, "GET", "/lw/state"))  # one at connect, none after
    eid = lw_entity(hass, "sensor", "lw_ride_est_ftp_w")
    await fake_pi.set_est_ftp(231)
    await until(hass, lambda: hass.states.get(eid).state == "231")
    set_ride(hass, "on")
    fire(hass, DEBOUNCE_S + 0.1)
    fire(hass, 3 * RIDE_KEEPALIVE_EVERY.total_seconds())
    await settle(hass)
    assert len(calls(fake_pi, "GET", "/lw/state")) == reads


async def test_time_event_updates_the_time_source(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    ent = "sensor.matrix_time_source"
    await fake_pi.push(
        {"type": "time", "data": {"source": "ptp", "ptp": {"available": True}}}
    )
    await until(hass, lambda: hass.states.get(ent).state == "ptp")


async def test_listeners_only_hear_their_keys_and_changes(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    seen: list[str] = []
    c.async_add_listener(lambda: seen.append("stats"), frozenset({"stats"}))
    c.async_add_listener(lambda: seen.append("any"))
    await fake_pi.push({"type": "panel", "data": {"on": False}})
    await until(hass, lambda: c.data["panel"] == {"on": False})
    assert seen == ["any"]
    await fake_pi.push({"type": "stats", "data": {"cpu": 1}})
    await until(hass, lambda: c.data["stats"] == {"cpu": 1})
    assert seen == ["any", "stats", "any"]
    await fake_pi.push({"type": "stats", "data": {"cpu": 1}})  # unchanged: skipped
    await fake_pi.push({"type": "display", "data": {"x": 1}})
    await until(hass, lambda: c.data["display"] == {"x": 1})
    assert seen == ["any", "stats", "any", "any"]


async def test_event_stream_is_closed_before_reconnecting(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    await c.async_stop()
    log: list[str] = []

    async def events():
        log.append("open")
        try:
            yield {"type": "full", "data": dict(fake_pi.state)}
            yield {"no": "type"}  # apply() raises on this
        finally:
            log.append("close")

    with patch.object(c.client, "events", events):
        c.async_start()
        await until(hass, lambda: len(log) >= 3)
        await c.async_stop()
    assert log[:3] == ["open", "close", "open"]


# safety --------------------------------------------------------------------------


def test_seg_and_host_validation():
    assert seg("../lw/state#") == "..%2Flw%2Fstate%23"
    assert build_base("[::1]", 8080) == "http://[::1]:8080/api/v1"
    assert build_base("192.0.2.1", 80) == "http://192.0.2.1/api/v1"
    assert build_base("192.0.2.1", 8080) == "http://192.0.2.1:8080/api/v1"
    for bad in ("a.b/x?", "user@host", "host#x", "a b", ""):
        with pytest.raises(InvalidHost):
            build_base(bad, 80)


@pytest.mark.parametrize("page", ["../lw/state#", "a/b", "UPPER", "x" * 33, ""])
async def test_page_id_is_validated(hass: HomeAssistant, fake_pi, page):
    entry = await setup(hass, fake_pi)
    for service, extra in (("show_page", {}), ("set_page_data", {"text": "x"})):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                service,
                {"config_entry_id": entry.entry_id, "page": page, **extra},
                blocking=True,
            )
    assert not [c for c in fake_pi.calls if c[0] in ("PUT", "PATCH")]


async def test_wrong_shaped_reply_is_a_clean_error(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    fake_pi.fail_next("/panel", 200, [1, 2])
    with pytest.raises(HomeAssistantError) as err:
        await svc(hass, "light", "turn_on", "light.matrix_panel")
    assert err.value.translation_key == "request_failed"


async def test_setup_retries_on_a_malformed_capabilities_reply(
    hass: HomeAssistant, fake_pi
):
    fake_pi.fail_next("/capabilities", 200, [])
    entry = await setup(hass, fake_pi)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_action_401_starts_reauth(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.revoked = True  # REST 401 only; the socket stays open
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "show_page",
            {"config_entry_id": entry.entry_id, "page": "clock"},
            blocking=True,
        )
    assert err.value.translation_key == "auth_rejected"
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [f for f in flows if f["context"]["source"] == "reauth"]


def test_errors_are_translated():
    err = to_ha_error(QuotaFull())
    assert (err.translation_domain, err.translation_key) == (DOMAIN, "storage_full")


async def test_remove_revokes_the_token(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    await hass.config_entries.async_remove(entry.entry_id)
    assert len([c for c in fake_pi.calls if c[:2] == ("DELETE", "/auth/token")]) == 1


async def test_remove_ignores_a_failed_revoke(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.fail_next("/auth/token", 500)
    await hass.config_entries.async_remove(entry.entry_id)
    assert not hass.config_entries.async_entries(DOMAIN)


# repairs and diagnostics -----------------------------------------------------------


async def test_storage_full_raises_and_clears_a_repair(hass: HomeAssistant, fake_pi):
    hass.states.async_set("sensor.a", "1")
    fake_pi.fail_next("/pages/ha_sensor_a", 507)
    entry = await start_info(hass, fake_pi, ["sensor.a"])
    issues = ir.async_get(hass)
    issue_id = f"storage_full_{entry.entry_id}"
    await until(hass, lambda: issues.async_get_issue(DOMAIN, issue_id))
    await entry.runtime_data.info_pages.async_reconcile()  # room again
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_old_api_with_living_window_options_raises_a_repair(
    hass: HomeAssistant, fake_pi
):
    hass.states.async_set(WX, "sunny")
    entry = await start(hass, fake_pi, {"lw_weather": WX}, api=1)
    issue_id = f"lw_api_old_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_old_api_without_options_has_no_repair(hass: HomeAssistant, fake_pi):
    entry = await start(hass, fake_pi, {}, api=1)
    assert not ir.async_get(hass).async_get_issue(
        DOMAIN, f"lw_api_old_{entry.entry_id}"
    )


async def test_diagnostics_redacts_secrets(hass: HomeAssistant, fake_pi):
    fake_pi.lw_settings = {
        "enabled": True,
        "site": {"lat": 1.5, "lon": 2.5},
        "mosaic": {"base_url": "http://secret.example", "has_api_key": True},
    }
    entry = await start(hass, fake_pi, {"lw_weather": WX})
    out = await async_get_config_entry_diagnostics(hass, entry)
    text = str(out)
    for secret in (
        fake_pi.token,
        "127.0.0.1",
        "secret.example",
        "1.5",
        "unit-0001",
        WX,
    ):
        assert secret not in text
    assert out["settings_patch"] is True and out["living_window"]["enabled"] is True
    assert out["data"]["panel"]


def test_unused_imports_guard():
    # coord_mod is patched by fast_backoff; keep the import referenced.
    assert coord_mod.BACKOFF and dt_util and timedelta and async_fire_time_changed


async def test_diagnostics_unloaded_entry_and_new_redactions(hass: HomeAssistant):
    from tests.ha import MockConfigEntry

    entry = MockConfigEntry(domain="pi_matrix", data={"host": "h", "token": "t"})
    entry.add_to_hass(hass)
    out = await async_get_config_entry_diagnostics(hass, entry)
    assert out["loaded"] is False and "t" != out["entry"]["token"]
    from homeassistant.components.diagnostics import async_redact_data

    from custom_components.pi_matrix.diagnostics import TO_REDACT

    red = async_redact_data(
        {"time": {"primary": "ntp.corp", "backup": ["x"]}, "pages": {"text": "hi"}},
        TO_REDACT,
    )
    assert "ntp.corp" not in str(red) and "hi" not in str(red)
