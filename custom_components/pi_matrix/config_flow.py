"""Config flow: manual host, zeroconf discovery, pairing and reauth."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import CodeError, PiMatrixClient, PiMatrixError, RateLimited
from .const import DEFAULT_PORT, DOMAIN

CONF_TOKEN = "token"
CONF_CODE = "code"
CLIENT_NAME = "Home Assistant"
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})


class PiMatrixConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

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
            self._title = self._host
            try:
                health = await self._client().health()
            except PiMatrixError:
                errors["base"] = "cannot_connect"
            else:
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
                    vol.Required(CONF_PORT, default=self._port): int,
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
            try:
                token = await client.pair(user_input[CONF_CODE].strip(), CLIENT_NAME)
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
            entry = self._get_reauth_entry()
            try:
                health = await self._client().health()
            except PiMatrixError:
                return self.async_abort(reason="cannot_connect")
            await self.async_set_unique_id(health["unit_id"])
            self._abort_if_unique_id_mismatch()
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_TOKEN: token}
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
            return await self.async_step_pair()
        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={"name": self._title},
        )
