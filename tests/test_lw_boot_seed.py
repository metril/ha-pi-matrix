from homeassistant.core import CoreState

from tests.test_living_window import start


async def test_settings_seeded_before_ha_started(hass, fake_pi):
    """LW entities must see the unit's settings right after setup, before HA has started."""
    fake_pi.lw_settings = {"enabled": True, "floor": {"adaptive": True}}
    hass.set_state(CoreState.starting)
    entry = await start(hass, fake_pi)
    lw = entry.runtime_data.living_window
    assert lw.settings.get("enabled") is True
