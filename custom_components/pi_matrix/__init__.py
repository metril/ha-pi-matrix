"""The pi-matrix integration."""

import asyncio

from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    CONF_SSL,
    CONF_TOKEN,
    CONF_VERIFY_SSL,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import (
    DATA_RESOLVER,
    async_get_clientsession,
)
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.ssl import client_context

from .api import (
    AuthError,
    CannotConnect,
    PiMatrixClient,
    PiMatrixError,
    WrongHost,
)
from .connection import conn_of
from .const import (
    CONF_FINGERPRINT,
    CONF_INFO_ENTITIES,
    DOMAIN,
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
from .living_window import LivingWindow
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


_REPINNING = f"{DOMAIN}_repinning"


def _issue_id(entry: PiMatrixConfigEntry) -> str:
    return f"fingerprint_changed_{entry.entry_id}"


async def _fingerprint_changed(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> None:
    """The unit presents another certificate than the one trusted on first use. If it now
    verifies against the system CAs for the configured host name (a CertForge certificate
    replaced the self-signed one), switch the entry to verification. Otherwise ask the user."""
    busy: set[str] = hass.data.setdefault(_REPINNING, set())
    if entry.entry_id in busy:
        return
    busy.add(entry.entry_id)
    try:
        conn = conn_of(entry.data)
        probe = PiMatrixClient(
            async_get_clientsession(hass),
            conn.host,
            conn.port,
            entry.data[CONF_TOKEN],
            resolver=hass.data.get(DATA_RESOLVER),
            verify_ssl=True,
            ssl_context=client_context(),
        )
        try:
            trusted = await probe.holds_token() is True
        except PiMatrixError:
            trusted = False
        finally:
            await probe.close()
        issue = _issue_id(entry)
        if trusted:
            data = {k: v for k, v in entry.data.items() if k != CONF_FINGERPRINT}
            hass.config_entries.async_update_entry(
                entry, data={**data, CONF_VERIFY_SSL: True}
            )
            ir.async_delete_issue(hass, DOMAIN, issue)
            hass.config_entries.async_schedule_reload(entry.entry_id)
        else:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="fingerprint_changed",
                translation_placeholders={"name": entry.title, "host": conn.host},
            )
    finally:
        busy.discard(entry.entry_id)


def _client(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> PiMatrixClient:
    session = async_get_clientsession(hass)
    conn = conn_of(entry.data)

    @callback
    def changed(got: str) -> None:
        # Not tied to the entry: a failed setup cancels the entry's own tasks.
        hass.async_create_background_task(
            _fingerprint_changed(hass, entry), "pi_matrix fingerprint"
        )

    return PiMatrixClient(
        session,
        conn.host,
        conn.port,
        entry.data[CONF_TOKEN],
        verify_ssl=conn.verify,
        ssl_context=client_context() if conn.verify else None,
        resolver=hass.data.get(DATA_RESOLVER),  # the one the shared session uses (mDNS)
        fingerprint=conn.fingerprint,
        on_fingerprint_changed=changed,
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    data = entry.data
    if (
        data.get(CONF_SSL) is False
        or data.get(CONF_PORT) == 80
        or (not data.get(CONF_VERIFY_SSL, True) and not data.get(CONF_FINGERPRINT))
    ):
        # Made before HTTPS (plain HTTP) or without a pinned certificate: re-pair.
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="entry_outdated"
        )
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
        await client.health()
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
    # Connected and (if pinned or verified) the certificate is the right one.
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))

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
    lw = LivingWindow(hass, coordinator, dict(entry.options))
    entry.runtime_data = PiMatrixRuntime(coordinator, client, lw)
    entry.async_on_unload(coordinator.async_stop)
    info_pages = InfoPages(hass, coordinator, entry.options.get(CONF_INFO_ENTITIES, []))
    entry.runtime_data.info_pages = info_pages
    info_pages.async_start()
    entry.async_on_unload(info_pages.async_stop)
    lw.async_start()
    entry.async_on_unload(lw.async_stop)
    # The Living Window sub-device points at this one, so it must exist first.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_device_kwargs(main_device_info(coordinator))
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> None:
    created = await async_load_created(hass, entry.entry_id)
    try:
        client = _client(hass, entry)
    except PiMatrixError:
        client = None
    if client is not None:
        try:
            await async_cleanup(client, created)
            await client.revoke_token()  # best effort: the token dies with the entry
        finally:
            await client.close()
    for issue in (_issue_id(entry), f"storage_full_{entry.entry_id}"):
        ir.async_delete_issue(hass, DOMAIN, issue)
    await async_remove_store(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
