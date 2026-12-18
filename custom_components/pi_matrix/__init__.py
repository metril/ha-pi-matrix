"""The pi-matrix integration."""

import asyncio

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import AuthError, CannotConnect, PiMatrixClient, PiMatrixError
from .const import CONF_INFO_ENTITIES, DEFAULT_PORT, DOMAIN, SETUP_TIMEOUT
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator, PiMatrixRuntime
from .entity import _device_kwargs, main_device_info
from .info_pages import (
    InfoPages,
    async_cleanup,
    async_load_created,
    async_remove_store,
)
from .living_window import LivingWindow, supported
from .services import async_setup_services

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.FAN,
    Platform.IMAGE,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _client(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> PiMatrixClient:
    return PiMatrixClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data[CONF_TOKEN],
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    try:
        client = _client(hass, entry)
    except PiMatrixError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_host",
            translation_placeholders={"host": str(entry.data[CONF_HOST])},
        ) from err
    try:
        caps = await client.capabilities()
    except AuthError as err:
        raise ConfigEntryAuthFailed from err
    except (CannotConnect, PiMatrixError) as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = PiMatrixCoordinator(hass, entry, client, caps)
    coordinator.async_start()
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            await coordinator.got_first_full.wait()
    except TimeoutError as err:
        await coordinator.async_stop()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="no_state"
        ) from err
    if coordinator.auth_failed:
        raise ConfigEntryAuthFailed
    coordinator.setup_done = True
    entry.runtime_data = PiMatrixRuntime(coordinator, client)
    entry.async_on_unload(coordinator.async_stop)
    info_pages = InfoPages(hass, coordinator, entry.options.get(CONF_INFO_ENTITIES, []))
    entry.runtime_data.info_pages = info_pages
    info_pages.async_start()
    entry.async_on_unload(info_pages.async_stop)
    if supported(coordinator):
        lw = LivingWindow(hass, coordinator, dict(entry.options))
        entry.runtime_data.living_window = lw
        lw.async_start()
        entry.async_on_unload(lw.async_stop)
    _check_lw_api(hass, entry, coordinator)
    # The Living Window sub-device points at this one, so it must exist first.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_device_kwargs(main_device_info(coordinator))
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _check_lw_api(
    hass: HomeAssistant, entry: PiMatrixConfigEntry, coordinator: PiMatrixCoordinator
) -> None:
    """Raise a repair when Living Window is configured but the unit's API is too old."""
    issue_id = f"lw_api_old_{entry.entry_id}"
    configured = any(str(k).startswith("lw_") for k in entry.options)
    if configured and not supported(coordinator):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="lw_api_old",
            translation_placeholders={"name": entry.title},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    entry.async_on_unload(lambda: ir.async_delete_issue(hass, DOMAIN, issue_id))


async def async_remove_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> None:
    created = await async_load_created(hass, entry.entry_id)
    try:
        client = _client(hass, entry)
    except PiMatrixError:
        client = None
    if client is not None:
        await async_cleanup(client, created)
        await client.revoke_token()  # best effort: the token dies with the entry
    await async_remove_store(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
