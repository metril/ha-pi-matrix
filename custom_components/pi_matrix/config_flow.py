"""Config flow (placeholder; the full flow arrives with the pairing task)."""

from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class PiMatrixConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1
