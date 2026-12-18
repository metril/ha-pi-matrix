"""In-process fake of the Pi HTTP/WebSocket API for tests."""

import asyncio
from typing import Any

from aiohttp import WSMsgType, web

PREFIX = "/api/v1"
TOKEN = "a" * 64
CODE = "123456"


def default_state() -> dict[str, Any]:
    return {
        "panel": {"on": True, "brightness": 50, "brightness_cap": 50},
        "strip": {"on": False, "brightness": 128},
        "stats": {},
        "power": {},
        "power_settings": {},
        "display": {},
        "library_revision": 1,
        "update": {"auto": False},
        "fans": {
            "fans": [
                {"fault": False, "mode": {"mode": "auto"}, "percent": 30, "rpm": 900},
                {"fault": False, "mode": {"mode": "auto"}, "percent": 30, "rpm": 900},
            ]
        },
    }


class FakePi:
    """Fake Pi on 127.0.0.1 with an OS-assigned port."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = default_state()
        self.pages: dict[str, dict] = {}
        self.playlists: dict[str, dict] = {}
        self.api_version: int | None = None  # set to 2 for Living Window
        self.lw_settings: dict[str, Any] = {"enabled": False}
        self.lw_control: list[dict[str, Any]] = []
        self.lw_key = ""
        self.lw_state: dict[str, Any] = {}
        self.lw_est_ftp: int | None = None  # the unit's ride.est_ftp_w
        self.lw_images: dict[str, bytes] = {}
        self.lw_image_rev = 0
        self.lw_catalog: dict[str, Any] = {
            "playlists": [{"id": "lw-auto", "name": "Living Window", "builtin": True}],
            "scenes": [],
            "looks": [
                {"id": "natural", "name": "Natural", "fields": {}},
                {"id": "vivid", "name": "Vivid", "fields": {}},
                {"id": "pixel_art", "name": "Pixel art", "fields": {}},
                {"id": "custom", "name": "Custom", "fields": None},
            ],
            "test_cards": [{"id": "seam", "title": "Panel seam"}],
            "worlds": [
                {"id": "lakeside", "name": "Lakeside", "how": "", "events": []},
                {"id": "harbor", "name": "Harbor", "how": "", "events": []},
            ],
        }
        self.curve = [{"percent": 20, "temp_c": 40.0}, {"percent": 100, "temp_c": 70.0}]
        self.calls: list[tuple[str, str, Any]] = []
        self.token = TOKEN
        self.code = CODE
        self.unit_id = "unit-0001"
        self.revoked = False
        self.push_delay = 0.0
        self.ws_attempts = 0
        self._fail: dict[str, list[tuple[int, Any]]] = {}
        self._ws: list[web.WebSocketResponse] = []
        self._tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self.host = "127.0.0.1"
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", PREFIX + "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, 0)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        for ws in list(self._ws):
            await ws.close()
        if self._runner:
            await self._runner.cleanup()

    def fail_next(self, path: str, status: int, body: Any = None) -> None:
        """Make the next request to `path` (without /api/v1) fail once."""
        self._fail.setdefault(path, []).append((status, body))

    def revoke(self) -> None:
        """Make every later request 401 and close the open sockets."""
        self.revoked = True
        for ws in list(self._ws):
            task = asyncio.get_running_loop().create_task(ws.close(code=4401))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def push(self, event: dict[str, Any]) -> None:
        for ws in list(self._ws):
            await ws.send_json(event)

    async def _late(self, key: str, body: Any) -> None:
        await asyncio.sleep(self.push_delay)
        await self.push({"type": key, "data": body})

    async def drop_ws(self) -> None:
        for ws in list(self._ws):
            await ws.close()

    def _authed(self, request: web.Request) -> bool:
        if self.revoked:
            return False
        return request.headers.get("Authorization") == f"Bearer {self.token}"

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        path = request.path.removeprefix(PREFIX)
        method = request.method
        body: Any = None
        if request.can_read_body and request.content_type == "application/json":
            body = await request.json()
        elif request.can_read_body:
            body = await request.read()
        self.calls.append((method, path, body))
        if path == "/events":
            self.ws_attempts += 1

        if queue := self._fail.get(path):
            status, fbody = queue.pop(0)
            if fbody is None:
                return web.Response(status=status)
            return web.json_response(fbody, status=status)

        if path == "/health":
            return web.json_response(
                {
                    "ok": True,
                    "version": "0.1.0",
                    "unit_id": self.unit_id,
                    "hostname": "pi-matrix-test",
                    "setup_mode": False,
                }
            )
        if path == "/pair/start":
            return web.Response(status=204)
        if path == "/pair" and method == "POST":
            if (body or {}).get("code") != self.code:
                return web.json_response({"error": "wrong code"}, status=403)
            return web.json_response({"token": self.token})

        if not self._authed(request):
            return web.json_response({"error": "unauthorized"}, status=401)

        if path == "/events":
            return await self._events(request)
        if path == "/capabilities":
            caps: dict[str, Any] = {
                "panel": {"width": 64, "height": 64},
                "unit_id": self.unit_id,
                "fans": 2,
                "strip_effects": ["solid", "rainbow", "breathe"],
            }
            if self.api_version is not None:
                caps["api_version"] = self.api_version
            return web.json_response(caps)
        if path.startswith("/lw/"):
            return self._lw(path, method, body)
        if path == "/state":
            return web.json_response(self.state)
        if path in ("/panel", "/strip"):
            key = path[1:]
            if (
                "id" in (body or {}).get("content", {})
                and body["content"]["id"] == "bad"
            ):
                return web.json_response(
                    {"field": "content.id", "message": "unknown page"}, status=422
                )
            body = {**self.state.get(key, {}), **(body or {})}
            self.state[key] = body
            if self.push_delay:
                task = asyncio.get_running_loop().create_task(self._late(key, body))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                await self.push({"type": key, "data": body})
            return web.json_response(body)
        if path.startswith("/fans/"):
            if method == "GET":
                return web.json_response(
                    {"mode": {"mode": "auto"}, "curve": self.curve}
                )
            return web.json_response(body or {"mode": "auto"})
        if path == "/pages":
            return web.json_response(list(self.pages.values()))
        if path.startswith("/pages/"):
            return self._page(path, method, body)
        if path == "/playlists":
            return web.json_response(list(self.playlists.values()))
        if path.startswith("/playlists/"):
            pid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                if self.playlists.pop(pid, None) is None:
                    return web.json_response({"error": "not found"}, status=404)
                return web.Response(status=204)
            self.playlists[pid] = body
            return web.json_response(body)
        if path == "/media" and method == "POST":
            return web.json_response(
                {"id": "m1", "name": request.query.get("name", ""), "size": len(body)},
                status=201,
            )
        if path == "/notifications" and method == "POST":
            return web.json_response({"id": 1}, status=202)
        if path == "/preview":
            return web.Response(body=b"\x89PNG", content_type="image/png")
        if path in ("/system/reboot", "/system/shutdown"):
            return web.Response(status=202)
        if path == "/power" and method == "PUT":
            self.state["power_settings"] = body
            await self.push({"type": "power_settings", "data": body})
            return web.json_response(body)
        if path == "/system/update":
            if method == "POST":
                return web.Response(status=202)
            self.state["update"] = {**self.state["update"], "auto": body["auto"]}
            await self.push({"type": "update", "data": self.state["update"]})
            return web.json_response({"auto": body["auto"]})
        return web.json_response({"error": "not found"}, status=404)

    def _lw(self, path: str, method: str, body: Any) -> web.StreamResponse:
        if path == "/lw/settings":
            if method == "PUT":
                rot = body.get("rotation") or {}
                mode = rot.get("mode", "fixed")
                lists = {"pool": rot.get("pool")}
                lists.update(
                    {f"seasons.{k}": v for k, v in (rot.get("seasons") or {}).items()}
                )
                for f, v in lists.items():
                    need = (
                        mode == "season"
                        if f.startswith("seasons.")
                        else mode in ("daily_shuffle", "random_loop")
                    )
                    if v is not None and (len(v) > 20 or (need and not v)):
                        return web.json_response(
                            {"field": f"rotation.{f}", "message": "invalid list"},
                            status=422,
                        )
                # Like the unit: the Mosaic key is write-only (a blank one keeps the stored key).
                m = dict(body.get("mosaic") or {})
                m.pop("has_api_key", None)
                if m.get("api_key"):
                    self.lw_key = m["api_key"]
                if m.pop("clear_api_key", False):
                    self.lw_key = ""
                m.pop("api_key", None)
                if self.lw_key:
                    m["has_api_key"] = True
                if "mosaic" in body or self.lw_key:
                    body = {**body, "mosaic": m}
                self.lw_settings = body
            return web.json_response(self.lw_settings)
        if path == "/lw/gallery/reset" and method == "POST":
            self.lw_settings = {
                k: v for k, v in self.lw_settings.items() if k != "gallery"
            }
            return web.json_response(self.lw_settings)
        if path.startswith("/lw/images/") and method == "PUT":
            slot = path.rsplit("/", 1)[1]
            if not self.lw_settings.get("enabled"):
                return web.json_response({"error": "lw_disabled"}, status=409)
            self.lw_images[slot] = body
            self.lw_image_rev += 1
            return web.json_response(
                {"slot": slot, "rev": self.lw_image_rev}, status=202
            )
        if path == "/lw/control" and method == "POST":
            if not self.lw_settings.get("enabled"):
                return web.json_response({"error": "disabled"}, status=409)
            self.lw_control.append(body)
            return web.json_response({"seq": len(self.lw_control)})
        if path == "/lw/catalog":
            return web.json_response(self.lw_catalog)
        if path == "/lw/state" and method == "GET":
            return web.json_response(
                {"ride": {"est_ftp_w": self.lw_est_ftp}}
                if self.lw_est_ftp is not None
                else {}
            )
        if path == "/lw/state" and method in ("PUT", "PATCH"):
            if method == "PUT":
                self.lw_state = {k: v for k, v in body.items() if v is not None}
            else:
                for k, v in body.items():
                    if v is None:
                        self.lw_state.pop(k, None)
                    else:
                        self.lw_state[k] = v
            return web.json_response({"rev": len(self.calls)})
        return web.json_response({"error": "not found"}, status=404)

    def _page(self, path: str, method: str, body: Any) -> web.StreamResponse:
        parts = path.split("/")
        pid = parts[2]
        if len(parts) == 4 and parts[3] == "data":
            page = self.pages.get(pid)
            if page is None:
                return web.json_response({"error": "no page"}, status=404)
            page.update({k: v for k, v in body.items() if v is not None})
            return web.json_response(page)
        if method == "DELETE":
            if self.pages.pop(pid, None) is None:
                return web.json_response({"error": "not found"}, status=404)
            return web.Response(status=204)
        self.pages[pid] = body
        return web.json_response(body)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)
        self._ws.append(ws)
        await ws.send_json({"type": "full", "data": self.state})
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            if ws in self._ws:
                self._ws.remove(ws)
        return ws


__all__ = ["CODE", "TOKEN", "FakePi"]
