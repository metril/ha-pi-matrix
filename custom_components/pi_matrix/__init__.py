"""The pi-matrix integration."""

import asyncio

from homeassistant.const import CONF_HOST, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import (
    DATA_RESOLVER,
    async_get_clientsession,
)
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.ssl import client_context

from .api import AuthError, CannotConnect, PiMatrixClient, PiMatrixError, WrongHost
from .connection import conn_of
from .const import (
    CONF_INFO_ENTITIES,
    CONF_PROOF_SUPPORTED,
    DOMAIN,
    REMOVED_ENTITY_KEYS,
    SETUP_TIMEOUT,
)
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
    Platform.CAMERA,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _client(
    hass: HomeAssistant, entry: PiMatrixConfigEntry, remember_proof: bool = True
) -> PiMatrixClient:
    session = async_get_clientsession(hass)

    @callback
    def remember() -> None:
        # Never accept a unit without the challenge endpoint again, across restarts.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PROOF_SUPPORTED: True}
        )

    conn = conn_of(entry.data, entry.options)
    return PiMatrixClient(
        session,
        conn.host,
        conn.port,
        entry.data[CONF_TOKEN],
        use_ssl=conn.ssl,
        verify_ssl=conn.verify,
        ssl_context=client_context() if conn.ssl and conn.verify else None,
        resolver=hass.data.get(DATA_RESOLVER),  # the one the shared session uses (mDNS)
        proof_supported=bool(entry.data.get(CONF_PROOF_SUPPORTED)),
        on_proof_supported=remember if remember_proof else None,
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
        await client.prove()  # no bearer leaves HA before the host has proven itself
        caps = await client.capabilities()
    except (AuthError, WrongHost) as err:
        # The host answered but cannot prove it holds the token: revoked token or another
        # unit. Re-pairing sends no bearer, so asking the user is safe either way.
        await client.close()
        raise ConfigEntryAuthFailed from err
    except (CannotConnect, PiMatrixError) as err:
        await client.close()
        raise ConfigEntryNotReady(str(err)) from err
    entry.async_on_unload(client.close)

    coordinator = PiMatrixCoordinator(hass, entry, client, caps)
    coordinator.async_start()
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            await coordinator.got_first_full.wait()
    except TimeoutError as err:
        await coordinator.async_stop()
        await client.close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="no_state"
        ) from err
    if coordinator.auth_failed:
        await client.close()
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
    _remove_retired_entities(hass, entry, coordinator.unit_id)
    # The Living Window sub-device points at this one, so it must exist first.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_device_kwargs(main_device_info(coordinator))
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


@callback
def _remove_retired_entities(
    hass: HomeAssistant, entry: PiMatrixConfigEntry, unit_id: str
) -> None:
    """Drop this entry's registry entries for entities that no longer exist."""
    registry = er.async_get(hass)
    for platform, keys in REMOVED_ENTITY_KEYS.items():
        for key in keys:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, f"{unit_id}_{key}"
            )
            if entity_id is None:
                continue
            reg = registry.async_get(entity_id)
            if reg is not None and reg.config_entry_id == entry.entry_id:
                registry.async_remove(entity_id)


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
        client = _client(hass, entry, remember_proof=False)  # the entry is going away
    except PiMatrixError:
        client = None
    if client is not None:
        try:
            await async_cleanup(client, created)
            await client.revoke_token()  # best effort: the token dies with the entry
        finally:
            await client.close()
    await async_remove_store(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
