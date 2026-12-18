"""The pi-matrix integration."""

import asyncio

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import AuthError, CannotConnect, PiMatrixClient, PiMatrixError
from .const import CONF_INFO_ENTITIES, DEFAULT_PORT, SETUP_TIMEOUT
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator, PiMatrixRuntime
from .entity import main_device_info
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


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    client = PiMatrixClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data[CONF_TOKEN],
    )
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
        raise ConfigEntryNotReady("no state from the Pi") from err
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
    # The Living Window sub-device points at this one, so it must exist first.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **main_device_info(coordinator)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> None:
    client = PiMatrixClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data[CONF_TOKEN],
    )
    created = await async_load_created(hass, entry.entry_id)
    await async_cleanup(client, created)
    await async_remove_store(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
