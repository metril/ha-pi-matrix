"""Base entity."""

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import (
    AuthError,
    Conflict,
    InvalidField,
    PiMatrixError,
    QuotaFull,
    RateLimited,
    TooLarge,
)
from .const import DEFAULT_PORT, DOMAIN
from .coordinator import PiMatrixCoordinator
from .errors import ha_error, invalid

if TYPE_CHECKING:
    from .living_window import LivingWindow


def to_ha_error(
    err: PiMatrixError, coordinator: PiMatrixCoordinator | None = None
) -> HomeAssistantError:
    """Map a client error to a clear Home Assistant error (and start reauth on a 401)."""
    if isinstance(err, AuthError):
        if coordinator is not None:
            coordinator.request_reauth()
        return ha_error("auth_rejected")
    if isinstance(err, InvalidField):
        return invalid("invalid_field", field=err.field, message=err.message)
    if isinstance(err, Conflict):
        body = err.body if isinstance(err.body, dict) else {}
        if refs := body.get("referrers"):
            return ha_error("in_use", referrers=", ".join(map(str, refs)))
        return ha_error("conflict")
    if isinstance(err, RateLimited):
        return ha_error("rate_limited")
    if isinstance(err, TooLarge):
        return invalid("upload_too_large")
    if isinstance(err, QuotaFull):
        return ha_error("storage_full")
    return ha_error("request_failed", error=err)


def update_channel(data: dict[str, Any] | None, target: str) -> dict[str, Any] | None:
    """The `app` or `os` part of the update status.

    Units from before the app channel report one flat status, which is the OS.
    """
    upd = (data or {}).get("update") or {}
    if "app" in upd or "os" in upd:
        return upd.get(target) or {}
    return upd if target == "os" else None


def sw_version(data: dict[str, Any] | None) -> str | None:
    """Version shown on the device: the app's, or the OS's on a unit without app updates."""
    chan = update_channel(data, "app") or update_channel(data, "os") or {}
    return chan.get("installed")


def _device_kwargs(info: DeviceInfo) -> dict[str, Any]:
    """Keyword arguments for async_get_or_create (HA 2026.12+ wants `as_dict()`)."""
    as_dict = getattr(info, "as_dict", None)
    return dict(as_dict() if callable(as_dict) else info)


def main_device_info(c: PiMatrixCoordinator) -> DeviceInfo:
    """The unit's own device."""
    data = c.config_entry.data
    host, port = data.get(CONF_HOST), data.get(CONF_PORT, DEFAULT_PORT)
    return DeviceInfo(
        identifiers={(DOMAIN, c.unit_id)},
        name=c.config_entry.title,
        manufacturer="pi-matrix",
        model="HUB75 controller",
        sw_version=sw_version(c.data),
        configuration_url=f"http://{host}:{port}/",
    )


class PiMatrixEntity(CoordinatorEntity[PiMatrixCoordinator]):
    """Entity bound to the coordinator; unavailable while the socket is down."""

    _attr_has_entity_name = True
    # Living Window entities sit on their own sub-device under the unit.
    _lw_device = False
    # State keys this entity reads; it is only refreshed when one of them changes.
    # None means every update.
    _data_keys: frozenset[str] | None = None

    def __init__(self, coordinator: PiMatrixCoordinator, key: str) -> None:
        super().__init__(coordinator, self._data_keys)
        self._attr_unique_id = f"{coordinator.unit_id}_{key}"
        self._attr_translation_key = key

    @property
    def internal_integration_suggested_object_id(self) -> str | None:  # type: ignore[override]
        """Full object id "<unit> living window <name>" for newly registered entities.

        The child device is named just "Living Window", so HA's own prefix would
        drop the unit's name. Existing registry entries keep their entity ids.
        """
        if not self._lw_device:
            return None
        name = self.suggested_object_id
        if not name:
            return None
        return f"{self.coordinator.config_entry.title} Living Window {name}"

    @property
    def device_info(self) -> DeviceInfo | ChildDeviceInfo:
        c = self.coordinator
        info = main_device_info(c)
        if not self._lw_device:
            return info
        main = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, c.unit_id), c.config_entry.entry_id
        )
        if (
            main is None
        ):  # the unit's device is registered at setup, before any platform
            main = dr.async_get(self.hass).async_get_or_create(
                config_entry_id=c.config_entry.entry_id, **_device_kwargs(info)
            )
        # A logical part of the same product: a child device (an older via_device sub-device
        # with this identifier is converted in place by the registry, keeping its id).
        return ChildDeviceInfo(
            identifiers={(DOMAIN, f"{c.unit_id}_living_window")},
            # A child's name is a part name; HA shows and prefixes it with the parent's.
            name="Living Window",
            parent_device_id=main.id,
        )

    async def _send(self, coro: Awaitable[Any]) -> Any:
        """Await a client call, mapping client errors to HA errors."""
        try:
            return await coro
        except PiMatrixError as err:
            raise to_ha_error(err, self.coordinator) from err

    async def _patch(self, key: str, patch: dict[str, Any]) -> None:
        """Change fields of a panel/strip/power setting and show the reply at once."""
        result = await self._send(self.coordinator.client.patch_settings(key, patch))
        self.coordinator.async_set_key(key, result)


class LwEntity(PiMatrixEntity):
    """Living Window sub-device entity; its data changes with the LW settings."""

    _lw_device = True
    _data_keys = frozenset({"lw"})

    @property
    def _lw(self) -> LivingWindow:
        lw = self.coordinator.config_entry.runtime_data.living_window
        assert lw is not None
        return lw


class PiMatrixLwEntity(LwEntity):
    """Living Window entity that is unavailable while Living Window is off."""

    @property
    def available(self) -> bool:
        return super().available and bool(self._lw.enabled)
