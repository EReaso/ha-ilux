"""Tests for setting up and unloading the iLux integration."""

from unittest.mock import AsyncMock

from bleak.exc import BleakError
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from iluxpy import IluxMesh
from iluxpy.simulator import SimulatedMesh
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ilux.const import CONF_MESH_NAME, CONF_MESH_PASSWORD, DOMAIN

from . import (
    CONNECT_ADDRESS,
    MESH_NAME,
    OTHER_ADDRESS,
    inject_service_info,
    make_service_info,
    setup_entry,
)


async def test_setup_and_unload(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    sim: SimulatedMesh,
    entity_registry: er.EntityRegistry,
) -> None:
    """The entry connects to the mesh, creates a light per lamp and disconnects on unload."""
    entry = init_integration
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.connected
    assert coordinator.mesh_name == MESH_NAME
    assert coordinator.known_addresses == {0x81, 0x82}
    assert sim.client is not None and sim.client.is_connected

    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert {e.unique_id for e in entities} == {f"{MESH_NAME}-0081", f"{MESH_NAME}-0082"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not sim.client.is_connected
    for entity in entities:
        state = hass.states.get(entity.entity_id)
        assert state is not None and state.state == STATE_UNAVAILABLE


async def test_setup_retry_when_not_in_range(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_ilux_mesh: list[IluxMesh]
) -> None:
    """Without a lamp of the mesh in range, setup is retried later."""
    config_entry.add_to_hass(hass)
    # A lamp of a different mesh does not count.
    inject_service_info(hass, make_service_info("201112", OTHER_ADDRESS))
    await hass.async_block_till_done()

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not mock_ilux_mesh


@pytest.mark.parametrize("error", [BleakError("no slot"), TimeoutError()])
async def test_setup_retry_on_connection_error(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
    sim: SimulatedMesh,
    error: Exception,
) -> None:
    """Connection problems make setup retry."""
    sim.client_factory = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    await setup_entry(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("sim_password", ["1111"])
async def test_setup_auth_failed_starts_reauth(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_ilux_mesh: list[IluxMesh]
) -> None:
    """A rejected password fails setup and asks the user to reauthenticate."""
    await setup_entry(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == config_entry.entry_id


async def test_connects_through_strongest_lamp(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_ilux_mesh: list[IluxMesh]
) -> None:
    """The lamp with the best signal is used to reach the mesh."""
    config_entry.add_to_hass(hass)
    inject_service_info(
        hass, make_service_info(MESH_NAME, OTHER_ADDRESS, mesh_address=0x82, rssi=-90)
    )
    inject_service_info(hass, make_service_info(MESH_NAME, CONNECT_ADDRESS, rssi=-50))
    await hass.async_block_till_done()

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.mesh.address == CONNECT_ADDRESS


async def test_password_from_entry_is_used(
    hass: HomeAssistant, mock_ilux_mesh: list[IluxMesh]
) -> None:
    """The stored password (not a derived one) is used to log in."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MESH_NAME,
        data={CONF_MESH_NAME: MESH_NAME, CONF_MESH_PASSWORD: "9999"},
    )
    await setup_entry(hass, entry)
    # The simulator only accepts the derived password, so the stored one must have been tried.
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_stop_disconnects(
    hass: HomeAssistant, init_integration: MockConfigEntry, sim: SimulatedMesh
) -> None:
    """Home Assistant stopping closes the Bluetooth connection."""
    assert sim.client is not None and sim.client.is_connected
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not sim.client.is_connected
