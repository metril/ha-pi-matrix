"""Update entities: the app and the OS."""

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Conflict, NotSupported, PiMatrixError
from .coordinator import PiMatrixConfigEntry, PiMatrixCoordinator
from .entity import PiMatrixEntity, sw_version, to_ha_error, update_channel
from .errors import ha_error

PARALLEL_UPDATES = 1
RELEASE_URL = "https://github.com/metril/pi-matrix/releases/tag/{}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PiMatrixConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        [
            # "firmware" is the OS entity's original key; it keeps its unique id.
            ChannelUpdate(coordinator, "firmware", "os", "os-v"),
            ChannelUpdate(coordinator, "app", "app", "v"),
        ]
    )


class ChannelUpdate(PiMatrixEntity, UpdateEntity):
    _data_keys = frozenset({"update"})
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    def __init__(
        self, coordinator: PiMatrixCoordinator, key: str, target: str, tag_prefix: str
    ) -> None:
        super().__init__(coordinator, key)
        self._target = target
        self._tag_prefix = tag_prefix
        self._sw: str | None = None

    @property
    def _upd(self) -> dict[str, Any]:
        return update_channel(self.coordinator.data, self._target)

    @property
    def available(self) -> bool:
        return super().available and self._upd.get("state") != "unsupported"

    @property
    def installed_version(self) -> str | None:
        return self._upd.get("installed")

    @property
    def latest_version(self) -> str | None:
        latest = self._upd.get("latest")
        if not latest or latest == self._upd.get("failed"):
            return self.installed_version  # a rolled-back version is not offered
        return latest

    @property
    def in_progress(self) -> bool:
        return self._upd.get("state") == "installing"

    @property
    def release_url(self) -> str | None:
        latest = self.latest_version
        if not latest:
            return None
        # The unit names the release that carries the version (an OS bundle rides on an app release);
        # units that predate that field only had one release tag per version.
        tag = (
            self._upd.get("release_tag") if latest == self._upd.get("latest") else None
        )
        return RELEASE_URL.format(tag or f"{self._tag_prefix}{latest}")

    @property
    def release_summary(self) -> str | None:
        parts = []
        if failed := self._upd.get("failed"):
            parts.append(f"v{failed} rolled back")
        if note := self._upd.get("note"):
            parts.append(note[:1].upper() + note[1:])
        if error := self._upd.get("error"):
            parts.append(f"Last install failed: {error}")
        return "; ".join(parts) or None

    @callback
    def _handle_coordinator_update(self) -> None:
        # The device's sw_version is only set at registration; keep it current.
        version = sw_version(self.coordinator.data)
        if (
            version
            and version != self._sw
            and self.registry_entry
            and self.registry_entry.device_id
        ):
            self._sw = version
            registry = dr.async_get(self.hass)
            device = registry.async_get(self.registry_entry.device_id)
            if isinstance(device, dr.DeviceEntry) and device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)
        super()._handle_coordinator_update()

    async def async_update(self) -> None:
        """`homeassistant.update_entity`: have the unit check for releases now.

        The reply is the new update status; it is applied to both update entities. Units
        older than 0.1.73 lack the endpoint and keep their usual push-fed state.
        """
        try:
            status = await self.coordinator.client.check_update()
        except NotSupported:
            return
        except PiMatrixError as err:
            raise to_ha_error(err, self.coordinator) from err
        self.coordinator.async_set_key("update", status)

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        try:
            await self.coordinator.client.install_update(self._target)
        except Conflict as err:
            body = err.body if isinstance(err.body, dict) else {}
            raise ha_error(
                "update_refused", reason=body.get("error") or "update refused"
            ) from err
        except PiMatrixError as err:
            raise to_ha_error(err, self.coordinator) from err
