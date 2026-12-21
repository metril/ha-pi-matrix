"""Config flow tests."""

from ipaddress import ip_address

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from custom_components.pi_matrix.const import DOMAIN

from .fake_pi import CODE, TOKEN, FakePi
from .ha import MockConfigEntry


@pytest.fixture(autouse=True)
def flow_port(request, monkeypatch):
    """Discovery reaches units on the default HTTPS port: point that at the fake unit."""
    if "fake_pi" in request.fixturenames:
        monkeypatch.setattr(
            "custom_components.pi_matrix.config_flow.DEFAULT_PORT",
            request.getfixturevalue("fake_pi").port,
        )


@pytest.fixture(autouse=True)
def no_setup(monkeypatch):
    """Keep entry setup out of the flow tests."""

    async def ok(hass, entry):
        return True

    monkeypatch.setattr("custom_components.pi_matrix.async_setup_entry", ok)


def zc(host="127.0.0.1", port=80, name="pi-matrix"):
    return ZeroconfServiceInfo(
        ip_address=ip_address(host),
        ip_addresses=[ip_address(host)],
        port=port,
        hostname=f"{name}.local.",
        type="_pi-matrix._tcp.local.",
        name=f"{name}._pi-matrix._tcp.local.",
        properties={"api": "1"},
    )


async def start_user(hass, pi):
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert r["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": pi.host, "port": pi.port, "verify_ssl": False}
    )


async def test_user_pair_creates_entry(hass: HomeAssistant, fake_pi):
    r = await start_user(hass, fake_pi)
    assert r["step_id"] == "pair"
    assert ("POST", "/pair/start", None) in fake_pi.calls
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"] == {
        "host": "127.0.0.1",
        "port": fake_pi.port,
        "verify_ssl": False,
        "fingerprint": r["data"]["fingerprint"],
        "token": TOKEN,
    }
    assert r["result"].unique_id == "unit-0001"
    assert r["title"] == "pi-matrix-test"


async def test_wrong_code_shows_form_again(hass: HomeAssistant, fake_pi):
    r = await start_user(hass, fake_pi)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "000000"})
    assert r["type"] is FlowResultType.FORM
    assert r["step_id"] == "pair"
    assert r["errors"] == {"base": "invalid_code"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY


async def test_rate_limited_pair(hass: HomeAssistant, fake_pi):
    r = await start_user(hass, fake_pi)
    fake_pi.fail_next("/pair", 429)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["errors"] == {"base": "too_many_attempts"}


async def test_rate_limited_start(hass: HomeAssistant, fake_pi):
    fake_pi.fail_next("/pair/start", 429)
    r = await start_user(hass, fake_pi)
    assert r["step_id"] == "pair"
    assert r["errors"] == {"base": "too_many_attempts"}


async def test_code_already_live_is_fine(hass: HomeAssistant, fake_pi):
    fake_pi.fail_next("/pair/start", 409)
    r = await start_user(hass, fake_pi)
    assert r["step_id"] == "pair"
    assert not r.get("errors")


async def test_unreachable_host(hass: HomeAssistant):
    pi = FakePi()
    pi.port = 1
    r = await start_user(hass, pi)
    assert r["step_id"] == "user"
    assert r["errors"] == {"base": "cannot_connect"}


async def test_pair_connection_lost(hass: HomeAssistant, fake_pi):
    r = await start_user(hass, fake_pi)
    await fake_pi.stop()
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["errors"] == {"base": "cannot_connect"}


async def test_user_configured_unit_aborts(hass: HomeAssistant, fake_pi):
    MockConfigEntry(domain=DOMAIN, unique_id="unit-0001", data={}).add_to_hass(hass)
    r = await start_user(hass, fake_pi)
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "already_configured"


async def test_zeroconf_new_unit(hass: HomeAssistant, fake_pi):
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=fake_pi.port),
    )
    assert r["step_id"] == "zeroconf_confirm"
    assert r["description_placeholders"]["name"] == "pi-matrix"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "pair"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "pi-matrix"
    assert r["data"]["host"] == "127.0.0.1"


async def test_zeroconf_ip_change_updates_host(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "192.0.2.9",
            "port": fake_pi.port,
            "token": TOKEN,
            "verify_ssl": False,
        },
    )
    entry.add_to_hass(hass)
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=fake_pi.port),
    )
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "127.0.0.1"
    assert entry.data["port"] == fake_pi.port
    assert entry.data["token"] == TOKEN


async def test_zeroconf_ipv6_aborts(hass: HomeAssistant):
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(host="2001:db8::1"),
    )
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "not_ipv4_address"


async def test_zeroconf_unreachable(hass: HomeAssistant):
    r = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=1),
    )
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "cannot_connect"


async def test_second_unit_gets_own_entry(hass: HomeAssistant, fake_pi):
    MockConfigEntry(domain=DOMAIN, unique_id="unit-0002", data={}).add_to_hass(hass)
    r = await start_user(hass, fake_pi)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


def reauth_entry(hass, pi, unit="unit-0001"):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=unit,
        data={"host": pi.host, "port": pi.port, "token": "old", "verify_ssl": False},
    )
    entry.add_to_hass(hass)
    return entry


async def test_reauth_replaces_token(hass: HomeAssistant, fake_pi):
    entry = reauth_entry(hass, fake_pi)
    r = await entry.start_reauth_flow(hass)
    assert r["step_id"] == "reauth_confirm"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "pair"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": CODE})
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "reauth_successful"
    assert entry.data["token"] == TOKEN
    assert entry.data["host"] == "127.0.0.1"


async def test_reauth_different_unit(hass: HomeAssistant, fake_pi):
    entry = reauth_entry(hass, fake_pi, unit="unit-0002")
    r = await entry.start_reauth_flow(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "unique_id_mismatch"
    assert not [c for c in fake_pi.calls if c[1].startswith("/pair")]
    assert entry.data["token"] == "old"


async def test_reconfigure_updates_address(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "192.0.2.9",
            "port": fake_pi.port,
            "token": TOKEN,
            "verify_ssl": False,
        },
    )
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    assert r["step_id"] == "reconfigure"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": fake_pi.host, "port": fake_pi.port, "verify_ssl": False}
    )
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "reconfigure_successful"
    assert entry.data == {
        "host": fake_pi.host,
        "port": fake_pi.port,
        "verify_ssl": False,
        "fingerprint": entry.data["fingerprint"],
        "token": TOKEN,
    }


async def test_reconfigure_drops_legacy_ssl_and_loads(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "192.0.2.9",
            "port": fake_pi.port,
            "token": TOKEN,
            "ssl": False,
        },
    )
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": fake_pi.host, "port": fake_pi.port, "verify_ssl": False}
    )
    assert r["reason"] == "reconfigure_successful"
    assert "ssl" not in entry.data
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_different_unit(hass: HomeAssistant, fake_pi):
    entry = reauth_entry(hass, fake_pi, unit="unit-0002")
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": fake_pi.host, "port": fake_pi.port}
    )
    assert r["type"] is FlowResultType.ABORT
    assert r["reason"] == "unique_id_mismatch"
    assert entry.data["token"] == "old"


async def test_reconfigure_unreachable(hass: HomeAssistant, fake_pi):
    entry = reauth_entry(hass, fake_pi)
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": "127.0.0.1", "port": 1}
    )
    assert r["type"] is FlowResultType.FORM
    assert r["errors"] == {"base": "cannot_connect"}
    assert entry.data["port"] == fake_pi.port


async def test_malformed_code_not_sent(hass: HomeAssistant, fake_pi):
    r = await start_user(hass, fake_pi)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "12ab"})
    assert r["errors"] == {"base": "invalid_code"}
    assert ("POST", "/pair") not in [(c[0], c[1]) for c in fake_pi.calls]


def loaded_entry(hass, port, connected=True):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={"host": "192.0.2.9", "port": port, "token": TOKEN, "verify_ssl": False},
    )
    entry.add_to_hass(hass)
    return entry


async def discover(hass, fake_pi):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc(port=fake_pi.port),
    )


def test_challenge_proof_vector():
    from custom_components.pi_matrix.api import challenge_proof

    assert (
        challenge_proof(TOKEN, "ab" * 16, "192.0.2.7:8080")
        == "d76967d6a8cc18ab7badb008975f8f0ec9b4f2aac40afd42af8d527b07883a80"
    )


async def test_zeroconf_repoints_a_unit_that_proves_the_token(
    hass: HomeAssistant, fake_pi
):
    entry = loaded_entry(hass, fake_pi.port, connected=True)
    r = await discover(hass, fake_pi)
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "127.0.0.1"
    assert entry.data["port"] == fake_pi.port
    assert entry.data["token"] == TOKEN
    assert any(c[1] == "/auth/challenge" for c in fake_pi.calls)


async def test_zeroconf_does_not_repoint_on_wrong_proof(hass: HomeAssistant, fake_pi):
    fake_pi.proof_token = "b" * 64
    entry = loaded_entry(hass, fake_pi.port, connected=False)
    r = await discover(hass, fake_pi)
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "192.0.2.9"
    assert entry.data["port"] == fake_pi.port


async def test_zeroconf_rejects_a_relayed_proof(hass: HomeAssistant, fake_pi):
    # A spoofer forwards the nonce to the real unit, which answers for its own address.
    fake_pi.proof_addr = "192.0.2.50:443"
    entry = loaded_entry(hass, fake_pi.port, connected=False)
    r = await discover(hass, fake_pi)
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "192.0.2.9"
    assert entry.data["port"] == fake_pi.port


async def test_zeroconf_does_not_repoint_a_unit_without_the_endpoint(
    hass: HomeAssistant, fake_pi
):
    fake_pi.challenge = False
    entry = loaded_entry(hass, fake_pi.port, connected=False)
    r = await discover(hass, fake_pi)
    assert r["reason"] == "already_configured"
    assert entry.data["host"] == "192.0.2.9"
    assert entry.data["port"] == fake_pi.port


async def test_zeroconf_same_address_asks_nothing(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "127.0.0.1",
            "port": fake_pi.port,
            "token": TOKEN,
            "verify_ssl": False,
        },
    )
    entry.add_to_hass(hass)
    r = await discover(hass, fake_pi)
    assert r["reason"] == "already_configured"
    assert not any(c[1] == "/auth/challenge" for c in fake_pi.calls)


async def test_malformed_health_reply_is_cannot_connect(hass: HomeAssistant, fake_pi):
    fake_pi.fail_next("/health", 200, [])
    r = await start_user(hass, fake_pi)
    assert r["type"] is FlowResultType.FORM
    assert r["errors"] == {"base": "cannot_connect"}


async def test_host_with_a_path_is_rejected(hass: HomeAssistant, fake_pi):
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": "127.0.0.1/api?x=", "port": fake_pi.port}
    )
    assert r["errors"] == {"base": "invalid_host"}
    assert not fake_pi.calls


async def test_reconfigure_refuses_unproven_host(hass: HomeAssistant, fake_pi):
    fake_pi.proof_token = "b" * 64
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-0001",
        data={
            "host": "192.0.2.9",
            "port": fake_pi.port,
            "token": TOKEN,
            "verify_ssl": False,
        },
    )
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": fake_pi.host, "port": fake_pi.port}
    )
    assert r["type"] is FlowResultType.FORM
    assert r["errors"] == {"base": "host_not_verified"}
    assert entry.data["host"] == "192.0.2.9"


async def test_user_flow_does_not_repoint_on_unproven_host(
    hass: HomeAssistant, fake_pi
):
    fake_pi.proof_token = "b" * 64
    entry = loaded_entry(hass, fake_pi.port)
    r = await start_user(hass, fake_pi)
    assert r["type"] is FlowResultType.ABORT
    assert entry.data["host"] == "192.0.2.9"


async def test_user_flow_repoints_on_proven_host(hass: HomeAssistant, fake_pi):
    entry = loaded_entry(hass, fake_pi.port)
    r = await start_user(hass, fake_pi)
    assert r["type"] is FlowResultType.ABORT
    assert entry.data["host"] == fake_pi.host
