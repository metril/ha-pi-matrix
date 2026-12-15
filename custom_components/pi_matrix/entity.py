"""Base entity."""

from collections.abc import Awaitable
from typing import Any

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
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


class PiMatrixEntity(CoordinatorEntity[PiMatrixCoordinator]):
    """Entity bound to the coordinator; unavailable while the socket is down."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PiMatrixCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unit_id}_{key}"
        self._attr_translation_key = key

    @property
    def device_info(self) -> DeviceInfo:
        c = self.coordinator
        data = c.config_entry.data
        host, port = data.get(CONF_HOST), data.get(CONF_PORT, DEFAULT_PORT)
        return DeviceInfo(
            identifiers={(DOMAIN, c.unit_id)},
            name=c.config_entry.title,
            manufacturer="pi-matrix",
            model="HUB75 controller",
            sw_version=((c.data or {}).get("update") or {}).get("installed"),
            configuration_url=f"http://{host}:{port}/",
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

    async def _put_settings(self, key: str, coro: Awaitable[Any]) -> None:
        """Send a panel/strip PUT and store the reply before the push arrives."""
        result = await self._send(coro)
        if isinstance(result, dict):
            data = dict(self.coordinator.data)
            data[key] = result
            self.coordinator.async_set_updated_data(data)  # type: ignore[arg-type]
