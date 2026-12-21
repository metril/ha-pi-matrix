"""A real entry over HTTPS."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.pi_matrix.const import DOMAIN
from custom_components.pi_matrix.entity import _device_kwargs, main_device_info

from .certs import self_signed
from .fake_pi import TOKEN
from .ha import MockConfigEntry
from .https_util import serve_with
from .test_coordinator import until


async def test_entry_connects_over_https_and_links_to_it(
    hass: HomeAssistant, fake_pi, tmp_path
):
    await serve_with(fake_pi, self_signed(["127.0.0.1"], tmp_path))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Matrix",
        unique_id="unit-0001",
        data={
            "host": "127.0.0.1",
            "port": fake_pi.port,
            "ssl": True,
            "verify_ssl": False,
            "token": TOKEN,
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    c = entry.runtime_data.coordinator
    await until(hass, lambda: c.data == fake_pi.state)
    assert _device_kwargs(main_device_info(c))["configuration_url"].startswith(
        "https://127.0.0.1:"
    )
    # The live preview rides the same TLS.
    async with c.client.preview_stream() as resp:
        assert resp is not None and str(resp.url).startswith("https://")


async def test_http_entry_without_ssl_key_keeps_working(hass: HomeAssistant, fake_pi):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Matrix",
        unique_id="unit-0001",
        data={"host": "127.0.0.1", "port": fake_pi.port, "token": TOKEN},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    info = _device_kwargs(main_device_info(entry.runtime_data.coordinator))
    assert info["configuration_url"].startswith("http://")
    assert "ssl" not in entry.data  # not rewritten
