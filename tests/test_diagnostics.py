"""Tests for iLux diagnostics."""

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.ilux.const import CONF_MESH_NAME, CONF_MESH_PASSWORD

from . import CONNECT_ADDRESS, DESK_MAC, MESH_NAME, MESH_PASSWORD


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
) -> None:
    """Diagnostics describe the mesh and its lamps without the password."""
    result = await get_diagnostics_for_config_entry(hass, hass_client, init_integration)

    assert result["entry"]["data"] == {
        CONF_MESH_NAME: MESH_NAME,
        CONF_MESH_PASSWORD: "**REDACTED**",
    }
    assert MESH_PASSWORD not in str(result)

    assert result["coordinator"]["mesh_name"] == MESH_NAME
    assert result["coordinator"]["connected"] is True
    assert result["coordinator"]["known_addresses"] == ["0x0081", "0x0082"]

    mesh = result["mesh"]
    assert mesh["connected"] is True
    assert mesh["connected_through"] == CONNECT_ADDRESS
    lights = {light["address"]: light for light in result["coordinator"]["lights"]}
    assert set(lights) == {"0x0081", "0x0082"}

    desk = lights["0x0081"]
    assert desk["name"] == "Desk"
    assert desk["online"] is True
    assert desk["state"]["is_on"] is True
    assert desk["state"]["brightness"] == 100
    assert desk["state"]["data_type"] == "LEVEL"
    assert desk["details"] == {
        "device_type": "LIGHT_RGBWC",
        "secondary_type": "BULB",
        "firmware_version": 17,
        "mac": DESK_MAC,
    }
    assert lights["0x0082"]["state"]["data_type"] == "CCT"


async def test_diagnostics_disconnected(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    init_integration: MockConfigEntry,
) -> None:
    """Diagnostics work while the mesh is disconnected."""
    await init_integration.runtime_data.async_stop()
    result = await get_diagnostics_for_config_entry(hass, hass_client, init_integration)
    assert result["entry"]["data"][CONF_MESH_PASSWORD] == "**REDACTED**"
    assert result["coordinator"]["connected"] is False
    assert result["mesh"] is None
