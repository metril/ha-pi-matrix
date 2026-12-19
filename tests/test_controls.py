"""Control entity tests against the fake Pi."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix import coordinator as coord_mod

from .ha import async_fire_time_changed
from .test_coordinator import fast_backoff, setup, until  # noqa: F401


def calls(fake_pi, method, path):
    return [b for m, p, b in fake_pi.calls if (m, p) == (method, path)]


async def svc(hass, domain, service, entity_id, **data):
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )


async def test_panel_light(hass: HomeAssistant, fake_pi):
    content = {"type": "page", "id": "clock"}
    fake_pi.state["panel"] = {
        "on": True,
        "brightness": 50,
        "brightness_cap": 60,
        "content": content,
    }
    await setup(hass, fake_pi)
    st = hass.states.get("light.matrix_panel")
    assert st.state == "on" and st.attributes["brightness"] == 128
    await svc(hass, "light", "turn_on", "light.matrix_panel", brightness=255)
    assert calls(fake_pi, "PUT", "/panel")[-1] == {"on": True, "brightness": 100}
    assert fake_pi.state["panel"]["content"] == content
    await until(
        hass,
        lambda: hass.states.get("light.matrix_panel").attributes["brightness"] == 255,
    )
    await svc(hass, "light", "turn_off", "light.matrix_panel")
    assert calls(fake_pi, "PUT", "/panel")[-1] == {"on": False}
    await until(hass, lambda: hass.states.get("light.matrix_panel").state == "off")


async def test_strip_light(hass: HomeAssistant, fake_pi):
    fake_pi.state["strip"] = {
        "on": True,
        "brightness": 128,
        "color": {"r": 1, "g": 2, "b": 3},
    }
    await setup(hass, fake_pi)
    st = hass.states.get("light.matrix_strip")
    assert st.attributes["effect_list"] == ["solid", "rainbow", "breathe"]
    assert st.attributes["rgb_color"] == (1, 2, 3)
    await svc(
        hass,
        "light",
        "turn_on",
        "light.matrix_strip",
        effect="rainbow",
        rgb_color=[9, 8, 7],
    )
    assert calls(fake_pi, "PUT", "/strip")[-1] == {
        "on": True,
        "effect": "rainbow",
        "color": {"r": 9, "g": 8, "b": 7},
    }
    assert fake_pi.state["strip"]["brightness"] == 128
    await until(
        hass,
        lambda: hass.states.get("light.matrix_strip").attributes["effect"] == "rainbow",
    )


async def test_fans(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    st = hass.states.get("fan.matrix_fan_1")
    assert st.attributes["percentage"] == 30 and st.attributes["preset_mode"] == "auto"
    await svc(hass, "fan", "set_percentage", "fan.matrix_fan_1", percentage=33)
    assert calls(fake_pi, "PUT", "/fans/1")[-1] == {
        "mode": {"mode": "manual", "percent": 40}
    }
    await svc(hass, "fan", "set_preset_mode", "fan.matrix_fan_2", preset_mode="auto")
    assert calls(fake_pi, "PUT", "/fans/2")[-1] == {"mode": {"mode": "auto"}}
    await svc(hass, "fan", "turn_off", "fan.matrix_fan_2")
    assert calls(fake_pi, "PUT", "/fans/2")[-1]["mode"] == {
        "mode": "manual",
        "percent": 0,
    }
    await svc(hass, "fan", "turn_on", "fan.matrix_fan_2")
    assert calls(fake_pi, "PUT", "/fans/2")[-1] == {"mode": {"mode": "auto"}}


async def test_fans_null_unavailable(hass: HomeAssistant, fake_pi):
    fake_pi.state["fans"] = None
    await setup(hass, fake_pi)
    for e in ("fan.matrix_fan_1", "fan.matrix_fan_2"):
        assert hass.states.get(e).state == "unavailable"
    assert hass.states.get("light.matrix_panel").state != "unavailable"


async def test_playlist_select(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {
        "a": {"id": "a", "name": "Day", "items": []},
        "b": {"id": "b", "name": "Day", "items": []},
        "c": {"id": "c", "name": "Night", "items": []},
    }
    fake_pi.state["panel"] = {
        "on": True,
        "brightness": 50,
        "content": {"type": "playlist", "id": "c"},
    }
    await setup(hass, fake_pi)
    ent = "select.matrix_playlist"
    await until(hass, lambda: len(hass.states.get(ent).attributes["options"]) == 3)
    st = hass.states.get(ent)
    assert st.attributes["options"] == ["Day (a)", "Day (b)", "Night"]
    assert st.state == "Night"
    fake_pi.playlists["d"] = {"id": "d", "name": "New", "items": []}
    await fake_pi.push({"type": "library", "data": {"revision": 2}})
    await until(
        hass,
        lambda: (
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
            or "New" in hass.states.get(ent).attributes["options"]
        ),
    )
    assert "New" in hass.states.get(ent).attributes["options"]
    await svc(hass, "select", "select_option", ent, option="Day (b)")
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == {
        "type": "playlist",
        "id": "b",
    }
    await until(hass, lambda: hass.states.get(ent).state == "Day (b)")


async def test_playlist_none_when_not_playlist(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    await setup(hass, fake_pi)
    await until(
        hass, lambda: hass.states.get("select.matrix_playlist").state != "unavailable"
    )
    assert hass.states.get("select.matrix_playlist").state == "unknown"


async def test_switch_and_button(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    await svc(hass, "switch", "turn_on", "switch.matrix_auto_update")
    assert calls(fake_pi, "PUT", "/system/update")[-1] == {"auto": True}
    await until(
        hass, lambda: hass.states.get("switch.matrix_auto_update").state == "on"
    )
    await svc(hass, "button", "press", "button.matrix_reboot")
    assert calls(fake_pi, "POST", "/system/reboot")
    await svc(hass, "button", "press", "button.matrix_shut_down")
    assert calls(fake_pi, "POST", "/system/shutdown")


async def test_power_limiter_switch(hass: HomeAssistant, fake_pi):
    fake_pi.state["power_settings"] = {"j1_budget_a": 7.0}
    await setup(hass, fake_pi)
    ent = "switch.matrix_power_limiter"
    assert hass.states.get(ent).state == "on"
    await svc(hass, "switch", "turn_off", ent)
    assert calls(fake_pi, "PUT", "/power")[-1] == {"limiter_enabled": False}
    assert fake_pi.state["power_settings"]["j1_budget_a"] == 7.0
    await until(hass, lambda: hass.states.get(ent).state == "off")
    await svc(hass, "switch", "turn_on", ent)
    assert calls(fake_pi, "PUT", "/power")[-1]["limiter_enabled"] is True
    await until(hass, lambda: hass.states.get(ent).state == "on")
    assert er.async_get(hass).async_get(ent).entity_category == "config"


async def test_panel_reinit_switch(hass: HomeAssistant, fake_pi):
    fake_pi.state["power_settings"] = {"j1_budget_a": 7.0}
    await setup(hass, fake_pi)
    ent = "switch.matrix_panel_re_setup"
    assert hass.states.get(ent).state == "on"
    await svc(hass, "switch", "turn_off", ent)
    assert calls(fake_pi, "PUT", "/power")[-1] == {"panel_reinit": False}
    await until(hass, lambda: hass.states.get(ent).state == "off")
    await svc(hass, "switch", "turn_on", ent)
    assert calls(fake_pi, "PUT", "/power")[-1]["panel_reinit"] is True
    await until(hass, lambda: hass.states.get(ent).state == "on")
    assert er.async_get(hass).async_get(ent).entity_category == "config"


async def test_errors_mapped(hass: HomeAssistant, fake_pi):
    fake_pi.state["panel"] = {
        "on": True,
        "brightness": 50,
        "content": {"type": "blank"},
    }
    await setup(hass, fake_pi)
    fake_pi.fail_next("/panel", 422, {"field": "brightness", "message": "too high"})
    with pytest.raises(ServiceValidationError, match="brightness: too high"):
        await svc(hass, "light", "turn_on", "light.matrix_panel")
    fake_pi.fail_next("/system/reboot", 500)
    with pytest.raises(HomeAssistantError):
        await svc(hass, "button", "press", "button.matrix_reboot")


async def test_all_unavailable_on_ws_drop(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    ents = [
        "light.matrix_panel",
        "light.matrix_strip",
        "fan.matrix_fan_1",
        "select.matrix_playlist",
        "switch.matrix_auto_update",
        "switch.matrix_power_limiter",
        "button.matrix_reboot",
        "button.matrix_shut_down",
    ]
    with patch.object(coord_mod, "OUTAGE_GRACE", 0):
        fake_pi.fail_next("/events", 500)
        await fake_pi.drop_ws()
        await until(
            hass, lambda: all(hass.states.get(e).state == "unavailable" for e in ents)
        )
        await until(
            hass, lambda: all(hass.states.get(e).state != "unavailable" for e in ents)
        )


async def test_back_to_back_calls_both_stick(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    fake_pi.state["panel"] = {
        "on": True,
        "brightness": 50,
        "content": {"type": "blank"},
    }
    await setup(hass, fake_pi)
    await until(
        hass,
        lambda: (
            hass.states.get("select.matrix_playlist").attributes["options"] == ["Day"]
        ),
    )
    fake_pi.push_delay = 0.1
    await svc(hass, "select", "select_option", "select.matrix_playlist", option="Day")
    await svc(hass, "light", "turn_on", "light.matrix_panel", brightness=255)
    assert [b for b in calls(fake_pi, "PUT", "/panel")] == [
        {"content": {"type": "playlist", "id": "a"}},
        {"on": True, "brightness": 100},
    ]
    assert fake_pi.state["panel"]["content"] == {"type": "playlist", "id": "a"}
    await until(hass, lambda: not fake_pi._tasks)


async def test_library_burst_coalesced(hass: HomeAssistant, fake_pi):
    fake_pi.settings_patch = False  # an older unit: 30 s select debounce
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    writes = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: (
            writes.append(e) if e.data["entity_id"] == "image.matrix_preview" else None
        ),
    )
    await until(hass, lambda: calls(fake_pi, "GET", "/playlists"))
    for _ in range(5):  # let the other first reads (info pages) land
        await asyncio.sleep(0.02)
        await hass.async_block_till_done()
    n = len(calls(fake_pi, "GET", "/playlists"))
    for rev in range(2, 12):
        await fake_pi.push({"type": "library", "data": {"revision": rev}})
    await until(hass, lambda: c.data["library_revision"] == 11)
    assert len(calls(fake_pi, "GET", "/playlists")) == n  # debounced
    assert not writes
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    await until(hass, lambda: len(writes) == 1)  # image throttled to 15 s
    assert len(calls(fake_pi, "GET", "/playlists")) == n
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await until(hass, lambda: len(calls(fake_pi, "GET", "/playlists")) == n + 1)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(("patch_caps", "wait"), [(True, 3), (False, 31)])
async def test_playlist_select_debounce_by_unit_capability(
    hass: HomeAssistant, fake_pi, patch_caps, wait
):
    fake_pi.settings_patch = patch_caps
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    entry = await setup(hass, fake_pi)
    await until(hass, lambda: calls(fake_pi, "GET", "/playlists"))
    for _ in range(5):  # let the other first reads (info pages) land
        await asyncio.sleep(0.02)
        await hass.async_block_till_done()
    n = len(calls(fake_pi, "GET", "/playlists"))
    await fake_pi.push({"type": "library", "data": {"revision": 50}})
    c = entry.runtime_data.coordinator
    await until(hass, lambda: c.data["library_revision"] == 50)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert len(calls(fake_pi, "GET", "/playlists")) == n
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=wait))
    await until(hass, lambda: len(calls(fake_pi, "GET", "/playlists")) == n + 1)


async def test_playlist_select_unavailable_until_options_load(
    hass: HomeAssistant, fake_pi
):
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    gate = fake_pi.hold("/playlists")
    entry = await setup(hass, fake_pi)
    await until(hass, lambda: calls(fake_pi, "GET", "/playlists"))
    assert hass.states.get("select.matrix_playlist").state == "unavailable"
    ent = next(
        e
        for e in hass.data["select"].entities
        if e.entity_id == "select.matrix_playlist"
    )
    with pytest.raises(HomeAssistantError) as err:
        await ent.async_select_option("Day")
    assert err.value.translation_key == "options_loading"
    gate.set()
    await until(
        hass, lambda: hass.states.get("select.matrix_playlist").state != "unavailable"
    )
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_entity_action_401_starts_reauth_once(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    fake_pi.revoked = True  # REST 401 only; the socket stays open
    for _ in range(2):
        with pytest.raises(HomeAssistantError):
            await svc(hass, "light", "turn_off", "light.matrix_panel")
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert len([f for f in flows if f["context"]["source"] == "reauth"]) == 1


async def test_brightness_cap_number(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    entity_id = "number.matrix_panel_brightness_cap"
    assert hass.states.get(entity_id).state == "50"
    assert er.async_get(hass).async_get(entity_id).entity_category == "config"
    await svc(hass, "number", "set_value", entity_id, value=70)
    assert calls(fake_pi, "PUT", "/panel")[-1] == {"brightness_cap": 70}
    await until(hass, lambda: hass.states.get(entity_id).state == "70")


SAMPLING = {
    "select.matrix_strip_sample_region": "auto",
    "select.matrix_strip_colour_pick": "vivid",
    "number.matrix_strip_saturation": "1.0",
    "number.matrix_strip_smoothing": "200",
}


async def test_strip_sampling_unavailable_when_absent(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    for entity_id in SAMPLING:
        assert hass.states.get(entity_id).state == "unavailable"


async def test_strip_sampling_entities(hass: HomeAssistant, fake_pi):
    fake_pi.state["strip"].update(
        sample_region="auto", sample_method="vivid", saturation=1.0, smoothing_ms=200
    )
    await setup(hass, fake_pi)
    reg = er.async_get(hass)
    for entity_id, state in SAMPLING.items():
        assert hass.states.get(entity_id).state == state
        assert reg.async_get(entity_id).entity_category == "config"
    await svc(
        hass,
        "select",
        "select_option",
        "select.matrix_strip_sample_region",
        option="lower_third",
    )
    assert calls(fake_pi, "PUT", "/strip")[-1] == {"sample_region": "lower_third"}
    await svc(
        hass,
        "select",
        "select_option",
        "select.matrix_strip_colour_pick",
        option="dominant",
    )
    assert calls(fake_pi, "PUT", "/strip")[-1] == {"sample_method": "dominant"}
    await svc(hass, "number", "set_value", "number.matrix_strip_saturation", value=1.5)
    assert calls(fake_pi, "PUT", "/strip")[-1] == {"saturation": 1.5}
    await svc(hass, "number", "set_value", "number.matrix_strip_smoothing", value=500)
    assert calls(fake_pi, "PUT", "/strip")[-1] == {"smoothing_ms": 500}
    await until(
        hass,
        lambda: (
            hass.states.get("select.matrix_strip_sample_region").state == "lower_third"
            and hass.states.get("select.matrix_strip_colour_pick").state == "dominant"
            and hass.states.get("number.matrix_strip_saturation").state == "1.5"
            and hass.states.get("number.matrix_strip_smoothing").state == "500"
        ),
    )


async def test_select_refreshes_after_revision_reset(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    await setup(hass, fake_pi)
    ent = "select.matrix_playlist"
    n = len(calls(fake_pi, "GET", "/playlists"))
    await fake_pi.push({"type": "library", "data": {"revision": 50}})
    await hass.async_block_till_done()
    # One jump per step: a second jump while the read is in flight would time it out.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await until(hass, lambda: len(calls(fake_pi, "GET", "/playlists")) > n)
    await hass.async_block_till_done()
    # unit reboots: revision counter restarts low, with a new playlist
    fake_pi.playlists["r"] = {"id": "r", "name": "Ride", "items": []}
    await fake_pi.push({"type": "library", "data": {"revision": 3}})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=62))
    await until(hass, lambda: "Ride" in hass.states.get(ent).attributes["options"])


async def test_light_ignores_stale_cache_on_a_legacy_unit(hass: HomeAssistant, fake_pi):
    """Without `settings_patch` the current object is read fresh before the full PUT."""
    fake_pi.settings_patch = False
    a = {"type": "page", "id": "a"}
    b = {"type": "playlist", "id": "b"}
    fake_pi.state["panel"] = {"on": False, "brightness": 50, "content": a}
    await setup(hass, fake_pi)
    fake_pi.state["panel"] = {**fake_pi.state["panel"], "content": b}
    await svc(hass, "light", "turn_on", "light.matrix_panel")
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == b
    fake_pi.state["panel"] = {**fake_pi.state["panel"], "content": a}
    await svc(hass, "light", "turn_off", "light.matrix_panel")
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == a
