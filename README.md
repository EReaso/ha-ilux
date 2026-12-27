# ha-ilux

> **Vibecoded, for personal use.** This project was written almost entirely with AI coding tools
> (Claude), including the code, tests and documentation. It is designed for my own personal use and
> shared as-is in case it helps someone else: expect rough edges, and no support or stability
> guarantees.

Home Assistant custom integration for **iLUX Mesh** Bluetooth lights (Lighting EVER / LE / Lepro lamps
that use the *iLUX Mesh* app). Fully local, built on [iluxpy](https://github.com/EReaso/iluxpy).

> **Status: alpha.** Tested against iluxpy's simulated mesh; please report how it behaves with real lamps.

## Features

- Bluetooth discovery of iLUX meshes (local adapters and ESPHome Bluetooth proxies).
- No password needed for app-created meshes (`DDHHMM` names) or new lamps (`LEMesh`); custom meshes ask for one.
- One config entry per mesh, one light entity per lamp, push updates (no polling).
- On/off, brightness, HS colour, colour temperature and built-in effects, depending on lamp type.
- Lamps that join the mesh later are added automatically.
- Automatic reconnect with backoff; switches to another lamp of the mesh if the current one disappears.
- Re-authentication flow if the mesh password changes; diagnostics with the password redacted.

## Installation

Requires Home Assistant 2026.10+ with Bluetooth set up.

### HACS (custom repository)

1. HACS → Integrations → ⋮ → Custom repositories
2. Add `https://github.com/EReaso/ha-ilux` with category **Integration**
3. Install **iLux** and restart Home Assistant

### Manual

Copy `custom_components/ilux` into your Home Assistant `config/custom_components/` directory and restart.

iluxpy isn't on PyPI yet, so Home Assistant installs it from GitHub (pinned commit in `manifest.json`).

## Setup

Lamps in range are discovered automatically. Otherwise: Settings → Devices & Services → Add Integration →
**iLux**, then pick the mesh.

## Known gaps

- **Local Linux BlueZ (BlueZ #2383):** iLUX lamps omit the standard `0x2902` CCCD on their notify
  characteristic (only exposing a `0x2901` `"Status"` user description). Stock BlueZ synthesizes a
  fake `0x2902` at that handle, which breaks `StartNotify`. Connect through an ESPHome Bluetooth
  proxy, or run a BlueZ patched to discover single descriptors instead of synthesizing `0x2902`.
- Which end of the colour-temperature scale is warm is unverified (`COLOR_TEMP_ZERO_IS_WARM` in `const.py`).
- Discovery matches Telink's Bluetooth company ID, which other Telink-mesh brands share.

## Development

```sh
uv venv --python 3.14 && uv pip install -r requirements_test.txt -e ../iluxpy
.venv/bin/pytest tests --cov=custom_components.ilux
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```
