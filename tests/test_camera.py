"""Preview camera tests against the fake Pi."""

import asyncio

import pytest
from homeassistant.components import camera
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .test_controls import calls
from .test_coordinator import fast_backoff, setup, until  # noqa: F401

EID = "camera.matrix_preview"


def parts(body: bytes) -> list[bytes]:
    return [
        p.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n") for p in body.split(b"--frame")[1:]
    ]


async def test_still_image(hass: HomeAssistant, fake_pi, hass_client):
    await setup(hass, fake_pi)
    client = await hass_client()
    st = hass.states.get(EID)
    assert st is not None
    resp = await client.get(st.attributes["entity_picture"])
    assert resp.status == 200 and await resp.read() == b"\x89PNG"
    assert calls(fake_pi, "GET", "/preview")


async def test_mjpeg_proxied_with_boundary(hass: HomeAssistant, fake_pi, hass_client):
    await setup(hass, fake_pi)
    client = await hass_client()
    resp = await client.get(f"/api/camera_proxy_stream/{EID}")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "multipart/x-mixed-replace; boundary=frame"
    got = b""
    while len(parts(got)) < 2:
        got += await asyncio.wait_for(resp.content.readany(), 5)
    assert parts(got)[:2] == [b"one", b"two"]
    resp.close()
    await asyncio.wait_for(fake_pi.stream_closed.wait(), 5)
    # Only the pinned connection carried the bearer.
    assert fake_pi.auth_headers[-1] == f"Bearer {fake_pi.token}"


async def test_stream_503_falls_back_to_stills(
    hass: HomeAssistant, fake_pi, hass_client
):
    await setup(hass, fake_pi)
    client = await hass_client()
    fake_pi.fail_next("/preview/stream", 503, {"error": "busy"})
    resp = await client.get(f"/api/camera_proxy_stream/{EID}")
    assert resp.status == 200
    got = b""
    while b"\x89PNG" not in got:
        got += await asyncio.wait_for(resp.content.readany(), 5)
    assert calls(fake_pi, "GET", "/preview")
    resp.close()


async def test_offline_unit_gives_no_picture(hass: HomeAssistant, fake_pi):
    await setup(hass, fake_pi)
    await fake_pi.drop_ws()
    await fake_pi.stop()
    with pytest.raises(HomeAssistantError):
        await camera.async_get_image(hass, EID)
