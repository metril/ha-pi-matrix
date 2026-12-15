"""Shared fixtures."""

import pytest
import pytest_asyncio

from .fake_pi import FakePi


@pytest.fixture(autouse=True)
def auto_enable(enable_custom_integrations, socket_enabled):
    """Load this repo's custom_components and allow sockets (the plugin blocks them by default)."""


@pytest_asyncio.fixture
async def fake_pi():
    pi = FakePi()
    await pi.start()
    yield pi
    await pi.stop()
