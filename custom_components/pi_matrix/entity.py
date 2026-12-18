"""Base entity."""

from collections.abc import Awaitable
from typing import Any

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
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


def to_ha_error(err: PiMatrixError) -> HomeAssistantError:
    """Map a client error to a clear Home Assistant error."""
    if isinstance(err, InvalidField):
        return ServiceValidationError(f"{err.field}: {err.message}")
    if isinstance(err, Conflict):
        body = err.body if isinstance(err.body, dict) else {}
        refs = body.get("referrers")
        if refs:
            return HomeAssistantError(f"in use by: {', '.join(map(str, refs))}")
        return HomeAssistantError("conflict with the current pi-matrix state")
    if isinstance(err, RateLimited):
        return HomeAssistantError("pi-matrix is rate limiting requests, try again")
    if isinstance(err, TooLarge):
        return ServiceValidationError("upload is too large (limit 4 MiB)")
    if isinstance(err, QuotaFull):
        return HomeAssistantError("pi-matrix storage is full")
    return HomeAssistantError(f"pi-matrix request failed: {err}")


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

    def __init__(self, coordinator: PiMatrixCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unit_id}_{key}"
        self._attr_translation_key = key

    @property
    def internal_integration_suggested_object_id(self) -> str | None:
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
                config_entry_id=c.config_entry.entry_id, **info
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
        except AuthError as err:
            self.coordinator.request_reauth()
            raise HomeAssistantError("pi-matrix rejected the token") from err
        except PiMatrixError as err:
            raise to_ha_error(err) from err

    async def _fresh(self, key: str) -> dict[str, Any]:
        """Current settings object from the device, not the coordinator cache."""
        state = await self._send(self.coordinator.client.state())
        return dict((state or {}).get(key) or {})

    async def _put_settings(self, key: str, coro: Awaitable[Any]) -> None:
        """Send a panel/strip PUT and store the reply before the push arrives."""
        result = await self._send(coro)
        if isinstance(result, dict):
            data = dict(self.coordinator.data)
            data[key] = result
            self.coordinator.async_set_updated_data(data)  # type: ignore[arg-type]


class PiMatrixLwEntity(PiMatrixEntity):
    """Living Window sub-device entity; unavailable while Living Window is off."""

    _lw_device = True

    @property
    def _lw(self):
        return self.coordinator.config_entry.runtime_data.living_window

    @property
    def available(self) -> bool:
        return super().available and bool(self._lw.enabled)
