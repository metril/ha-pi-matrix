"""How to reach a unit: host, port, HTTPS and certificate checking.

Entries made before HTTPS existed have no `ssl` key and stay on plain HTTP. Options override
the entry's data (the options flow can change the scheme without re-pairing).
"""

from collections.abc import Mapping
from typing import Any, NamedTuple

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_SSL, CONF_VERIFY_SSL

from .const import CONF_FINGERPRINT, DEFAULT_PORT, DEFAULT_SSL_PORT


class Conn(NamedTuple):
    host: str
    port: int
    ssl: bool
    verify: bool
    fingerprint: str | None = None

    @property
    def scheme(self) -> str:
        return "https" if self.ssl else "http"


# Entry keys that describe the connection; options of these override the entry's data.
CONN_KEYS = (CONF_PORT, CONF_SSL, CONF_VERIFY_SSL, CONF_FINGERPRINT)


def default_port(use_ssl: bool) -> int:
    return DEFAULT_SSL_PORT if use_ssl else DEFAULT_PORT


def conn_of(data: Mapping[str, Any], options: Mapping[str, Any] | None = None) -> Conn:
    """Effective connection settings of an entry (`options` win over `data`)."""
    opt = options or {}

    def get(key: str, default: Any) -> Any:
        return opt.get(key, data.get(key, default))

    use_ssl = bool(get(CONF_SSL, False))
    return Conn(
        str(data.get(CONF_HOST, "")),
        int(get(CONF_PORT, default_port(use_ssl))),
        use_ssl,
        bool(get(CONF_VERIFY_SSL, True)),
        get(CONF_FINGERPRINT, None),
    )
