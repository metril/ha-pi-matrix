"""Config flow: manual host, zeroconf discovery, pairing, reauth and reconfigure."""

import ipaddress
import re
from collections.abc import Iterable, Mapping
from functools import partialmethod
from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    CONF_SSL,
    CONF_TOKEN,
    CONF_VERIFY_SSL,
    UnitOfDensity,
    UnitOfPower,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util.ssl import client_context
from homeassistant.util.unit_conversion import (
    AreaConverter,
    DistanceConverter,
    DurationConverter,
    SpeedConverter,
    TemperatureConverter,
)

from .api import (
    CertificateError,
    CodeError,
    InvalidHost,
    PiMatrixClient,
    PiMatrixError,
    RateLimited,
)
from .connection import Conn, conn_of
from .const import (
    CONF_FINGERPRINT,
    CONF_INFO_ENTITIES,
    CONF_LW_AIR_INDOOR,
    CONF_LW_AIR_OUTDOOR,
    CONF_LW_CIRCUITS,
    CONF_LW_GARAGE,
    CONF_LW_HOUSE_W,
    CONF_LW_LABELS,
    CONF_LW_LEAKS,
    CONF_LW_LIGHTS,
    CONF_LW_LUX,
    CONF_LW_MEDIA_PLAYERS,
    CONF_LW_PRINTER_BED,
    CONF_LW_PRINTER_NOZZLE,
    CONF_LW_PRINTER_REMAINING,
    CONF_LW_RIDE_DISTANCE,
    CONF_LW_RIDE_PEAK,
    CONF_LW_RIDE_POWER,
    CONF_LW_RIDE_SPEED,
    CONF_LW_UPS,
    CONF_LW_VACUUM_AREA,
    CONF_LW_VACUUM_BATTERY,
    CONF_LW_VACUUM_TIME,
    CONF_LW_WASHER_ELAPSED,
    CONF_LW_WASHER_REMAINING,
    CONF_LW_WASHER_TOTAL,
    CONF_LW_WEATHER,
    CONF_LW_WINDOWS,
    DEFAULT_PORT,
    DOMAIN,
    MAX_INFO_ENTITIES,
)
from .lw_blocks import BLOCK_ROLES, LW_ROLES

CONF_CODE = "code"
CLIENT_NAME = "Home Assistant"

MAX_ROLE_LIST = 8
# role key -> max label length for the optional lw_labels step
LABEL_ROLES = {CONF_LW_CIRCUITS: 5, CONF_LW_UPS: 5, CONF_LW_WINDOWS: 2}
# Every entity field: key -> (entity domains, multiple). The basics are not all roles.
FIELDS: dict[str, tuple[list[str] | None, bool]] = {
    CONF_LW_WEATHER: (["weather"], False),
    CONF_LW_LIGHTS: (["light", "binary_sensor"], False),
    CONF_LW_MEDIA_PLAYERS: (["media_player"], True),
    **LW_ROLES,
}
# options step -> the fields on it, in order
LW_PAGES: dict[str, tuple[str, ...]] = {
    "lw_basics": (
        CONF_LW_WEATHER,
        CONF_LW_LIGHTS,
        CONF_LW_MEDIA_PLAYERS,
        *BLOCK_ROLES["ambient"],
    ),
    "lw_laundry": (*BLOCK_ROLES["washer"], *BLOCK_ROLES["dryer"]),
    "lw_air": BLOCK_ROLES["air"],
    "lw_energy": BLOCK_ROLES["energy"],
    "lw_house": (*BLOCK_ROLES["house"], *BLOCK_ROLES["calendar"]),
    "lw_printer": BLOCK_ROLES["printer"],
    "lw_vacuum": BLOCK_ROLES["vacuum"],
    "lw_ride": BLOCK_ROLES["ride"],
}

# The picker shows an entity that matches any one filter entry (device class, or the unit for
# sensors that have none). Filters only narrow the list: a stored entity stays valid.
_Match = tuple[str, list[str]]  # ("device_class" | "unit_of_measurement", values)


def _by_class_or_unit(device_class: str, units: Iterable[str]) -> tuple[_Match, ...]:
    return (
        ("device_class", [device_class]),
        ("unit_of_measurement", sorted(str(u) for u in units)),
    )


# Power is read as watts, unconverted, so W is the only unit offered without a class.
_POWER = _by_class_or_unit("power", [UnitOfPower.WATT])
_TEMPERATURE = _by_class_or_unit("temperature", TemperatureConverter.VALID_UNITS)
_DURATION = _by_class_or_unit("duration", DurationConverter.VALID_UNITS)
_PM25 = (
    ("device_class", ["pm25"]),
    # Greek mu (HA's unit) and the micro sign some integrations still send.
    (
        "unit_of_measurement",
        [UnitOfDensity.MICROGRAMS_PER_CUBIC_METER.value, "\u00b5g/m\u00b3"],
    ),
)
# sensor role -> alternatives
SENSOR_MATCH: dict[str, tuple[_Match, ...]] = {
    CONF_LW_HOUSE_W: _POWER,
    CONF_LW_CIRCUITS: _POWER,
    CONF_LW_RIDE_POWER: _POWER,
    CONF_LW_RIDE_PEAK: _POWER,
    CONF_LW_PRINTER_NOZZLE: _TEMPERATURE,
    CONF_LW_PRINTER_BED: _TEMPERATURE,
    CONF_LW_WASHER_ELAPSED: _DURATION,
    CONF_LW_WASHER_REMAINING: _DURATION,
    CONF_LW_WASHER_TOTAL: _DURATION,
    CONF_LW_PRINTER_REMAINING: _DURATION,
    CONF_LW_VACUUM_TIME: _DURATION,
    CONF_LW_AIR_INDOOR: _PM25,
    CONF_LW_AIR_OUTDOOR: _PM25,
    # "%" alone would offer humidity, load, progress and so on.
    CONF_LW_VACUUM_BATTERY: (("device_class", ["battery"]),),
    CONF_LW_VACUUM_AREA: _by_class_or_unit("area", AreaConverter.VALID_UNITS),
    CONF_LW_RIDE_SPEED: _by_class_or_unit("speed", SpeedConverter.VALID_UNITS),
    CONF_LW_RIDE_DISTANCE: _by_class_or_unit("distance", DistanceConverter.VALID_UNITS),
    CONF_LW_LUX: (("device_class", ["illuminance"]),),
}
# other roles -> (domain, device classes) alternatives
CLASS_MATCH: dict[str, tuple[tuple[str, list[str]], ...]] = {
    CONF_LW_LEAKS: (("binary_sensor", ["moisture"]),),
    CONF_LW_WINDOWS: (
        ("binary_sensor", ["window", "door", "opening", "garage_door"]),
        ("cover", ["window", "door"]),
    ),
    CONF_LW_GARAGE: (
        ("cover", ["garage", "gate"]),
        ("binary_sensor", ["garage_door"]),
    ),
}


def _entity_selector(key: str) -> EntitySelector:
    domains, multiple = FIELDS[key]
    cfg = EntitySelectorConfig(multiple=multiple)
    if domains is not None:
        # The server validates the domain; the picker uses `filter` when there is one.
        cfg["domain"] = domains
    filters: list[dict[str, list[str]]] = [
        {"domain": ["sensor"], name: values}
        for name, values in SENSOR_MATCH.get(key, ())
    ] + [
        {"domain": [domain], "device_class": classes}
        for domain, classes in CLASS_MATCH.get(key, ())
    ]
    if filters:
        cfg["filter"] = cast(Any, filters)
    return EntitySelector(cfg)


CODE_RE = re.compile(r"\d{6}")
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})


def _conn_fields(conn: Conn, with_host: bool) -> dict[Any, Any]:
    """Form fields for the connection. The port is left blank unless it is not the default."""
    fields: dict[Any, Any] = {}
    if with_host:
        fields[vol.Required(CONF_HOST, default=conn.host)] = str
    fields[vol.Required(CONF_VERIFY_SSL, default=conn.verify)] = bool
    fields[
        vol.Optional(
            CONF_PORT,
            description={
                "suggested_value": None if conn.port == DEFAULT_PORT else conn.port
            },
        )
    ] = vol.All(int, vol.Range(min=1, max=65535))
    return fields


def _conn_from(user_input: dict[str, Any], host: str) -> Conn:
    return Conn(
        host,
        user_input.get(CONF_PORT) or DEFAULT_PORT,
        bool(user_input[CONF_VERIFY_SSL]),
    )


def _client_for(hass: Any, conn: Conn) -> PiMatrixClient:
    return PiMatrixClient(
        async_get_clientsession(hass),
        conn.host,
        conn.port,
        verify_ssl=conn.verify,
        ssl_context=client_context() if conn.verify else None,
        fingerprint=conn.fingerprint,
    )


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


class PiMatrixOptionsFlow(OptionsFlowWithReload):
    """Menu: page data and one short page per group of Living Window entities.

    Each page merges its own keys into `_pending`; "Save and close" stores it.
    Everything else about the unit is set in the unit's web page.
    """

    _pending: dict[str, Any]
    _label_max: dict[str, int]

    def _ensure_pending(self) -> dict[str, Any]:
        if not hasattr(self, "_pending"):
            self._pending = dict(self.config_entry.options)
        return self._pending

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._ensure_pending()
        options = ["pages"]
        entry = self.config_entry
        if (
            entry.state is ConfigEntryState.LOADED
            and entry.runtime_data.living_window is not None
        ):
            options += LW_PAGES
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

    async def _entity_page(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """One group of entity fields. Only this page's keys and labels change."""
        pending = self._ensure_pending()
        keys = LW_PAGES[step_id]
        errors: dict[str, str] = {}
        if user_input is not None:
            for key in keys:
                if (
                    key in LW_ROLES
                    and LW_ROLES[key][1]
                    and len(user_input.get(key, [])) > MAX_ROLE_LIST
                ):
                    errors[key] = "too_many_entities_role"
            if not errors:
                return await self._merge_page(keys, user_input)
        cur = pending if user_input is None else user_input
        fields: dict[Any, Any] = {}
        for key in keys:
            multiple = FIELDS[key][1]
            marker = (
                vol.Optional(key, default=cur.get(key, []))
                if multiple
                else vol.Optional(key, description={"suggested_value": cur.get(key)})
            )
            fields[marker] = _entity_selector(key)
        return self.async_show_form(
            step_id=step_id, data_schema=vol.Schema(fields), errors=errors
        )

    async def _merge_page(
        self, keys: tuple[str, ...], user_input: dict[str, Any]
    ) -> ConfigFlowResult:
        old = self._pending
        data = {k: v for k, v in old.items() if k not in keys}
        for key in keys:
            # Empty role fields are not stored; the basics keep what was sent.
            if key in user_input and (
                key not in LW_ROLES or user_input[key] not in (None, [])
            ):
                data[key] = user_input[key]
        # entity id -> shortest label limit, over all pages' label fields
        limits: dict[str, int] = {}
        for key, limit in LABEL_ROLES.items():
            for eid in data.get(key) or []:
                limits[eid] = min(limit, limits.get(eid, limit))
        mine = [k for k in LABEL_ROLES if k in keys]
        self._label_max = {
            eid: limits[eid] for key in mine for eid in data.get(key) or []
        }
        removed = {eid for key in mine for eid in old.get(key) or []} - set(limits)
        self._set_labels(
            data,
            {
                e: v
                for e, v in (old.get(CONF_LW_LABELS) or {}).items()
                if e not in removed
            },
        )
        self._pending = data
        if self._label_max:
            return await self.async_step_lw_labels()
        return await self.async_step_init()

    @staticmethod
    def _set_labels(data: dict[str, Any], labels: dict[str, str]) -> None:
        if labels:
            data[CONF_LW_LABELS] = labels
        else:
            data.pop(CONF_LW_LABELS, None)

    async_step_lw_basics = partialmethod(_entity_page, "lw_basics")
    async_step_lw_laundry = partialmethod(_entity_page, "lw_laundry")
    async_step_lw_air = partialmethod(_entity_page, "lw_air")
    async_step_lw_energy = partialmethod(_entity_page, "lw_energy")
    async_step_lw_house = partialmethod(_entity_page, "lw_house")
    async_step_lw_printer = partialmethod(_entity_page, "lw_printer")
    async_step_lw_vacuum = partialmethod(_entity_page, "lw_vacuum")
    async_step_lw_ride = partialmethod(_entity_page, "lw_ride")

    async def async_step_lw_labels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        stored: dict[str, str] = self._pending.get(CONF_LW_LABELS) or {}
        if user_input is not None:
            labels = {e: v for e, v in stored.items() if e not in self._label_max}
            for eid, raw in user_input.items():
                label = str(raw or "").strip().upper()
                if len(label) > self._label_max[eid]:
                    errors[eid] = "label_too_long"
                elif label:
                    labels[eid] = label
            if not errors:
                self._set_labels(self._pending, labels)
                return await self.async_step_init()
        cur = stored if user_input is None else user_input
        fields = {
            vol.Optional(eid, description={"suggested_value": cur.get(eid)}): str
            for eid in self._label_max
        }
        return self.async_show_form(
            step_id="lw_labels", data_schema=vol.Schema(fields), errors=errors
        )


class PiMatrixConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> PiMatrixOptionsFlow:
        return PiMatrixOptionsFlow()

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        self._verify = True
        # Certificate trusted on first use (verification off); None until seen.
        self._fp: str | None = None
        self._title = ""

    @property
    def _conn(self) -> Conn:
        return Conn(self._host, self._port, self._verify, self._fp)

    async def _health(self) -> Any:
        """Ask the unit who it is. Without verification this is the first sight of its
        certificate: remember it, and hold this request and later ones to it."""
        if not self._verify:
            probe = _client_for(self.hass, self._conn._replace(fingerprint=None))
            self._fp = await probe.learn_fingerprint()
        else:
            self._fp = None
        health = await self._client().health()
        return health

    def _client(self) -> PiMatrixClient:
        return _client_for(self.hass, self._conn)

    def _take(self, user_input: dict[str, Any]) -> None:
        c = _conn_from(user_input, user_input[CONF_HOST].strip())
        self._host, self._port, self._verify = c[:3]
        self._fp = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._take(user_input)
            try:
                health = await self._health()
            except InvalidHost:
                errors["base"] = "invalid_host"
            except CertificateError:
                errors["base"] = "invalid_certificate"
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
                self._title = (health.get("hostname") or "").strip() or self._host
                existing = await self.async_set_unique_id(health["unit_id"])
                if (
                    existing is not None
                    and conn_of(existing.data)[:3] != self._conn[:3]
                    and await self._holds_token(existing.data.get(CONF_TOKEN))
                ):
                    self._abort_if_unique_id_configured(updates=self._conn_data())
                self._abort_if_unique_id_configured()
                return await self.async_step_pair()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_conn_fields(self._conn, True)),
            errors=errors,
        )

    def _conn_data(self) -> dict[str, Any]:
        return {
            CONF_HOST: self._host,
            CONF_PORT: self._port,
            CONF_VERIFY_SSL: self._verify,
            **({CONF_FINGERPRINT: self._fp} if self._fp else {}),
        }

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        conn = conn_of(entry.data)
        if user_input is not None:
            self._take(user_input)
            conn = self._conn
            try:
                health = await self._health()
            except InvalidHost:
                errors["base"] = "invalid_host"
            except CertificateError:
                errors["base"] = "invalid_certificate"
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(health["unit_id"])
                self._abort_if_unique_id_mismatch()
                if not await self._holds_token(entry.data.get(CONF_TOKEN)):
                    errors["base"] = "host_not_verified"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data={
                            **{
                                k: v
                                for k, v in entry.data.items()
                                if k not in (CONF_FINGERPRINT, CONF_SSL)
                            },
                            **self._conn_data(),
                        },
                    )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(_conn_fields(conn, True)),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        if discovery_info.ip_address.version != 4:
            return self.async_abort(reason="not_ipv4_address")
        # Discovery knows an address, not a name the certificate could match: HTTPS without
        # verification until the user sets a host name (the token is protected by the
        # challenge, not by TLS).
        self._host = str(discovery_info.ip_address)
        self._verify, self._port = False, DEFAULT_PORT
        self._title = discovery_info.hostname.removesuffix(".").removesuffix(".local")
        try:
            health = await self._health()
        except PiMatrixError:
            return self.async_abort(reason="cannot_connect")
        entry = await self.async_set_unique_id(health["unit_id"])
        if entry is not None:
            # Discovery is unauthenticated: only a unit that proves it holds this entry's
            # token (without receiving it) may move the entry to a new address. Entries
            # that use a name keep it (the certificate is checked against the name).
            known = conn_of(entry.data)
            probe = known._replace(host=self._host, verify=False, fingerprint=None)
            if (
                (known.host, known.port) != (probe.host, probe.port)
                and _is_ip(known.host)
                and await self._holds_token(entry.data.get(CONF_TOKEN), conn=probe)
            ):
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
            self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": self._title}
        return await self.async_step_zeroconf_confirm()

    async def _holds_token(
        self,
        token: str | None,
        conn: Conn | None = None,
    ) -> bool:
        """Whether the unit at the address proves it holds `token`."""
        client = _client_for(self.hass, conn) if conn else self._client()
        try:
            return await client.holds_token(token)
        except PiMatrixError:
            return False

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
                self._get_reauth_entry(),
                data_updates={CONF_TOKEN: token},
            )
        return self.async_create_entry(
            title=self._title,
            data={**self._conn_data(), CONF_TOKEN: token},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        self._host, self._port, self._verify, self._fp = conn_of(entry.data)
        self._title = entry.title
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
