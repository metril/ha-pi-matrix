"""Constants for the pi-matrix integration."""

DOMAIN = "pi_matrix"
DEFAULT_PORT = 8080
ZEROCONF_TYPE = "_pi-matrix._tcp.local."
API_BASE = "/api/v1"
REQUEST_TIMEOUT = 10
WS_IDLE_TIMEOUT = 75  # Pi pings every 30 s
SETUP_TIMEOUT = 10
CONF_INFO_ENTITIES = "info_entities"
MAX_INFO_ENTITIES = 64
