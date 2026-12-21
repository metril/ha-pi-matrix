"""Control entity tests against the fake Pi."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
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
    coord = (await setup(hass, fake_pi)).runtime_data.coordinator
    ent = "select.matrix_playlist"
    await until(hass, lambda: len(hass.states.get(ent).attributes["options"]) == 3)
    st = hass.states.get(ent)
    assert st.attributes["options"] == ["Day (a)", "Day (b)", "Night"]
    assert st.state == "Night"
    fake_pi.playlists["d"] = {"id": "d", "name": "New", "items": []}
    await fake_pi.push({"type": "library", "data": {"revision": 2}})
    await until(hass, lambda: coord.data["library_revision"] == 2)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
    await until(hass, lambda: "New" in hass.states.get(ent).attributes["options"])
    assert "New" in hass.states.get(ent).attributes["options"]
    await svc(hass, "select", "select_option", ent, option="Day (b)")
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == {
        "type": "playlist",
        "id": "b",
    }
    await until(hass, lambda: hass.states.get(ent).state == "Day (b)")


async def test_playlist_select_hides_ha_false(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {
        "a": {"id": "a", "name": "Shown", "items": [], "ha": True},
        "b": {"id": "b", "name": "Hidden", "items": [], "ha": False},
        "c": {"id": "c", "name": "Legacy", "items": []},
    }
    fake_pi.state["panel"] = {
        "on": True,
        "brightness": 50,
        "content": {"type": "playlist", "id": "b"},
    }
    await setup(hass, fake_pi)
    ent = "select.matrix_playlist"
    await until(hass, lambda: hass.states.get(ent).state != "unavailable")
    st = hass.states.get(ent)
    assert st.attributes["options"] == ["Shown", "Legacy"]
    assert st.state == "unknown"  # current playlist is hidden


async def test_playlist_none_when_not_playlist(hass: HomeAssistant, fake_pi):
    fake_pi.playlists = {"a": {"id": "a", "name": "Day", "items": []}}
    await setup(hass, fake_pi)
    await until(
        hass, lambda: hass.states.get("select.matrix_playlist").state != "unavailable"
    )
    assert hass.states.get("select.matrix_playlist").state == "unknown"


async def test_buttons(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    await svc(hass, "button", "press", "button.matrix_reboot")
    assert calls(fake_pi, "POST", "/system/reboot")
    await svc(hass, "button", "press", "button.matrix_shut_down")
    assert calls(fake_pi, "POST", "/system/shutdown")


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


async def test_playlist_select_debounce(hass: HomeAssistant, fake_pi):
    wait = 3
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


async def test_step_buttons(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    for b in ("previous", "next"):
        await hass.services.async_call(
            "button", "press", {"entity_id": f"button.matrix_{b}"}, blocking=True
        )
    assert fake_pi.steps == [
        {"direction": "prev", "target": "auto"},
        {"direction": "next", "target": "auto"},
    ]
    fake_pi.can_step = False
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.matrix_next"}, blocking=True
        )
    assert err.value.translation_key == "nothing_to_step"


async def test_current_item_sensor(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    eid = "sensor.matrix_current_item"
    assert hass.states.get(eid).state == "unknown"
    await fake_pi.push(
        {
            "type": "display",
            "data": {
                "source": "playlist",
                "playlist": "morning",
                "page": "a",
                "page_index": 1,
                "page_count": 3,
                "queued": 0,
            },
        }
    )
    await until(hass, lambda: hass.states.get(eid).state == "morning \u00b7 page 2/3")
    await fake_pi.push(
        {
            "type": "lw",
            "data": {
                "scene": "weather",
                "world": "tide",
                "loop_index": 0,
                "loop_len": 5,
            },
        }
    )
    await fake_pi.push(
        {
            "type": "display",
            "data": {"source": "playlist", "playlist": "lw-auto", "queued": 0},
        }
    )
    await until(
        hass,
        lambda: (
            hass.states.get(eid).state == "Living Window \u00b7 tide \u00b7 scene 1/5"
        ),
    )
    await fake_pi.push(
        {
            "type": "display",
            "data": {"source": "notification", "notification": 4, "queued": 0},
        }
    )
    await until(hass, lambda: hass.states.get(eid).state == "Notification")
    await fake_pi.push(
        {"type": "display", "data": {"source": "page", "page": "clock", "queued": 0}}
    )
    await until(hass, lambda: hass.states.get(eid).state == "clock")


async def test_pause_controls(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    # Default length 0 = no limit: no minutes sent.
    await svc(hass, "button", "press", "button.matrix_pause")
    await svc(hass, "number", "set_value", "number.matrix_pause_length", value=45)
    assert hass.states.get("number.matrix_pause_length").state == "45"
    await svc(hass, "button", "press", "button.matrix_pause")
    await svc(hass, "button", "press", "button.matrix_resume")
    assert fake_pi.pauses == [
        {"on": True},
        {"on": True, "minutes": 45},
        {"on": False},
    ]
    # "No limit" again.
    await svc(hass, "number", "set_value", "number.matrix_pause_length", value=0)
    await svc(hass, "button", "press", "button.matrix_pause")
    assert fake_pi.pauses[-1] == {"on": True}


async def test_paused_binary_sensor_follows_display_events(
    hass: HomeAssistant, fake_pi
):
    await setup(hass, fake_pi)
    eid = "binary_sensor.matrix_paused"
    assert hass.states.get(eid).state == "off"
    shown = {"source": "content", "queued": 0}
    await fake_pi.push({"type": "display", "data": {**shown, "paused": True}})
    await until(hass, lambda: hass.states.get(eid).state == "on")
    await fake_pi.push({"type": "display", "data": {**shown, "paused": False}})
    await until(hass, lambda: hass.states.get(eid).state == "off")


async def test_paused_until_sensor(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    eid = "sensor.matrix_paused_until"
    state = hass.states.get(eid)
    assert state.state == "unknown"
    assert state.attributes["device_class"] == "timestamp"
    shown = {"source": "content", "queued": 0, "paused": True}
    # An open pause has no end time.
    await fake_pi.push({"type": "display", "data": shown})
    await asyncio.sleep(0.05)
    assert hass.states.get(eid).state == "unknown"
    now = dt_util.utcnow()
    end = now + timedelta(seconds=90)
    # Already over (missed event, clock skew): never shown.
    await fake_pi.push(
        {
            "type": "display",
            "data": {**shown, "paused_until": int(now.timestamp()) - 5},
        }
    )
    await asyncio.sleep(0.05)
    assert hass.states.get(eid).state == "unknown"
    # A live pause flips to unknown at its end with no event from the unit.
    await fake_pi.push(
        {"type": "display", "data": {**shown, "paused_until": int(end.timestamp())}}
    )
    await until(hass, lambda: hass.states.get(eid).state != "unknown")
    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await until(hass, lambda: hass.states.get(eid).state == "unknown")
    # Resumed by hand: the value goes.
    await fake_pi.push(
        {
            "type": "display",
            "data": {**shown, "paused_until": int(end.timestamp()) + 3600},
        }
    )
    await until(hass, lambda: hass.states.get(eid).state != "unknown")
    await fake_pi.push(
        {"type": "display", "data": {"source": "content", "queued": 0, "paused": False}}
    )
    await until(hass, lambda: hass.states.get(eid).state == "unknown")


async def test_update_entity_checks_and_applies_status(hass: HomeAssistant, fake_pi):
    fake_pi.state["update"] = {"auto": False, "app": {"installed": "0.1.73"}}
    fake_pi.check_status = {"app": {"installed": "0.1.73", "latest": "0.1.74"}}
    await async_setup_component(hass, "homeassistant", {})
    await setup(hass, fake_pi)
    assert hass.states.get("update.matrix_app").state == "off"
    await svc(hass, "homeassistant", "update_entity", "update.matrix_app")
    assert len(calls(fake_pi, "POST", "/system/update/check")) == 1
    assert hass.states.get("update.matrix_app").state == "on"
    assert hass.states.get("update.matrix_app").attributes["latest_version"] == "0.1.74"


async def test_update_check_old_unit_is_silent(hass: HomeAssistant, fake_pi):
    await async_setup_component(hass, "homeassistant", {})
    await setup(hass, fake_pi)
    fake_pi.fail_next("/system/update/check", 404)
    await svc(hass, "homeassistant", "update_entity", "update.matrix_os")
    assert len(calls(fake_pi, "POST", "/system/update/check")) == 1
