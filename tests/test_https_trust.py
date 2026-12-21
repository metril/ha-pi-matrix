"""HTTP entries after a unit starts redirecting, trust on first use, and moving entries."""

import hashlib

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.pi_matrix.api import (
    FingerprintChanged,
    HttpsRequired,
    PiMatrixClient,
)
from custom_components.pi_matrix.const import DOMAIN

from .certs import Ca, self_signed
from .fake_pi import CODE, TOKEN
from .ha import MockConfigEntry
from .https_util import serve_with
from .test_config_flow import loaded_entry, zc
from .test_coordinator import until


def fp_of(ctx_dir_cert) -> str:  # pragma: no cover - helper doc only
    return hashlib.sha256(ctx_dir_cert).hexdigest()


async def served_fp(fake_pi) -> str:
    """What a client sees: the fingerprint of the certificate the fake unit serves now."""
    c = PiMatrixClient(
        aiohttp.ClientSession(),
        "127.0.0.1",
        fake_pi.port,
        use_ssl=True,
        verify_ssl=False,
    )
    fp = await c.learn_fingerprint()
    await c._session.close()
    return fp


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


# --- a unit that now redirects HTTP to HTTPS ------------------------------------------


async def test_redirect_is_never_followed(fake_pi, session):
    fake_pi.redirect_https = True
    seen: list[int] = []
    c = PiMatrixClient(
        session,
        "127.0.0.1",
        fake_pi.port,
        TOKEN,
        on_https_required=lambda: seen.append(1),
    )
    try:
        with pytest.raises(HttpsRequired):
            await c.health()
        with pytest.raises(HttpsRequired):
            await c.prove()  # the challenge is not followed either
        with pytest.raises(HttpsRequired):
            await c.events().__anext__()
        assert fake_pi.auth_headers and all(a is None for a in fake_pi.auth_headers)
        # One request each, and none went to a second URL.
        assert len(fake_pi.calls) == 3
        assert len(seen) == 3
    finally:
        await c.close()


async def test_redirect_to_another_host_is_just_an_error(fake_pi, session):
    fake_pi.redirect_https = True
    fake_pi.redirect_host = "other.example.com"
    c = PiMatrixClient(session, "127.0.0.1", fake_pi.port)
    from custom_components.pi_matrix.api import CannotConnect

    with pytest.raises(CannotConnect) as err:
        await c.health()
    assert not isinstance(err.value, HttpsRequired)


async def test_http_entry_raises_a_repair_not_a_reauth(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Matrix",
        unique_id="unit-0001",
        data={"host": "127.0.0.1", "port": fake_pi.port, "token": TOKEN},
    )
    entry.add_to_hass(hass)
    fake_pi.redirect_https = True
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"https_required_{entry.entry_id}"
    )
    assert issue is not None and issue.translation_key == "https_required"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert all(a is None for a in fake_pi.auth_headers)


# --- trust on first use ----------------------------------------------------------------


async def test_first_proven_connection_pins_the_certificate(fake_pi, session, tmp_path):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    pins: list[str] = []
    changed: list[str] = []
    c = PiMatrixClient(
        session,
        "127.0.0.1",
        fake_pi.port,
        TOKEN,
        use_ssl=True,
        verify_ssl=False,
        on_fingerprint=pins.append,
        on_fingerprint_changed=changed.append,
    )
    try:
        await c.state()
        assert pins == [await served_fp(fake_pi)]
        assert c.pinned == "127.0.0.1"
        # Same certificate afterwards: nothing more is recorded.
        await c.state()
        assert len(pins) == 1
    finally:
        await c.close()
    # Another certificate on the same address is refused.
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path), same_port=True)
    c = PiMatrixClient(
        session,
        "127.0.0.1",
        fake_pi.port,
        TOKEN,
        use_ssl=True,
        verify_ssl=False,
        fingerprint=pins[0],
        on_fingerprint_changed=changed.append,
    )
    try:
        before = len(fake_pi.calls)
        with pytest.raises(FingerprintChanged):
            await c.state()
        assert changed
        assert changed[0] == await served_fp(fake_pi)
        assert len(fake_pi.calls) == before, "nothing, bearer included, was sent"
    finally:
        await c.close()


async def make_pinned_entry(hass, fake_pi, tmp_path):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Matrix",
        unique_id="unit-0001",
        data={
            "host": "127.0.0.1",
            "port": fake_pi.port,
            "ssl": True,
            "verify_ssl": False,
            "token": TOKEN,
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def test_setup_pins_and_a_changed_certificate_raises_a_repair(
    hass: HomeAssistant, fake_pi, tmp_path
):
    entry = await make_pinned_entry(hass, fake_pi, tmp_path)
    first = await served_fp(fake_pi)
    assert entry.data["fingerprint"] == first
    await hass.config_entries.async_unload(entry.entry_id)
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path), same_port=True)
    await hass.config_entries.async_setup(entry.entry_id)
    await until(
        hass,
        lambda: (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"fingerprint_changed_{entry.entry_id}"
            )
            is not None
        ),
    )
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data["fingerprint"] == first and entry.data["verify_ssl"] is False
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_ca_issued_certificate_switches_the_entry_to_verification(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    entry = await make_pinned_entry(hass, fake_pi, tmp_path)
    await hass.config_entries.async_unload(entry.entry_id)
    ca = Ca()
    monkeypatch.setattr(
        "custom_components.pi_matrix.client_context", lambda: ca.client_context()
    )
    await serve_with(fake_pi, ca.issue(["127.0.0.1"], tmp_path), same_port=True)
    await hass.config_entries.async_setup(entry.entry_id)
    await until(hass, lambda: entry.data.get("verify_ssl") is True)
    assert "fingerprint" not in entry.data
    await until(hass, lambda: entry.state is ConfigEntryState.LOADED, tries=400)
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"fingerprint_changed_{entry.entry_id}"
        )
        is None
    )


# --- flows pin and re-pin --------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_setup_in_flows(request, monkeypatch):
    if "hass" in request.fixturenames and "make_pinned_entry" not in request.node.name:
        pass


async def test_user_flow_without_verification_records_the_certificate(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", _ok)
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"host": "127.0.0.1", "port": fake_pi.port, "verify_ssl": False},
    )
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"]["fingerprint"] == await served_fp(fake_pi)


async def _ok(hass, entry):
    return True


async def test_reconfigure_repins_to_the_new_certificate(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", _ok)
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "127.0.0.1",
            "port": fake_pi.port,
            "ssl": True,
            "verify_ssl": False,
            "fingerprint": "00" * 32,
            "token": TOKEN,
        },
        options={"fingerprint": "11" * 32},
    )
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"host": "127.0.0.1", "port": fake_pi.port, "ssl": True, "verify_ssl": False},
    )
    assert r["reason"] == "reconfigure_successful"
    assert entry.data["fingerprint"] == await served_fp(fake_pi)
    assert "fingerprint" not in entry.options


async def test_zeroconf_records_the_certificate(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", _ok)
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    monkeypatch.setattr(
        "custom_components.pi_matrix.config_flow.DEFAULT_SSL_PORT", fake_pi.port
    )
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc(port=80)
    )
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["data"]["fingerprint"] == await served_fp(fake_pi)


# --- moving an entry clears conflicting options ------------------------------------------


async def test_user_flow_move_clears_connection_options(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", _ok)
    entry = loaded_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={"port": 81, "ssl": True, "info_entities": ["sensor.a"]}
    )
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": "127.0.0.1", "port": fake_pi.port, "ssl": False}
    )
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "127.0.0.1" and entry.data["port"] == fake_pi.port
    assert entry.options == {"info_entities": ["sensor.a"]}


async def test_zeroconf_move_clears_the_port_option(
    hass: HomeAssistant, fake_pi, monkeypatch
):
    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", _ok)
    entry = loaded_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={"port": 81, "info_entities": ["sensor.a"]}
    )
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=fake_pi.port),
    )
    assert r["reason"] == "already_configured"
    assert entry.data["port"] == fake_pi.port
    assert entry.options == {"info_entities": ["sensor.a"]}


# --- the options connection step checks who answers ---------------------------------------


async def options_connection(hass, entry, ui):
    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "connection"}
    )
    return res, await hass.config_entries.options.async_configure(res["flow_id"], ui)


async def test_options_connection_pins_and_checks_the_unit(
    hass: HomeAssistant, fake_pi, tmp_path
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={"host": "127.0.0.1", "port": fake_pi.port, "token": TOKEN},
    )
    entry.add_to_hass(hass)
    ui = {"ssl": True, "verify_ssl": False, "port": fake_pi.port}
    # A unit that cannot prove it holds our token is not accepted.
    fake_pi.proof_token = "b" * 64
    _, res = await options_connection(hass, entry, ui)
    assert res["errors"] == {"base": "not_this_unit"}
    fake_pi.proof_token = None
    res = await hass.config_entries.options.async_configure(res["flow_id"], ui)
    assert res["step_id"] == "init"
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "save"}
    )
    assert res["data"]["fingerprint"] == await served_fp(fake_pi)
    # Another certificate than the pinned one is refused.
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path), same_port=True)
    hass.config_entries.async_update_entry(entry, options=res["data"])
    _, res = await options_connection(hass, entry, ui)
    assert res["errors"] == {"base": "fingerprint_changed"}
