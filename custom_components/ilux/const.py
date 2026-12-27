"""Constants for the iLux integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "ilux"
MANUFACTURER: Final = "Lighting EVER"

# Telink's Bluetooth company ID (0x0211); iLUX lamps advertise it in manufacturer data.
TELINK_MANUFACTURER_ID: Final = 0x0211

CONF_MESH_NAME: Final = "mesh_name"
CONF_MESH_PASSWORD: Final = "mesh_password"

# Seconds to wait for lamps to report after connecting and refreshing.
STARTUP_LIGHT_TIMEOUT: Final = 5.0
# Reconnect backoff, in seconds.
RECONNECT_INITIAL_DELAY: Final = 5.0
RECONNECT_MAX_DELAY: Final = 300.0

# Dispatcher signal (format with entry_id) sent with a mesh address when a new lamp appears.
SIGNAL_NEW_LIGHT: Final = "ilux_new_light_{}"

# Colour temperature range exposed to Home Assistant. iluxpy uses the app's 0-100 slider.
MIN_COLOR_TEMP_KELVIN: Final = 2700
MAX_COLOR_TEMP_KELVIN: Final = 6500
# Which end of the 0-100 slider is warm still needs checking on a real lamp.
COLOR_TEMP_ZERO_IS_WARM: Final = True
