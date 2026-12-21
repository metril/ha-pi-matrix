"""Helpers shared by the HTTPS tests."""

import asyncio

import aiohttp

from custom_components.pi_matrix.api import PiMatrixClient


def _ignore_failed_handshakes() -> None:
    """A client that refuses the certificate aborts the handshake; the server side logs that
    to the loop's exception handler, which Home Assistant's test harness turns into a failure."""
    loop = asyncio.get_running_loop()
    inner = loop.get_exception_handler()

    def handler(lp: asyncio.AbstractEventLoop, ctx: dict) -> None:
        if "incoming connection" in str(ctx.get("message", "")):
            return
        if inner is not None:
            inner(lp, ctx)
        else:
            lp.default_exception_handler(ctx)

    loop.set_exception_handler(handler)


async def serve_with(fake_pi, ctx, seen=None, same_port=False):
    """Make the fake unit serve HTTPS (on a new port), recording the SNI names it is asked for."""
    if seen is not None:
        ctx.sni_callback = lambda sock, name, c: seen.append(name)
    _ignore_failed_handshakes()
    port = fake_pi.port if same_port else 0
    await fake_pi.stop()
    fake_pi.ssl_context = ctx
    await fake_pi.start(port)


async def served_fp(fake_pi) -> str:
    """What a client sees: the fingerprint of the certificate the fake unit serves now."""
    c = PiMatrixClient(
        aiohttp.ClientSession(),
        "127.0.0.1",
        fake_pi.port,
        verify_ssl=False,
    )
    fp = await c.learn_fingerprint()
    await c._session.close()
    return fp
