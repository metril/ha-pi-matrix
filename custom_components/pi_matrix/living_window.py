"""Living Window: settings access and the HA -> unit state forwarder."""

import asyncio
import logging
import math
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfArea,
    UnitOfLength,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    AreaConverter,
    DistanceConverter,
    DurationConverter,
    SpeedConverter,
    TemperatureConverter,
)

from .api import PiMatrixError
from .const import (
    CONF_LW_AIR_FAN,
    CONF_LW_AIR_INDOOR,
    CONF_LW_AIR_OUTDOOR,
    CONF_LW_ALARM,
    CONF_LW_CALENDARS,
    CONF_LW_CIRCUITS,
    CONF_LW_DRYER,
    CONF_LW_GARAGE,
    CONF_LW_HOUSE_W,
    CONF_LW_HVAC,
    CONF_LW_LABELS,
    CONF_LW_LEAKS,
    CONF_LW_LIGHTS,
    CONF_LW_LUX,
    CONF_LW_MEDIA_PLAYERS,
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
    LW_MIN_API,
)
from .coordinator import PiMatrixCoordinator
from .services import _fetch_image

_LOGGER = logging.getLogger(__name__)
_mono = time.monotonic

DEBOUNCE_S = 1.0
FULL_EVERY = timedelta(minutes=15)
KEEPALIVE_EVERY = timedelta(seconds=60)
KEEPALIVE_BLOCKS = ("energy", "house", "ambient")
# The unit drops the ride block after 10 s, so it is refreshed every 4 s while a ride is on.
RIDE_KEEPALIVE_EVERY = timedelta(seconds=4)
# The FTP estimate is read back every 15th keepalive (a minute) during a ride, and 2 s after it ends.
RIDE_EST_EVERY = 15
RIDE_END_READ_S = 2.0
LUX_MIN_GAP_S = 30.0
# The unit sends no settings event, so settings edited on the unit are re-read at most this often.
SETTINGS_REFRESH_S = 45.0
FORECAST_EVERY = timedelta(minutes=30)
CALENDAR_EVERY = timedelta(minutes=5)
CALENDAR_WINDOW = timedelta(hours=24)
MAX_LIST = 8
MAX_STR = 64
HOURLY_MAX = 8
ART_MAX = 4 << 20
ART_RETRY_S = 30.0
SEEK_S = 5.0
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN, None, "")
_COMPASS = {
    name: i * 22.5
    for i, name in enumerate(
        [
            "N",
            "NNE",
            "NE",
            "ENE",
            "E",
            "ESE",
            "SE",
            "SSE",
            "S",
            "SSW",
            "SW",
            "WSW",
            "W",
            "WNW",
            "NW",
            "NNW",
        ]
    )
}


def supported(coordinator: PiMatrixCoordinator) -> bool:
    return int(coordinator.capabilities.get("api_version") or 0) >= LW_MIN_API


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except TypeError, ValueError:
        return None


def lux_block(state: State | None) -> dict[str, float] | None:
    """`ambient{lux}` from an illuminance sensor; None while unavailable or non-numeric."""
    n = _num(state.state) if state is not None else None
    if n is None or not math.isfinite(n):
        return None
    return {"lux": max(0.0, round(n, 1))}


def pick_player(states: list[State | None]) -> State | None:
    """The first playing player in priority order, else the first one that is available."""
    live = [s for s in states if s is not None and s.state not in _BAD]
    return next((s for s in live if s.state == "playing"), live[0] if live else None)


def _str(v: Any) -> str:
    return str(v)[:MAX_STR] if v not in (None, "") else ""


def _iso(v: Any) -> str | None:
    if not isinstance(v, datetime):
        return None
    return dt_util.as_utc(v).strftime("%Y-%m-%dT%H:%M:%SZ")


def art_key(state: State | None) -> tuple[str, str] | None:
    """Identity of the art of a playing player; None when it is not playing or has none."""
    if state is None or state.state != "playing":
        return None
    a = state.attributes
    pic = a.get("media_image_hash") or a.get("entity_picture")
    return (state.entity_id, str(pic)) if pic else None


def media_block(state: State | None, art_rev: int | None) -> dict[str, Any] | None:
    """`media{}` from a player; None when there is no available player."""
    if state is None:
        return None
    a = state.attributes
    blk: dict[str, Any] = {
        "state": state.state,
        "title": _str(a.get("media_title")),
        "artist": _str(a.get("media_artist") or a.get("media_album_artist")),
    }
    if album := _str(a.get("media_album_name")):
        blk["album"] = album
    if (dur := _num(a.get("media_duration"))) is not None:
        blk["duration_s"] = max(0.0, dur)
    if (pos := _num(a.get("media_position"))) is not None:
        blk["position_s"] = max(0.0, pos)
        if at := _iso(a.get("media_position_updated_at")):
            blk["position_at"] = at
    if art_rev is not None:
        blk["art_rev"] = art_rev
    return blk


def _conv(conv: Any, v: Any, unit: str | None, to: str) -> float | None:
    n = _num(v)
    if n is None:
        return None
    if unit and unit != to:
        try:
            n = conv.convert(n, unit, to)
        except HomeAssistantError, ValueError:
            return None
    return round(n, 1)


def _bearing(v: Any) -> float | None:
    if isinstance(v, str):
        return _COMPASS.get(v.upper())
    return _num(v)


def _units(attrs: Any, default_temp: str) -> tuple[str, str]:
    return (
        attrs.get("temperature_unit") or default_temp,
        attrs.get("wind_speed_unit") or UnitOfSpeed.KILOMETERS_PER_HOUR,
    )


def _cond(v: Any) -> str | None:
    return None if v in _BAD else str(v)[:64]


def hourly_item(f: dict[str, Any], t_unit: str, w_unit: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "condition": _cond(f.get("condition")),
        "temp_c": _conv(
            TemperatureConverter,
            f.get("temperature"),
            t_unit,
            UnitOfTemperature.CELSIUS,
        ),
        "wind_mph": _conv(
            SpeedConverter, f.get("wind_speed"), w_unit, UnitOfSpeed.MILES_PER_HOUR
        ),
        "precip_prob": _num(f.get("precipitation_probability")),
    }
    if isinstance(f.get("datetime"), str):
        item["t"] = f["datetime"]
    return item


def _local_date(f: dict[str, Any]):
    dt = dt_util.parse_datetime(f["datetime"]) if f.get("datetime") else None
    return dt_util.as_local(dt).date() if dt else None


def weather_block(
    state: State | None,
    hourly: list[dict[str, Any]],
    daily: list[dict[str, Any]],
    default_temp: str,
    now: datetime,
) -> dict[str, Any] | None:
    """Normalize a weather entity (+ cached forecasts) to the unit's block."""
    if state is None or state.state in _BAD:
        return None
    a = state.attributes
    t_unit, w_unit = _units(a, default_temp)
    to_c = lambda v: _conv(TemperatureConverter, v, t_unit, UnitOfTemperature.CELSIUS)
    block: dict[str, Any] = {
        "condition": _cond(state.state),
        "temp_c": to_c(a.get("temperature")),
        "wind_mph": _conv(
            SpeedConverter, a.get("wind_speed"), w_unit, UnitOfSpeed.MILES_PER_HOUR
        ),
        "wind_bearing": _bearing(a.get("wind_bearing")),
    }
    today = dt_util.as_local(now).date()
    by_day = {d: f for f in daily if (d := _local_date(f)) is not None}
    if (t := by_day.get(today)) is not None:
        block["today"] = {
            "hi_c": to_c(t.get("temperature")),
            "lo_c": to_c(t.get("templow")),
        }
    if (tm := by_day.get(today + timedelta(days=1))) is not None:
        block["tomorrow"] = {
            "condition": _cond(tm.get("condition")),
            "hi_c": to_c(tm.get("temperature")),
        }
    cutoff = now - timedelta(hours=1)
    items = []
    for f in hourly:
        dt = dt_util.parse_datetime(f["datetime"]) if f.get("datetime") else None
        if dt is None or dt < cutoff:
            continue
        items.append(hourly_item(f, t_unit, w_unit))
        if len(items) >= HOURLY_MAX:
            break
    if items:
        block["hourly"] = items
    return block


def lights_value(state: State | None) -> bool | None:
    if state is None:
        return None
    return {STATE_ON: True, STATE_OFF: False}.get(state.state)


def _name(state: State | None, fallback: str) -> str:
    name = state.attributes.get("friendly_name") if state else None
    return str(name or fallback)


LABEL_MAX = 5
INITIAL_MAX = 2
_VOWELS = frozenset("AEIOU")
UPS_SIBLINGS = {
    "charge": ("battery_charge", "battery_level"),
    "load": ("ups_load", "load"),
    "runtime": ("battery_runtime", "runtime_remaining"),
}


def _abbrev(word: str) -> str:
    """First letter plus following consonants, at most 3 letters."""
    w = word.upper()
    if len(w) <= 3:
        return w
    out = w[0] + "".join(c for c in w[1:] if c not in _VOWELS)[:2]
    for c in w[1:]:
        if len(out) >= 3:
            break
        if c in _VOWELS:
            out += c
    return out


def default_label(name: str) -> str:
    """Short label: abbreviated leading word plus the first number ("SRV1")."""
    letters = re.search(r"[A-Za-z]+", name)
    digits = re.search(r"\d+", name)
    num = digits.group()[:2] if digits else ""
    word = _abbrev(letters.group()) if letters else ""
    return (word[: LABEL_MAX - len(num)] + num) or name[:LABEL_MAX].upper()


def default_initials(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name)[:2]
    return "".join(w[0] for w in words).upper() or "?"


def _unique(label: str, taken: set[str], limit: int) -> str:
    out, n = label, 1
    while out in taken:
        n += 1
        out = label[: limit - len(str(n))] + str(n)
    taken.add(out)
    return out


def assign_labels(
    entries: list[tuple[str, State | None]],
    overrides: dict[str, str],
    make: Callable[[str], str],
    limit: int,
) -> list[str]:
    """Labels (<= limit chars) per entry: user override or default, unique."""
    taken: set[str] = set()
    out: list[str | None] = []
    for e, _ in entries:
        o = str(overrides.get(e) or "").strip().upper()[:limit]
        if o:
            taken.add(o)
            out.append(o)
        else:
            out.append(None)
    res: list[str] = []
    for (e, s), o in zip(entries, out, strict=True):
        if o is not None:
            res.append(o)
            continue
        res.append(_unique(make(_name(s, e.split(".", 1)[-1]))[:limit], taken, limit))
    return res


def _onoff(state: State | None, on: tuple[str, ...] = (STATE_ON,)) -> bool | None:
    if state is None or state.state in _BAD:
        return None
    return state.state in on


def _text(state: State | None) -> str | None:
    if state is None or state.state in _BAD:
        return None
    return str(state.state)[:MAX_STR]


def _number(state: State | None) -> float | None:
    return None if state is None else _num(state.state)


def _duration(state: State | None, to: str) -> float | None:
    if state is None:
        return None
    return _conv(
        DurationConverter,
        state.state,
        state.attributes.get("unit_of_measurement"),
        to,
    )


def washer_block(
    state: State | None,
    program: State | None,
    elapsed: State | None,
    remaining: State | None,
    total: State | None,
) -> dict[str, Any]:
    prog = _text(program)
    return {
        "state": _text(state),
        "program": prog,
        "elapsed_s": _duration(elapsed, "s"),
        "time_remaining_min": _duration(remaining, "min"),
        "total_min": _duration(total, "min"),
    }


def dryer_block(state: State | None) -> dict[str, Any]:
    running = _onoff(state)
    since = state.last_changed.isoformat() if state and running else None
    return {"running": running, "since": since}


_NO_ERROR = frozenset({"none", "ok", "normal", "no_error", "0"})
PRINTER_STATES = {
    "prepare": "prepare",
    "slicing": "prepare",
    "running": "printing",
    "printing": "printing",
    "pause": "paused",
    "paused": "paused",
    "finish": "finish",
    "finished": "finish",
    "failed": "failed",
    "error": "failed",
}
VACUUM_STATES = {"docked", "cleaning", "returning", "idle", "paused", "error"}
# Status enum -> (activity, vacuum state used when the vacuum entity itself is not set).
VACUUM_STATUS = {
    "cleaning": (None, "cleaning"),
    "segment_cleaning": ("segment", "cleaning"),
    "zoned_cleaning": ("segment", "cleaning"),
    "spot_cleaning": ("segment", "cleaning"),
    "returning_home": (None, "returning"),
    "going_to_wash_the_mop": ("going_wash", "returning"),
    "charging": ("charging", "docked"),
    "charging_complete": ("charging", "docked"),
    "emptying_the_bin": ("emptying", "docked"),
    "washing_the_mop": ("washing_mop", "docked"),
    "paused": (None, "paused"),
    "error": (None, "error"),
}


def _ok_text(state: State | None) -> str | None:
    """Free text, or None while the sensor is unavailable or reads a no-error word."""
    t = _text(state)
    return None if t is None or t.strip().lower() in _NO_ERROR else t


def _minutes_to(state: State | None, to: str) -> float | None:
    """A duration whose unit defaults to minutes when the sensor has none."""
    if state is None:
        return None
    return _conv(
        DurationConverter,
        state.state,
        state.attributes.get("unit_of_measurement") or "min",
        to,
    )


def _temp(state: State | None, default_unit: str) -> float | None:
    """Celsius from the sensor's own unit (the unit system's when it has none)."""
    if state is None:
        return None
    return _conv(
        TemperatureConverter,
        state.state,
        state.attributes.get("unit_of_measurement") or default_unit,
        UnitOfTemperature.CELSIUS,
    )


def printer_block(
    state: State | None,
    stage: State | None,
    progress: State | None,
    remaining: State | None,
    layer: State | None,
    layers: State | None,
    nozzle: State | None,
    bed: State | None,
    error: State | None,
    default_temp: str,
    thumb_rev: int | None = None,
) -> dict[str, Any] | None:
    """`printer{}`; None while the state sensor is unavailable or has no job (idle)."""
    if state is None or state.state in _BAD:
        return None
    st = PRINTER_STATES.get(state.state.lower())
    if st is None:
        return None
    blk: dict[str, Any] = {
        "state": st,
        "progress_pct": _number(progress),
        "eta_s": _minutes_to(remaining, "s"),
        "layer": _number(layer),
        "layers": _number(layers),
        "nozzle_c": _temp(nozzle, default_temp),
        "bed_c": _temp(bed, default_temp),
        "stage": _text(stage),
        "error": _ok_text(error),
    }
    if thumb_rev is not None:
        blk["thumb_rev"] = thumb_rev
    return blk


def vacuum_block(
    vacuum: State | None,
    status: State | None,
    battery: State | None,
    area: State | None,
    time: State | None,
    progress: State | None,
    room: State | None,
    error: State | None,
    dock_error: State | None,
) -> dict[str, Any] | None:
    """`vacuum{}`; None while neither the vacuum nor its status is available."""
    stat = (
        status.state.lower()
        if status is not None and status.state not in _BAD
        else None
    )
    activity, derived = VACUUM_STATUS.get(stat or "", (None, None))
    state = None
    if vacuum is not None and vacuum.state not in _BAD:
        state = vacuum.state.lower() if vacuum.state.lower() in VACUUM_STATES else None
    else:
        # Not set, or a brief unavailable blip: fall back to the status sensor.
        state = derived or ("idle" if stat and vacuum is None else None)
    if state is None:
        return None
    pct = _number(battery)
    if pct is None and vacuum is not None:
        pct = _num(vacuum.attributes.get("battery_level"))
    sq_m = None
    if area is not None:
        sq_m = _conv(
            AreaConverter,
            area.state,
            area.attributes.get("unit_of_measurement") or UnitOfArea.SQUARE_METERS,
            UnitOfArea.SQUARE_METERS,
        )
    return {
        "state": state,
        "activity": activity,
        "battery_pct": pct,
        "area_m2": sq_m,
        "clean_min": _minutes_to(time, "min"),
        "progress_pct": _number(progress),
        "room": _text(room),
        "error": _ok_text(error) or _ok_text(dock_error),
    }


def _unit_conv(state: State | None, conv: Any, to: str) -> float | None:
    """A reading converted to `to` from the entity's own unit (taken as `to` when it has none)."""
    if state is None or state.state in _BAD:
        return None
    return _conv(conv, state.state, state.attributes.get("unit_of_measurement"), to)


def _started_iso(state: State | None) -> str | None:
    """RFC 3339 UTC from an input_datetime (date and time in the HA time zone, or time only)."""
    if state is None or state.state in _BAD:
        return None
    if (dt := dt_util.parse_datetime(state.state)) is not None:
        return _iso(dt_util.as_utc(dt))
    if (t := dt_util.parse_time(state.state)) is not None:
        now = dt_util.now()
        dt = now.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
        return _iso(dt - timedelta(days=1) if dt > now else dt)
    return None


def ride_block(
    active: State | None,
    power: State | None,
    cadence: State | None,
    speed: State | None,
    distance: State | None,
    calories: State | None,
    started: State | None,
    peak: State | None,
    final_distance: State | None,
    final_calories: State | None,
) -> dict[str, Any] | None:
    """`ride{}`; None while the active flag is not set or unavailable.

    `active` comes only from that flag. Idle bike sensors read unknown, which stays null (never 0).
    Speed and distance are converted to km/h and km from the entity's unit. `started` is read only
    while active (it is never reset). When the flag is off, the final distance and calories (a value
    above 0) replace the live ones, because the live sensors have gone unknown by then.
    """
    if active is None or active.state in _BAD:
        return None
    on = active.state == STATE_ON
    blk: dict[str, Any] = {
        "active": on,
        "watts": _number(power),
        "cadence_rpm": _number(cadence),
        "speed_kph": _unit_conv(speed, SpeedConverter, UnitOfSpeed.KILOMETERS_PER_HOUR),
        "distance_km": _unit_conv(distance, DistanceConverter, UnitOfLength.KILOMETERS),
        "kcal": _number(calories),
        "peak_w": _number(peak),
    }
    if on:
        if (iso := _started_iso(started)) is not None:
            blk["started"] = iso
        return blk
    # The final distance shares the live sensor's unit when it has none of its own.
    fd = None
    if final_distance is not None and final_distance.state not in _BAD:
        unit = final_distance.attributes.get("unit_of_measurement") or (
            distance.attributes.get("unit_of_measurement") if distance else None
        )
        fd = _conv(
            DistanceConverter, final_distance.state, unit, UnitOfLength.KILOMETERS
        )
    if fd:
        blk["distance_km"] = fd
    if (fc := _number(final_calories)) and fc > 0:
        blk["kcal"] = fc
    return blk


def air_block(
    indoor: State | None, outdoor: State | None, fan: State | None
) -> dict[str, Any]:
    pct: float | None = None
    preset: str | None = None
    if fan is not None and fan.state not in _BAD:
        preset = fan.attributes.get("preset_mode")
        preset = str(preset)[:MAX_STR] if preset else None
        pct = 0.0 if fan.state == STATE_OFF else _num(fan.attributes.get("percentage"))
    return {
        "indoor_pm25": _number(indoor),
        "outdoor_pm25": _number(outdoor),
        "fan_pct": pct,
        "preset": preset,
        "filter_pct": None,
    }


def ups_item(
    state: State | None,
    eid: str,
    label: str | None = None,
    sib: dict[str, State | None] | None = None,
) -> dict[str, Any]:
    """One UPS from a NUT status sensor (OL/OB) or a numeric charge sensor.

    NUT exposes charge, load and runtime as sibling sensors of the same
    device; `sib` carries their states (attributes are the fallback).
    """
    a = state.attributes if state else {}
    sib = sib or {}
    charge = _number(state)
    on_battery: bool | None = None
    if state is not None and state.state not in _BAD and charge is None:
        on_battery = "OB" in state.state.upper().split()
    if charge is None:
        charge = _number(sib.get("charge"))
    if charge is None:
        charge = _num(a.get("battery_charge"))
    load = _number(sib.get("load"))
    if load is None:
        load = _num(a.get("ups_load"))
    rt = sib.get("runtime")
    runtime = (
        _conv(
            DurationConverter,
            rt.state,
            rt.attributes.get("unit_of_measurement") or "s",
            "min",
        )
        if rt is not None
        else None
    )
    if runtime is None:
        runtime = _duration_attr(a.get("battery_runtime"))
    if on_battery is False and runtime == 0:
        runtime = None  # some UPSes report 0 on mains
    return {
        "name": label or default_label(_name(state, eid.split(".", 1)[-1])),
        "charge_pct": charge,
        "load_pct": load,
        "runtime_min": runtime,
        "on_battery": on_battery,
    }


def _duration_attr(v: Any) -> float | None:
    n = _num(v)
    return None if n is None else round(n / 60, 1)  # NUT reports seconds


def energy_block(
    house: State | None,
    circuits: list[tuple[str, State | None]],
    ups: list[tuple[str, State | None]],
    on_battery: State | None,
    labels: dict[str, str] | None = None,
    siblings: dict[str, dict[str, State | None]] | None = None,
) -> dict[str, Any]:
    labels = labels or {}
    siblings = siblings or {}
    ups = ups[:MAX_LIST]
    circuits = circuits[:MAX_LIST]
    ups_labels = assign_labels(ups, labels, default_label, LABEL_MAX)
    items = [
        ups_item(s, e, lbl, siblings.get(e))
        for (e, s), lbl in zip(ups, ups_labels, strict=True)
    ]
    any_ob = _onoff(on_battery)
    if any_ob is None and items:
        flags = [i["on_battery"] for i in items if i["on_battery"] is not None]
        any_ob = any(flags) if flags else None
    c_labels = assign_labels(circuits, labels, default_label, LABEL_MAX)
    return {
        "house_w": _number(house),
        "circuits": [
            {"key": f"c{i + 1}", "label": lbl, "w": _number(s)}
            for i, ((_, s), lbl) in enumerate(zip(circuits, c_labels, strict=True))
        ],
        "ups": items,
        "on_battery_any": any_ob,
        "history_48": [],
    }


def house_block(
    alarm: State | None,
    leaks: list[tuple[str, State | None]],
    garage: list[tuple[str, State | None]],
    windows: list[tuple[str, State | None]],
    hvac: State | None,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    def label(e: str, s: State | None) -> str:
        return _name(s, e.split(".", 1)[-1])[:MAX_STR]

    hvac_running: bool | None = None
    if hvac is not None and hvac.state not in _BAD:
        action = hvac.attributes.get("hvac_action")
        hvac_running = (
            action in ("heating", "cooling")
            if action
            else hvac.state in (STATE_ON, "heat", "cool", "heat_cool")
        )
    return {
        "alarm": _text(alarm),
        "leaks": [
            {"label": label(e, s), "wet": _onoff(s)} for e, s in leaks[:MAX_LIST]
        ],
        "garage": [
            {
                "label": label(e, s),
                "open": _onoff(s, (STATE_ON, "open", "opening")),
                "since": s.last_changed.isoformat()
                if s is not None and s.state in (STATE_ON, "open", "opening")
                else None,
            }
            for e, s in garage[:MAX_LIST]
        ],
        "windows": [
            {
                "label": label(e, s),
                "initial": ini,
                "open": _onoff(s, (STATE_ON, "open")),
            }
            for (e, s), ini in zip(
                windows[:MAX_LIST],
                assign_labels(
                    windows[:MAX_LIST], labels or {}, default_initials, INITIAL_MAX
                ),
                strict=True,
            )
        ],
        "hvac_running": hvac_running,
    }


def _event_time(v: Any) -> tuple[str, bool] | None:
    """Return (RFC 3339 or date string, all_day)."""
    if isinstance(v, datetime):
        return dt_util.as_local(v).isoformat(), False
    if isinstance(v, date):
        return v.isoformat(), True
    if not isinstance(v, str) or not v:
        return None
    if "T" not in v and " " not in v:
        return v[:10], True
    dt = dt_util.parse_datetime(v)
    if dt is None:
        return None
    return dt_util.as_local(dt).isoformat(), False


def calendar_block(events: list[dict[str, Any]]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for ev in events:
        start = _event_time(ev.get("start"))
        end = _event_time(ev.get("end"))
        if start is None or end is None:
            continue
        out.append(
            {
                "title": str(ev.get("summary") or "")[:MAX_STR],
                "start": start[0],
                "end": end[0],
                "all_day": start[1],
            }
        )
    out.sort(key=lambda e: e["start"])
    return {"events": out[:MAX_LIST]}


class LivingWindow:
    """LwSettings cache plus the forwarder (only when entities are configured)."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: PiMatrixCoordinator,
        options: dict[str, Any],
    ) -> None:
        self.hass = hass
        self._c = coordinator
        self.weather_id: str | None = options.get(CONF_LW_WEATHER) or None
        self.lights_id: str | None = options.get(CONF_LW_LIGHTS) or None
        self.options = options
        self._roles = self._role_map(options)
        self._labels: dict[str, str] = dict(options.get(CONF_LW_LABELS) or {})
        self._ups_sib: dict[str, dict[str, str]] = {}
        self.settings: dict[str, Any] = {}
        self.pause_minutes = 30  # length of the next "pause events" press
        self._cal_events: list[dict[str, Any]] = []
        self._boot_id: str | None = None
        self._lock = asyncio.Lock()
        self._settings_at = -SETTINGS_REFRESH_S
        self._unsubs: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task] = set()
        self._timer: Callable[[], None] | None = None
        self._dirty: set[str] = set()
        self._hourly: list[dict[str, Any]] = []
        self._daily: list[dict[str, Any]] = []
        self._last_condition: str | None = None
        self._lux_last: float | None = None
        self._lux_timer: Callable[[], None] | None = None
        self._art_lock = asyncio.Lock()
        self._art_key: tuple[str, str] | None = None
        self._art_rev: int | None = None
        self._art_fail: tuple[tuple[str, str], float] | None = None
        self._thumb_lock = asyncio.Lock()
        self._thumb_key: tuple[str, str] | None = None
        self._thumb_rev: int | None = None
        self._thumb_fail: tuple[tuple[str, str], float] | None = None
        self._ride_ticks = 0
        self._ride_sent_active: bool | None = None
        self._ride_read: Callable[[], None] | None = None
        # The unit's estimated FTP (W) of the current or last ride, read from /lw/state.
        self.est_ftp_w: int | None = None
        self._media_sig: tuple | None = None
        self._media_pos: tuple[float, datetime] | None = None

    @staticmethod
    def _role_map(o: dict[str, Any]) -> dict[str, list[str]]:
        def one(key: str) -> list[str]:
            return [o[key]] if o.get(key) else []

        def many(key: str) -> list[str]:
            return [e for e in (o.get(key) or []) if e][:MAX_LIST]

        return {
            "washer": [
                *one(CONF_LW_WASHER_STATE),
                *one(CONF_LW_WASHER_PROGRAM),
                *one(CONF_LW_WASHER_ELAPSED),
                *one(CONF_LW_WASHER_REMAINING),
                *one(CONF_LW_WASHER_TOTAL),
            ],
            "dryer": one(CONF_LW_DRYER),
            "air": [
                *one(CONF_LW_AIR_INDOOR),
                *one(CONF_LW_AIR_OUTDOOR),
                *one(CONF_LW_AIR_FAN),
            ],
            "energy": [
                *one(CONF_LW_HOUSE_W),
                *many(CONF_LW_CIRCUITS),
                *many(CONF_LW_UPS),
                *one(CONF_LW_ON_BATTERY),
            ],
            "house": [
                *one(CONF_LW_ALARM),
                *many(CONF_LW_LEAKS),
                *many(CONF_LW_GARAGE),
                *many(CONF_LW_WINDOWS),
                *one(CONF_LW_HVAC),
            ],
            "calendar": many(CONF_LW_CALENDARS),
            "ambient": one(CONF_LW_LUX),
            "media": many(CONF_LW_MEDIA_PLAYERS),
            "printer": [
                *one(CONF_LW_PRINTER_STATE),
                *one(CONF_LW_PRINTER_STAGE),
                *one(CONF_LW_PRINTER_PROGRESS),
                *one(CONF_LW_PRINTER_REMAINING),
                *one(CONF_LW_PRINTER_LAYER),
                *one(CONF_LW_PRINTER_LAYERS),
                *one(CONF_LW_PRINTER_NOZZLE),
                *one(CONF_LW_PRINTER_BED),
                *one(CONF_LW_PRINTER_ERROR),
                *one(CONF_LW_PRINTER_THUMB),
            ],
            "vacuum": [
                *one(CONF_LW_VACUUM),
                *one(CONF_LW_VACUUM_STATUS),
                *one(CONF_LW_VACUUM_BATTERY),
                *one(CONF_LW_VACUUM_AREA),
                *one(CONF_LW_VACUUM_TIME),
                *one(CONF_LW_VACUUM_PROGRESS),
                *one(CONF_LW_VACUUM_ROOM),
                *one(CONF_LW_VACUUM_ERROR),
                *one(CONF_LW_VACUUM_DOCK_ERROR),
            ],
            "ride": [
                *one(CONF_LW_RIDE_ACTIVE),
                *one(CONF_LW_RIDE_POWER),
                *one(CONF_LW_RIDE_CADENCE),
                *one(CONF_LW_RIDE_SPEED),
                *one(CONF_LW_RIDE_DISTANCE),
                *one(CONF_LW_RIDE_CALORIES),
                *one(CONF_LW_RIDE_STARTED),
                *one(CONF_LW_RIDE_PEAK),
                *one(CONF_LW_RIDE_FINAL_DISTANCE),
                *one(CONF_LW_RIDE_FINAL_CALORIES),
            ],
        }

    def _find_ups_siblings(self) -> dict[str, dict[str, str]]:
        """Charge/load/runtime sensors on the same device as each UPS entity."""
        reg = er.async_get(self.hass)
        out: dict[str, dict[str, str]] = {}
        for eid in self.options.get(CONF_LW_UPS) or []:
            ent = reg.async_get(eid) if eid else None
            if ent is None or not ent.device_id:
                continue
            found: dict[str, str] = {}
            for cand in er.async_entries_for_device(reg, ent.device_id):
                if cand.entity_id == eid or cand.domain != "sensor":
                    continue
                oid = cand.entity_id.split(".", 1)[1]
                oname = re.sub(r"\W+", "_", (cand.original_name or "").lower()).strip(
                    "_"
                )
                dclass = cand.device_class or cand.original_device_class
                if not dclass:
                    st = self.hass.states.get(cand.entity_id)
                    dclass = st.attributes.get("device_class") if st else None
                for kind, keys in UPS_SIBLINGS.items():
                    if kind in found:
                        continue
                    if (
                        kind == "charge"
                        and dclass == "battery"
                        or any(
                            cand.translation_key == k
                            or oname == k
                            or oid == k
                            or oid.endswith("_" + k)
                            for k in keys
                        )
                    ):
                        found[kind] = cand.entity_id
            if found:
                out[eid] = found
        return out

    def _ups_states(self) -> dict[str, dict[str, State | None]]:
        return {
            e: {k: self.hass.states.get(sid) for k, sid in sib.items()}
            for e, sib in self._ups_sib.items()
        }

    def _st(self, key: str) -> State | None:
        eid = self.options.get(key)
        return self.hass.states.get(eid) if eid else None

    def _sts(self, key: str) -> list[tuple[str, State | None]]:
        ids = [e for e in (self.options.get(key) or []) if e][:MAX_LIST]
        return [(e, self.hass.states.get(e)) for e in ids]

    @property
    def _client(self):
        return self._c.client

    @property
    def enabled(self) -> bool | None:
        return self.settings.get("enabled") if self.settings else None

    @property
    def forwarding(self) -> bool:
        return True  # at least the site and units are always forwarded

    @property
    def media_players(self) -> list[str]:
        """Ordered media players; the first one playing wins."""
        entry = self._c.config_entry
        return list(entry.options.get(CONF_LW_MEDIA_PLAYERS) or [])

    @property
    def temp_unit(self) -> str:
        """HA's unit system, pushed to the device so `auto` can follow it."""
        return (
            "f"
            if self.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
            else "c"
        )

    def _spawn(self, coro) -> None:
        task = self.hass.async_create_background_task(coro, "pi_matrix living window")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def async_start(self) -> None:
        self._unsubs.append(self._c.async_add_full_listener(self._on_full))
        self._unsubs.append(self._c.async_add_listener(self._on_coordinator))
        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._on_core_config)
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._tick_full, FULL_EVERY)
        )
        if any(self._roles[b] for b in KEEPALIVE_BLOCKS):
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_keepalive, KEEPALIVE_EVERY
                )
            )
        if self._roles["ride"]:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_ride, RIDE_KEEPALIVE_EVERY
                )
            )
        self._ups_sib = self._find_ups_siblings()
        self._roles["energy"].extend(
            sid for sib in self._ups_sib.values() for sid in sib.values()
        )
        role_ids = {e for es in self._roles.values() for e in es}
        ids = [i for i in (self.weather_id, self.lights_id, *sorted(role_ids)) if i]
        if self._roles["calendar"]:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_calendar, CALENDAR_EVERY
                )
            )
        if ids:
            self._unsubs.append(
                async_track_state_change_event(self.hass, ids, self._on_state_change)
            )
        if self.weather_id:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._tick_forecast, FORECAST_EVERY
                )
            )
        self._on_full()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._timer:
            self._timer()
            self._timer = None
        if self._lux_timer:
            self._lux_timer()
            self._lux_timer = None
        if self._ride_read:
            self._ride_read()
            self._ride_read = None
        self._dirty.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # settings ---------------------------------------------------------------

    @callback
    def _on_coordinator(self) -> None:
        """Pick up settings changed on the unit, throttled and never overlapping."""
        if self._lock.locked() or _mono() - self._settings_at < SETTINGS_REFRESH_S:
            return
        self._settings_at = _mono()
        self._spawn(self._background_refresh())

    async def _background_refresh(self) -> None:
        try:
            async with self._lock:
                await self.async_refresh_settings()
        except PiMatrixError as err:
            _LOGGER.debug("Living Window settings refresh failed: %s", err)

    async def async_refresh_settings(self) -> dict[str, Any]:
        self.settings = dict(await self._client.lw_settings())
        self._settings_at = _mono()
        self._c.async_update_listeners()
        return self.settings

    async def async_update_settings(self, **changes: Any) -> None:
        """Read-modify-write the full LwSettings."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            cur.update(changes)
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    async def async_update_gallery(self, **changes: Any) -> None:
        """Read-modify-write gallery fields (GET first, so nothing else is clobbered)."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            cur["gallery"] = {**(cur.get("gallery") or {}), **changes}
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    async def async_reset_gallery(self) -> None:
        """Put every gallery setting back to its default."""
        async with self._lock:
            self.settings = dict(await self._client.reset_lw_gallery())  # type: ignore[arg-type]
        self._c.async_update_listeners()

    @property
    def gallery(self) -> dict[str, Any]:
        return self.settings.get("gallery") or {}

    async def async_update_block(self, block: str, **changes: Any) -> None:
        """Read-modify-write fields of a settings block such as `night` or `clock`."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            cur[block] = {**(cur.get(block) or {}), **changes}
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    def block(self, name: str) -> dict[str, Any]:
        return self.settings.get(name) or {}

    async def async_update_floor(self, **changes: Any) -> None:
        """Read-modify-write one or more floor fields (GET first, so nothing else is clobbered)."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            cur["floor"] = {**(cur.get("floor") or {}), **changes}
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    @property
    def floor(self) -> dict[str, Any]:
        return self.settings.get("floor") or {}

    async def async_set_enabled(self, on: bool) -> None:
        # The unit drops its images when disabled; upload again after enabling.
        self._art_key = self._art_rev = self._art_fail = None
        self._thumb_key = self._thumb_rev = self._thumb_fail = None
        changes: dict[str, Any] = {"enabled": on}
        if on:
            changes.update(self._site_want())
        await self.async_update_settings(**changes)
        if on:
            self._spawn(self._push_full())

    def time_settings(self) -> dict[str, Any]:
        t = self.settings.get("time") or {}
        return {
            "primary": list(t.get("primary") or []),
            "backup": list(t.get("backup") or []),
            "dhcp_backups": bool(t.get("dhcp_backups", True)),
        }

    @property
    def ptp(self) -> dict[str, Any]:
        return (self.settings.get("time") or {}).get("ptp") or {}

    async def async_set_ptp(self, on: bool) -> None:
        """Read-modify-write time.ptp.enabled (GET first, so nothing else is clobbered)."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            t = dict(cur.get("time") or {})
            t["ptp"] = {**(t.get("ptp") or {}), "enabled": on}
            cur["time"] = t
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    def mosaic_settings(self) -> dict[str, Any]:
        """Mosaic, gallery and image-host settings as the unit holds them (the key is never returned)."""
        m = self.settings.get("mosaic") or {}
        g = self.settings.get("gallery") or {}
        return {
            "base_url": m.get("base_url") or "",
            "group_id": m.get("group_id") or "",
            "endpoint_id": m.get("endpoint_id") or "pi-matrix",
            "has_api_key": bool(m.get("has_api_key")),
            "palette": g.get("palette") or "adaptive",
            "dither": g.get("dither") or "bayer",
            "portrait": g.get("portrait") or "crop_fit",
            "auto_levels": g.get("auto_levels", True),
            "hosts": list(
                (self.settings.get("images") or {}).get("allowed_hosts") or []
            ),
        }

    async def async_set_mosaic(
        self,
        mosaic: dict[str, Any],
        gallery: dict[str, Any],
        hosts: list[str],
        api_key: str = "",
    ) -> None:
        """Write the Mosaic client and gallery settings. Sends nothing while Living Window is
        disabled. A blank key keeps the stored one."""
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            if not cur.get("enabled"):
                return
            m = {
                k: v for k, v in (cur.get("mosaic") or {}).items() if k != "has_api_key"
            }
            m.update(mosaic)
            if api_key:
                m["api_key"] = api_key
            cur["mosaic"] = m
            cur["gallery"] = {**(cur.get("gallery") or {}), **gallery}
            cur["images"] = {**(cur.get("images") or {}), "allowed_hosts": hosts}
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]
        self._c.async_update_listeners()

    async def async_set_time(
        self, primary: list[str], backup: list[str], dhcp_backups: bool
    ) -> None:
        async with self._lock:
            cur = dict(await self._client.lw_settings())
            t = dict(cur.get("time") or {})
            t.update(primary=primary, backup=backup, dhcp_backups=dhcp_backups)
            cur["time"] = t
            self.settings = dict(await self._client.put_lw_settings(cur))  # type: ignore[arg-type]

    def _site_want(self) -> dict[str, Any]:
        cfg = self.hass.config
        want: dict[str, Any] = {}
        if cfg.latitude or cfg.longitude:
            want["site"] = {"lat": cfg.latitude, "lon": cfg.longitude}
        return want

    async def _sync_site_unit(self) -> None:
        """Seed the site from hass.config (only while enabled)."""
        if not self.settings.get("enabled"):
            return
        want = self._site_want()
        if any(self.settings.get(k) != v for k, v in want.items()):
            await self.async_update_settings(**want)

    # forwarding -------------------------------------------------------------

    @callback
    def _on_full(self) -> None:
        self._spawn(self._full_sync())

    async def _full_sync(self) -> None:
        boot = (self._c.data or {}).get("boot_id")
        changed = boot != self._boot_id
        self._boot_id = boot
        if changed:
            self._art_key = self._art_rev = self._art_fail = None
            self._thumb_key = self._thumb_rev = self._thumb_fail = None
        try:
            await self.async_refresh_settings()
            if changed:
                await self._sync_site_unit()
        except PiMatrixError as err:
            _LOGGER.debug("Living Window settings sync failed: %s", err)
        if changed and self.forwarding and self.enabled is not False:
            await self._push_full(refresh_forecast=True)

    @callback
    def _tick_full(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._push_full())

    @callback
    def _tick_keepalive(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._send({b for b in KEEPALIVE_BLOCKS if self._has(b)}))

    def _ride_on(self) -> bool:
        st = self._st(CONF_LW_RIDE_ACTIVE)
        return st is not None and st.state == STATE_ON

    @callback
    def _tick_ride(self, _now: datetime) -> None:
        """While a ride is on, refresh the block every 4 s (it expires on the unit after 10 s)."""
        if self.enabled is not True or not self._ride_on():
            self._ride_ticks = 0
            return
        self._ride_ticks += 1
        self._spawn(self._send({"ride"}))
        if self._ride_ticks % RIDE_EST_EVERY == 0:
            self._spawn(self._refresh_est())

    async def _refresh_est(self) -> None:
        """Reads the unit's FTP estimate (`ride.est_ftp_w` of /lw/state) for the sensor."""
        if self.enabled is not True or not self._roles["ride"]:
            return
        try:
            state = await self._client.lw_state()
        except PiMatrixError as err:
            _LOGGER.debug("Reading the FTP estimate failed: %s", err)
            return
        est = (state.get("ride") or {}).get("est_ftp_w")
        if est != self.est_ftp_w:
            self.est_ftp_w = est
            self._c.async_update_listeners()

    @callback
    def _ride_ended(self, _now: datetime) -> None:
        self._ride_read = None
        self._spawn(self._refresh_est())

    @callback
    def _tick_calendar(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._refresh_calendar(mark=True))

    async def _refresh_calendar(self, mark: bool) -> None:
        ids = self._roles["calendar"]
        if not ids:
            return
        start = dt_util.utcnow()
        try:
            res = await self.hass.services.async_call(
                "calendar",
                "get_events",
                {
                    "entity_id": ids,
                    "start_date_time": start,
                    "end_date_time": start + CALENDAR_WINDOW,
                },
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("No calendar events: %s", err)
            return
        events: list[dict[str, Any]] = []
        for ent in (res or {}).values():
            events.extend((ent or {}).get("events") or [])
        self._cal_events = events
        if mark:
            self._mark("calendar")

    @callback
    def _tick_forecast(self, _now: datetime) -> None:
        if self.enabled is False:
            return
        self._spawn(self._refresh_forecast(mark=True))

    async def _fetch_forecast(self, kind: str) -> list[dict[str, Any]]:
        try:
            res = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": self.weather_id, "type": kind},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("No %s forecast from %s: %s", kind, self.weather_id, err)
            return []
        entry = (res or {}).get(self.weather_id) or {}
        return list(entry.get("forecast") or [])

    async def _refresh_forecast(self, mark: bool) -> None:
        if not self.weather_id:
            return
        self._hourly = await self._fetch_forecast("hourly")
        self._daily = await self._fetch_forecast("daily")
        if mark:
            self._mark("weather")

    def snapshot(self) -> dict[str, Any]:
        cfg = self.hass.config
        snap: dict[str, Any] = {"units": {"temp": self.temp_unit}}
        if cfg.latitude or cfg.longitude:
            snap["site"] = {"lat": cfg.latitude, "lon": cfg.longitude}
        for block in ("weather", "lights_on", *self._roles):
            if self._has(block) and (value := self._block(block)) is not None:
                snap[block] = value
        return snap

    def _has(self, block: str) -> bool:
        if block == "units":
            return True
        if block in self._roles:
            return bool(self._roles[block])
        return bool(self.weather_id if block == "weather" else self.lights_id)

    def _block(self, block: str) -> Any:
        if block == "units":
            return {"temp": self.temp_unit}
        if block == "weather":
            return weather_block(
                self.hass.states.get(self.weather_id or ""),
                self._hourly,
                self._daily,
                self.hass.config.units.temperature_unit,
                dt_util.utcnow(),
            )
        if block == "washer":
            return washer_block(
                self._st(CONF_LW_WASHER_STATE),
                self._st(CONF_LW_WASHER_PROGRAM),
                self._st(CONF_LW_WASHER_ELAPSED),
                self._st(CONF_LW_WASHER_REMAINING),
                self._st(CONF_LW_WASHER_TOTAL),
            )
        if block == "dryer":
            return dryer_block(self._st(CONF_LW_DRYER))
        if block == "air":
            return air_block(
                self._st(CONF_LW_AIR_INDOOR),
                self._st(CONF_LW_AIR_OUTDOOR),
                self._st(CONF_LW_AIR_FAN),
            )
        if block == "energy":
            return energy_block(
                self._st(CONF_LW_HOUSE_W),
                self._sts(CONF_LW_CIRCUITS),
                self._sts(CONF_LW_UPS),
                self._st(CONF_LW_ON_BATTERY),
                self._labels,
                self._ups_states(),
            )
        if block == "house":
            return house_block(
                self._st(CONF_LW_ALARM),
                self._sts(CONF_LW_LEAKS),
                self._sts(CONF_LW_GARAGE),
                self._sts(CONF_LW_WINDOWS),
                self._st(CONF_LW_HVAC),
                self._labels,
            )
        if block == "calendar":
            return calendar_block(self._cal_events)
        if block == "ambient":
            return lux_block(self._st(CONF_LW_LUX))
        if block == "printer":
            key = self._thumb_now()
            return printer_block(
                self._st(CONF_LW_PRINTER_STATE),
                self._st(CONF_LW_PRINTER_STAGE),
                self._st(CONF_LW_PRINTER_PROGRESS),
                self._st(CONF_LW_PRINTER_REMAINING),
                self._st(CONF_LW_PRINTER_LAYER),
                self._st(CONF_LW_PRINTER_LAYERS),
                self._st(CONF_LW_PRINTER_NOZZLE),
                self._st(CONF_LW_PRINTER_BED),
                self._st(CONF_LW_PRINTER_ERROR),
                self.hass.config.units.temperature_unit,
                self._thumb_rev if key is not None and key == self._thumb_key else None,
            )
        if block == "vacuum":
            return vacuum_block(
                self._st(CONF_LW_VACUUM),
                self._st(CONF_LW_VACUUM_STATUS),
                self._st(CONF_LW_VACUUM_BATTERY),
                self._st(CONF_LW_VACUUM_AREA),
                self._st(CONF_LW_VACUUM_TIME),
                self._st(CONF_LW_VACUUM_PROGRESS),
                self._st(CONF_LW_VACUUM_ROOM),
                self._st(CONF_LW_VACUUM_ERROR),
                self._st(CONF_LW_VACUUM_DOCK_ERROR),
            )
        if block == "ride":
            return ride_block(
                self._st(CONF_LW_RIDE_ACTIVE),
                self._st(CONF_LW_RIDE_POWER),
                self._st(CONF_LW_RIDE_CADENCE),
                self._st(CONF_LW_RIDE_SPEED),
                self._st(CONF_LW_RIDE_DISTANCE),
                self._st(CONF_LW_RIDE_CALORIES),
                self._st(CONF_LW_RIDE_STARTED),
                self._st(CONF_LW_RIDE_PEAK),
                self._st(CONF_LW_RIDE_FINAL_DISTANCE),
                self._st(CONF_LW_RIDE_FINAL_CALORIES),
            )
        if block == "media":
            st = self._picked()
            same = art_key(st) == self._art_key
            return media_block(st, self._art_rev if same else None)
        return lights_value(self.hass.states.get(self.lights_id or ""))

    def _picked(self) -> State | None:
        ids = self.media_players[:MAX_LIST]
        return pick_player([self.hass.states.get(e) for e in ids])

    def _player_entity(self, eid: str) -> Any:
        comp = self.hass.data.get("media_player")
        return comp.get_entity(eid) if comp is not None else None

    async def _fetch_art(self, st: State) -> bytes | None:
        """Art bytes from the player itself (no URL fetch), else an absolute picture URL."""
        ent = self._player_entity(st.entity_id)
        if ent is not None:
            try:
                res = await ent.async_get_media_image()
            except (HomeAssistantError, OSError, TimeoutError) as err:
                _LOGGER.debug("No art from %s: %s", st.entity_id, err)
                res = None
            if res and res[0]:
                return bytes(res[0]) if len(res[0]) <= ART_MAX else None
        pic = st.attributes.get("entity_picture")
        if isinstance(pic, str) and pic.startswith(("http://", "https://")):
            try:
                return await _fetch_image(self.hass, pic)
            except HomeAssistantError as err:
                _LOGGER.debug("Art download failed for %s: %s", st.entity_id, err)
        return None

    async def _sync_art(self) -> None:
        """Upload the art of the picked player when it changed; sets the revision `art_rev` quotes."""
        if not self._roles["media"] or self.enabled is not True:
            return
        async with self._art_lock:
            st = self._picked()
            key = art_key(st)
            if st is None or key is None:
                self._art_key = self._art_rev = None
                return
            if key == self._art_key and self._art_rev is not None:
                return
            fail = self._art_fail
            if fail and fail[0] == key and _mono() - fail[1] < ART_RETRY_S:
                return
            data = await self._fetch_art(st)
            if data:
                try:
                    ack = await self._client.put_lw_image("now_playing", data)
                except PiMatrixError as err:
                    _LOGGER.debug("Art upload failed: %s", err)
                else:
                    self._art_key, self._art_rev = key, int(ack["rev"])
                    self._art_fail = None
                    return
            self._art_key, self._art_rev = key, None
            self._art_fail = (key, _mono())

    def _thumb_now(self) -> tuple[str, str] | None:
        """Identity of the job thumbnail to show; None without a job or an image."""
        img = self._st(CONF_LW_PRINTER_THUMB)
        job = self._st(CONF_LW_PRINTER_STATE)
        if (
            img is None
            or img.state in _BAD
            or job is None
            or PRINTER_STATES.get(job.state.lower()) is None
        ):
            return None
        return (img.entity_id, img.state)

    def _image_entity(self, eid: str) -> Any:
        comp = self.hass.data.get("image")
        return comp.get_entity(eid) if comp is not None else None

    async def _fetch_thumb(self, eid: str) -> bytes | None:
        ent = self._image_entity(eid)
        if ent is None:
            return None
        try:
            data = await ent.async_image()
        except (HomeAssistantError, OSError, TimeoutError) as err:
            _LOGGER.debug("No thumbnail from %s: %s", eid, err)
            return None
        return bytes(data) if data and len(data) <= ART_MAX else None

    async def _sync_thumb(self) -> None:
        """Upload the job thumbnail when it changed; sets the revision `thumb_rev` quotes."""
        if not self._roles["printer"] or self.enabled is not True:
            return
        if self.options.get(CONF_LW_PRINTER_THUMB) is None:
            return
        async with self._thumb_lock:
            key = self._thumb_now()
            if key is None:
                self._thumb_key = self._thumb_rev = None
                return
            if key == self._thumb_key and self._thumb_rev is not None:
                return
            fail = self._thumb_fail
            if fail and fail[0] == key and _mono() - fail[1] < ART_RETRY_S:
                return
            data = await self._fetch_thumb(key[0])
            if data:
                try:
                    ack = await self._client.put_lw_image("printer", data)
                except PiMatrixError as err:
                    _LOGGER.debug("Thumbnail upload failed: %s", err)
                else:
                    self._thumb_key, self._thumb_rev = key, int(ack["rev"])
                    self._thumb_fail = None
                    return
            self._thumb_key, self._thumb_rev = key, None
            self._thumb_fail = (key, _mono())

    def _remember_media(self) -> None:
        st = self._picked()
        a = st.attributes if st else {}
        self._media_sig = (
            st.entity_id if st else None,
            st.state if st else None,
            a.get("media_title"),
            a.get("media_artist"),
            a.get("media_album_name"),
            a.get("media_duration"),
            art_key(st),
        )
        pos = _num(a.get("media_position"))
        at = a.get("media_position_updated_at")
        self._media_pos = (
            (pos, at) if pos is not None and isinstance(at, datetime) else None
        )

    def _on_media_change(self) -> None:
        """Forward `media` when what is shown changed or the position jumped (a seek)."""
        before, pos = self._media_sig, self._media_pos
        self._remember_media()
        changed = self._media_sig != before
        if not changed and pos and self._media_pos and self._media_sig:
            st = self._picked()
            if st is not None and st.state == "playing":
                want = pos[0] + (dt_util.utcnow() - pos[1]).total_seconds()
                now = self._media_pos
                got = now[0] + (dt_util.utcnow() - now[1]).total_seconds()
                changed = abs(got - want) > SEEK_S
        if changed:
            self._mark("media")
        else:
            self._media_pos = pos

    async def _push_full(self, refresh_forecast: bool = True) -> None:
        if refresh_forecast:
            await self._refresh_forecast(mark=False)
        await self._refresh_calendar(mark=False)
        await self._sync_art()
        await self._sync_thumb()
        self._remember_media()
        try:
            await self._client.put_lw_state(self.snapshot())  # type: ignore[arg-type]
        except PiMatrixError as err:
            _LOGGER.debug("Living Window full push failed: %s", err)
            return
        if self._roles["ride"]:
            await self._refresh_est()

    @callback
    def _on_core_config(self, _event: Event) -> None:
        if self.enabled is False:
            return
        self._mark("units")

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        if self.enabled is False:
            return
        for block, ids in self._roles.items():
            if eid in ids and block not in ("calendar", "ambient", "media"):
                self._mark(block)
        if eid in self._roles["media"]:
            self._on_media_change()
        if eid in self._roles["ambient"]:
            self._on_lux_change(event.data["new_state"])
        if eid == self.lights_id:
            old = lights_value(event.data["old_state"])
            if old != lights_value(event.data["new_state"]):
                self._mark("lights_on")
        if eid == self.weather_id:
            self._mark("weather")
            new = event.data["new_state"]
            cond = new.state if new else None
            if cond != self._last_condition:
                self._last_condition = cond
                self._spawn(self._refresh_forecast(mark=True))

    def _on_lux_change(self, new: State | None) -> None:
        """Forward `ambient` at most once per LUX_MIN_GAP_S; a held change is sent when due."""
        if lux_block(new) is None or self._lux_timer is not None:
            return
        wait = (
            LUX_MIN_GAP_S - (_mono() - self._lux_last)
            if self._lux_last is not None
            else 0.0
        )
        if wait <= 0:
            self._lux_due(None)
        else:
            self._lux_timer = async_call_later(self.hass, wait, self._lux_due)

    @callback
    def _lux_due(self, _now: datetime | None) -> None:
        self._lux_timer = None
        self._lux_last = _mono()
        self._mark("ambient")

    def _mark(self, block: str) -> None:
        self._dirty.add(block)
        if self._timer is None:
            self._timer = async_call_later(self.hass, DEBOUNCE_S, self._flush)

    async def _flush(self, _now: datetime) -> None:
        self._timer = None
        blocks, self._dirty = self._dirty, set()
        if self.enabled is False:
            return
        await self._send(blocks)

    async def _send(self, blocks: set[str]) -> None:
        if "media" in blocks:
            await self._sync_art()
        if "printer" in blocks:
            await self._sync_thumb()
        patch = {b: self._block(b) for b in sorted(blocks) if self._has(b)}
        patch = {b: v for b, v in patch.items() if v is not None or b != "ambient"}
        if self.enabled is not True:
            patch.pop("ride", None)
        if not patch:
            return
        try:
            await self._client.patch_lw_state(patch)  # type: ignore[arg-type]
        except PiMatrixError as err:
            _LOGGER.debug("Living Window update failed: %s", err)
            return
        if "ride" in patch:
            ride = patch["ride"]
            was = self._ride_sent_active
            self._ride_sent_active = None if ride is None else ride.get("active")
        else:
            ride, was = None, None
        if (
            ride is not None
            and was is True
            and ride.get("active") is False
            and self._ride_read is None
        ):
            # The unit has just closed the ride: read its FTP estimate once it has.
            self._ride_read = async_call_later(
                self.hass, RIDE_END_READ_S, self._ride_ended
            )
