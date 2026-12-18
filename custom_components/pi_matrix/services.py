"""Actions: send_notification, show_image, show_page, set_page_data."""

import asyncio
import ipaddress
import math
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PiMatrixError, RateLimited
from .api_models import PageData
from .const import DOMAIN
from .coordinator import PiMatrixConfigEntry
from .entity import to_ha_error
from .errors import ha_error, invalid

MAX_IMAGE = 4 * 1024 * 1024
FETCH_TIMEOUT = 10
MAX_REDIRECTS = 5
ENTRY = {vol.Required("config_entry_id"): cv.string}
# A page id is spliced into a URL path, so only the unit's own id charset is accepted.
PAGE_ID = vol.All(cv.string, vol.Match(r"^[a-z0-9_-]{1,32}$"))
DURATION = vol.All(vol.Coerce(int), vol.Range(min=1, max=3600))
RGB = vol.All(vol.ExactSequence([vol.Range(0, 255)] * 3), vol.Coerce(list))

NOTIFY_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Optional("text"): vol.All(cv.string, vol.Length(max=200)),
        vol.Optional("color"): RGB,
        vol.Optional("icon"): cv.string,
        vol.Optional("image_url"): cv.string,
        vol.Optional("duration_s", default=10): DURATION,
        vol.Optional("urgent", default=False): cv.boolean,
    }
)
IMAGE_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Required("url"): cv.string,
        vol.Optional("duration_s", default=10): DURATION,
        vol.Optional("urgent", default=False): cv.boolean,
    }
)
PAGE_SCHEMA = vol.Schema({**ENTRY, vol.Required("page"): PAGE_ID})


def _finite(v: Any) -> float:
    if isinstance(v, bool):
        raise vol.Invalid("must be a number")
    try:
        out = float(v)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("must be a number") from err
    if not math.isfinite(out):
        raise vol.Invalid("must be a finite number")
    return out


DATA_KEYS = ("text", "value", "percent", "points")
DATA_SCHEMA = vol.All(
    vol.Schema(
        {
            **ENTRY,
            vol.Required("page"): PAGE_ID,
            vol.Optional("text"): cv.string,
            vol.Optional("value"): cv.string,
            vol.Optional("percent"): vol.All(_finite, vol.Range(min=0, max=100)),
            vol.Optional("points"): vol.All([_finite], vol.Length(max=128)),
        }
    ),
    cv.has_at_least_one_key(*DATA_KEYS),
)


def _entry(hass: HomeAssistant, call: ServiceCall) -> PiMatrixConfigEntry:
    entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
    if entry is None or entry.domain != DOMAIN:
        raise invalid("unknown_entry")
    if entry.state is not ConfigEntryState.LOADED:
        raise invalid("entry_not_loaded")
    return entry


def _check_url(url: str) -> None:
    if urlsplit(url).scheme not in ("http", "https"):
        raise invalid("image_scheme")


def _internal_host(url: str) -> bool:
    """A redirect target that is a loopback, link-local or unspecified address."""
    try:
        ip = ipaddress.ip_address((urlsplit(url).hostname or "").strip("[]"))
    except ValueError:
        return (urlsplit(url).hostname or "").lower() == "localhost"
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


async def fetch_image(hass: HomeAssistant, url: str) -> bytes:
    """Fetch an image over http(s): bounded size and time, safe redirects, image content only."""
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            for hop in range(MAX_REDIRECTS + 1):
                _check_url(url)
                if hop and _internal_host(url):
                    raise invalid("bad_redirect")
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise invalid("bad_redirect")
                        url = urljoin(url, loc)
                        continue
                    if resp.status != 200:
                        raise ha_error(
                            "image_download_failed", error=f"HTTP {resp.status}"
                        )
                    if not resp.content_type.startswith("image/"):
                        raise invalid("image_not_image")
                    if (resp.content_length or 0) > MAX_IMAGE:
                        raise invalid("image_too_large")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        buf += chunk
                        if len(buf) > MAX_IMAGE:
                            raise invalid("image_too_large")
                    return bytes(buf)
            raise invalid("too_many_redirects")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ha_error("image_download_failed", error=err) from err


async def _notify(
    hass: HomeAssistant, entry: PiMatrixConfigEntry, data: dict[str, Any]
) -> None:
    client = entry.runtime_data.client
    body: dict[str, Any] = {
        "duration_s": data["duration_s"],
        "urgent": data["urgent"],
    }
    if (text := data.get("text")) is not None:
        body["text"] = text
    if (color := data.get("color")) is not None:
        body["color"] = dict(zip("rgb", color, strict=True))
    if (icon := data.get("icon")) is not None:
        body["icon"] = icon
    if url := data.get("image_url"):
        _check_url(url)
    if not body.get("text") and not url:
        raise invalid("text_or_image_required")
    try:
        if url:
            image = await fetch_image(hass, url)
            media = await client.upload_media(image, "notification", True)
            body["image"] = media["id"]
        await client.notify(body)
    except RateLimited as err:
        raise ha_error("notification_queue_full") from err
    except PiMatrixError as err:
        raise to_ha_error(err, entry.runtime_data.coordinator) from err


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def send_notification(call: ServiceCall) -> None:
        await _notify(hass, _entry(hass, call), dict(call.data))

    async def show_image(call: ServiceCall) -> None:
        data = dict(call.data)
        data["image_url"] = data.pop("url")
        await _notify(hass, _entry(hass, call), data)

    async def show_page(call: ServiceCall) -> None:
        entry = _entry(hass, call)
        try:
            await entry.runtime_data.client.patch_settings(
                "panel", {"content": {"type": "page", "id": call.data["page"]}}
            )
        except PiMatrixError as err:
            raise to_ha_error(err, entry.runtime_data.coordinator) from err

    async def set_page_data(call: ServiceCall) -> None:
        entry = _entry(hass, call)
        body = cast(PageData, {k: call.data[k] for k in DATA_KEYS if k in call.data})
        try:
            await entry.runtime_data.client.patch_page_data(call.data["page"], body)
        except PiMatrixError as err:
            raise to_ha_error(err, entry.runtime_data.coordinator) from err

    hass.services.async_register(
        DOMAIN, "send_notification", send_notification, NOTIFY_SCHEMA
    )
    hass.services.async_register(DOMAIN, "show_image", show_image, IMAGE_SCHEMA)
    hass.services.async_register(DOMAIN, "show_page", show_page, PAGE_SCHEMA)
    hass.services.async_register(DOMAIN, "set_page_data", set_page_data, DATA_SCHEMA)
