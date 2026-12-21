"""Action tests."""

import time

import pytest
import voluptuous as vol
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.pi_matrix import services
from custom_components.pi_matrix.const import DOMAIN

from .test_controls import calls
from .test_coordinator import fast_backoff, setup, until  # noqa: F401


@pytest.fixture
async def img_server(socket_enabled, monkeypatch):
    big = b"x" * (5 * 1024 * 1024)

    async def small(_):
        return web.Response(body=b"\x89PNG-small", content_type="image/png")

    async def huge(_):
        return web.Response(body=big, content_type="image/png")

    async def redir(_):
        raise web.HTTPFound("ftp://example.invalid/x.png")

    app = web.Application()
    app.router.add_get("/small.png", small)
    app.router.add_get("/huge.png", huge)
    app.router.add_get("/redir.png", redir)

    async def text(_):
        return web.Response(body=b"<html>", content_type="text/html")

    async def loopback(_):
        raise web.HTTPFound("http://127.0.0.1:1/x.png")

    app.router.add_get("/text", text)
    app.router.add_get("/loop.png", loopback)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    real = services._guard

    async def guard(hass, url):
        # The test server is on loopback; anything else (redirect targets) is still checked.
        if not url.startswith(base):
            return await real(hass, url)
        return None

    monkeypatch.setattr(services, "_guard", guard)
    yield base
    await runner.cleanup()


async def call(hass, service, entry, **data):
    await hass.services.async_call(
        DOMAIN,
        service,
        {"config_entry_id": entry.entry_id, **data},
        blocking=True,
    )


async def test_send_notification(hass: HomeAssistant, fake_pi):
    entry = await setup(hass, fake_pi)
    await call(
        hass,
        "send_notification",
        entry,
        text="hi",
        color=[1, 2, 3],
        duration_s=5,
        urgent=True,
    )
    body = calls(fake_pi, "POST", "/notifications")[-1]
    assert body == {
        "text": "hi",
        "color": {"r": 1, "g": 2, "b": 3},
        "duration_s": 5,
        "urgent": True,
    }


async def test_needs_text_or_image(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    with pytest.raises(ServiceValidationError):
        await call(hass, "send_notification", entry, duration_s=5)


async def test_image_url(hass, fake_pi, img_server):
    entry = await setup(hass, fake_pi)
    await call(hass, "send_notification", entry, image_url=img_server + "/small.png")
    assert calls(fake_pi, "POST", "/media")
    media = [c for c in fake_pi.calls if c[1] == "/media"]
    assert media and calls(fake_pi, "POST", "/notifications")[-1]["image"] == "m1"
    await call(hass, "show_image", entry, url=img_server + "/small.png")
    assert len(calls(fake_pi, "POST", "/notifications")) == 2


async def test_image_too_big(hass, fake_pi, img_server):
    entry = await setup(hass, fake_pi)
    with pytest.raises(ServiceValidationError):
        await call(hass, "show_image", entry, url=img_server + "/huge.png")
    assert not calls(fake_pi, "POST", "/media")


@pytest.mark.parametrize("path", ["ftp://example.invalid/a.png", "/redir.png"])
async def test_bad_scheme(hass, fake_pi, img_server, path):
    entry = await setup(hass, fake_pi)
    url = path if "://" in path else img_server + path
    with pytest.raises(ServiceValidationError):
        await call(hass, "show_image", entry, url=url)
    assert not calls(fake_pi, "POST", "/media")


async def test_unknown_entry(hass, fake_pi):
    await setup(hass, fake_pi)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "show_page",
            {"config_entry_id": "nope", "page": "clock"},
            blocking=True,
        )


async def test_queue_full(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.fail_next("/notifications", 429)
    with pytest.raises(HomeAssistantError, match="notification queue is full"):
        await call(hass, "send_notification", entry, text="x")


async def test_show_page(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    await call(hass, "show_page", entry, page="clock")
    assert calls(fake_pi, "PUT", "/panel")[-1]["content"] == {
        "type": "page",
        "id": "clock",
    }
    fake_pi.fail_next("/panel", 422, {"field": "content.id", "message": "unknown"})
    with pytest.raises(ServiceValidationError):
        await call(hass, "show_page", entry, page="bad")


async def test_set_page_data(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.pages["clock"] = {"id": "clock"}
    await call(hass, "set_page_data", entry, page="clock", text="hi", percent=5)
    assert calls(fake_pi, "PATCH", "/pages/clock/data")[-1] == {
        "text": "hi",
        "percent": 5.0,
    }


async def test_set_page_data_points_coerced(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    fake_pi.pages["clock"] = {"id": "clock"}
    await call(hass, "set_page_data", entry, page="clock", points=["1", 2, "3.5"])
    assert calls(fake_pi, "PATCH", "/pages/clock/data")[-1] == {
        "points": [1.0, 2.0, 3.5]
    }
    with pytest.raises(vol.Invalid):
        await call(hass, "set_page_data", entry, page="clock", points=["x"])


async def test_set_page_data_validation(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    with pytest.raises(vol.Invalid):
        await call(hass, "set_page_data", entry, page="clock")
    with pytest.raises(vol.Invalid):
        await call(hass, "set_page_data", entry, page="clock", points=[1] * 129)


async def test_set_page_data_unknown_page(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    with pytest.raises(HomeAssistantError, match="request failed"):
        await call(hass, "set_page_data", entry, page="nope", text="x")


@pytest.mark.parametrize(
    "extra", [{"percent": float("nan")}, {"points": [1, float("inf")]}]
)
async def test_set_page_data_rejects_non_finite(hass, fake_pi, extra):
    entry = await setup(hass, fake_pi)
    with pytest.raises(vol.Invalid):
        await call(hass, "set_page_data", entry, page="clock", **extra)


async def test_services_exist_without_loaded_entry(hass):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, DOMAIN, {})
    for name in (
        "send_notification",
        "show_image",
        "show_page",
        "set_page_data",
        "step",
    ):
        assert hass.services.has_service(DOMAIN, name)


async def test_image_must_be_an_image(hass, fake_pi, img_server):
    entry = await setup(hass, fake_pi)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "show_image", entry, url=img_server + "/text")
    assert err.value.translation_key == "image_not_image"
    assert not calls(fake_pi, "POST", "/media")


async def test_image_redirect_to_loopback_is_refused(hass, fake_pi, img_server):
    entry = await setup(hass, fake_pi)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "show_image", entry, url=img_server + "/loop.png")
    assert err.value.translation_key == "bad_redirect"


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.1",
        "2130706433",
        "0x7f000001",
        "[::1]",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "[::ffff:127.0.0.1]",
        "localhost",
    ],
)
async def test_fetch_refuses_forbidden_hosts_on_first_hop(hass, host):
    with pytest.raises(ServiceValidationError) as err:
        await services.fetch_image(hass, f"http://{host}/a.png")
    assert err.value.translation_key == "bad_redirect"


async def test_fetch_refuses_name_resolving_to_loopback(hass, monkeypatch):
    async def resolve(_hass, host):
        return ["93.184.216.34", "127.0.0.1"]

    monkeypatch.setattr(services, "_resolve", resolve)
    with pytest.raises(ServiceValidationError) as err:
        await services.fetch_image(hass, "http://rebind.example/a.png")
    assert err.value.translation_key == "bad_redirect"


async def test_guard_allows_private_lan_address(hass):
    await services._guard(hass, "http://192.168.1.20:8123/local/a.png")


@pytest.mark.parametrize("ip", ["172.17.0.2", "172.30.32.1", "172.30.33.9"])
async def test_guard_refuses_container_networks(hass, ip):
    with pytest.raises(ServiceValidationError) as err:
        await services._guard(hass, f"http://{ip}/a.png")
    assert err.value.translation_key == "bad_redirect"


async def test_guard_allows_other_172_lan(hass):
    assert await services._guard(hass, "http://172.20.0.5/a.png") == ["172.20.0.5"]


async def test_fetch_connects_to_the_vetted_address(hass, monkeypatch):
    """A name that resolves again to loopback after the check is not followed."""
    from aiohttp import web

    async def img(_):
        return web.Response(body=b"PNG", content_type="image/png")

    app = web.Application()
    app.router.add_get("/a.png", img)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]

    async def vet(_hass, url):
        return ["127.0.0.1"]  # what the guard vetted for rebind.example

    monkeypatch.setattr(services, "_guard", vet)
    try:
        # rebind.example does not resolve in DNS; only the pinned address can work.
        data = await services.fetch_image(hass, f"http://rebind.example:{port}/a.png")
    finally:
        await runner.cleanup()
    assert data == b"PNG"


async def test_step_service(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    await call(hass, "step", entry, direction="next")
    await call(hass, "step", entry, direction="prev", target="world")
    assert fake_pi.steps == [
        {"direction": "next", "target": "auto"},
        {"direction": "prev", "target": "world"},
    ]
    with pytest.raises(vol.Invalid):
        await call(hass, "step", entry, direction="sideways")
    fake_pi.can_step = False
    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "step", entry, direction="next")
    assert err.value.translation_key == "nothing_to_step"


async def test_pause_service(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    await call(hass, "pause", entry)
    await call(hass, "pause", entry, minutes=30)
    await call(hass, "pause", entry, on=False)
    assert fake_pi.pauses == [
        {"on": True},
        {"on": True, "minutes": 30},
        {"on": False},
    ]
    with pytest.raises(vol.Invalid):
        await call(hass, "pause", entry, minutes=0)
    with pytest.raises(vol.Invalid):
        await call(hass, "pause", entry, minutes=1441)


async def test_adjust_pause_service(hass, fake_pi):
    entry = await setup(hass, fake_pi)
    eid = "sensor.matrix_paused_until"
    # Not paused: the unit does nothing.
    await call(hass, "adjust_pause", entry, delta_minutes=15)
    assert fake_pi.pauses[-1] == {"on": True, "delta_minutes": 15}
    assert not fake_pi.state["display"].get("paused")
    # Absolute: starts a pause; 0 means no limit.
    await call(hass, "adjust_pause", entry, minutes=30)
    assert fake_pi.pauses[-1] == {"on": True, "minutes": 30}
    await until(hass, lambda: hass.states.get(eid).state != "unknown")
    first = hass.states.get(eid).state
    await call(hass, "adjust_pause", entry, delta_minutes=15)
    await until(hass, lambda: hass.states.get(eid).state != first)
    delta = (
        dt_util.parse_datetime(hass.states.get(eid).state)
        - dt_util.parse_datetime(first)
    ).total_seconds()
    assert delta == 900
    # Clamped to 1 minute left.
    await call(hass, "adjust_pause", entry, delta_minutes=-1440)
    left = fake_pi.state["display"]["paused_until"] - time.time()
    assert 55 <= left <= 61
    await call(hass, "adjust_pause", entry, minutes=0)
    assert fake_pi.pauses[-1] == {"on": True}
    await until(hass, lambda: hass.states.get(eid).state == "unknown")
    # No limit: a delta changes nothing.
    await call(hass, "adjust_pause", entry, delta_minutes=15)
    assert "paused_until" not in fake_pi.state["display"]
    # The pause length setting is never touched.
    assert not any(c[0] == "PUT" for c in fake_pi.calls)
    for bad in (
        {},
        {"delta_minutes": 0},
        {"delta_minutes": 1441},
        {"minutes": 1441},
        {"minutes": -1},
        {"delta_minutes": 5, "minutes": 5},
    ):
        with pytest.raises(vol.Invalid):
            await call(hass, "adjust_pause", entry, **bad)
