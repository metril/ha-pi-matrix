"""Shared fixtures."""

import pytest
import pytest_asyncio

from .fake_pi import FakePi


@pytest.fixture(autouse=True)
def auto_enable(enable_custom_integrations, socket_enabled):
    """Load this repo's custom_components and allow loopback sockets."""


@pytest_asyncio.fixture
async def fake_pi():
    pi = FakePi()
    await pi.start()
    yield pi
    await pi.stop()


@pytest.fixture
def expected_lingering_timers() -> bool:
    """aiohttp (3.14) leaves a cancelled-then-rearmed heartbeat timer after ws.close()."""
    return True
