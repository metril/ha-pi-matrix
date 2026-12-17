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
CONF_LW_WEATHER = "lw_weather"
CONF_LW_LIGHTS = "lw_lights"
CONF_LW_MEDIA_PLAYERS = "lw_media_players"
CONF_LW_TIME_PRIMARY = "lw_time_primary"
CONF_LW_TIME_BACKUP = "lw_time_backup"
CONF_LW_DHCP_BACKUPS = "lw_dhcp_backups"
LW_MIN_API = 2
MAX_TIME_PRIMARY = 4
MAX_TIME_BACKUP = 8
MAX_ROTATION_WORLDS = 20
