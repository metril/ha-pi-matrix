<p align="center">
  <img src="https://raw.githubusercontent.com/metril/ha-pi-matrix/main/custom_components/pi_matrix/brand/logo.png" alt="pi-matrix" width="380">
</p>

# ha-pi-matrix

Home Assistant integration for [pi-matrix](https://github.com/metril/pi-matrix), a Raspberry Pi driven HUB75 LED matrix panel. The device software (app and OS) lives in the pi-matrix repository; this repository holds only the integration. It talks to the unit over its local API (push over WebSocket).

## Install

HACS > Custom repositories > add `https://github.com/metril/ha-pi-matrix` as an Integration, then install "pi-matrix" and restart Home Assistant.

## Requirements

Requires pi-matrix app 0.1.68 or newer.

## Pairing

Add the "pi-matrix" integration (discovered via `_pi-matrix._tcp`, or enter the host) and enter the code shown on the unit.

## Entities

- Panel, strip, Living Window and settings controls, plus a camera entity.
- Two update entities, App and OS. Their release notes link to releases in the [pi-matrix](https://github.com/metril/pi-matrix/releases) repository.
- Settings are sent as partial bodies (RFC 7396): only the changed fields, with no polling.

## Options

Settings > Devices & services > pi-matrix > Configure. Changes are stored on Save and close.

- Data for pages: entities shown on the panel as pages.
- Living Window entities, one page per group: basics (weather, lights, media players, room light), laundry, air, energy, house and calendar, 3D printer, vacuum and ride. Circuits, UPS and windows can be given short labels.

The entity pickers list entities by device class or unit where that is reliable; an entity chosen earlier is kept even if it is not listed.

Mosaic, gallery, world rotation and time servers are set in the unit's web page.

## Security

Assume a trusted LAN. The unit serves HTTPS with its own certificate, which the integration trusts on first use (pinned) or verifies, as chosen when adding the unit. Discovery over mDNS is unauthenticated, so Home Assistant never changes the address of a unit it is currently connected to because of a discovery announcement. Removing the integration revokes its token on the unit (best effort).

## Blueprint

Turns the panel and/or strip off when every presence sensor has been off for a delay, and restores them when presence returns (lights that were off stay off).

[![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/create-link/?redirect=blueprint_import&blueprint_url=https%3A%2F%2Fgithub.com%2Fmetril%2Fha-pi-matrix%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fpi_matrix%2Fpresence.yaml)

## Moving from the old metril/pi-matrix HACS repository

HACS will not remove a repository while its integration is configured, so the entry has to be deleted and added again. Home Assistant keeps deleted entities and devices for 30 days; when the same unique ID comes back it restores the entity ID, name, area, icon, labels and disabled/hidden state, so dashboards, automations and history carry over. Lost: the pairing token (enter the panel code again), the entry's options and its HTTPS trust setting.

1. Make a Home Assistant backup and note the entry's options.
2. Delete the pi-matrix integration entry.
3. In HACS remove `metril/pi-matrix`, add `metril/ha-pi-matrix`, download v0.2.0 and restart Home Assistant.
4. Add pi-matrix again (discovery or IP), enter the code and set the options again.
5. Check entity IDs, dashboards and the camera. Do all of this within 30 days.

## Development

`uv sync --frozen`, `uv run pytest`, `uv run ruff check .`, `uv run mypy`.

Models in `api_models.py` are generated from `openapi/openapi.json`, a copy of the unit API document (`openapi/SOURCE` records where it came from). A daily workflow opens a PR when pi-matrix's document changes. Regenerate with `scripts/gen-py-models.sh` and commit the result.

Releases: the `manifest.json` version must equal the tag without the leading `v`; pushing a `vX.Y.Z` tag publishes the GitHub release.

## License

Proprietary. All rights reserved: no use without explicit permission from the author. See [LICENSE](LICENSE).
