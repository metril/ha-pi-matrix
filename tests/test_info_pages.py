"""Info page manager tests."""

import re
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix.info_pages import (
    SAVE_DELAY_S,
    async_load_created,
    format_value,
    page_id,
)

from .ha import async_fire_time_changed
from .test_controls import calls
from .test_coordinator import fast_backoff, make_entry, until  # noqa: F401


def fire(hass, secs=2):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=secs))


ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


def test_page_id():
    pid = page_id("sensor." + "x" * 60)
    assert ID_RE.fullmatch(pid) and pid == page_id("sensor." + "x" * 60)
    assert page_id("sensor.Temp-1") == "ha_sensor_temp-1"
    assert page_id("sensor.a b") == "ha_sensor_a_b"
    assert page_id("sensor." + "x" * 59) != pid


def test_format_value():
    assert format_value("unavailable") == "--"
    assert format_value("unknown") == "--"
    assert len(format_value("y" * 40)) == 16
    out = format_value("3.14159265358979323846")
    assert len(out) <= 16 and out.startswith("3.14159")
    assert format_value("21.5") == "21.5"


async def start(hass, fake_pi, entities):
    entry = make_entry(hass, port=fake_pi.port)
    hass.config_entries.async_update_entry(entry, options={"info_entities": entities})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def patches(fake_pi, pid):
    return calls(fake_pi, "PATCH", f"/pages/{pid}/data")


async def test_pages_and_playlist(hass: HomeAssistant, fake_pi):
    hass.states.async_set(
        "sensor.a", "21.5", {"friendly_name": "Temp", "unit_of_measurement": "C"}
    )
    hass.states.async_set("sensor.b", "unavailable")
    await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    assert set(fake_pi.pages) == {"ha_sensor_a", "ha_sensor_b"}
    a = fake_pi.pages["ha_sensor_a"]
    assert a["type"] == "value" and a["label"] == "Temp" and a["unit"] == "C"
    assert a["value"] == "21.5" and a["duration_s"] == 10
    assert fake_pi.pages["ha_sensor_b"]["value"] == "--"
    assert fake_pi.playlists["ha"]["name"] == "Home Assistant"
    assert [i["page"] for i in fake_pi.playlists["ha"]["items"]] == [
        "ha_sensor_a",
        "ha_sensor_b",
    ]


async def test_state_change_patch(hass, fake_pi):
    hass.states.async_set("sensor.a", "1", {"friendly_name": "T"})
    await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    hass.states.async_set("sensor.a", "2", {"friendly_name": "T"})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 1)
    assert patches(fake_pi, "ha_sensor_a")[0] == {"value": "2"}
    hass.states.async_set("sensor.a", "2", {"friendly_name": "T", "x": 1})
    await hass.async_block_till_done()
    assert len(patches(fake_pi, "ha_sensor_a")) == 1


async def burst(hass, fake_pi, on_screen):
    hass.states.async_set("sensor.a", "0", {"friendly_name": "T"})
    hass.states.async_set("sensor.b", "0", {"friendly_name": "T"})
    entry = await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    c = entry.runtime_data.coordinator
    c.async_set_key("display", {"page": on_screen, "queued": 0})
    for i in range(1, 11):
        hass.states.async_set("sensor.a", str(i), {"friendly_name": "T"})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) >= 1)
    return c


async def test_on_screen_page_floor_5s(hass, fake_pi):
    await burst(hass, fake_pi, "ha_sensor_a")
    fire(hass, 6)
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 2)
    assert patches(fake_pi, "ha_sensor_a")[-1] == {"value": "10"}
    fire(hass, 12)
    await hass.async_block_till_done()
    assert len(patches(fake_pi, "ha_sensor_a")) == 2


async def test_off_screen_page_coalesced_30s(hass, fake_pi):
    await burst(hass, fake_pi, "ha_sensor_b")
    fire(hass, 6)
    await hass.async_block_till_done()
    assert len(patches(fake_pi, "ha_sensor_a")) == 1
    fire(hass, 31)
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 2)
    assert patches(fake_pi, "ha_sensor_a")[-1] == {"value": "10"}


async def test_held_value_sent_when_page_comes_on_screen(hass, fake_pi):
    c = await burst(hass, fake_pi, "ha_sensor_b")
    assert len(patches(fake_pi, "ha_sensor_a")) == 1
    c.async_set_key("display", {"page": "ha_sensor_a", "queued": 0})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 2)
    assert patches(fake_pi, "ha_sensor_a")[-1] == {"value": "10"}


async def off_screen_sent(hass, fake_pi):
    """Page a sent once while b is on screen: its 30 s off-screen cooldown is armed."""
    hass.states.async_set("sensor.a", "0", {"friendly_name": "T"})
    hass.states.async_set("sensor.b", "0", {"friendly_name": "T"})
    entry = await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    c = entry.runtime_data.coordinator
    c.async_set_key("display", {"page": "ha_sensor_b", "queued": 0})
    hass.states.async_set("sensor.a", "1", {"friendly_name": "T"})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 1)
    return c


async def test_cooldown_cut_when_page_comes_on_screen_with_nothing_held(hass, fake_pi):
    c = await off_screen_sent(hass, fake_pi)
    fire(hass, 2)
    c.async_set_key("display", {"page": "ha_sensor_a", "queued": 0})
    hass.states.async_set("sensor.a", "2", {"friendly_name": "T"})
    await hass.async_block_till_done()
    assert len(patches(fake_pi, "ha_sensor_a")) == 1  # held for the 5 s floor
    fire(hass, 3.5)  # 5.5 s after the send, far short of the 30 s
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 2)
    assert patches(fake_pi, "ha_sensor_a")[-1] == {"value": "2"}


async def test_on_screen_value_sent_at_once_when_floor_has_passed(hass, fake_pi):
    c = await off_screen_sent(hass, fake_pi)
    fire(hass, 6)
    c.data["display"] = {"page": "ha_sensor_a", "queued": 0}  # no listener wake-up
    hass.states.async_set("sensor.a", "2", {"friendly_name": "T"})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 2)
    assert patches(fake_pi, "ha_sensor_a")[-1] == {"value": "2"}


async def test_preview_refreshes_after_on_screen_value_push(hass, fake_pi):
    hass.states.async_set("sensor.a", "0", {"friendly_name": "T"})
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    c = entry.runtime_data.coordinator
    c.async_set_key("display", {"page": "ha_sensor_a", "queued": 0})
    fire(hass, 16)
    await hass.async_block_till_done()
    ent = hass.states.get("image.matrix_preview")
    before = ent.state
    hass.states.async_set("sensor.a", "5", {"friendly_name": "T"})
    await until(hass, lambda: len(patches(fake_pi, "ha_sensor_a")) == 1)
    await hass.async_block_till_done()
    assert hass.states.get("image.matrix_preview").state == before  # throttled
    fire(hass, 16)
    await until(hass, lambda: hass.states.get("image.matrix_preview").state != before)


async def test_reconcile_patches_when_only_value_differs(hass, fake_pi):
    hass.states.async_set("sensor.a", "1", {"friendly_name": "T"})
    hass.states.async_set("sensor.b", "1", {"friendly_name": "T"})
    await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: len(fake_pi.pages) == 2)
    fake_pi.pages["ha_sensor_a"]["value"] = "stale"
    fake_pi.pages["ha_sensor_b"]["label"] = "old"
    fake_pi.calls.clear()
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.pages["ha_sensor_b"]["label"] == "T")
    assert fake_pi.pages["ha_sensor_a"]["value"] == "1"
    assert calls(fake_pi, "PUT", "/pages/ha_sensor_b")
    assert not calls(fake_pi, "PUT", "/pages/ha_sensor_a")
    assert calls(fake_pi, "PATCH", "/pages/ha_sensor_a/data") == [{"value": "1"}]


async def test_label_change_puts_page(hass, fake_pi):
    hass.states.async_set("sensor.a", "1", {"friendly_name": "T"})
    await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    hass.states.async_set("sensor.a", "1", {"friendly_name": "New"})
    await until(hass, lambda: fake_pi.pages["ha_sensor_a"]["label"] == "New")
    assert not patches(fake_pi, "ha_sensor_a")


async def test_resync_on_reconnect(hass, fake_pi):
    hass.states.async_set("sensor.a", "1", {"friendly_name": "T"})
    await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    fake_pi.pages.clear()
    await fake_pi.drop_ws()
    await until(hass, lambda: "ha_sensor_a" in fake_pi.pages)


async def test_deselect_one(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.b", "1")
    entry = await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: len(fake_pi.pages) == 2)
    fake_pi.pages["user_page"] = {"id": "user_page"}
    hass.config_entries.async_update_entry(
        entry, options={"info_entities": ["sensor.a"]}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await until(hass, lambda: "ha_sensor_b" not in fake_pi.pages)
    assert set(fake_pi.pages) == {"ha_sensor_a", "user_page"}
    assert [i["page"] for i in fake_pi.playlists["ha"]["items"]] == ["ha_sensor_a"]
    order = [(m, p) for m, p, _ in fake_pi.calls]
    assert (
        order.index(("DELETE", "/pages/ha_sensor_b"))
        > max(i for i, c in enumerate(order) if c == ("PUT", "/playlists/ha")) - 1
    )


async def test_deselect_all_while_shown(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    fake_pi.state["panel"] = {"on": True, "content": {"type": "playlist", "id": "ha"}}
    await fake_pi.push({"type": "panel", "data": fake_pi.state["panel"]})
    fake_pi.fail_next("/playlists/ha", 409, {"referrers": ["panel"]})
    hass.config_entries.async_update_entry(entry, options={"info_entities": []})
    await hass.config_entries.async_reload(entry.entry_id)
    await until(hass, lambda: "ha" not in fake_pi.playlists and not fake_pi.pages)
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == {"type": "blank"}


async def test_quota_full_warns_once(hass, fake_pi, caplog):
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.b", "1")
    fake_pi.fail_next("/pages/ha_sensor_b", 507)
    await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    assert "ha_sensor_a" in fake_pi.pages and "ha_sensor_b" not in fake_pi.pages
    assert [i["page"] for i in fake_pi.playlists["ha"]["items"]] == ["ha_sensor_a"]
    assert caplog.text.count("storage is full") == 1


async def test_options_flow(hass, fake_pi):
    entry = make_entry(hass, port=fake_pi.port)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert res["type"] == "menu" and res["step_id"] == "init"
    assert res["menu_options"] == ["pages", "save"]  # no Living Window on this unit
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "pages"}
    )
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"info_entities": [f"sensor.s{i}" for i in range(65)]}
    )
    assert res["errors"] == {"info_entities": "too_many_entities"}
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"info_entities": ["sensor.a"]}
    )
    assert res["type"] == "menu"
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "save"}
    )
    assert res["type"] == "create_entry"
    assert entry.options == {"info_entities": ["sensor.a"]}
    await hass.async_block_till_done()
    await until(hass, lambda: "ha" in fake_pi.playlists)


async def test_no_entities_no_warning(hass, fake_pi, caplog):
    await start(hass, fake_pi, [])
    await until(hass, lambda: ("GET", "/pages", None) in fake_pi.calls)
    await hass.async_block_till_done()
    assert "Could not" not in caplog.text


async def test_quota_new_page_keeps_existing(hass, fake_pi):
    for e in ("a", "b", "c"):
        hass.states.async_set(f"sensor.{e}", "1")
    entry = await start(hass, fake_pi, ["sensor.a", "sensor.c"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    fake_pi.fail_next("/pages/ha_sensor_b", 507)
    hass.config_entries.async_update_entry(
        entry, options={"info_entities": ["sensor.b", "sensor.a", "sensor.c"]}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await until(
        hass,
        lambda: (
            [i["page"] for i in fake_pi.playlists["ha"]["items"]]
            == ["ha_sensor_a", "ha_sensor_c"]
        ),
    )
    assert {"ha_sensor_a", "ha_sensor_c"} <= set(fake_pi.pages)
    assert not [c for c in fake_pi.calls if c[0] == "DELETE"]


async def test_507_on_existing_page_keeps_it(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    fake_pi.fail_next("/pages/ha_sensor_a", 507)
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.ws_attempts >= 2)
    await hass.async_block_till_done()
    assert "ha_sensor_a" in fake_pi.pages
    assert [i["page"] for i in fake_pi.playlists["ha"]["items"]] == ["ha_sensor_a"]
    assert not [c for c in fake_pi.calls if c[0] == "DELETE"]
    assert entry.runtime_data.info_pages is not None


async def test_foreign_items_in_ha_playlist_kept(hass, fake_pi):
    fake_pi.pages["mine"] = {"id": "mine"}
    fake_pi.playlists["ha"] = {"id": "ha", "name": "x", "items": [{"page": "mine"}]}
    hass.states.async_set("sensor.a", "1")
    await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha_sensor_a" in fake_pi.pages)
    await hass.async_block_till_done()
    assert "mine" in fake_pi.pages


async def test_remove_entry_cleans_up(hass, fake_pi):
    fake_pi.pages["mine"] = {"id": "mine"}
    hass.states.async_set("sensor.a", "1")
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "ha" not in fake_pi.playlists
    assert set(fake_pi.pages) == {"mine"}


async def test_transient_error_deletes_nothing(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha" in fake_pi.playlists)
    fake_pi.fail_next("/pages/ha_sensor_a", 503)
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.ws_attempts >= 2)
    await hass.async_block_till_done()
    assert "ha_sensor_a" in fake_pi.pages and "ha" in fake_pi.playlists
    assert not [c for c in fake_pi.calls if c[0] == "DELETE"]
    assert entry.runtime_data.info_pages is not None


async def test_user_ha_page_kept(hass, fake_pi):
    fake_pi.pages["ha_mine"] = {"id": "ha_mine"}
    hass.states.async_set("sensor.a", "1")
    await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha_sensor_a" in fake_pi.pages)
    await hass.async_block_till_done()
    assert "ha_mine" in fake_pi.pages


async def test_orphan_409_retried_after_leaving_playlist(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    hass.states.async_set("sensor.b", "1")
    entry = await start(hass, fake_pi, ["sensor.a", "sensor.b"])
    await until(hass, lambda: len(fake_pi.pages) == 2)
    fake_pi.fail_next("/pages/ha_sensor_b", 409, {"referrers": ["pl"]})
    hass.config_entries.async_update_entry(
        entry, options={"info_entities": ["sensor.a"]}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await until(hass, lambda: calls(fake_pi, "DELETE", "/pages/ha_sensor_b"))
    await hass.async_block_till_done()
    assert "ha_sensor_b" in fake_pi.pages  # skipped, not raised
    assert "ha_sensor_b" not in [i["page"] for i in fake_pi.playlists["ha"]["items"]]
    await entry.runtime_data.info_pages.async_reconcile()
    assert "ha_sensor_b" not in fake_pi.pages


async def test_created_store_survives_reload(hass, fake_pi):
    hass.states.async_set("sensor.a", "1")
    entry = await start(hass, fake_pi, ["sensor.a"])
    await until(hass, lambda: "ha_sensor_a" in fake_pi.pages)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=SAVE_DELAY_S + 1)
    )
    await hass.async_block_till_done()
    assert await async_load_created(hass, entry.entry_id) == {"ha_sensor_a"}
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert await async_load_created(hass, entry.entry_id) == {"ha_sensor_a"}


async def test_sanitising():
    from homeassistant.core import State

    from custom_components.pi_matrix.info_pages import page_for

    assert format_value("a\nb\x00c") == "a b c"
    assert len(format_value("1" * 30)) <= 16
    p = page_for(
        State(
            "sensor.a", "1", {"friendly_name": "x\ty", "unit_of_measurement": "\x07C"}
        )
    )
    assert p["label"] == "x y" and p["unit"] == " C"
