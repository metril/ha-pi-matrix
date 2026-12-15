import aiohttp
import pytest

from custom_components.pi_matrix.api import (
    CannotConnect,
    CodeError,
    InvalidField,
    PiMatrixClient,
    RateLimited,
)


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


def client(pi, session, token="a" * 64):
    return PiMatrixClient(session, pi.host, pi.port, token)


async def test_pair_returns_token(fake_pi, session):
    c = client(fake_pi, session, None)
    assert await c.pair("123456", "ha") == fake_pi.token


async def test_pair_wrong_code(fake_pi, session):
    with pytest.raises(CodeError):
        await client(fake_pi, session, None).pair("000000", "ha")


async def test_pair_rate_limited(fake_pi, session):
    fake_pi.fail_next("/pair", 429)
    with pytest.raises(RateLimited):
        await client(fake_pi, session, None).pair("123456", "ha")


async def test_pair_start_409_is_none(fake_pi, session):
    fake_pi.fail_next("/pair/start", 409, {"error": "busy"})
    assert await client(fake_pi, session, None).pair_start() is None


async def test_health(fake_pi, session):
    assert (await client(fake_pi, session, None).health())["unit_id"] == "unit-0001"


async def test_put_panel_sends_bearer_and_json(fake_pi, session):
    await client(fake_pi, session).put_panel({"on": True, "brightness": 10})
    assert fake_pi.calls[-1] == ("PUT", "/panel", {"on": True, "brightness": 10})


async def test_invalid_field(fake_pi, session):
    fake_pi.fail_next("/panel", 422, {"field": "content.id", "message": "unknown page"})
    with pytest.raises(InvalidField) as e:
        await client(fake_pi, session).put_panel({})
    assert e.value.field == "content.id"
    assert e.value.message == "unknown page"


async def test_auth_error_after_revoke(fake_pi, session):
    from custom_components.pi_matrix.api import AuthError

    fake_pi.revoke()
    with pytest.raises(AuthError):
        await client(fake_pi, session).state()


async def test_cannot_connect(session):
    with pytest.raises(CannotConnect):
        await PiMatrixClient(session, "127.0.0.1", 1, "t").health()


async def test_upload_notify_preview(fake_pi, session):
    c = client(fake_pi, session)
    assert (await c.upload_media(b"abc", "x.png", True))["id"] == "m1"
    assert (await c.notify({"text": "hi"}))["id"] == 1
    assert await c.preview() == b"\x89PNG"


# aiohttp 3.14 re-arms the client ws heartbeat timer during close().
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_events_first_is_full(fake_pi, session):
    c = client(fake_pi, session)
    gen = c.events()
    first = await anext(gen)
    assert first["type"] == "full"
    await fake_pi.push({"type": "panel", "data": {"on": False}})
    assert (await anext(gen))["type"] == "panel"
    await gen.aclose()
