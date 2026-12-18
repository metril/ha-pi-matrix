"""Config flow: manual host, zeroconf discovery, pairing, reauth and reconfigure."""

import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import CodeError, InvalidField, PiMatrixClient, PiMatrixError, RateLimited
from .const import (
    CONF_INFO_ENTITIES,
    CONF_LW_AIR_FAN,
    CONF_LW_AIR_INDOOR,
    CONF_LW_AIR_OUTDOOR,
    CONF_LW_ALARM,
    CONF_LW_CALENDARS,
    CONF_LW_CIRCUITS,
    CONF_LW_DHCP_BACKUPS,
    CONF_LW_DRYER,
    CONF_LW_GAL_AUTO_LEVELS,
    CONF_LW_GAL_DITHER,
    CONF_LW_GAL_PALETTE,
    CONF_LW_GAL_PORTRAIT,
    CONF_LW_GARAGE,
    CONF_LW_HOUSE_W,
    CONF_LW_HVAC,
    CONF_LW_IMAGE_HOSTS,
    CONF_LW_LABELS,
    CONF_LW_LEAKS,
    CONF_LW_LIGHTS,
    CONF_LW_LUX,
    CONF_LW_MEDIA_PLAYERS,
    CONF_LW_MOSAIC_ENDPOINT,
    CONF_LW_MOSAIC_GROUP,
    CONF_LW_MOSAIC_KEY,
    CONF_LW_MOSAIC_URL,
    CONF_LW_ON_BATTERY,
    CONF_LW_PRINTER_BED,
    CONF_LW_PRINTER_ERROR,
    CONF_LW_PRINTER_LAYER,
    CONF_LW_PRINTER_LAYERS,
    CONF_LW_PRINTER_NOZZLE,
    CONF_LW_PRINTER_PROGRESS,
    CONF_LW_PRINTER_REMAINING,
    CONF_LW_PRINTER_STAGE,
    CONF_LW_PRINTER_STATE,
    CONF_LW_PRINTER_THUMB,
    CONF_LW_RIDE_ACTIVE,
    CONF_LW_RIDE_CADENCE,
    CONF_LW_RIDE_CALORIES,
    CONF_LW_RIDE_DISTANCE,
    CONF_LW_RIDE_FINAL_CALORIES,
    CONF_LW_RIDE_FINAL_DISTANCE,
    CONF_LW_RIDE_PEAK,
    CONF_LW_RIDE_POWER,
    CONF_LW_RIDE_SPEED,
    CONF_LW_RIDE_STARTED,
    CONF_LW_TIME_BACKUP,
    CONF_LW_TIME_PRIMARY,
    CONF_LW_UPS,
    CONF_LW_VACUUM,
    CONF_LW_VACUUM_AREA,
    CONF_LW_VACUUM_BATTERY,
    CONF_LW_VACUUM_DOCK_ERROR,
    CONF_LW_VACUUM_ERROR,
    CONF_LW_VACUUM_PROGRESS,
    CONF_LW_VACUUM_ROOM,
    CONF_LW_VACUUM_STATUS,
    CONF_LW_VACUUM_TIME,
    CONF_LW_WASHER_ELAPSED,
    CONF_LW_WASHER_PROGRAM,
    CONF_LW_WASHER_REMAINING,
    CONF_LW_WASHER_STATE,
    CONF_LW_WASHER_TOTAL,
    CONF_LW_WEATHER,
    CONF_LW_WINDOWS,
    DEFAULT_PORT,
    DOMAIN,
    MAX_IMAGE_HOSTS,
    MAX_INFO_ENTITIES,
    MAX_ROTATION_WORLDS,
    MAX_TIME_BACKUP,
    MAX_TIME_PRIMARY,
)

CONF_TOKEN = "token"
CONF_CODE = "code"
CLIENT_NAME = "Home Assistant"

MAX_ROLE_LIST = 8
# role key -> (entity domains or None for any, multiple)
LW_ROLES: dict[str, tuple[list[str] | None, bool]] = {
    CONF_LW_WASHER_STATE: (["sensor"], False),
    CONF_LW_WASHER_PROGRAM: (["sensor"], False),
    CONF_LW_WASHER_ELAPSED: (["sensor"], False),
    CONF_LW_WASHER_REMAINING: (["sensor"], False),
    CONF_LW_WASHER_TOTAL: (["sensor"], False),
    CONF_LW_DRYER: (["input_boolean", "binary_sensor", "switch"], False),
    CONF_LW_AIR_INDOOR: (["sensor"], False),
    CONF_LW_AIR_OUTDOOR: (["sensor"], False),
    CONF_LW_AIR_FAN: (["fan"], False),
    CONF_LW_HOUSE_W: (["sensor"], False),
    CONF_LW_CIRCUITS: (["sensor"], True),
    CONF_LW_UPS: (["sensor"], True),
    CONF_LW_ON_BATTERY: (["binary_sensor"], False),
    CONF_LW_ALARM: (["alarm_control_panel"], False),
    CONF_LW_LEAKS: (["binary_sensor"], True),
    CONF_LW_GARAGE: (["cover", "binary_sensor"], True),
    CONF_LW_WINDOWS: (["binary_sensor", "cover"], True),
    CONF_LW_HVAC: (["climate", "binary_sensor"], False),
    CONF_LW_CALENDARS: (["calendar"], True),
    CONF_LW_LUX: (["sensor"], False),
    CONF_LW_PRINTER_STATE: (["sensor"], False),
    CONF_LW_PRINTER_STAGE: (["sensor"], False),
    CONF_LW_PRINTER_PROGRESS: (["sensor"], False),
    CONF_LW_PRINTER_REMAINING: (["sensor"], False),
    CONF_LW_PRINTER_LAYER: (["sensor"], False),
    CONF_LW_PRINTER_LAYERS: (["sensor"], False),
    CONF_LW_PRINTER_NOZZLE: (["sensor"], False),
    CONF_LW_PRINTER_BED: (["sensor"], False),
    CONF_LW_PRINTER_ERROR: (["sensor"], False),
    CONF_LW_PRINTER_THUMB: (["image"], False),
    CONF_LW_VACUUM: (["vacuum"], False),
    CONF_LW_VACUUM_STATUS: (["sensor"], False),
    CONF_LW_VACUUM_BATTERY: (["sensor"], False),
    CONF_LW_VACUUM_AREA: (["sensor"], False),
    CONF_LW_VACUUM_TIME: (["sensor"], False),
    CONF_LW_VACUUM_PROGRESS: (["sensor"], False),
    CONF_LW_VACUUM_ROOM: (["sensor"], False),
    CONF_LW_VACUUM_ERROR: (["sensor"], False),
    CONF_LW_VACUUM_DOCK_ERROR: (["sensor"], False),
    CONF_LW_RIDE_ACTIVE: (["input_boolean", "binary_sensor"], False),
    CONF_LW_RIDE_POWER: (["sensor"], False),
    CONF_LW_RIDE_CADENCE: (["sensor"], False),
    CONF_LW_RIDE_SPEED: (["sensor"], False),
    CONF_LW_RIDE_DISTANCE: (["sensor"], False),
    CONF_LW_RIDE_CALORIES: (["sensor"], False),
    CONF_LW_RIDE_STARTED: (["input_datetime"], False),
    CONF_LW_RIDE_PEAK: (["sensor"], False),
    CONF_LW_RIDE_FINAL_DISTANCE: (["input_number"], False),
    CONF_LW_RIDE_FINAL_CALORIES: (["input_number"], False),
}
# role key -> required device class of the entity selector
LW_ROLE_CLASS = {CONF_LW_LUX: "illuminance"}
# role key -> max label length for the optional lw_labels step
LABEL_ROLES = {CONF_LW_CIRCUITS: 5, CONF_LW_UPS: 5, CONF_LW_WINDOWS: 2}
ROTATION_MODES = ["fixed", "daily_shuffle", "season", "random_loop"]
GALLERY_PALETTES = ["fixed", "adaptive"]
GALLERY_DITHERS = ["bayer", "floyd_steinberg", "none"]
GALLERY_PORTRAITS = ["crop_fit", "skip", "fit", "crop"]
SEASONS = ("winter", "spring", "summer", "autumn")
CODE_RE = re.compile(r"\d{6}")
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})


class PiMatrixOptionsFlow(OptionsFlowWithReload):
    """Menu: page data, Living Window, System.

    Each step merges into `_pending`; "Save and close" stores it. Settings that
    live on the unit (Mosaic, gallery, time servers) are written to it directly.
    """

    _pending: dict[str, Any]
    _label_max: dict[str, int]

    def _lw(self):
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return None
        return self.config_entry.runtime_data.living_window

    def _ensure_pending(self) -> dict[str, Any]:
        if not hasattr(self, "_pending"):
            self._pending = dict(self.config_entry.options)
        return self._pending

    async def _refresh(self, lw: Any) -> dict[str, str]:
        try:
            await lw.async_refresh_settings()
        except PiMatrixError:
            return {"base": "cannot_connect"}
        return {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._ensure_pending()
        options = ["pages"]
        if self._lw() is not None:
            options += ["living_window", "system"]
        options.append("save")
        return self.async_show_menu(step_id="init", menu_options=options)

    async def async_step_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_create_entry(data=self._ensure_pending())

    async def async_step_pages(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        pending = self._ensure_pending()
        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input[CONF_INFO_ENTITIES]) > MAX_INFO_ENTITIES:
                errors[CONF_INFO_ENTITIES] = "too_many_entities"
            else:
                pending[CONF_INFO_ENTITIES] = user_input[CONF_INFO_ENTITIES]
                return await self.async_step_init()
        cur = user_input or pending
        return self.async_show_form(
            step_id="pages",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_INFO_ENTITIES, default=cur.get(CONF_INFO_ENTITIES, [])
                    ): EntitySelector(EntitySelectorConfig(multiple=True))
                }
            ),
            errors=errors,
        )

    async def async_step_living_window(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        lw = self._lw()
        if lw is None:
            return await self.async_step_init()
        options = ["lw_basics"]
        if lw.enabled:
            options.append("lw_mosaic")
        options += ["rotation", "lw_roles", "init"]
        return self.async_show_menu(step_id="living_window", menu_options=options)

    async def async_step_lw_basics(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        pending = self._ensure_pending()
        if user_input is not None:
            for key in (CONF_LW_WEATHER, CONF_LW_LIGHTS, CONF_LW_MEDIA_PLAYERS):
                if key in user_input:
                    pending[key] = user_input[key]
                else:
                    pending.pop(key, None)
            return await self.async_step_living_window()
        cur = pending
        return self.async_show_form(
            step_id="lw_basics",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_LW_WEATHER,
                        description={"suggested_value": cur.get(CONF_LW_WEATHER)},
                    ): EntitySelector(EntitySelectorConfig(domain="weather")),
                    vol.Optional(
                        CONF_LW_LIGHTS,
                        description={"suggested_value": cur.get(CONF_LW_LIGHTS)},
                    ): EntitySelector(
                        EntitySelectorConfig(domain=["light", "binary_sensor"])
                    ),
                    vol.Optional(
                        CONF_LW_MEDIA_PLAYERS,
                        default=cur.get(CONF_LW_MEDIA_PLAYERS, []),
                    ): EntitySelector(
                        EntitySelectorConfig(domain="media_player", multiple=True)
                    ),
                }
            ),
        )

    async def async_step_lw_mosaic(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        lw = self._lw()
        if lw is None or not lw.enabled:
            return await self.async_step_init()
        errors: dict[str, str] = {}
        if user_input is None:
            errors = await self._refresh(lw)
        else:
            errors = await self._save_mosaic(lw, user_input)
            if not errors:
                return await self.async_step_living_window()
        mo = lw.mosaic_settings()
        text = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        multi = TextSelector(TextSelectorConfig(multiple=True))
        fields: dict[Any, Any] = {
            vol.Optional(CONF_LW_MOSAIC_URL, default=mo["base_url"]): TextSelector(
                TextSelectorConfig(type=TextSelectorType.URL)
            ),
            vol.Optional(CONF_LW_MOSAIC_GROUP, default=mo["group_id"]): text,
            vol.Optional(CONF_LW_MOSAIC_ENDPOINT, default=mo["endpoint_id"]): text,
            vol.Optional(CONF_LW_MOSAIC_KEY): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Optional(CONF_LW_GAL_PALETTE, default=mo["palette"]): SelectSelector(
                SelectSelectorConfig(
                    options=GALLERY_PALETTES,
                    translation_key="gallery_palette",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_LW_GAL_DITHER, default=mo["dither"]): SelectSelector(
                SelectSelectorConfig(
                    options=GALLERY_DITHERS,
                    translation_key="gallery_dither",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_LW_GAL_PORTRAIT, default=mo["portrait"]): SelectSelector(
                SelectSelectorConfig(
                    options=GALLERY_PORTRAITS,
                    translation_key="gallery_portrait",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_LW_GAL_AUTO_LEVELS, default=mo["auto_levels"]): bool,
            vol.Optional(CONF_LW_IMAGE_HOSTS, default=mo["hosts"]): multi,
        }
        return self.async_show_form(
            step_id="lw_mosaic", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_system(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        lw = self._lw()
        if lw is None:
            return await self.async_step_init()
        errors: dict[str, str] = {}
        if user_input is None:
            errors = await self._refresh(lw)
        else:
            errors = await self._save_time(lw, user_input)
            if not errors:
                return await self.async_step_init()
        t = lw.time_settings()
        cur = user_input or {}
        multi = TextSelector(TextSelectorConfig(multiple=True))
        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_LW_TIME_PRIMARY,
                default=cur.get(CONF_LW_TIME_PRIMARY, t["primary"]),
            ): multi,
            vol.Optional(
                CONF_LW_TIME_BACKUP, default=cur.get(CONF_LW_TIME_BACKUP, t["backup"])
            ): multi,
            vol.Optional(
                CONF_LW_DHCP_BACKUPS,
                default=cur.get(CONF_LW_DHCP_BACKUPS, t["dhcp_backups"]),
            ): bool,
        }
        return self.async_show_form(
            step_id="system", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_lw_roles(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        pending = self._ensure_pending()
        errors: dict[str, str] = {}
        if user_input is not None:
            for key, (_, multiple) in LW_ROLES.items():
                if multiple and len(user_input.get(key, [])) > MAX_ROLE_LIST:
                    errors[key] = "too_many_entities_role"
            if not errors:
                data = {
                    k: v
                    for k, v in pending.items()
                    if k not in LW_ROLES and k != CONF_LW_LABELS
                }
                data.update(
                    {k: v for k, v in user_input.items() if v not in (None, [])}
                )
                self._label_max = {}
                for key, limit in LABEL_ROLES.items():
                    for eid in data.get(key) or []:
                        self._label_max[eid] = min(
                            limit, self._label_max.get(eid, limit)
                        )
                self._pending = data
                if self._label_max:
                    return await self.async_step_lw_labels()
                return await self.async_step_living_window()
        cur = user_input or {k: v for k, v in pending.items() if k in LW_ROLES}
        fields: dict[Any, Any] = {}
        for key, (domains, multiple) in LW_ROLES.items():
            sel = EntitySelector(
                EntitySelectorConfig(
                    domain=domains,
                    multiple=multiple,
                    device_class=LW_ROLE_CLASS.get(key),
                )
            )
            if multiple:
                fields[vol.Optional(key, default=cur.get(key, []))] = sel
            else:
                fields[
                    vol.Optional(key, description={"suggested_value": cur.get(key)})
                ] = sel
        return self.async_show_form(
            step_id="lw_roles", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_lw_labels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            labels: dict[str, str] = {}
            for eid, raw in user_input.items():
                label = str(raw or "").strip().upper()
                if len(label) > self._label_max[eid]:
                    errors[eid] = "label_too_long"
                elif label:
                    labels[eid] = label
            if not errors:
                if labels:
                    self._pending[CONF_LW_LABELS] = labels
                return await self.async_step_living_window()
        cur = user_input or self._pending.get(CONF_LW_LABELS) or {}
        fields = {
            vol.Optional(eid, description={"suggested_value": cur.get(eid)}): str
            for eid in self._label_max
        }
        return self.async_show_form(
            step_id="lw_labels", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_rotation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        lw = self._lw()
        if lw is None:
            return await self.async_step_living_window()
        errors: dict[str, str] = {}
        try:
            cat = await self.config_entry.runtime_data.client.lw_catalog()
            await lw.async_refresh_settings()
        except PiMatrixError:
            # Keep the init-step options even when the unit is unreachable.
            return await self.async_step_living_window()
        worlds = [(w["id"], w.get("name") or w["id"]) for w in cat.get("worlds", [])]
        ids = [w for w, _ in worlds]
        cur = lw.settings.get("rotation") or {}
        cur_seasons = cur.get("seasons") or {}
        if user_input is not None:
            new = {
                "mode": user_input["rotation_mode"],
                "fixed_world": user_input["rotation_fixed_world"],
                "pool": list(user_input["rotation_pool"]),
                "seasons": {s: list(user_input[f"rotation_{s}"]) for s in SEASONS},
            }
            for key, val in [("rotation_pool", new["pool"])] + [
                (f"rotation_{s}", new["seasons"][s]) for s in SEASONS
            ]:
                if len(val) > MAX_ROTATION_WORLDS:
                    errors[key] = "too_many_worlds"
            if not errors:
                merged = {**cur, **new, "seasons": {**cur_seasons, **new["seasons"]}}
                if merged != cur:
                    try:
                        await lw.async_update_settings(rotation=merged)
                    except InvalidField:
                        errors["base"] = "invalid_rotation"
                    except PiMatrixError:
                        errors["base"] = "cannot_connect"
                if not errors:
                    return await self.async_step_living_window()
        src = user_input or {}

        def pick(multiple: bool = True) -> SelectSelector:
            return SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=i, label=n) for i, n in worlds],
                    multiple=multiple,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        def keep(ids_: list[str]) -> list[str]:
            return [i for i in ids_ if i in ids]

        fields: dict[Any, Any] = {
            vol.Required(
                "rotation_mode",
                default=src.get("rotation_mode", cur.get("mode", "fixed")),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=ROTATION_MODES,
                    translation_key="rotation_mode",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                "rotation_fixed_world",
                default=src.get(
                    "rotation_fixed_world", cur.get("fixed_world", "skyline")
                ),
            ): pick(False),
            vol.Required(
                "rotation_pool",
                default=src.get("rotation_pool", keep(cur.get("pool") or ids)),
            ): pick(),
        }
        for s in SEASONS:
            fields[
                vol.Required(
                    f"rotation_{s}",
                    default=src.get(f"rotation_{s}", keep(cur_seasons.get(s) or [])),
                )
            ] = pick()
        return self.async_show_form(
            step_id="rotation", data_schema=vol.Schema(fields), errors=errors
        )

    async def _save_mosaic(self, lw: Any, user_input: dict[str, Any]) -> dict[str, str]:
        """Write the Mosaic client and gallery settings to the unit if they changed.

        Nothing is sent while Living Window is disabled; a blank key keeps the stored one.
        """
        if not lw.enabled or CONF_LW_MOSAIC_URL not in user_input:
            return {}
        cur = lw.mosaic_settings()
        hosts = [
            h.strip() for h in user_input.get(CONF_LW_IMAGE_HOSTS, []) if h.strip()
        ]
        if len(hosts) > MAX_IMAGE_HOSTS:
            return {CONF_LW_IMAGE_HOSTS: "too_many_hosts"}
        mosaic = {
            "base_url": user_input[CONF_LW_MOSAIC_URL].strip().rstrip("/"),
            "group_id": user_input.get(CONF_LW_MOSAIC_GROUP, cur["group_id"]).strip(),
            "endpoint_id": (
                user_input.get(CONF_LW_MOSAIC_ENDPOINT, cur["endpoint_id"]).strip()
                or "pi-matrix"
            ),
        }
        gallery = {
            "palette": user_input.get(CONF_LW_GAL_PALETTE, cur["palette"]),
            "dither": user_input.get(CONF_LW_GAL_DITHER, cur["dither"]),
            "portrait": user_input.get(CONF_LW_GAL_PORTRAIT, cur["portrait"]),
            "auto_levels": user_input.get(CONF_LW_GAL_AUTO_LEVELS, cur["auto_levels"]),
        }
        key = (user_input.get(CONF_LW_MOSAIC_KEY) or "").strip()
        same = (
            mosaic == {k: cur[k] for k in ("base_url", "group_id", "endpoint_id")}
            and gallery
            == {
                "palette": cur["palette"],
                "dither": cur["dither"],
                "portrait": cur["portrait"],
                "auto_levels": cur["auto_levels"],
            }
            and hosts == cur["hosts"]
            and not key
        )
        if same:
            return {}
        try:
            await lw.async_set_mosaic(mosaic, gallery, hosts, key)
        except InvalidField:
            return {"base": "invalid_mosaic"}
        except PiMatrixError:
            return {"base": "cannot_connect"}
        return {}

    async def _save_time(self, lw: Any, user_input: dict[str, Any]) -> dict[str, str]:
        """Write the time server lists to the unit if they changed."""
        cur = lw.time_settings()
        primary = [
            h.strip() for h in user_input.get(CONF_LW_TIME_PRIMARY, []) if h.strip()
        ]
        backup = [
            h.strip() for h in user_input.get(CONF_LW_TIME_BACKUP, []) if h.strip()
        ]
        dhcp = user_input.get(CONF_LW_DHCP_BACKUPS, cur["dhcp_backups"])
        if len(primary) > MAX_TIME_PRIMARY:
            return {CONF_LW_TIME_PRIMARY: "too_many_primary"}
        if len(backup) > MAX_TIME_BACKUP:
            return {CONF_LW_TIME_BACKUP: "too_many_backup"}
        if (primary, backup, dhcp) == (
            cur["primary"],
            cur["backup"],
            cur["dhcp_backups"],
        ):
            return {}
        try:
            await lw.async_set_time(primary, backup, dhcp)
        except InvalidField:
            return {"base": "invalid_time_server"}
        except PiMatrixError:
            return {"base": "cannot_connect"}
        return {}


class PiMatrixConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> PiMatrixOptionsFlow:
        return PiMatrixOptionsFlow()

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        self._title = ""

    def _client(self) -> PiMatrixClient:
        return PiMatrixClient(
            async_get_clientsession(self.hass), self._host, self._port
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = user_input[CONF_PORT]
            try:
                health = await self._client().health()
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
                self._title = (health.get("hostname") or "").strip() or self._host
                await self.async_set_unique_id(health["unit_id"])
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: self._host, CONF_PORT: self._port}
                )
                return await self.async_step_pair()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PORT, default=self._port): vol.All(
                        int, vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        host = entry.data[CONF_HOST]
        port = entry.data.get(CONF_PORT, DEFAULT_PORT)
        if user_input is not None:
            host = self._host = user_input[CONF_HOST].strip()
            port = self._port = user_input[CONF_PORT]
            try:
                health = await self._client().health()
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(health["unit_id"])
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: host, CONF_PORT: port}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=host): str,
                    vol.Required(CONF_PORT, default=port): vol.All(
                        int, vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        if discovery_info.ip_address.version != 4:
            return self.async_abort(reason="not_ipv4_address")
        self._host = str(discovery_info.ip_address)
        self._port = discovery_info.port or DEFAULT_PORT
        self._title = discovery_info.hostname.removesuffix(".").removesuffix(".local")
        try:
            health = await self._client().health()
        except PiMatrixError:
            return self.async_abort(reason="cannot_connect")
        await self.async_set_unique_id(health["unit_id"])
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: self._host, CONF_PORT: self._port}
        )
        self.context["title_placeholders"] = {"name": self._title}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_pair()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={"name": self._title, "host": self._host},
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        client = self._client()
        if user_input is not None:
            code = user_input[CONF_CODE].strip()
            try:
                if not CODE_RE.fullmatch(code):
                    raise CodeError
                token = await client.pair(code, CLIENT_NAME)
            except CodeError:
                errors["base"] = "invalid_code"
            except RateLimited:
                errors["base"] = "too_many_attempts"
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
                return await self._finish(token)
        # Show (or re-show) the code on the panels; a live code answers 409.
        try:
            await client.pair_start()
        except RateLimited:
            errors.setdefault("base", "too_many_attempts")
        except PiMatrixError:
            errors.setdefault("base", "cannot_connect")
        return self.async_show_form(
            step_id="pair",
            data_schema=CODE_SCHEMA,
            description_placeholders={"name": self._title},
            errors=errors,
        )

    async def _finish(self, token: str) -> ConfigFlowResult:
        if self.source == "reauth":
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data_updates={CONF_TOKEN: token}
            )
        return self.async_create_entry(
            title=self._title,
            data={CONF_HOST: self._host, CONF_PORT: self._port, CONF_TOKEN: token},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        self._host = entry_data[CONF_HOST]
        self._port = entry_data.get(CONF_PORT, DEFAULT_PORT)
        self._title = self._get_reauth_entry().title
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            try:
                health = await self._client().health()
            except PiMatrixError:
                return self.async_abort(reason="cannot_connect")
            await self.async_set_unique_id(health["unit_id"], raise_on_progress=False)
            self._abort_if_unique_id_mismatch()
            return await self.async_step_pair()
        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={"name": self._title},
        )
