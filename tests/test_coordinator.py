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


def test_peer_addrs_formats():
    from custom_components.pi_matrix.api import peer_addrs

    assert peer_addrs(("192.0.2.7", 8080)) == [
        "192.0.2.7:8080",
        "[::ffff:192.0.2.7]:8080",
    ]
    assert peer_addrs(("fe80::1%eth0", 80, 0, 2)) == ["[fe80::1]:80"]
    assert peer_addrs(("::ffff:192.0.2.7", 80, 0, 0)) == [
        "192.0.2.7:80",
        "[::ffff:192.0.2.7]:80",
    ]
    assert peer_addrs(None) == []


class Dns:
    """A resolver that answers `pi-matrix.local` with fixed addresses."""

    def __init__(self, *addrs):
        self.addrs = addrs
        self.closed = False

    async def resolve(self, host, port=0, family=0):
        assert host == "pi-matrix.local"
        return [
            {
                "hostname": host,
                "host": a,
                "port": port,
                "family": 2,
                "proto": 0,
                "flags": 0,
            }
            for a in self.addrs
        ]

    async def close(self):
        self.closed = True


async def impostor(port, host="127.0.0.2"):
    """A server on another loopback address that records every request header."""
    from aiohttp import web

    seen = []

    async def handle(request):
        seen.append(request.headers.get("Authorization"))
        return web.json_response({"proofs": ["0" * 64]})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner, seen


@pytest.mark.usefixtures("loopback_range")
async def test_proof_uses_peer_address_and_skips_impostor(hass, fake_pi):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pi_matrix.api import PiMatrixClient

    runner, seen = await impostor(fake_pi.port)
    try:
        client = PiMatrixClient(
            async_get_clientsession(hass),
            "pi-matrix.local",
            fake_pi.port,
            TOKEN,
            resolver=Dns("127.0.0.2", "127.0.0.1"),
        )
        try:
            caps = await client.capabilities()
            assert caps["unit_id"]
            assert client.pinned == "127.0.0.1"
            assert client.proof_supported
            assert fake_pi.auth_headers[-1].startswith("Bearer ")  # the real one
            assert all(h is None for h in seen)  # the impostor never did
        finally:
            await client.close()
    finally:
        await runner.cleanup()


@pytest.mark.usefixtures("loopback_range")
async def test_impostor_alone_never_sees_the_bearer(hass, fake_pi):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pi_matrix.api import CannotConnect, PiMatrixClient, WrongHost

    runner, seen = await impostor(fake_pi.port)
    try:
        client = PiMatrixClient(
            async_get_clientsession(hass),
            "pi-matrix.local",
            fake_pi.port,
            TOKEN,
            resolver=Dns("127.0.0.2"),
        )
        with pytest.raises(WrongHost):
            await client.capabilities()
        with pytest.raises(CannotConnect):
            await client.state()
        assert seen and all(h is None for h in seen)
    finally:
        await runner.cleanup()


async def test_unproven_host_gets_no_bearer_from_setup(hass, fake_pi):
    fake_pi.proof_token = "b" * 64
    entry = await setup(hass, fake_pi)
    assert entry.state is ConfigEntryState.SETUP_ERROR  # asks to re-pair
    assert fake_pi.auth_headers
    assert all(h is None for h in fake_pi.auth_headers)


async def test_proof_supported_persists_and_blocks_downgrade_after_reload(
    hass, fake_pi
):
    entry = await setup(hass, fake_pi)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["proof_supported"] is True
    await hass.config_entries.async_unload(entry.entry_id)
    fake_pi.challenge = False
    fake_pi.auth_headers.clear()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert all(h is None for h in fake_pi.auth_headers)


async def test_legacy_unit_is_pinned_unproven_until_it_proves_once(hass, fake_pi):
    fake_pi.challenge = False
    entry = await setup(hass, fake_pi)
    assert entry.state is ConfigEntryState.LOADED
    assert "proof_supported" not in entry.data


async def test_reauth_after_grace_of_failed_proof(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    with patch.object(coord_mod, "OUTAGE_GRACE", 0):
        fake_pi.proof_token = "b" * 64
        await fake_pi.drop_ws()
        await until(
            hass,
            lambda: any(
                f["context"]["source"] == "reauth"
                for f in hass.config_entries.flow.async_progress()
            ),
        )
    assert entry.runtime_data.coordinator.auth_failed


async def test_holds_token_tristate(hass, fake_pi):
    import pytest as _pt
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pi_matrix.api import CannotConnect, PiMatrixClient

    s = async_get_clientsession(hass)
    client = PiMatrixClient(s, "127.0.0.1", fake_pi.port, TOKEN)
    fake_pi.challenge = False
    assert await client.holds_token() is None
    await fake_pi.stop()
    with _pt.raises(CannotConnect):
        await client.holds_token()


async def test_old_unit_without_challenge_still_reconnects(hass, fake_pi):
    fake_pi.challenge = False
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    await fake_pi.drop_ws()
    fake_pi.state["panel"] = {**fake_pi.state["panel"], "brightness": 7}
    await until(hass, lambda: c.connected and c.data["panel"]["brightness"] == 7)


async def test_supported_unit_cannot_downgrade_to_404(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    await until(hass, lambda: c.client.proof_supported)
    fake_pi.challenge = False
    fake_pi.calls.clear()
    await fake_pi.drop_ws()
    await until(
        hass, lambda: any(call[1] == "/auth/challenge" for call in fake_pi.calls)
    )
    await asyncio.sleep(0.05)
    assert not [call for call in fake_pi.calls if call[1] == "/events"]


async def test_restart_with_only_media_usage_change_keeps_entry(hass, fake_pi):
    fake_pi.state["boot_id"] = "boot-1"
    entry = await setup(hass, fake_pi)
    c = entry.runtime_data.coordinator
    c.capabilities = {**c.capabilities, "media_used": {"items": 99, "bytes": 1}}
    fake_pi.state["boot_id"] = "boot-2"
    await fake_pi.drop_ws()
    await until(
        hass, lambda: len([x for x in fake_pi.calls if x[1] == "/capabilities"]) >= 2
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator is c


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_challenge_non_200_is_an_outage_not_a_wrong_host(hass, fake_pi, status):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pi_matrix.api import CannotConnect, PiMatrixClient, WrongHost

    fake_pi.fail_next("/auth/challenge", status, {})
    client = PiMatrixClient(
        async_get_clientsession(hass), fake_pi.host, fake_pi.port, TOKEN
    )
    try:
        with pytest.raises(CannotConnect) as err:
            await client.capabilities()
        assert not isinstance(err.value, WrongHost)
        assert client.pinned is None
        await client.capabilities()  # the retry proves and works
    finally:
        await client.close()


async def test_retired_session_closes_only_when_idle_and_closed_client_refuses(
    hass, fake_pi
):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pi_matrix.api import CannotConnect, PiMatrixClient

    client = PiMatrixClient(
        async_get_clientsession(hass), fake_pi.host, fake_pi.port, TOKEN
    )
    session = await client._lease()
    await client.unpin()  # retired while a request is in flight
    await client._close_retired()
    assert not session.closed
    await client._release(session)
    assert session.closed
    await client.capabilities()  # re-proves on a new session
    assert client.pinned
    await client.close()
    with pytest.raises(CannotConnect):
        await client.capabilities()


async def test_removal_client_does_not_touch_the_entry(hass, fake_pi):
    from custom_components.pi_matrix import _client

    entry = make_entry(hass, port=fake_pi.port)
    assert _client(hass, entry, remember_proof=False)._on_proof_supported is None
    assert _client(hass, entry)._on_proof_supported is not None
