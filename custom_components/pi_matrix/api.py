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
import ssl as ssl_lib
from collections import defaultdict
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast
from urllib.parse import quote

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver
from yarl import URL

from .api_models import (
    Capabilities,
    DisplayStatus,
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
    StepAck,
    StepDir,
    StepTarget,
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


class CertificateError(CannotConnect):
    """The unit's HTTPS certificate was refused (untrusted, expired or for another name)."""


class FingerprintChanged(CertificateError):
    """The unit's certificate is not the one pinned when it was first trusted."""

    def __init__(self, got: str) -> None:
        super().__init__(f"certificate fingerprint changed to {got}")
        self.got = got


class HttpsRequired(CannotConnect):
    """The unit redirects plain HTTP to HTTPS: this entry has to be switched to HTTPS."""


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


class PinnedResolver(AbstractResolver):
    """Resolves every name to `addrs`, never via DNS. Mutable so a client can re-pin."""

    def __init__(self, addrs: list[str] | None = None) -> None:
        self.addrs: list[str] = addrs or []

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        out: list[ResolveResult] = []
        for a in self.addrs:
            fam = socket.AF_INET6 if ":" in a else socket.AF_INET
            if family in (socket.AF_UNSPEC, fam):
                out.append(
                    ResolveResult(
                        hostname=host,
                        host=a,
                        port=port,
                        family=fam,
                        proto=0,
                        flags=socket.AI_NUMERICHOST,
                    )
                )
        return out

    async def close(self) -> None:
        return None


class WrongHost(CannotConnect):
    """The host answered but did not prove it holds our token."""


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


def _conn_error(err: BaseException) -> CannotConnect:
    """`CannotConnect`, or its `CertificateError` flavour for a failed TLS handshake."""
    text = str(err) or type(err).__name__
    if isinstance(err, aiohttp.ServerFingerprintMismatch):
        return FingerprintChanged(err.got.hex())
    if isinstance(err, aiohttp.ClientSSLError | ssl_lib.SSLError):
        return CertificateError(text)
    return CannotConnect(text)


_REDIRECTS = (301, 302, 303, 307, 308)


class _Redirected(Exception):
    """A redirect was about to be followed (the session refuses to)."""

    def __init__(self, resp: aiohttp.ClientResponse) -> None:
        super().__init__("redirect")
        self.resp = resp


def _no_redirects() -> aiohttp.TraceConfig:
    """Trace config that turns any redirect into `_Redirected` (needed for `ws_connect`, which
    cannot be told not to follow them)."""

    async def refuse(
        session: aiohttp.ClientSession,
        ctx: Any,
        params: aiohttp.TraceRequestRedirectParams,
    ) -> None:
        raise _Redirected(params.response)

    cfg = aiohttp.TraceConfig()
    cfg.on_request_redirect.append(refuse)
    return cfg


async def fetch_fingerprint(ip: str, port: int) -> str:
    """SHA-256 (hex) of the certificate the server at `ip` presents, without trusting it. The
    caller pins what it gets, so every later request is held to this very certificate."""
    ctx = ssl_lib.SSLContext(ssl_lib.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl_lib.CERT_NONE
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            _, writer = await asyncio.open_connection(ip, port, ssl=ctx)
    except (OSError, TimeoutError) as err:
        raise CannotConnect(str(err) or type(err).__name__) from err
    try:
        obj = writer.get_extra_info("ssl_object")
        der = obj.getpeercert(binary_form=True) if obj else None
    finally:
        writer.close()
    if not der:
        raise CannotConnect("no certificate presented")
    return hashlib.sha256(der).hexdigest()


def build_base(host: str, port: int, https: bool = False) -> str:
    """`http(s)://host:port/api/v1`, refusing hosts that would alter the request target.

    The URL keeps the configured name even though connections go to the pinned address, so
    TLS uses that name for SNI and for checking the certificate.
    """
    host = host.strip().strip("[]")
    if not host or _BAD_HOST.search(host):
        raise InvalidHost(host)
    try:
        return str(
            URL.build(
                scheme="https" if https else "http", host=host, port=port, path=API_BASE
            )
        )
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
        *,
        resolver: AbstractResolver | None = None,
        proof_supported: bool = False,
        on_proof_supported: Callable[[], None] | None = None,
        use_ssl: bool = False,
        verify_ssl: bool = True,
        ssl_context: ssl_lib.SSLContext | None = None,
        fingerprint: str | None = None,
        on_fingerprint: Callable[[str], None] | None = None,
        on_fingerprint_changed: Callable[[str], None] | None = None,
        on_https_required: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self._base = build_base(host, port, use_ssl)
        # Certificate checking for every connection: off, the given context, or the default.
        # Without verification a unit is trusted on first use: its certificate fingerprint is
        # recorded at the first proven connection and required from then on.
        self._use_ssl = use_ssl
        self._ssl: ssl_lib.SSLContext | bool | aiohttp.Fingerprint = (
            (aiohttp.Fingerprint(bytes.fromhex(fingerprint)) if fingerprint else False)
            if use_ssl and not verify_ssl
            else (ssl_context or True)
        )
        self._tofu = use_ssl and not verify_ssl and not fingerprint
        # Fingerprint the unit presented on the last connection (verification off).
        self.peer_fingerprint: str | None = None
        self._on_fingerprint = on_fingerprint
        self._on_fingerprint_changed = on_fingerprint_changed
        self._on_https_required = on_https_required
        url = URL(self._base)
        self._host = url.host or ""
        self._port = url.port or port
        self._token = token
        # With a token, every request goes through a session of our own whose connector
        # only reaches the pinned address: the address that proved it holds the token. The bearer
        # is never sent anywhere else. Without a token the shared session is used.
        self._resolver = resolver
        self._pin_ip: str | None = None
        self._own: aiohttp.ClientSession | None = None
        self._retired: list[aiohttp.ClientSession] = []
        self._busy: dict[
            aiohttp.ClientSession, int
        ] = {}  # requests in flight per session
        self._closed = False
        self._prove_lock = asyncio.Lock()
        # Once a unit has proven it can be challenged, a 404 is never accepted again.
        self.proof_supported = proof_supported
        self._on_proof_supported = on_proof_supported
        # Set from /capabilities: the unit takes partial settings bodies (merge patch).
        self.settings_patch = False
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    async def learn_fingerprint(self) -> str:
        """Trust on first use for a flow: the certificate the host presents right now. Use it
        as `fingerprint` for the requests that follow."""
        ip = (await self._candidates())[0]
        self.peer_fingerprint = await fetch_fingerprint(ip, self._port)
        return self.peer_fingerprint

    def _wrap(self, err: BaseException) -> CannotConnect:
        out = _conn_error(err)
        if isinstance(out, FingerprintChanged) and self._on_fingerprint_changed:
            self._on_fingerprint_changed(out.got)
        return out

    def _no_redirect(self, resp: aiohttp.ClientResponse | None, status: int) -> None:
        """Never follow a redirect (the bearer must not leave the proven connection). A
        plain-HTTP entry whose unit sends us to HTTPS needs switching: say so."""
        if status not in _REDIRECTS:
            return
        loc = resp.headers.get("Location", "") if resp is not None else ""
        try:
            target = URL(loc)
        except ValueError:
            target = URL()
        if (
            not self._use_ssl
            and target.scheme == "https"
            and (target.host or "").lower() == self._host.lower()
        ):
            if self._on_https_required:
                self._on_https_required()
            raise HttpsRequired("this unit now requires HTTPS")
        raise CannotConnect(f"unexpected redirect (HTTP {status})")

    async def _raise(self, resp: aiohttp.ClientResponse) -> None:
        s = resp.status
        self._no_redirect(resp, s)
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
        session = self._session
        leased: aiohttp.ClientSession | None = None
        if self._token:
            session = leased = await self._lease()
        try:
            async with session.request(
                method,
                self._base + path,
                json=json_body,
                data=data,
                params=params,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                ssl=self._ssl,
                allow_redirects=False,
            ) as resp:
                if resp.status in allow:
                    return None
                await self._raise(resp)
                if raw:
                    return await _read(resp)
                res = await _body(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            if session is self._own:
                self._retire()
            raise self._wrap(err) from err
        finally:
            if leased is not None:
                await self._release(leased)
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

    @property
    def pinned(self) -> str | None:
        return self._pin_ip if self._own else None

    def _retire(self) -> None:
        """Forget the proven address so the next request re-proves. The old session is only
        closed once a new address is pinned, so requests in flight on it can finish."""
        if self._own is not None:
            self._retired.append(self._own)
        self._own = None
        self._pin_ip = None

    async def unpin(self) -> None:
        """Forget the proven address: the next request re-proves the host first."""
        self._retire()

    async def _close_retired(self) -> None:
        """Close the retired sessions with nothing in flight; the others close on release."""
        idle = [s for s in self._retired if not self._busy.get(s)]
        self._retired = [s for s in self._retired if self._busy.get(s)]
        for session in idle:
            await session.close()

    async def _lease(self) -> aiohttp.ClientSession:
        session = await self._authed_session()
        self._busy[session] = self._busy.get(session, 0) + 1
        return session

    async def _release(self, session: aiohttp.ClientSession) -> None:
        left = self._busy.get(session, 1) - 1
        if left > 0:
            self._busy[session] = left
            return
        self._busy.pop(session, None)
        if session in self._retired:
            self._retired.remove(session)
            await session.close()

    async def close(self) -> None:
        self._closed = True
        self._retire()
        await self._close_retired()

    async def _authed_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise CannotConnect("client closed")
        session = self._own or await self.prove()
        assert session is not None
        return session

    async def _candidates(self) -> list[str]:
        """The addresses the configured host resolves to, in the resolver's order."""
        try:
            return [str(ipaddress.ip_address(self._host))]
        except ValueError:
            pass
        resolver = self._resolver or DefaultResolver()
        try:
            found = await resolver.resolve(self._host, self._port, socket.AF_UNSPEC)
        except OSError as err:
            raise CannotConnect(str(err) or type(err).__name__) from err
        finally:
            if self._resolver is None:
                await resolver.close()
        out: list[str] = []
        for f in found:
            if f["host"] not in out:
                out.append(f["host"])
        if not out:
            raise CannotConnect(f"{self._host} did not resolve")
        return out

    async def _challenge_at(
        self, ip: str, token: str, fp: str | None = None
    ) -> bool | None:
        """Challenge the unit at `ip` over an unauthenticated connection to exactly that
        address. True: proven. False: answered wrongly. None: no such endpoint. `fp` holds the
        connection to one certificate (trust on first use)."""
        ssl_arg = aiohttp.Fingerprint(bytes.fromhex(fp)) if fp else self._ssl
        nonce = secrets.token_hex(16)
        url = URL(self._base + "/auth/challenge")
        try:
            async with (
                aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(
                        resolver=PinnedResolver([ip]), force_close=True, ssl=ssl_arg
                    ),
                    trace_configs=[_no_redirects()],
                ) as session,
                session.get(
                    url,
                    params={"nonce": nonce},
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                    ssl=ssl_arg,
                    allow_redirects=False,
                ) as resp,
            ):
                self._no_redirect(resp, resp.status)
                if resp.status == 404:
                    return None
                if resp.status != 200:  # 429, 5xx...: no answer, not a wrong host
                    raise CannotConnect(f"challenge answered HTTP {resp.status}")
                res = await _body(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise self._wrap(err) from err
        proofs = res.get("proofs") if isinstance(res, dict) else None
        if not isinstance(proofs, list) or not all(isinstance(p, str) for p in proofs):
            return False
        return any(
            hmac.compare_digest(challenge_proof(token, nonce, addr), p)
            for addr in peer_addrs((ip, self._port))
            for p in proofs
        )

    async def _probe(self, token: str) -> tuple[str | None, bool | None, str | None]:
        """(address, result, fingerprint) of challenging each candidate in order: the first to
        prove wins; else False if any answered wrongly, None if any lacked the endpoint.
        Raises `CannotConnect` when none answered."""
        wrong = False
        legacy: tuple[str, str | None] | None = None
        err: CannotConnect | None = None
        for ip in await self._candidates():
            try:
                fp = await fetch_fingerprint(ip, self._port) if self._tofu else None
                res = await self._challenge_at(ip, token, fp)
            except CannotConnect as e:
                err = e
                continue
            if res:
                return ip, True, fp
            if res is None:
                legacy = legacy or (ip, fp)
            else:
                wrong = True
        if wrong:
            return None, False, None
        if legacy:
            return legacy[0], None, legacy[1]
        raise err or CannotConnect("no address answered")

    async def holds_token(self, token: str | None = None) -> bool | None:
        """True: a unit at the host proves it holds `token` (default: ours). False: units
        answered and none does. None: no challenge endpoint. Outages raise `CannotConnect`."""
        token = token or self._token
        if not token:
            return False
        _, res, fp = await self._probe(token)
        self.peer_fingerprint = fp or self.peer_fingerprint
        return res

    async def prove(self) -> aiohttp.ClientSession | None:
        """Pin the first address of the host that proves it holds our token; until then no
        request carrying the bearer is made. A unit without the challenge endpoint is
        pinned unproven only if it has never been seen to support it."""
        async with self._prove_lock:
            if self._own is not None or not self._token:
                return self._own
            ip, res, fp = await self._probe(self._token)
            if res is True:
                if not self.proof_supported:
                    self.proof_supported = True
                    if self._on_proof_supported:
                        self._on_proof_supported()
            elif res is None and not self.proof_supported:
                pass  # a legacy unit
            else:
                raise WrongHost(f"{self._host} did not prove it holds the token")
            assert ip is not None
            self._pin_ip = ip
            if self._tofu and fp:
                # Trust on first use: from now on only this certificate is accepted.
                self._tofu = False
                self.peer_fingerprint = fp
                self._ssl = aiohttp.Fingerprint(bytes.fromhex(fp))
                if self._on_fingerprint:
                    self._on_fingerprint(fp)
            session = self._own = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(
                    resolver=PinnedResolver([ip]), ssl=self._ssl
                ),
                trace_configs=[_no_redirects()],
            )
        await self._close_retired()
        return session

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

    async def display_step(
        self, direction: StepDir, target: StepTarget = "auto"
    ) -> StepAck:
        return await self._req(
            "POST",
            "/display/step",
            json_body={"direction": direction, "target": target},
        )

    async def display_pause(
        self, on: bool, minutes: int | None = None
    ) -> DisplayStatus:
        body: dict[str, Any] = {"on": on}
        if on and minutes:
            body["minutes"] = minutes
        return await self._req("POST", "/display/pause", json_body=body)

    async def display_adjust_pause(self, delta_minutes: int) -> DisplayStatus:
        """Move the end of a running timed pause; the unit ignores it otherwise."""
        body: dict[str, Any] = {"on": True, "delta_minutes": delta_minutes}
        return await self._req("POST", "/display/pause", json_body=body)

    async def preview(self) -> bytes:
        return await self._req("GET", "/preview", raw=True)

    @asynccontextmanager
    async def preview_stream(
        self, *, fmt: str = "jpeg", scale: int = 4
    ) -> AsyncIterator[aiohttp.ClientResponse | None]:
        """The live multipart preview, or None when the unit has no free stream slot (503).

        The bearer only goes over the pinned, proven connection. Silence for 15 s ends it
        (the unit re-sends a frame every 5 s).
        """
        session = self._session
        leased: aiohttp.ClientSession | None = None
        if self._token:
            session = leased = await self._lease()
        try:
            try:
                resp = await session.get(
                    self._base + "/preview/stream",
                    params={"format": fmt, "scale": scale},
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(
                        total=None, connect=10, sock_connect=10, sock_read=15
                    ),
                    ssl=self._ssl,
                    allow_redirects=False,
                )
            except (aiohttp.ClientError, TimeoutError) as err:
                if session is self._own:
                    self._retire()
                raise self._wrap(err) from err
            try:
                if resp.status == 503:
                    yield None
                    return
                await self._raise(resp)
                yield resp
            finally:
                resp.release()
        finally:
            if leased is not None:
                await self._release(leased)

    async def reboot(self) -> None:
        await self._req("POST", "/system/reboot")

    async def shutdown(self) -> None:
        await self._req("POST", "/system/shutdown")

    async def install_update(self, target: str = "os") -> None:
        await self._req("POST", "/system/update", json_body={"target": target})

    async def lw_settings(self) -> LwSettings:
        return await self._req("GET", "/lw/settings", expect=dict)

    async def put_lw_settings(self, s: Mapping[str, Any]) -> LwSettings:
        return await self._req("PUT", "/lw/settings", json_body=dict(s), expect=dict)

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
        if not self._token:
            async for event in self._events(self._session):
                yield event
            return
        await self._authed_session()
        # The socket gets a session of its own, pinned to the proven address, so a
        # failing request never tears it down and its end never breaks a request.
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                resolver=PinnedResolver([self._pin_ip or ""]), ssl=self._ssl
            ),
            trace_configs=[_no_redirects()],
        )
        try:
            async for event in self._events(session):
                yield event
        finally:
            await session.close()

    async def _events(self, session: aiohttp.ClientSession) -> AsyncGenerator[Event]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                ws = await session.ws_connect(
                    self._base + "/events",
                    headers=self._headers,
                    heartbeat=None,
                    timeout=aiohttp.ClientWSTimeout(ws_close=REQUEST_TIMEOUT),
                    ssl=self._ssl,
                )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise AuthError from err
            raise CannotConnect(str(err) or type(err).__name__) from err
        except _Redirected as err:
            self._no_redirect(err.resp, err.resp.status)
            raise CannotConnect("unexpected redirect") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise self._wrap(err) from err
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
                    yield cast(Event, event)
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
