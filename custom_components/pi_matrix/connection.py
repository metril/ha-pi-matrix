"""How to reach a unit: host, port and certificate checking (always HTTPS)."""

from collections.abc import Mapping
from typing import Any, NamedTuple

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_VERIFY_SSL

from .const import CONF_FINGERPRINT, DEFAULT_PORT


class Conn(NamedTuple):
    host: str
    port: int
    verify: bool
    fingerprint: str | None = None


def conn_of(data: Mapping[str, Any]) -> Conn:
    """Connection settings of an entry (they live in its data only)."""
    return Conn(
        str(data.get(CONF_HOST, "")),
        int(data.get(CONF_PORT, DEFAULT_PORT)),
        bool(data.get(CONF_VERIFY_SSL, True)),
        data.get(CONF_FINGERPRINT),
    )
