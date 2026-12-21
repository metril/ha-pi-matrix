"""Constants for the pi-matrix integration."""

DOMAIN = "pi_matrix"
DEFAULT_PORT = 80
DEFAULT_SSL_PORT = 443
# SHA-256 (hex) of the certificate trusted on first use, for entries that do not verify.
CONF_FINGERPRINT = "fingerprint"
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
# M4 role entities (single entity ids, or lists where the key is plural); never hard-code ids.
CONF_LW_WASHER_STATE = "lw_washer_state"
CONF_LW_WASHER_PROGRAM = "lw_washer_program"
CONF_LW_WASHER_ELAPSED = "lw_washer_elapsed"
CONF_LW_WASHER_REMAINING = "lw_washer_remaining"
CONF_LW_WASHER_TOTAL = "lw_washer_total"
CONF_LW_DRYER = "lw_dryer"
CONF_LW_AIR_INDOOR = "lw_air_indoor"
CONF_LW_AIR_OUTDOOR = "lw_air_outdoor"
CONF_LW_AIR_FAN = "lw_air_fan"
CONF_LW_HOUSE_W = "lw_house_w"
CONF_LW_CIRCUITS = "lw_circuits"
CONF_LW_UPS = "lw_ups"
CONF_LW_ON_BATTERY = "lw_on_battery"
CONF_LW_ALARM = "lw_alarm"
CONF_LW_LEAKS = "lw_leaks"
CONF_LW_GARAGE = "lw_garage"
CONF_LW_WINDOWS = "lw_windows"
CONF_LW_HVAC = "lw_hvac"
CONF_LW_CALENDARS = "lw_calendars"
CONF_LW_LUX = "lw_lux_sensor"
CONF_LW_LABELS = "lw_labels"
# M6 role entities (printer, vacuum); never hard-code ids.
CONF_LW_PRINTER_STATE = "lw_printer_state"
CONF_LW_PRINTER_STAGE = "lw_printer_stage"
CONF_LW_PRINTER_PROGRESS = "lw_printer_progress"
CONF_LW_PRINTER_REMAINING = "lw_printer_remaining"
CONF_LW_PRINTER_LAYER = "lw_printer_layer"
CONF_LW_PRINTER_LAYERS = "lw_printer_layers"
CONF_LW_PRINTER_NOZZLE = "lw_printer_nozzle"
CONF_LW_PRINTER_BED = "lw_printer_bed"
CONF_LW_PRINTER_ERROR = "lw_printer_error"
CONF_LW_PRINTER_THUMB = "lw_printer_thumbnail"
CONF_LW_VACUUM = "lw_vacuum"
CONF_LW_VACUUM_STATUS = "lw_vacuum_status"
CONF_LW_VACUUM_BATTERY = "lw_vacuum_battery"
CONF_LW_VACUUM_AREA = "lw_vacuum_area"
CONF_LW_VACUUM_TIME = "lw_vacuum_time"
CONF_LW_VACUUM_PROGRESS = "lw_vacuum_progress"
CONF_LW_VACUUM_ROOM = "lw_vacuum_room"
CONF_LW_VACUUM_ERROR = "lw_vacuum_error"
CONF_LW_VACUUM_DOCK_ERROR = "lw_vacuum_dock_error"
# M6 ride roles (stationary bike); never hard-code ids.
CONF_LW_RIDE_ACTIVE = "lw_ride_active"
CONF_LW_RIDE_POWER = "lw_ride_power"
CONF_LW_RIDE_CADENCE = "lw_ride_cadence"
CONF_LW_RIDE_SPEED = "lw_ride_speed"
CONF_LW_RIDE_DISTANCE = "lw_ride_distance"
CONF_LW_RIDE_CALORIES = "lw_ride_calories"
CONF_LW_RIDE_STARTED = "lw_ride_started"
CONF_LW_RIDE_PEAK = "lw_ride_peak"
CONF_LW_RIDE_FINAL_DISTANCE = "lw_ride_final_distance"
CONF_LW_RIDE_FINAL_CALORIES = "lw_ride_final_calories"
CONF_LW_MOSAIC_URL = "lw_mosaic_url"
CONF_LW_MOSAIC_GROUP = "lw_mosaic_group"
CONF_LW_MOSAIC_ENDPOINT = "lw_mosaic_endpoint"
CONF_LW_MOSAIC_KEY = "lw_mosaic_key"
CONF_LW_GAL_PALETTE = "lw_gallery_palette"
CONF_LW_GAL_DITHER = "lw_gallery_dither"
CONF_LW_GAL_PORTRAIT = "lw_gallery_portrait"
CONF_LW_GAL_AUTO_LEVELS = "lw_gallery_auto_levels"
CONF_LW_IMAGE_HOSTS = "lw_image_hosts"
LW_MIN_API = 2
MAX_TIME_PRIMARY = 4
MAX_TIME_BACKUP = 8
MAX_IMAGE_HOSTS = 8
MAX_ROTATION_WORLDS = 20

CONF_PROOF_SUPPORTED = "proof_supported"

# Entities moved to the unit's web UI only: their registry entries are removed at setup.
REMOVED_ENTITY_KEYS: dict[str, tuple[str, ...]] = {
    # Replaced by the preview camera.
    "image": ("preview",),
    "select": (
        "lw_temp_unit",
        "lw_media_player",
        "lw_gallery_landscape",
        "lw_gallery_bar_fill",
        "lw_gallery_focus",
        "lw_gallery_dither",
        "lw_gallery_motion",
        "lw_gallery_crop_aspect",
        "lw_gallery_style",
        "lw_gallery_downscale",
        "lw_gallery_tone_map",
        "lw_gallery_look",
        "lw_clock_colon",
        "strip_sample_region",
        "strip_sample_method",
    ),
    "switch": (
        "auto_update",
        "power_limiter",
        "panel_reinit",
        "lw_adaptive_floor",
        "lw_ptp",
        "lw_clock_h12",
        "lw_clock_lead0",
        "lw_clock_seconds",
    ),
    "button": (
        "lw_gallery_reset",
        "lw_test_card",
        "lw_next_scene",
        "lw_pause_events",
        "lw_resume_events",
    ),
    "sensor": ("lw_events_paused_until",),
    "number": (
        "brightness_cap",
        "lw_lux_low",
        "lw_lux_high",
        "lw_gallery_landscape_threshold",
        "lw_gallery_bar_darken",
        "lw_gallery_dither_strength",
        "lw_gallery_min_hold_s",
        "lw_gallery_motion_speed",
        "lw_gallery_brightness",
        "lw_gallery_contrast",
        "lw_gallery_saturation",
        "lw_gallery_warmth",
        "lw_gallery_tint",
        "lw_gallery_sharpen",
        "lw_gallery_colors",
        "lw_gallery_auto_levels_strength",
        "lw_gallery_highlight_rolloff",
        "lw_gallery_display_black_l",
        "lw_gallery_reflectance",
        "lw_gallery_peak",
        "lw_dryer_typical_min",
        "lw_ride_ftp_w",
        "strip_saturation",
        "strip_smoothing",
        "lw_pause_minutes",
    ),
}
