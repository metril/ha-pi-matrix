"""REST and WebSocket client for the pi-matrix API."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
from collections import defaultdict
from collections.abc import AsyncGenerator, Mapping
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from yarl import URL

from .api_models import (
    Capabilities,
    Event,
    FullState,
    Health,
    LwCatalog,
    LwControlAck,
    LwImageAck,
    LwRev,
    LwSettings,
    LwStateView,
    MediaInfo,
    Notification,
    PageData,
    Playlist,
    UpdateStatus,
)
from .const import API_BASE, DEFAULT_PORT, REQUEST_TIMEOUT, WS_IDLE_TIMEOUT

_LOGGER = logging.getLogger(__name__)
AUTH_CLOSE = {1008, 4401}
MAX_BODY = 8 << 20  # cap on any response read from the unit
_BAD_HOST = re.compile(r"[\s/@?#\\]")
# Settings resource (state key) -> endpoint. `fan:N` maps to /fans/N.
_SETTINGS_PATHS = {"panel": "/panel", "strip": "/strip", "power_settings": "/power"}


class PiMatrixError(Exception):
    """Base error."""


class CannotConnect(PiMatrixError):
    """Pi unreachable or timed out."""


class AuthError(PiMatrixError):
    """401: token missing or revoked."""


class CodeError(PiMatrixError):
    """403: wrong pairing code."""


class RateLimited(PiMatrixError):
    """429."""


class Conflict(PiMatrixError):
    """409 with the response body."""

    def __init__(self, body: Any) -> None:
        super().__init__("conflict")
        self.body = body


class InvalidField(PiMatrixError):
    """422 naming the offending field."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


class TooLarge(PiMatrixError):
    """413: upload over the size limit."""


class QuotaFull(PiMatrixError):
    """507: storage quota exhausted."""


class BadResponse(PiMatrixError):
    """The unit answered with a body of the wrong shape."""


class InvalidHost(PiMatrixError):
    """The host is not a bare host name or address."""


class _FirstAddress(AbstractResolver):
    """Resolves with the system resolver but offers only the first address, and keeps it."""

    def __init__(self) -> None:
        self._inner = DefaultResolver()
        self.peer: tuple[str, int] | None = None

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        found = await self._inner.resolve(host, port, family)
        found = found[:1]
        if found:
            self.peer = (found[0]["host"], found[0]["port"])
        return found

    async def close(self) -> None:
        await self._inner.close()


class Unsupported(PiMatrixError):
    """The unit has no such endpoint (an older version)."""


def peer_addrs(peer: Any) -> list[str]:
    """The `SocketAddr` display forms of a connection's peer, as the unit would print it.

    A unit listening dual-stack sees an IPv4 peer as an IPv4-mapped IPv6 address, so both
    forms are offered. Empty when the peer is unknown.
    """
    try:
        ip = ipaddress.ip_address(str(peer[0]).partition("%")[0])
        port = int(peer[1])
    except TypeError, IndexError, ValueError:
        return []
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return [f"{ip.ipv4_mapped}:{port}", f"[{ip}]:{port}"]
        return [f"[{ip}]:{port}"]
    return [f"{ip}:{port}", f"[::ffff:{ip}]:{port}"]


def challenge_proof(token: str, nonce: str, addr: str) -> str:
    """What a unit holding `token` answers to `challenge(nonce)` received on `addr`.

    `addr` is `ip:port` of the unit's socket (IPv4; `[ip]:port` for IPv6). Keyed with
    SHA-256(token). Binding the address defeats a relay: proofs the real unit gives for
    its own address never match the address of the unit being challenged.
    """
    key = hashlib.sha256(token.encode()).hexdigest().encode()
    msg = f"pi-matrix-challenge:{nonce}|{addr}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def seg(value: str) -> str:
    """One URL path segment, so an id can never change the request target."""
    return quote(value, safe="")


def merge_patch(target: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """RFC 7396 JSON merge patch: objects merge, null deletes, anything else replaces.

    Like the unit, a tagged object whose `type` changes replaces the old one whole.
    """
    out = dict(target)
    if "type" in patch and "type" in out and patch["type"] != out["type"]:
        out = {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = merge_patch(out[k], v)
        elif isinstance(v, Mapping):
            out[k] = merge_patch({}, v)
        else:
            out[k] = v
    return out


def build_base(host: str, port: int) -> str:
    """`http://host:port/api/v1`, refusing hosts that would alter the request target."""
    host = host.strip().strip("[]")
    if not host or _BAD_HOST.search(host):
        raise InvalidHost(host)
    try:
        return str(URL.build(scheme="http", host=host, port=port, path=API_BASE))
    except ValueError as err:
        raise InvalidHost(host) from err


async def _read(resp: aiohttp.ClientResponse) -> bytes:
    if (resp.content_length or 0) > MAX_BODY:
        raise BadResponse("response too large")
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        buf += chunk
        if len(buf) > MAX_BODY:
            raise BadResponse("response too large")
    return bytes(buf)


async def _body(resp: aiohttp.ClientResponse) -> Any:
    try:
        return json.loads(await _read(resp))
    except aiohttp.ClientError, ValueError:
        return None


class PiMatrixClient:
    """Thin client; one instance per Pi."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = DEFAULT_PORT,
        token: str | None = None,
    ) -> None:
        self._session = session
        self._base = build_base(host, port)
        self._token = token
        # Set from /capabilities: the unit takes partial settings bodies (merge patch).
        self.settings_patch = False
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    async def _raise(self, resp: aiohttp.ClientResponse) -> None:
        s = resp.status
        if s < 400:
            return
        body = await _body(resp)
        if s == 401:
            raise AuthError
        if s == 403:
            raise CodeError
        if s == 429:
            raise RateLimited
        if s == 409:
            raise Conflict(body)
        if s == 413:
            raise TooLarge
        if s == 422:
            d = body if isinstance(body, dict) else {}
            raise InvalidField(str(d.get("field", "")), str(d.get("message", "")))
        if s == 507:
            raise QuotaFull
        raise PiMatrixError(f"HTTP {s}")

    async def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: bytes | None = None,
        params: dict[str, Any] | None = None,
        raw: bool = False,
        allow: tuple[int, ...] = (),
        expect: type | None = None,
        require: tuple[str, ...] = (),
        timeout: float = REQUEST_TIMEOUT,
    ) -> Any:
        try:
            async with self._session.request(
                method,
                self._base + path,
                json=json_body,
                data=data,
                params=params,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status in allow:
                    return None
                await self._raise(resp)
                if raw:
                    return await _read(resp)
                res = await _body(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err) or type(err).__name__) from err
        if expect is not None and not (
            isinstance(res, expect)
            and (
                not require
                or (isinstance(res, dict) and all(k in res for k in require))
            )
        ):
            raise BadResponse(f"unexpected response from {path}")
        return res

    async def health(self) -> Health:
        return await self._req("GET", "/health", expect=dict, require=("unit_id",))

    async def challenge(self, nonce: str) -> tuple[list[str], list[str]]:
        """The unit's proofs (hex HMAC-SHA256 of the nonce, one per token) and the addresses
        the unit may have seen us connect to, derived from this connection's own peer.

        Unauthenticated: no bearer is sent. A 404 (a unit without the endpoint) is
        `Unsupported`. Nothing the response says about its address is trusted.
        """
        url = URL(self._base + "/auth/challenge")
        try:
            peer: Any = (ipaddress.ip_address(url.host or ""), url.port)
        except ValueError:
            peer = None
        resolver = _FirstAddress()
        try:
            # A session of its own: the connection is pinned to one resolved address, which
            # is then exactly the peer the unit sees. No bearer is ever sent.
            async with (
                aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(resolver=resolver, force_close=True)
                ) as session,
                session.get(
                    url,
                    params={"nonce": nonce},
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                ) as resp,
            ):
                if resp.status == 404:
                    raise Unsupported
                await self._raise(resp)
                res = await _body(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err) or type(err).__name__) from err
        peer = peer or resolver.peer
        proofs = res.get("proofs") if isinstance(res, dict) else None
        if not isinstance(proofs, list) or not all(isinstance(p, str) for p in proofs):
            raise BadResponse("unexpected challenge response")
        return proofs, peer_addrs(peer)

    async def holds_token(self, token: str | None = None) -> bool | None:
        """True: the unit proves it holds `token` (default: ours). False: it answered and
        does not. None: it has no challenge endpoint. Outages raise `PiMatrixError`."""
        token = token or self._token
        if not token:
            return False
        nonce = secrets.token_hex(16)
        try:
            proofs, addrs = await self.challenge(nonce)
        except Unsupported:
            return None
        except BadResponse:
            return False
        return any(
            hmac.compare_digest(challenge_proof(token, nonce, addr), p)
            for addr in addrs
            for p in proofs
        )

    async def pair_start(self) -> None:
        await self._req("POST", "/pair/start", allow=(409,))

    async def pair(self, code: str, name: str) -> str:
        res = await self._req("POST", "/pair", json_body={"code": code, "name": name})
        if not isinstance(res, dict) or not isinstance(res.get("token"), str):
            raise PiMatrixError("unexpected pairing response")
        self._token = res["token"]
        return res["token"]

    async def capabilities(self) -> Capabilities:
        caps = await self._req(
            "GET", "/capabilities", expect=dict, require=("unit_id",)
        )
        self.settings_patch = caps.get("settings_patch") is True
        return caps

    async def state(self) -> FullState:
        return await self._req("GET", "/state", expect=dict)

    async def patch_settings(
        self, key: str, patch: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Change some fields of `panel`, `strip`, `power_settings` or `fan:N`.

        A unit that takes merge patches gets just `patch` (null deletes a key). An older
        unit replaces the whole object on PUT, so its current object is read, patched and
        written back, one writer at a time per resource.
        """
        if key.startswith("fan:"):
            path = f"/fans/{int(key[4:])}"
        else:
            path = _SETTINGS_PATHS[key]
        if self.settings_patch:
            return await self._req("PUT", path, json_body=dict(patch), expect=dict)
        async with self._locks[key]:
            if key.startswith("fan:"):
                cur = await self._req("GET", path, expect=dict)
            else:
                cur = (await self.state()).get(key) or {}
            body = merge_patch(cur, patch)
            if key == "panel" and "brightness_cap" not in patch:
                body.pop("brightness_cap", None)
            return await self._req("PUT", path, json_body=body, expect=dict)

    async def pages(self) -> list[dict[str, Any]]:
        return await self._req("GET", "/pages", expect=list)

    async def put_page(self, p: Mapping[str, Any]) -> dict[str, Any]:
        return await self._req("PUT", f"/pages/{seg(p['id'])}", json_body=p)

    async def patch_page_data(self, id: str, d: PageData) -> dict[str, Any]:
        return await self._req("PATCH", f"/pages/{seg(id)}/data", json_body=d)

    async def delete_page(self, id: str) -> None:
        await self._req("DELETE", f"/pages/{seg(id)}", allow=(404,))

    async def playlists(self) -> list[Playlist]:
        return await self._req("GET", "/playlists", expect=list)

    async def put_playlist(self, p: Playlist) -> Playlist:
        return await self._req("PUT", f"/playlists/{seg(p['id'])}", json_body=p)

    async def delete_playlist(self, id: str) -> None:
        await self._req("DELETE", f"/playlists/{seg(id)}", allow=(404,))

    async def revoke_token(self) -> None:
        """Best effort: invalidate this client's token on the unit."""
        try:
            await self._req("DELETE", "/auth/token", allow=(401, 404), timeout=3)
        except PiMatrixError:
            pass

    async def upload_media(self, data: bytes, name: str, temporary: bool) -> MediaInfo:
        return await self._req(
            "POST",
            "/media",
            data=data,
            params={"name": name, "temporary": "true" if temporary else "false"},
            expect=dict,
            require=("id",),
        )

    async def notify(self, n: Notification) -> dict:
        return await self._req("POST", "/notifications", json_body=n)

    async def preview(self) -> bytes:
        return await self._req("GET", "/preview", raw=True)

    async def reboot(self) -> None:
        await self._req("POST", "/system/reboot")

    async def shutdown(self) -> None:
        await self._req("POST", "/system/shutdown")

    async def install_update(self, target: str = "os") -> None:
        await self._req("POST", "/system/update", json_body={"target": target})

    async def put_update(self, auto: bool) -> UpdateStatus:
        return await self._req("PUT", "/system/update", json_body={"auto": auto})

    async def lw_settings(self) -> LwSettings:
        return await self._req("GET", "/lw/settings", expect=dict)

    async def put_lw_settings(self, s: Mapping[str, Any]) -> LwSettings:
        return await self._req("PUT", "/lw/settings", json_body=dict(s), expect=dict)

    async def reset_lw_gallery(self) -> LwSettings:
        return await self._req("POST", "/lw/gallery/reset", expect=dict)

    async def lw_control(self, body: dict[str, Any]) -> LwControlAck:
        return await self._req("POST", "/lw/control", json_body=body)

    async def lw_catalog(self) -> LwCatalog:
        return await self._req("GET", "/lw/catalog", expect=dict)

    async def lw_state(self) -> LwStateView:
        return await self._req("GET", "/lw/state", expect=dict)

    async def put_lw_state(self, s: Mapping[str, Any]) -> LwRev:
        return await self._req("PUT", "/lw/state", json_body=dict(s))

    async def patch_lw_state(self, s: Mapping[str, Any]) -> LwRev:
        return await self._req("PATCH", "/lw/state", json_body=s)

    async def put_lw_image(self, slot: str, data: bytes) -> LwImageAck:
        return await self._req(
            "PUT", f"/lw/images/{seg(slot)}", data=data, expect=dict, require=("rev",)
        )

    async def events(self) -> AsyncGenerator[Event]:
        """Yield events until the socket closes; raises AuthError on a 401."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                ws = await self._session.ws_connect(
                    self._base + "/events",
                    headers=self._headers,
                    heartbeat=None,
                    timeout=aiohttp.ClientWSTimeout(ws_close=REQUEST_TIMEOUT),
                )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise AuthError from err
            raise CannotConnect(str(err) or type(err).__name__) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err) or type(err).__name__) from err
        try:
            while True:
                # The Pi pings every 30 s; aiohttp pongs and the read timeout
                # (reset by each ping) detects a dead link without a timer.
                msg = await ws.receive(timeout=WS_IDLE_TIMEOUT)
                if msg.type is aiohttp.WSMsgType.TEXT:
                    try:
                        event = json.loads(msg.data)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or "type" not in event:
                        _LOGGER.debug("Ignoring malformed event frame")
                        continue
                    yield event
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
            if ws.close_code in AUTH_CLOSE:
                raise AuthError
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err) or type(err).__name__) from err
        finally:
            await ws.close()
