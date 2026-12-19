"""Coordinator and entry setup tests."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.pi_matrix import coordinator as coord_mod
from custom_components.pi_matrix.const import DOMAIN

from .fake_pi import TOKEN
from .ha import MockConfigEntry


@pytest.fixture(autouse=True)
def fast_backoff():
    with patch.object(coord_mod, "BACKOFF", (0,)):
        yield


def make_entry(hass, host="127.0.0.1", port=1, token=TOKEN):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Matrix",
        unique_id="unit-0001",
        data={"host": host, "port": port, "token": token},
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, fake_pi, **kw):
    entry = make_entry(hass, port=fake_pi.port, **kw)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def until(hass, cond, tries=200):
    for _ in range(tries):
        await hass.async_block_till_done()
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


async def test_setup_loads_and_pushes(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    assert entry.state is ConfigEntryState.LOADED
    c = entry.runtime_data.coordinator
    assert c.data == fake_pi.state
    assert c.unit_id == "unit-0001"
    await fake_pi.push({"type": "stats", "data": {"cpu": 1}})
    await until(hass, lambda: c.data["stats"] == {"cpu": 1})
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_reconnect_after_drop(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.ws_attempts >= 2)
    await until(hass, lambda: c.last_update_success)
    assert c.data == fake_pi.state
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unavailable_while_down(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    seen = []
    c.async_add_listener(lambda: seen.append(c.last_update_success))
    with patch.object(coord_mod, "OUTAGE_GRACE", 0):
        fake_pi.fail_next("/events", 503)
        await fake_pi.drop_ws()
        await until(hass, lambda: fake_pi.ws_attempts >= 3)
        await until(hass, lambda: c.last_update_success)
    assert seen.count(False) == 1
    assert c.last_update_success
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_short_outage_is_quiet(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    seen = []
    c.async_add_listener(lambda: seen.append(c.last_update_success))
    fake_pi.fail_next("/events", 503)
    await fake_pi.drop_ws()
    await until(hass, lambda: fake_pi.ws_attempts >= 3)
    await until(hass, lambda: c.last_update_success)
    assert False not in seen
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_revoke_starts_reauth_once_and_stops(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.revoke()
    await until(hass, lambda: len(hass.config_entries.flow.async_progress()) == 1)
    seen = fake_pi.ws_attempts
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()
    assert not entry.runtime_data.coordinator.last_update_success
    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    assert fake_pi.ws_attempts == seen
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pi_down_setup_retry(hass: HomeAssistant):
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_bad_token_setup_auth_failed(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi, token="bad")
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_unload_cancels_listener(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    task = c._task
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert task.done()


async def test_malformed_event_reconnects(hass: HomeAssistant, fake_pi, caplog):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    await fake_pi.push({"type": "library", "data": {}})
    await until(hass, lambda: fake_pi.ws_attempts >= 2 and c.last_update_success)
    assert "Bad event" in caplog.text
    assert not c._task.done()
    await fake_pi.push({"type": "stats", "data": {"cpu": 2}})
    await until(hass, lambda: c.data["stats"] == {"cpu": 2})
    assert await hass.config_entries.async_unload(entry.entry_id)


FULL = {"panel": {"on": True}, "stats": {}, "library_revision": 1}


@pytest.fixture
def bare(hass):
    entry = make_entry(hass)
    return coord_mod.PiMatrixCoordinator(hass, entry, None, {"unit_id": "u"})


async def test_apply(bare):
    bare.apply({"type": "stats", "data": {"x": 1}})  # no state yet: ignored
    assert bare.data is None
    bare.apply({"type": "full", "data": dict(FULL)})
    assert bare.data == FULL
    for kind in (
        "panel",
        "strip",
        "fans",
        "stats",
        "power",
        "power_settings",
        "display",
        "update",
    ):
        bare.apply({"type": kind, "data": {"k": kind}})
        assert bare.data[kind] == {"k": kind}
    bare.apply({"type": "library", "data": {"revision": 7}})
    assert bare.data["library_revision"] == 7
    bare.apply({"type": "full", "data": {"panel": {}}})
    assert bare.data == {"panel": {}}


async def test_update_error_message_never_blank(bare):
    bare.async_set_update_error(coord_mod._failed(coord_mod.PiMatrixError()))
    assert str(bare.last_exception) == "PiMatrixError"
    assert str(coord_mod._failed(ValueError("boom"))) == "ValueError: boom"


async def test_restart_with_changed_settings_protocol_reloads(
    hass: HomeAssistant, fake_pi
):
    fake_pi.state["boot_id"] = "boot-1"
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    assert c.settings_patch
    # A restart without a protocol change reads the capabilities but keeps the entry.
    fake_pi.state["boot_id"] = "boot-2"
    await fake_pi.drop_ws()
    await until(
        hass, lambda: len([c for c in fake_pi.calls if c[1] == "/capabilities"]) >= 2
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator is c
    # The unit comes back as an older version: the entry reloads and adopts that.
    fake_pi.settings_patch = False
    fake_pi.state["boot_id"] = "boot-3"
    await fake_pi.drop_ws()
    await until(hass, lambda: entry.runtime_data.coordinator is not c)
    assert not entry.runtime_data.coordinator.settings_patch
    assert not entry.runtime_data.client.settings_patch


async def test_restart_with_any_capability_change_reloads(hass: HomeAssistant, fake_pi):
    fake_pi.state["boot_id"] = "boot-1"
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    fake_pi.api_version = 7  # settings_patch unchanged
    fake_pi.state["boot_id"] = "boot-2"
    await fake_pi.drop_ws()
    await until(hass, lambda: entry.runtime_data.coordinator is not c)


async def test_reconnect_to_host_failing_proof_withholds_token(
    hass: HomeAssistant, fake_pi
):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    fake_pi.proof_token = "b" * 64
    fake_pi.calls.clear()
    await fake_pi.drop_ws()
    await until(
        hass, lambda: any(call[1] == "/auth/challenge" for call in fake_pi.calls)
    )
    await asyncio.sleep(0.05)
    assert not c.connected
    assert not [call for call in fake_pi.calls if call[1] == "/events"]


async def test_set_key_while_unavailable_does_not_publish(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    c.last_update_success = False
    seen = []
    c.async_add_listener(lambda: seen.append(1))
    c.async_set_key("panel", {"on": False})
    assert not seen
    assert c.data["panel"] == {"on": False}
    assert not c.last_update_success


async def test_malformed_ws_frames_are_skipped(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    for bad in ([1, 2], "x", {"no": "type"}, 5):
        await fake_pi.push(bad)
    await fake_pi.push({"type": "panel", "data": {"on": False}})
    await until(hass, lambda: c.data["panel"] == {"on": False})
    assert c.connected
