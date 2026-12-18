"""REST and WebSocket client for the pi-matrix API."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from .api_models import (
    Capabilities,
    Event,
    FanSettings,
    FullState,
    Health,
    LwCatalog,
    LwControlAck,
    LwImageAck,
    LwRev,
    LwSettings,
    LwSnapshot,
    LwStateView,
    MediaInfo,
    Notification,
    Page,
    PageData,
    PanelSettings,
    Playlist,
    PowerSettings,
    StripSettings,
    UpdateStatus,
)
from .const import API_BASE, DEFAULT_PORT, REQUEST_TIMEOUT, WS_IDLE_TIMEOUT

AUTH_CLOSE = {1008, 4401}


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


async def _body(resp: aiohttp.ClientResponse) -> Any:
    try:
        return await resp.json(content_type=None)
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
        self._base = f"http://{host}:{port}{API_BASE}"
        self._token = token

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
    ) -> Any:
        try:
            async with self._session.request(
                method,
                self._base + path,
                json=json_body,
                data=data,
                params=params,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                if resp.status in allow:
                    return None
                await self._raise(resp)
                if raw:
                    return await resp.read()
                return await _body(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err)) from err

    async def health(self) -> Health:
        return await self._req("GET", "/health")

    async def pair_start(self) -> None:
        await self._req("POST", "/pair/start", allow=(409,))

    async def pair(self, code: str, name: str) -> str:
        res = await self._req("POST", "/pair", json_body={"code": code, "name": name})
        if not isinstance(res, dict) or not isinstance(res.get("token"), str):
            raise PiMatrixError("unexpected pairing response")
        self._token = res["token"]
        return res["token"]

    async def capabilities(self) -> Capabilities:
        return await self._req("GET", "/capabilities")

    async def state(self) -> FullState:
        return await self._req("GET", "/state")

    async def put_panel(self, p: PanelSettings) -> PanelSettings:
        return await self._req("PUT", "/panel", json_body=p)

    async def put_strip(self, s: StripSettings) -> StripSettings:
        return await self._req("PUT", "/strip", json_body=s)

    async def put_power(self, p: PowerSettings) -> PowerSettings:
        return await self._req("PUT", "/power", json_body=p)

    async def get_fan(self, n: int) -> FanSettings:
        return await self._req("GET", f"/fans/{n}")

    async def put_fan(self, n: int, f: FanSettings) -> FanSettings:
        return await self._req("PUT", f"/fans/{n}", json_body=f)

    async def pages(self) -> list[Page]:
        return await self._req("GET", "/pages")

    async def put_page(self, p: Page) -> Page:
        return await self._req("PUT", f"/pages/{p['id']}", json_body=p)

    async def patch_page_data(self, id: str, d: PageData) -> Page:
        return await self._req("PATCH", f"/pages/{id}/data", json_body=d)

    async def delete_page(self, id: str) -> None:
        await self._req("DELETE", f"/pages/{id}", allow=(404,))

    async def playlists(self) -> list[Playlist]:
        return await self._req("GET", "/playlists")

    async def put_playlist(self, p: Playlist) -> Playlist:
        return await self._req("PUT", f"/playlists/{p['id']}", json_body=p)

    async def delete_playlist(self, id: str) -> None:
        await self._req("DELETE", f"/playlists/{id}", allow=(404,))

    async def upload_media(self, data: bytes, name: str, temporary: bool) -> MediaInfo:
        return await self._req(
            "POST",
            "/media",
            data=data,
            params={"name": name, "temporary": "true" if temporary else "false"},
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
        return await self._req("GET", "/lw/settings")

    async def put_lw_settings(self, s: LwSettings) -> LwSettings:
        return await self._req("PUT", "/lw/settings", json_body=s)

    async def reset_lw_gallery(self) -> LwSettings:
        return await self._req("POST", "/lw/gallery/reset")

    async def lw_control(self, body: dict[str, Any]) -> LwControlAck:
        return await self._req("POST", "/lw/control", json_body=body)

    async def lw_catalog(self) -> LwCatalog:
        return await self._req("GET", "/lw/catalog")

    async def lw_state(self) -> LwStateView:
        return await self._req("GET", "/lw/state")

    async def put_lw_state(self, s: LwSnapshot) -> LwRev:
        return await self._req("PUT", "/lw/state", json_body=s)

    async def patch_lw_state(self, s: LwSnapshot) -> LwRev:
        return await self._req("PATCH", "/lw/state", json_body=s)

    async def put_lw_image(self, slot: str, data: bytes) -> LwImageAck:
        return await self._req("PUT", f"/lw/images/{slot}", data=data)

    async def events(self) -> AsyncIterator[Event]:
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
            raise CannotConnect(str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err)) from err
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
            raise CannotConnect(str(err)) from err
        finally:
            await ws.close()
