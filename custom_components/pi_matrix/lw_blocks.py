"""Living Window: pure builders of the state blocks sent to the unit."""

import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.const import (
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
    State,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    AreaConverter,
    DistanceConverter,
    DurationConverter,
    SpeedConverter,
    TemperatureConverter,
)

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
    CONF_LW_LEAKS,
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
    CONF_LW_WINDOWS,
)

_LOGGER = logging.getLogger(__name__)
_mono = time.monotonic

MAX_LIST = 8
MAX_STR = 64
HOURLY_MAX = 8
BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN, None, "")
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


def num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except TypeError, ValueError:
        return None


def lux_block(state: State | None) -> dict[str, float] | None:
    """`ambient{lux}` from an illuminance sensor; None while unavailable or non-numeric."""
    n = num(state.state) if state is not None else None
    if n is None or not math.isfinite(n):
        return None
    return {"lux": max(0.0, round(n, 1))}


def pick_player(states: list[State | None]) -> State | None:
    """The first playing player in priority order, else the first one that is available."""
    live = [s for s in states if s is not None and s.state not in BAD]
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
    if (dur := num(a.get("media_duration"))) is not None:
        blk["duration_s"] = max(0.0, dur)
    if (pos := num(a.get("media_position"))) is not None:
        blk["position_s"] = max(0.0, pos)
        if at := _iso(a.get("media_position_updated_at")):
            blk["position_at"] = at
    if art_rev is not None:
        blk["art_rev"] = art_rev
    return blk


def _conv(conv: Any, v: Any, unit: str | None, to: str) -> float | None:
    n = num(v)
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
    return num(v)


def _amount(v: Any, unit: str | None, to: str) -> float | None:
    """A finite, non-negative distance in `to`; None when unknown (never 0)."""
    n = num(v)
    if n is None or not math.isfinite(n) or n < 0:
        return None
    if unit and unit != to:
        try:
            n = DistanceConverter.convert(n, unit, to)
        except HomeAssistantError:
            return None
    return n


def _visibility_km(v: Any, unit: str | None) -> float | None:
    """Whole km from 5 km up, where the unit no longer cares: no pushes on noise."""
    n = _amount(v, unit, UnitOfLength.KILOMETERS)
    if n is None:
        return None
    return round(n, 1) if n < 5 else float(round(n))


def _precip_mm_h(
    hourly: list[dict[str, Any]], unit: str | None, now: datetime
) -> float | None:
    """Rain of the forecast hour covering `now`. A trace stays above 0 ("dry")."""
    for f in hourly:
        dt = dt_util.parse_datetime(f["datetime"]) if f.get("datetime") else None
        if dt is None:
            continue
        dt = dt_util.as_utc(dt)  # a naive time counts as local
        if dt <= now < dt + timedelta(hours=1):
            n = _amount(f.get("precipitation"), unit, UnitOfLength.MILLIMETERS)
            if n is None:
                return None
            return max(0.1, round(n, 1)) if n > 0 else 0.0
    return None


def _units(attrs: Any, default_temp: str) -> tuple[str, str]:
    return (
        attrs.get("temperature_unit") or default_temp,
        attrs.get("wind_speed_unit") or UnitOfSpeed.KILOMETERS_PER_HOUR,
    )


def _cond(v: Any) -> str | None:
    return None if v in BAD else str(v)[:64]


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
        "precip_prob": num(f.get("precipitation_probability")),
    }
    if isinstance(f.get("datetime"), str):
        item["t"] = f["datetime"]
    return item


def _local_date(f: dict[str, Any]) -> date | None:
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
    if state is None or state.state in BAD:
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
    vis = _visibility_km(a.get("visibility"), a.get("visibility_unit"))
    if vis is not None:
        block["visibility_km"] = vis
    rain = _precip_mm_h(hourly, a.get("precipitation_unit"), now)
    if rain is not None:
        block["precip_mm_h"] = rain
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
        o: str | None = str(overrides.get(e) or "").strip().upper()[:limit]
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
    if state is None or state.state in BAD:
        return None
    return state.state in on


def _text(state: State | None) -> str | None:
    if state is None or state.state in BAD:
        return None
    return str(state.state)[:MAX_STR]


def _number(state: State | None) -> float | None:
    return None if state is None else num(state.state)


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
    return {
        "state": _text(state),
        "program": _text(program),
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


def _whole(value: float | None) -> int | None:
    """Whole degrees: tenths only make the block change (and PATCH) more often."""
    return None if value is None else round(value)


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
    if state is None or state.state in BAD:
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
        "nozzle_c": _whole(_temp(nozzle, default_temp)),
        "bed_c": _whole(_temp(bed, default_temp)),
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
        status.state.lower() if status is not None and status.state not in BAD else None
    )
    activity, derived = VACUUM_STATUS.get(stat or "", (None, None))
    state = None
    if vacuum is not None and vacuum.state not in BAD:
        state = vacuum.state.lower() if vacuum.state.lower() in VACUUM_STATES else None
    else:
        # Not set, or a brief unavailable blip: fall back to the status sensor.
        state = derived or ("idle" if stat and vacuum is None else None)
    if state is None:
        return None
    pct = _number(battery)
    if pct is None and vacuum is not None:
        pct = num(vacuum.attributes.get("battery_level"))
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
    if state is None or state.state in BAD:
        return None
    return _conv(conv, state.state, state.attributes.get("unit_of_measurement"), to)


def _started_iso(state: State | None) -> str | None:
    """RFC 3339 UTC from an input_datetime (date and time in the HA time zone, or time only)."""
    if state is None or state.state in BAD:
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
    if active is None or active.state in BAD:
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
    if final_distance is not None and final_distance.state not in BAD:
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
    if fan is not None and fan.state not in BAD:
        preset = fan.attributes.get("preset_mode")
        preset = str(preset)[:MAX_STR] if preset else None
        pct = 0.0 if fan.state == STATE_OFF else num(fan.attributes.get("percentage"))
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
    if state is not None and state.state not in BAD and charge is None:
        on_battery = "OB" in state.state.upper().split()
    if charge is None:
        charge = _number(sib.get("charge"))
    if charge is None:
        charge = num(a.get("battery_charge"))
    load = _number(sib.get("load"))
    if load is None:
        load = num(a.get("ups_load"))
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
    n = num(v)
    return None if n is None else round(n / 60, 1)  # NUT reports seconds


def _watts(state: State | None) -> int | None:
    """Whole watts: a power sensor's noise below 1 W is not worth a request."""
    n = num(state.state) if state is not None else None
    return round(n) if n is not None and math.isfinite(n) else None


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
        "house_w": _watts(house),
        "circuits": [
            {"key": f"c{i + 1}", "label": lbl, "w": _watts(s)}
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
    if hvac is not None and hvac.state not in BAD:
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

# Block -> the option keys that feed it, in the argument order of its builder. This one table
# drives the options flow (LW_ROLES), the state-change subscriptions and the block builders.
BLOCK_ROLES: dict[str, tuple[str, ...]] = {
    "washer": (
        CONF_LW_WASHER_STATE,
        CONF_LW_WASHER_PROGRAM,
        CONF_LW_WASHER_ELAPSED,
        CONF_LW_WASHER_REMAINING,
        CONF_LW_WASHER_TOTAL,
    ),
    "dryer": (CONF_LW_DRYER,),
    "air": (CONF_LW_AIR_INDOOR, CONF_LW_AIR_OUTDOOR, CONF_LW_AIR_FAN),
    "energy": (CONF_LW_HOUSE_W, CONF_LW_CIRCUITS, CONF_LW_UPS, CONF_LW_ON_BATTERY),
    "house": (
        CONF_LW_ALARM,
        CONF_LW_LEAKS,
        CONF_LW_GARAGE,
        CONF_LW_WINDOWS,
        CONF_LW_HVAC,
    ),
    "calendar": (CONF_LW_CALENDARS,),
    "ambient": (CONF_LW_LUX,),
    "media": (CONF_LW_MEDIA_PLAYERS,),
    "printer": (
        CONF_LW_PRINTER_STATE,
        CONF_LW_PRINTER_STAGE,
        CONF_LW_PRINTER_PROGRESS,
        CONF_LW_PRINTER_REMAINING,
        CONF_LW_PRINTER_LAYER,
        CONF_LW_PRINTER_LAYERS,
        CONF_LW_PRINTER_NOZZLE,
        CONF_LW_PRINTER_BED,
        CONF_LW_PRINTER_ERROR,
        CONF_LW_PRINTER_THUMB,
    ),
    "vacuum": (
        CONF_LW_VACUUM,
        CONF_LW_VACUUM_STATUS,
        CONF_LW_VACUUM_BATTERY,
        CONF_LW_VACUUM_AREA,
        CONF_LW_VACUUM_TIME,
        CONF_LW_VACUUM_PROGRESS,
        CONF_LW_VACUUM_ROOM,
        CONF_LW_VACUUM_ERROR,
        CONF_LW_VACUUM_DOCK_ERROR,
    ),
    "ride": (
        CONF_LW_RIDE_ACTIVE,
        CONF_LW_RIDE_POWER,
        CONF_LW_RIDE_CADENCE,
        CONF_LW_RIDE_SPEED,
        CONF_LW_RIDE_DISTANCE,
        CONF_LW_RIDE_CALORIES,
        CONF_LW_RIDE_STARTED,
        CONF_LW_RIDE_PEAK,
        CONF_LW_RIDE_FINAL_DISTANCE,
        CONF_LW_RIDE_FINAL_CALORIES,
    ),
}


def role_map(options: Mapping[str, Any]) -> dict[str, list[str]]:
    """Block -> the entity ids configured for it (lists capped at MAX_LIST)."""
    out: dict[str, list[str]] = {}
    for block, keys in BLOCK_ROLES.items():
        ids: list[str] = []
        for key in keys:
            # Roles absent from LW_ROLES (the media players) hold lists.
            multiple = LW_ROLES[key][1] if key in LW_ROLES else True
            val = options.get(key)
            if multiple:
                ids += [e for e in (val or []) if e][:MAX_LIST]
            elif val:
                ids.append(val)
        out[block] = ids
    return out
