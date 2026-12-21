"""Shared fixtures."""

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix.api import fetch_fingerprint
from custom_components.pi_matrix.const import DOMAIN

from .certs import self_signed
from .fake_pi import FakePi
from .ha import CLOCK, FINGERPRINTS, T0
from .https_util import _ignore_failed_handshakes


@pytest.fixture(autouse=True)
def auto_enable(request, socket_enabled):
    """Allow sockets (the plugin blocks them) and load this repo's custom_components.

    pytest-homeassistant enables custom integrations by default; the older
    custom-component fork needs its `enable_custom_integrations` fixture.
    """
    try:
        request.getfixturevalue("enable_custom_integrations")
    except pytest.FixtureLookupError:
        pass


@pytest.fixture(autouse=True)
def mono_clock(monkeypatch):
    """Drive the forwarder's rate limits from fired time jumps instead of the wall clock."""
    CLOCK[0] = 1000.0
    T0[0] = dt_util.utcnow()
    monkeypatch.setattr(
        "custom_components.pi_matrix.living_window._mono", lambda: CLOCK[0]
    )
    monkeypatch.setattr(
        "custom_components.pi_matrix.info_pages._mono", lambda: CLOCK[0]
    )


@pytest_asyncio.fixture
async def fake_pi(hass, tmp_path):
    _ignore_failed_handshakes()
    pi = FakePi()
    pi.ssl_context = self_signed(["127.0.0.1"], tmp_path)
    await pi.start()
    pi.fingerprint = FINGERPRINTS[pi.port] = await fetch_fingerprint(
        "127.0.0.1", pi.port
    )
    yield pi
    # Unload first: a live entry would still be talking to the fake while it shuts down.
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await pi.stop()


@pytest.fixture
def loopback_range():
    """Let a test reach a second loopback address (an impostor next to the fake unit)."""
    from pytest_socket import socket_allow_hosts

    socket_allow_hosts(["127.0.0.1", "127.0.0.2"], allow_unix_socket=True)
