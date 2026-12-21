"""HTTPS to the unit: connections go to the pinned address but use the configured name."""

import asyncio

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.pi_matrix.api import (
    CannotConnect,
    CertificateError,
    PiMatrixClient,
    PinnedResolver,
    build_base,
)
from custom_components.pi_matrix.connection import conn_of
from custom_components.pi_matrix.const import DOMAIN

from .certs import Ca, self_signed
from .fake_pi import CODE, TOKEN
from .ha import MockConfigEntry
from .test_config_flow import zc

NAME = "pi-matrix.example.com"


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


@pytest.fixture
def ca():
    return Ca()


from .https_util import serve_with


def https_client(fake_pi, session, host=NAME, **kw):
    # The name resolves to the fake unit (as DNS would), then the address is pinned.
    c = PiMatrixClient(
        session,
        host,
        fake_pi.port,
        TOKEN,
        resolver=PinnedResolver(["127.0.0.1"]),
        use_ssl=True,
        **kw,
    )
    return c


def test_base_url_scheme():
    assert build_base("a.example.com", 443, True) == "https://a.example.com/api/v1"
    assert (
        build_base("a.example.com", 8443, True) == "https://a.example.com:8443/api/v1"
    )
    assert build_base("a.example.com", 80) == "http://a.example.com/api/v1"


def test_old_entries_stay_plain_http():
    c = conn_of({"host": "pi.local", "port": 80, "token": "x"})
    assert (c.ssl, c.port, c.verify, c.scheme) == (False, 80, True, "http")
    c = conn_of({"host": "pi.local", "token": "x"})
    assert c.port == 80
    c = conn_of({"host": "pi.local", "ssl": True, "token": "x"})
    assert (c.ssl, c.port) == (True, 443)
    # Options win over data.
    c = conn_of({"host": "h", "ssl": True, "verify_ssl": True}, {"verify_ssl": False})
    assert c.verify is False


async def test_verifies_the_configured_name_not_the_address(
    fake_pi, session, ca, tmp_path
):
    seen: list[str | None] = []
    await serve_with(fake_pi, ca.issue([NAME], tmp_path), seen)
    c = https_client(fake_pi, session, ssl_context=ca.client_context())
    try:
        assert (await c.health())["unit_id"] == "unit-0001"
        assert (await c.capabilities())["unit_id"] == "unit-0001"
        # Pinned to the proven address, and the name was sent as SNI.
        assert c.pinned == "127.0.0.1"
        assert NAME in seen
        assert fake_pi.auth_headers[-1] == f"Bearer {TOKEN}"
    finally:
        await c.close()


async def test_certificate_for_another_name_is_refused(fake_pi, session, ca, tmp_path):
    await serve_with(fake_pi, ca.issue(["other.example.com"], tmp_path))
    c = https_client(fake_pi, session, ssl_context=ca.client_context())
    try:
        with pytest.raises(CertificateError):
            await c.prove()
        with pytest.raises(CannotConnect):  # a CannotConnect, so setup retries
            await c.state()
        assert not fake_pi.calls  # nothing, bearer included, was sent
    finally:
        await c.close()


async def test_untrusted_issuer_is_refused_unless_verification_is_off(
    fake_pi, session, tmp_path
):
    await serve_with(fake_pi, self_signed([NAME], tmp_path))
    c = https_client(fake_pi, session, ssl_context=Ca().client_context())
    with pytest.raises(CertificateError):
        await c.health()
    await c.close()
    c = https_client(fake_pi, session, verify_ssl=False)
    try:
        assert (await c.state())["panel"]["on"] is True
    finally:
        await c.close()


async def test_pairing_works_before_the_token_is_known(fake_pi, session, tmp_path):
    await serve_with(fake_pi, self_signed([NAME], tmp_path))
    c = PiMatrixClient(
        session, "127.0.0.1", fake_pi.port, use_ssl=True, verify_ssl=False
    )
    assert await c.pair(CODE, "ha") == TOKEN


async def test_events_and_stream_use_tls(fake_pi, session, ca, tmp_path):
    await serve_with(fake_pi, ca.issue([NAME], tmp_path))
    c = https_client(fake_pi, session, ssl_context=ca.client_context())
    try:
        events = c.events()

        async def stats():
            async for ev in events:
                if ev["type"] == "stats":
                    return ev

        task = asyncio.create_task(stats())
        for _ in range(200):
            await asyncio.sleep(0.01)
            if fake_pi._ws:
                break
        await fake_pi.push({"type": "stats", "data": {"cpu": 1}})
        assert (await asyncio.wait_for(task, 5))["data"] == {"cpu": 1}
        await events.aclose()
        async with c.preview_stream() as resp:
            assert resp is not None and resp.status == 200
            assert str(resp.url).startswith("https://")
    finally:
        await c.close()


async def test_challenge_runs_over_tls(fake_pi, session, ca, tmp_path):
    await serve_with(fake_pi, ca.issue([NAME], tmp_path))
    c = https_client(fake_pi, session, ssl_context=ca.client_context())
    try:
        assert await c.holds_token() is True
        fake_pi.proof_token = "b" * 64
        assert await c.holds_token() is False
    finally:
        await c.close()


# --- config flow -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_setup(monkeypatch):
    async def ok(hass, entry):
        return True

    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", ok)


async def test_new_entry_defaults_to_https_with_verification(
    hass: HomeAssistant, fake_pi, tmp_path
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    keys = {str(k): k for k in r["data_schema"].schema}
    assert keys["ssl"].default() is True and keys["verify_ssl"].default() is True
    # A self-signed unit fails verification with a hint instead of a vague error.
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": "127.0.0.1", "port": fake_pi.port}
    )
    assert r["errors"] == {"base": "invalid_certificate"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"host": "127.0.0.1", "port": fake_pi.port, "verify_ssl": False},
    )
    assert r["step_id"] == "pair"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"] == {
        "host": "127.0.0.1",
        "port": fake_pi.port,
        "ssl": True,
        "verify_ssl": False,
        "fingerprint": r["data"]["fingerprint"],
        "token": TOKEN,
    }
    assert len(r["data"]["fingerprint"]) == 64


async def test_default_ports_follow_the_scheme():
    from custom_components.pi_matrix.config_flow import _conn_from

    assert _conn_from({"ssl": True, "verify_ssl": True}, "h").port == 443
    assert _conn_from({"ssl": False, "verify_ssl": True}, "h").port == 80
    assert _conn_from({"ssl": True, "verify_ssl": True, "port": 8443}, "h").port == 8443


async def test_zeroconf_prefers_https_without_verification(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    # 443 is not ours to bind in a test.
    monkeypatch.setattr(
        "custom_components.pi_matrix.config_flow.DEFAULT_SSL_PORT", fake_pi.port
    )
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=80),
    )
    assert r["step_id"] == "zeroconf_confirm"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["data"]["ssl"] is True and r["data"]["verify_ssl"] is False
    assert r["data"]["port"] == fake_pi.port


async def test_zeroconf_falls_back_to_http_for_an_older_unit(
    hass: HomeAssistant, fake_pi
):
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=fake_pi.port),
    )
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["data"]["ssl"] is False and r["data"]["port"] == fake_pi.port


async def test_zeroconf_does_not_touch_a_named_https_entry(
    hass: HomeAssistant, fake_pi, tmp_path, monkeypatch
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    monkeypatch.setattr(
        "custom_components.pi_matrix.config_flow.DEFAULT_SSL_PORT", fake_pi.port
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": NAME,
            "port": 443,
            "ssl": True,
            "verify_ssl": True,
            "token": TOKEN,
        },
    )
    entry.add_to_hass(hass)
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=80),
    )
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == NAME and entry.data["port"] == 443


async def test_reconfigure_to_https_replaces_connection_options(
    hass: HomeAssistant, fake_pi, tmp_path
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={"host": "127.0.0.1", "port": 80, "token": TOKEN},
        options={"ssl": False, "info_entities": ["sensor.a"]},
    )
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"host": "127.0.0.1", "port": fake_pi.port, "ssl": True, "verify_ssl": False},
    )
    assert r["reason"] == "reconfigure_successful"
    assert entry.data["ssl"] is True and entry.data["verify_ssl"] is False
    assert entry.options == {"info_entities": ["sensor.a"]}


# --- options ---


async def test_options_connection_step(hass: HomeAssistant, fake_pi, tmp_path):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={"host": "127.0.0.1", "port": fake_pi.port, "token": TOKEN},
    )
    entry.add_to_hass(hass)
    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert "connection" in res["menu_options"]
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "connection"}
    )
    # Plain HTTP unit settings do not reach an HTTPS server.
    bad = await hass.config_entries.options.async_configure(
        res["flow_id"], {"ssl": False, "verify_ssl": True, "port": fake_pi.port}
    )
    assert bad["errors"] == {"base": "cannot_connect"}
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"ssl": True, "verify_ssl": False, "port": fake_pi.port}
    )
    assert res["step_id"] == "init"
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"next_step_id": "save"}
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    c = conn_of(entry.data, entry.options)
    assert (c.ssl, c.verify, c.port) == (True, False, fake_pi.port)
