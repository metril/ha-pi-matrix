"""Control entity tests against the fake Pi."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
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


async def test_old_lw_pause_entities_are_removed_from_the_registry(
    hass: HomeAssistant, fake_pi
):
    from homeassistant.helpers import entity_registry as er

    from .test_coordinator import make_entry

    fake_pi.api_version = 2
    fake_pi.state["boot_id"] = "boot-1"
    entry = make_entry(hass, port=fake_pi.port)
    ents = er.async_get(hass)
    old = {
        ents.async_get_or_create(
            platform, "pi_matrix", f"unit-0001_{key}", config_entry=entry
        ).entity_id
        for platform, key in (
            ("button", "lw_pause_events"),
            ("button", "lw_resume_events"),
            ("number", "lw_pause_minutes"),
            ("sensor", "lw_events_paused_until"),
        )
    }
    assert len(old) == 4
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert all(ents.async_get(e) is None for e in old)
    assert all(hass.states.get(e) is None for e in old)
    assert hass.states.get("button.matrix_pause") is not None
