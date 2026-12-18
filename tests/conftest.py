"""Shared fixtures."""

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntryState

from custom_components.pi_matrix.const import DOMAIN

from .fake_pi import FakePi


@pytest.fixture(autouse=True)
def auto_enable(enable_custom_integrations, socket_enabled):
    """Load this repo's custom_components and allow sockets (the plugin blocks them by default)."""


@pytest_asyncio.fixture
async def fake_pi(hass):
    pi = FakePi()
    await pi.start()
    yield pi
    # Unload first: a live entry would still be talking to the fake while it shuts down.
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await pi.stop()
