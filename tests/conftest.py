"""Fixtures for iLux tests."""

from collections.abc import Generator
from typing import Any
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from homeassistant.core import HomeAssistant
from iluxpy import DataType, DeviceType, IluxMesh
from iluxpy.simulator import SimulatedLamp, SimulatedMesh
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ilux.const import CONF_MESH_NAME, CONF_MESH_PASSWORD, DOMAIN

from . import CONNECT_ADDRESS, DESK_MAC, MESH_NAME, MESH_PASSWORD, SPOT_MAC, setup_entry


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom_components/ilux in every test."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth(
    auto_enable_custom_integrations: None, enable_bluetooth: None
) -> None:
    """Set up a mocked Bluetooth stack in every test.

    Custom integrations must be enabled first so Bluetooth picks up our manifest matcher.
    """


@pytest.fixture(autouse=True)
def fast_timeouts() -> Generator[None]:
    """Do not wait seconds for lamps to report during setup in tests."""
    with patch("custom_components.ilux.coordinator.STARTUP_LIGHT_TIMEOUT", 0.1):
        yield


@pytest.fixture
def lamps() -> list[SimulatedLamp]:
    """Lamps in the simulated mesh; override (or parametrize) to change them."""
    return [
        SimulatedLamp(
            0x81,
            mac=DESK_MAC,
            name="Desk",
            device_type=DeviceType.LIGHT_RGBWC,
            is_on=True,
            brightness=100,
            data_type=DataType.LEVEL,
        ),
        SimulatedLamp(
            0x82,
            mac=SPOT_MAC,
            device_type=DeviceType.LIGHT_CCT,
            data_type=DataType.CCT,
            color_temp=0,
        ),
    ]


@pytest.fixture
def sim_password() -> str:
    """Password the simulated mesh accepts."""
    return MESH_PASSWORD


@pytest.fixture
def sim_name() -> str:
    """Name of the simulated mesh."""
    return MESH_NAME


@pytest.fixture
def sim(sim_name: str, sim_password: str, lamps: list[SimulatedLamp]) -> SimulatedMesh:
    """Return an in-memory mesh reachable through the lamp at ``CONNECT_ADDRESS``."""
    return SimulatedMesh(sim_name, sim_password, lamps, connect_mac=CONNECT_ADDRESS)


@pytest.fixture
def mock_ilux_mesh(sim: SimulatedMesh) -> Generator[list[IluxMesh]]:
    """Make the integration's ``IluxMesh`` talk to the simulator; yields every mesh created."""
    created: list[IluxMesh] = []

    async def client_factory(ble_device: BLEDevice, disconnected_callback: Any) -> Any:
        # Looked up on every call so tests can swap ``sim.client_factory`` to inject failures.
        return await sim.client_factory(ble_device, disconnected_callback)

    def factory(
        ble_device: BLEDevice,
        mesh_name: str,
        mesh_password: str | None = None,
        **kwargs: Any,
    ) -> IluxMesh:
        kwargs["client_factory"] = client_factory
        mesh = IluxMesh(ble_device, mesh_name, mesh_password, **kwargs)
        created.append(mesh)
        return mesh

    with (
        patch("custom_components.ilux.coordinator.IluxMesh", new=factory),
        patch("custom_components.ilux.config_flow.IluxMesh", new=factory),
    ):
        yield created


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return a config entry for the simulated mesh."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=MESH_NAME,
        unique_id=MESH_NAME,
        data={CONF_MESH_NAME: MESH_NAME, CONF_MESH_PASSWORD: MESH_PASSWORD},
    )


@pytest.fixture
async def init_integration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
) -> MockConfigEntry:
    """Set up the integration against the simulated mesh."""
    await setup_entry(hass, config_entry)
    return config_entry
