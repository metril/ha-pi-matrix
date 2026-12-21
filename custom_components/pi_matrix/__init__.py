"""The pi-matrix integration."""

import asyncio

from homeassistant.const import CONF_HOST, CONF_TOKEN, CONF_VERIFY_SSL, Platform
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
    CONF_FINGERPRINT,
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


_REPINNING = f"{DOMAIN}_repinning"


def _issue_ids(entry: PiMatrixConfigEntry) -> tuple[str, str]:
    return f"https_required_{entry.entry_id}", f"fingerprint_changed_{entry.entry_id}"


async def _fingerprint_changed(hass: HomeAssistant, entry: PiMatrixConfigEntry) -> None:
    """The unit presents another certificate than the one trusted on first use. If it now
    verifies against the system CAs for the configured host name (a CertForge certificate
    replaced the self-signed one), switch the entry to verification. Otherwise ask the user."""
    busy: set[str] = hass.data.setdefault(_REPINNING, set())
    if entry.entry_id in busy:
        return
    busy.add(entry.entry_id)
    try:
        conn = conn_of(entry.data, entry.options)
        probe = PiMatrixClient(
            async_get_clientsession(hass),
            conn.host,
            conn.port,
            entry.data[CONF_TOKEN],
            resolver=hass.data.get(DATA_RESOLVER),
            use_ssl=True,
            verify_ssl=True,
            ssl_context=client_context(),
        )
        try:
            trusted = await probe.holds_token() is True
        except PiMatrixError:
            trusted = False
        finally:
            await probe.close()
        _, issue = _issue_ids(entry)
        if trusted:
            data = {k: v for k, v in entry.data.items() if k != CONF_FINGERPRINT}
            hass.config_entries.async_update_entry(
                entry,
                data={**data, CONF_VERIFY_SSL: True},
                options={
                    k: v
                    for k, v in entry.options.items()
                    if k not in (CONF_VERIFY_SSL, CONF_FINGERPRINT)
                },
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

    @callback
    def pinned(fingerprint: str) -> None:
        # Trust on first use: keep the certificate seen at the first proven connection.
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_FINGERPRINT: fingerprint},
            options={k: v for k, v in entry.options.items() if k != CONF_FINGERPRINT},
        )

    @callback
    def changed(got: str) -> None:
        # Not tied to the entry: a failed setup cancels the entry's own tasks.
        hass.async_create_background_task(
            _fingerprint_changed(hass, entry), "pi_matrix fingerprint"
        )

    @callback
    def https_required() -> None:
        ir.async_create_issue(
            hass,
            DOMAIN,
            _issue_ids(entry)[0],
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="https_required",
            translation_placeholders={"name": entry.title, "host": conn.host},
        )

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
        fingerprint=conn.fingerprint,
        on_fingerprint=pinned,
        on_fingerprint_changed=changed,
        on_https_required=https_required,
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
    # Connected and (if pinned or verified) the certificate is the right one.
    for issue in _issue_ids(entry):
        ir.async_delete_issue(hass, DOMAIN, issue)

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
