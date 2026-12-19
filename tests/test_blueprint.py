"""The presence blueprint, run against the fake Pi."""

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.blueprint import models
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as yaml_util

from .ha import async_fire_time_changed
from .test_coordinator import setup, until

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
    hass, fake_pi, *, targets=(PANEL, STRIP), without=True, sensors=(S1,), delay=None
):
    dest = Path(hass.config.path("blueprints/automation/pi_matrix/presence.yaml"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SRC, dest)
    fake_pi.state["panel"]["on"] = True
    fake_pi.state["strip"]["on"] = True
    await setup(hass, fake_pi)
    assert await async_setup_component(
        hass,
        "input_boolean",
        {"input_boolean": {"p1": {"initial": True}, "p2": {"initial": True}}},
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
                        "off_delay": delay or {"minutes": 1},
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


async def elapse(hass, freezer):
    freezer.move_to(dt_util.utcnow() + timedelta(minutes=2))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def st(hass, e):
    return hass.states.get(e).state


async def test_away_and_restore(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": STRIP}, blocking=True
    )
    await until(hass, lambda: st(hass, STRIP) == "off")
    await put(hass, S1, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off")
    assert st(hass, STRIP) == "off"
    assert hass.states.get(SCENE) is not None
    await put(hass, S1, True)
    await until(hass, lambda: st(hass, PANEL) == "on")
    await until(hass, lambda: hass.states.get(SCENE) is None)
    assert st(hass, STRIP) == "off"


@pytest.mark.parametrize("without", [True, False])
async def test_no_snapshot(hass: HomeAssistant, fake_pi, without):
    await start(hass, fake_pi, without=without)
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": [PANEL, STRIP]}, blocking=True
    )
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")
    await put(hass, S1, False)  # already off: nothing was saved
    assert hass.states.get(SCENE) is None
    await put(hass, S1, True)
    if without:
        await until(hass, lambda: st(hass, PANEL) == "on" and st(hass, STRIP) == "on")
    else:
        await hass.async_block_till_done()
        assert st(hass, PANEL) == "off"


async def test_two_sensors(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2))
    await put(hass, S1, False)
    await elapse(hass, freezer)
    assert st(hass, PANEL) == "on" and st(hass, STRIP) == "on"
    await put(hass, S2, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")


async def test_panel_only(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, targets=(PANEL,))
    await put(hass, S1, False)
    await elapse(hass, freezer)
    await until(hass, lambda: st(hass, PANEL) == "off")
    assert st(hass, STRIP) == "on"


async def test_staggered_sensors(hass: HomeAssistant, fake_pi, freezer):
    await start(hass, fake_pi, sensors=(S1, S2), delay={"minutes": 10})
    t0 = dt_util.utcnow()

    async def at(minutes):
        freezer.move_to(t0 + timedelta(minutes=minutes))
        async_fire_time_changed(hass, t0 + timedelta(minutes=minutes))
        await hass.async_block_till_done()

    await put(hass, S1, False)
    await at(8)
    await put(hass, S2, False)
    await at(10)  # S1's delay is up, S2's is not
    assert st(hass, PANEL) == "on" and st(hass, STRIP) == "on"
    await at(18)
    await until(hass, lambda: st(hass, PANEL) == "off" and st(hass, STRIP) == "off")
