"""In-process fake of the Pi HTTP/WebSocket API for tests."""

import asyncio
import itertools
import ssl
import time
from collections.abc import Mapping
from typing import Any

from aiohttp import WSMsgType, web

from custom_components.pi_matrix.api import challenge_proof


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
        self.version = "0.1.70"  # the unit's app version, as /health reports it
        # False: a unit without `GET /auth/challenge` (404).
        self.challenge = True
        self.auth_headers: list[str | None] = []  # the Authorization of every request
        # The token the unit proves it holds when challenged (None: it holds `token`).
        self.proof_token: str | None = None
        # The address the unit believes it was reached on (None: its real one).
        self.proof_addr: str | None = None
        self.fan_settings: dict[int, dict[str, Any]] = {}
        self.lw_settings: dict[str, Any] = {"enabled": False}
        self.lw_control: list[dict[str, Any]] = []
        self.steps: list[Any] = []
        self.pauses: list[Any] = []
        self.can_step = True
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
        self.check_status: dict[str, Any] = {}
        self.token = TOKEN
        self.code = CODE
        self.unit_id = "unit-0001"
        self.revoked = False
        self.push_delay = 0.0
        self.ws_attempts = 0
        self.stream_closed = asyncio.Event()
        self._fail: dict[str, list[tuple[int, Any]]] = {}
        self._gates: dict[str, asyncio.Event] = {}
        self._ws: list[web.WebSocketResponse] = []
        self._tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self.host = "127.0.0.1"
        self.port = 0
        # Serve HTTPS with this context (None: plain HTTP).
        self.ssl_context: ssl.SSLContext | None = None
        # A unit that sends plain HTTP to HTTPS (OS 0.7.0 and later) answers every request so.
        self.redirect_https = False
        self.redirect_host: str | None = None  # redirect to another host name instead

    @property
    def url(self) -> str:
        scheme = "https" if self.ssl_context else "http"
        return f"{scheme}://{self.host}:{self.port}"

    async def start(self, port: int = 0) -> None:
        app = web.Application()
        app.router.add_route("*", PREFIX + "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, port, ssl_context=self.ssl_context)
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

    def hold(self, path: str) -> asyncio.Event:
        """Park every request to `path` (once it is recorded in `calls`) until the event is set."""
        gate = self._gates[path] = asyncio.Event()
        return gate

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

    async def set_est_ftp(self, value: int | None) -> None:
        """Change the unit's estimated FTP and announce it like the unit does."""
        self.lw_est_ftp = value
        await self.push({"type": "lw_ride", "data": {"est_ftp_w": value}})

    def _write(self, old: dict[str, Any], body: Any) -> dict[str, Any]:
        """A settings PUT is a merge patch."""
        return merge_patch(old, body or {})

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
        self.auth_headers.append(request.headers.get("Authorization"))
        if self.redirect_https:
            host = self.redirect_host or request.host.rpartition(":")[0] or request.host
            return web.Response(
                status=307, headers={"Location": f"https://{host}{request.path_qs}"}
            )
        if path == "/events":
            self.ws_attempts += 1
        if path == "/auth/challenge" and not self.challenge:
            return web.json_response({"error": "not found"}, status=404)
        if gate := self._gates.get(path):
            await gate.wait()

        if queue := self._fail.get(path):
            status, fbody = queue.pop(0)
            if fbody is None:
                return web.Response(status=status)
            return web.json_response(fbody, status=status)

        if path == "/health":
            return web.json_response(
                {
                    "ok": True,
                    "version": self.version,
                    "unit_id": self.unit_id,
                    "hostname": "pi-matrix-test",
                    "setup_mode": False,
                }
            )
        if path == "/auth/challenge" and self.challenge:
            nonce = request.query.get("nonce", "")
            return web.json_response(
                {
                    "unit_id": self.unit_id,
                    "proofs": [
                        challenge_proof(
                            self.proof_token or self.token,
                            nonce,
                            self.proof_addr or f"{self.host}:{self.port}",
                        )
                    ],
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
            caps["settings_patch"] = True
            return web.json_response(caps)
        if path.startswith("/lw/"):
            return self._lw(path, method, body)
        if path == "/auth/token" and method == "DELETE":
            self.revoked = True
            return web.Response(status=204)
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
            body = self._write(self.state.get(key, {}), body)
            self.state[key] = body
            if self.push_delay:
                task = asyncio.get_running_loop().create_task(self._late(key, body))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                await self.push({"type": key, "data": body})
            return web.json_response(body)
        if path.startswith("/fans/"):
            n = int(path.rsplit("/", 1)[1])
            cur = self.fan_settings.setdefault(
                n, {"mode": {"mode": "auto"}, "curve": self.curve}
            )
            if method == "PUT":
                cur = self.fan_settings[n] = self._write(cur, body)
            return web.json_response(cur)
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
        if path == "/display/step" and method == "POST":
            self.steps.append(body)
            if not self.can_step:
                return web.json_response({"error": "nothing to step"}, status=409)
            return web.json_response({"target": "page", "page": "a"})
        if path == "/display/pause" and method == "POST":
            self.pauses.append(body)
            now = int(time.time())
            d = self.state["display"]
            end = d.get("paused_until")
            if not body["on"]:
                d = {"paused": False}
            elif "delta_minutes" in body:
                if d.get("paused") and end:
                    left = end - now + body["delta_minutes"] * 60
                    d = {**d, "paused_until": now + min(max(left, 60), 86400)}
            else:
                d = {"paused": True}
                if body.get("minutes"):
                    d["paused_until"] = now + body["minutes"] * 60
            d = {"source": "content", "queued": 0, **d}
            if d != self.state["display"]:
                self.state["display"] = d
                await self.push({"type": "display", "data": d})
            return web.json_response(d)
        if path == "/notifications" and method == "POST":
            return web.json_response({"id": 1}, status=202)
        if path == "/preview":
            return web.Response(body=b"\x89PNG", content_type="image/png")
        if path == "/preview/stream":
            return await self._preview_stream(request)
        if path in ("/system/reboot", "/system/shutdown"):
            return web.Response(status=202)
        if path == "/power" and method == "PUT":
            body = self.state["power_settings"] = self._write(
                self.state["power_settings"], body
            )
            await self.push({"type": "power_settings", "data": body})
            return web.json_response(body)
        if path == "/system/update/check":
            self.state["update"] = {
                **self.state["update"],
                **self.check_status,
                "last_check_ok": True,
            }
            return web.json_response(self.state["update"])
        if path == "/system/update":
            if method == "POST":
                return web.Response(status=202)
            self.state["update"] = {**self.state["update"], "auto": body["auto"]}
            await self.push({"type": "update", "data": self.state["update"]})
            return web.json_response({"auto": body["auto"]})
        return web.json_response({"error": "not found"}, status=404)

    async def _preview_stream(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"}
        )
        await resp.prepare(request)
        try:
            # Two parts at once, then a keepalive part like the unit's heartbeat.
            for n in itertools.chain((b"one", b"two"), itertools.repeat(b"beat")):
                await resp.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n"
                    % (len(n), n)
                )
                if n == b"two" or n == b"beat":
                    await asyncio.sleep(0.05)
        finally:
            self.stream_closed.set()
        return resp

    def _lw(self, path: str, method: str, body: Any) -> web.StreamResponse:
        if path == "/lw/settings":
            if method in ("PUT", "PATCH"):
                body = merge_patch(self.lw_settings, body)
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
                self._spawn(
                    self.push({"type": "lw_settings", "data": self.lw_settings})
                )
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

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)
        self._ws.append(ws)
        full = dict(self.state)
        if self.api_version is not None:
            full["lw_settings"] = self.lw_settings
        await ws.send_json({"type": "full", "data": full})
        try:
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            if ws in self._ws:
                self._ws.remove(ws)
        return ws


__all__ = ["CODE", "TOKEN", "FakePi"]
