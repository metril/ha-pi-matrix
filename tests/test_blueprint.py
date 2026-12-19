"""The presence blueprint, run against the fake Pi."""

import shutil
import time
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.blueprint import models
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as yaml_util

from .ha import async_fire_time_changed
from .test_coordinator import setup

SRC = Path(__file__).parent.parent / "blueprints/automation/pi_matrix/presence.yaml"
PANEL, STRIP = "light.matrix_panel", "light.matrix_strip"
S1, S2 = "input_boolean.p1", "input_boolean.p2"
SCENE = "scene.pi_matrix_presence_presence_bp"


def test_blueprint_valid():
    bp = models.Blueprint(
        yaml_util.load_yaml(str(SRC)),
        expected_domain="automation",
        path=str(SRC),
        schema=BLUEPRINT_SCHEMA,
    )
    assert set(bp.inputs) == {
        "presence",
        "targets",
        "off_delay",
        "turn_on_without_snapshot",
    }


async def start(
    hass,
    fake_pi,
    *,
    targets=(PANEL, STRIP),
    without=True,
    sensors=(S1,),
    sensors_on=True,
    lights_on=True,
):
    dest = Path(hass.config.path("blueprints/automation/pi_matrix/presence.yaml"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SRC, dest)
    fake_pi.state["panel"]["on"] = lights_on
    fake_pi.state["strip"]["on"] = lights_on
    fake_pi.state["strip"].setdefault("color", {"r": 1, "g": 2, "b": 3})
    await setup(hass, fake_pi)
    assert await async_setup_component(
        hass,
        "input_boolean",
        {
            "input_boolean": {
                "p1": {"initial": sensors_on},
                "p2": {"initial": sensors_on},
            }
        },
    )
    assert await async_setup_component(hass, "scene", {})
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "id": "bp",
                "alias": "presence bp",
                "use_blueprint": {
                    "path": "pi_matrix/presence.yaml",
                    "input": {
                        "presence": list(sensors),
                        "targets": list(targets),
                        "off_delay": {"seconds": 5},
                        "turn_on_without_snapshot": without,
                    },
                },
            }
        },
    )
    await hass.async_block_till_done()


async def put(hass, entity, on):
    await hass.services.async_call(
        "input_boolean",
        "turn_on" if on else "turn_off",
        {"entity_id": entity},
        blocking=True,
    )
    await hass.async_block_till_done()


async def until(hass, cond, tries=400):
    """Like test_coordinator.until, but sleeps on the real clock: `freezer` freezes the loop's."""
    for _ in range(tries):
        await hass.async_block_till_done()
        if cond():
            return
        await hass.async_add_executor_job(time.sleep, 0.01)
    raise AssertionError("condition not met")


async def fire_start(hass):
    # No block_till_done: the run sits in its delay, which would block it.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    for _ in range(500):  # no block_till_done: the run sits in its delay
        if hass.states.get("automation.presence_bp").attributes["current"]:
            break
        await hass.async_add_executor_job(time.sleep, 0.01)
    await hass.async_add_executor_job(time.sleep, 0.05)  # let the run reach its delay


async def elapse(hass, freezer, seconds=7):
    """Jump time forward (kept under the integration's 10 s request timeout)."""
    freezer.move_to(dt_util.utcnow() + timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def lights_off(hass, *lights):
    await hass.services.async_call(
        "light",
        "turn_off",
        {"entity_id": list(lights or (PANEL, STRIP))},
        blocking=True,
    )
    await until(
        hass, lambda: all(st(hass, e) == "off" for e in lights or (PANEL, STRIP))
    )


def st(hass, e):
    return hass.states.get(e).state


async def test_away_and_restore(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi)
    await lights_off(hass, STRIP)
    await put(hass, S1, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off")
    assert st(hass, STRIP) == "off"
    assert hass.states.get(SCENE) is not None
    await put(hass, S1, True)
    await until(hass, lambda: st(hass, PANEL) == "on")
    await until(hass, lambda: hass.states.get(SCENE) is None)
    assert st(hass, STRIP) == "off"


async def test_strip_restored_exactly(hass: HomeAssistant, fake_pi, freezer):
    fake_pi.state["strip"].update(brightness=200, color={"r": 10, "g": 200, "b": 30})
    await start(hass, fake_pi)
    await until(hass, lambda: st(hass, STRIP) == "on")
    await put(hass, S1, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, STRIP) == "off")
    await put(hass, S1, True)
    await until(hass, lambda: st(hass, STRIP) == "on")
    a = hass.states.get(STRIP).attributes
    assert a["brightness"] == 200 and tuple(a["rgb_color"]) == (10, 200, 30)


@pytest.mark.parametrize("without", [True, False])
async def test_no_snapshot_after_restart(
    hass: HomeAssistant, fake_pi, freezer, without
):
    # Away before a restart: lights off, sensor off, the scene is gone.
    await start(hass, fake_pi, without=without, sensors_on=False, lights_on=False)
    await fire_start(hass)
    await elapse(hass, freezer)
    assert hass.states.get(SCENE) is None  # nothing snapshotted: all were off
    await put(hass, S1, True)
    if without:
        await until(hass, lambda: st(hass, PANEL) == "on" and st(hass, STRIP) == "on")
    else:
        assert st(hass, PANEL) == "off" and st(hass, STRIP) == "off"


async def test_restart_during_delay(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors_on=False)
    await fire_start(hass)
    assert st(hass, PANEL) == "on"
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")


async def test_brief_absence_keeps_manual_off(hass: HomeAssistant, fake_pi):
    await start(hass, fake_pi)
    await lights_off(hass)
    await put(hass, S1, False)
    await put(hass, S1, True)
    assert st(hass, PANEL) == "off" and st(hass, STRIP) == "off"


async def test_other_sensor_home_no_fallback(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2))
    await lights_off(hass)
    await put(hass, S1, False)
    await elapse(hass, freezer, 9)
    await put(hass, S1, True)  # S2 was on the whole time
    assert st(hass, PANEL) == "off" and st(hass, STRIP) == "off"
    assert hass.states.get(SCENE) is None


async def test_unavailable_ignored(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi)
    await lights_off(hass)
    hass.states.async_set(S1, "unavailable")
    await hass.async_block_till_done()
    await elapse(hass, freezer)
    hass.states.async_set(S1, "on")
    await hass.async_block_till_done()
    assert st(hass, PANEL) == "off" and st(hass, STRIP) == "off"
    assert hass.states.get(SCENE) is None


async def test_second_away_keeps_first_snapshot(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2))
    await put(hass, S1, False)
    await put(hass, S2, False)
    await elapse(hass, freezer)  # both timers fire: two queued away runs
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")
    hass.states.async_set(S1, "unavailable")
    hass.states.async_set(S1, "off")
    await elapse(hass, freezer)
    await put(hass, S1, True)
    await until(hass, lambda: st(hass, PANEL) == "on" and st(hass, STRIP) == "on")


async def test_two_sensors(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2))
    await put(hass, S1, False)
    await elapse(hass, freezer)
    assert st(hass, PANEL) == "on" and st(hass, STRIP) == "on"
    await put(hass, S2, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")


async def test_staggered_sensors(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2))
    t0 = dt_util.utcnow()

    async def at(seconds):
        freezer.move_to(t0 + timedelta(seconds=seconds))
        async_fire_time_changed(hass, t0 + timedelta(seconds=seconds))
        await hass.async_block_till_done()

    await put(hass, S1, False)
    await at(4)
    await put(hass, S2, False)
    await at(5.5)  # S1's delay (5 s) is up, S2's is not
    assert st(hass, PANEL) == "on" and st(hass, STRIP) == "on"
    await at(9.5)
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")


async def test_panel_only(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, targets=(PANEL,))
    await put(hass, S1, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off")
    assert st(hass, STRIP) == "on"
