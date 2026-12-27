"""Tests for the iLux config flow."""

from unittest.mock import AsyncMock

from bleak.exc import BleakError
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from iluxpy import IluxMesh
from iluxpy.simulator import SimulatedMesh
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ilux.const import CONF_MESH_NAME, CONF_MESH_PASSWORD, DOMAIN

from . import (
    CONNECT_ADDRESS,
    CUSTOM_MESH_NAME,
    CUSTOM_MESH_PASSWORD,
    CUSTOM_SERVICE_INFO,
    MESH_NAME,
    MESH_PASSWORD,
    NOT_ILUX_SERVICE_INFO,
    OTHER_ADDRESS,
    SERVICE_INFO,
    inject_service_info,
    make_service_info,
)

pytestmark = pytest.mark.usefixtures("mock_ilux_mesh")


def _flows(hass: HomeAssistant) -> list:
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_bluetooth_discovery_starts_flow(hass: HomeAssistant) -> None:
    """An advertisement with Telink manufacturer data starts a discovery flow (manifest matcher)."""
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done(wait_background_tasks=True)

    flows = _flows(hass)
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == SOURCE_BLUETOOTH
    assert flows[0]["context"]["unique_id"] == MESH_NAME
    assert flows[0]["step_id"] == "bluetooth_confirm"


async def test_bluetooth_confirm_derived_password(
    hass: HomeAssistant, mock_ilux_mesh: list[IluxMesh], sim: SimulatedMesh
) -> None:
    """A mesh with an app-generated name only needs a confirmation."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=SERVICE_INFO
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == {"name": MESH_NAME}
    assert not mock_ilux_mesh  # nothing connects before the user confirms

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == MESH_NAME
    assert result["data"] == {
        CONF_MESH_NAME: MESH_NAME,
        CONF_MESH_PASSWORD: MESH_PASSWORD,
    }
    assert result["result"].unique_id == MESH_NAME
    # Validation logged in through the discovered lamp and disconnected again.
    assert len(mock_ilux_mesh) >= 1
    assert mock_ilux_mesh[0].address == CONNECT_ADDRESS
    assert sim.client is not None


@pytest.mark.parametrize("sim_password", ["9999"])
async def test_bluetooth_confirm_wrong_derived_password(hass: HomeAssistant) -> None:
    """If the derived password is rejected, ask for the real one."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=SERVICE_INFO
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: "9999"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MESH_NAME: MESH_NAME, CONF_MESH_PASSWORD: "9999"}


@pytest.mark.parametrize(
    ("sim_name", "sim_password"), [(CUSTOM_MESH_NAME, CUSTOM_MESH_PASSWORD)]
)
async def test_bluetooth_password_step(hass: HomeAssistant) -> None:
    """A mesh whose password cannot be derived asks for it."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=CUSTOM_SERVICE_INFO
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["description_placeholders"] == {"name": CUSTOM_MESH_NAME}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: "0000"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == CUSTOM_MESH_NAME
    assert result["data"] == {
        CONF_MESH_NAME: CUSTOM_MESH_NAME,
        CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD,
    }


@pytest.mark.parametrize(
    ("sim_name", "sim_password"), [(CUSTOM_MESH_NAME, CUSTOM_MESH_PASSWORD)]
)
@pytest.mark.parametrize("password", ["", "x" * 17])
async def test_bluetooth_invalid_password(hass: HomeAssistant, password: str) -> None:
    """Passwords iluxpy cannot use are reported as such."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=CUSTOM_SERVICE_INFO
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: password}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": "invalid_password"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(("sim_name", "sim_password"), [("LEMesh", "5188")])
async def test_bluetooth_unprovisioned_mesh(hass: HomeAssistant) -> None:
    """New lamps in the default mesh can be set up with its well-known password."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=make_service_info("LEMesh"),
    )
    assert result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MESH_NAME: "LEMesh", CONF_MESH_PASSWORD: "5188"}


async def test_bluetooth_not_supported(hass: HomeAssistant) -> None:
    """Devices that are not iLUX lamps are rejected."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=NOT_ILUX_SERVICE_INFO
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_bluetooth_already_configured(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A mesh is only set up once, whichever lamp is discovered."""
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=make_service_info(MESH_NAME, OTHER_ADDRESS, mesh_address=0x82),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_bluetooth_already_in_progress(hass: HomeAssistant) -> None:
    """A second lamp of a mesh being set up does not start another flow."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=SERVICE_INFO
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=make_service_info(MESH_NAME, OTHER_ADDRESS, mesh_address=0x82),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (BleakError("boom"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
        (RuntimeError("unexpected"), "unknown"),
    ],
)
async def test_bluetooth_confirm_errors(
    hass: HomeAssistant, sim: SimulatedMesh, error: Exception, reason: str
) -> None:
    """Connection problems are shown on the confirm form and can be retried."""
    real_factory = sim.client_factory
    sim.client_factory = AsyncMock(side_effect=error)  # type: ignore[method-assign]

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=SERVICE_INFO
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    assert result["errors"] == {"base": reason}

    sim.client_factory = real_factory  # type: ignore[method-assign]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("sim_name", "sim_password"), [(CUSTOM_MESH_NAME, CUSTOM_MESH_PASSWORD)]
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [(BleakError("boom"), "cannot_connect"), (RuntimeError("?"), "unknown")],
)
async def test_password_step_errors(
    hass: HomeAssistant, sim: SimulatedMesh, error: Exception, reason: str
) -> None:
    """Connection problems on the password step keep the form open."""
    real_factory = sim.client_factory
    sim.client_factory = AsyncMock(side_effect=error)  # type: ignore[method-assign]

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=CUSTOM_SERVICE_INFO
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"
    assert result["errors"] == {"base": reason}

    sim.client_factory = real_factory  # type: ignore[method-assign]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_step(hass: HomeAssistant, mock_ilux_mesh: list[IluxMesh]) -> None:
    """The user picks a mesh from the lamps in range."""
    inject_service_info(hass, SERVICE_INFO)
    # A weaker lamp of the same mesh, and a lamp of another mesh.
    inject_service_info(
        hass, make_service_info(MESH_NAME, OTHER_ADDRESS, mesh_address=0x82, rssi=-90)
    )
    inject_service_info(
        hass, make_service_info(CUSTOM_MESH_NAME, "A4:C1:38:00:00:03", rssi=-70)
    )
    inject_service_info(hass, NOT_ILUX_SERVICE_INFO)
    await hass.async_block_till_done(wait_background_tasks=True)
    # Bluetooth discovery started flows for both meshes.
    assert len(_flows(hass)) == 2

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    schema = result["data_schema"].schema
    options = next(iter(v for k, v in schema.items() if k == CONF_MESH_NAME)).container
    assert sorted(options) == sorted([MESH_NAME, CUSTOM_MESH_NAME])

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_NAME: MESH_NAME}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_MESH_NAME: MESH_NAME,
        CONF_MESH_PASSWORD: MESH_PASSWORD,
    }
    # The strongest lamp of the mesh was used.
    assert mock_ilux_mesh[0].address == CONNECT_ADDRESS
    # The discovery flow for the same mesh went away once the entry was created.
    assert not [
        flow for flow in _flows(hass) if flow["context"].get("unique_id") == MESH_NAME
    ]


@pytest.mark.parametrize(
    ("sim_name", "sim_password"), [(CUSTOM_MESH_NAME, CUSTOM_MESH_PASSWORD)]
)
async def test_user_step_password(hass: HomeAssistant) -> None:
    """Picking a mesh with a custom name leads to the password step."""
    inject_service_info(hass, CUSTOM_SERVICE_INFO)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_NAME: CUSTOM_MESH_NAME}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: CUSTOM_MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == CUSTOM_MESH_NAME


async def test_user_step_no_devices(hass: HomeAssistant) -> None:
    """Abort when no lamp is in range."""
    inject_service_info(hass, NOT_ILUX_SERVICE_INFO)
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_step_skips_configured(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Meshes that are already set up are not offered again."""
    config_entry.add_to_hass(hass)
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_step_configured_meanwhile(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A mesh configured while the user form was open aborts."""
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_NAME: MESH_NAME}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def _reauth_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=MESH_NAME,
        unique_id=MESH_NAME,
        data={CONF_MESH_NAME: MESH_NAME, CONF_MESH_PASSWORD: "0000"},
    )


async def test_reauth(hass: HomeAssistant) -> None:
    """A rejected password can be replaced."""
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {"name": MESH_NAME}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: "1111"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: MESH_PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {CONF_MESH_NAME: MESH_NAME, CONF_MESH_PASSWORD: MESH_PASSWORD}


async def test_reauth_not_in_range(hass: HomeAssistant) -> None:
    """Reauth needs a lamp of the mesh in range to check the password."""
    entry = _reauth_entry()
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "not_in_range"}

    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: MESH_PASSWORD}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def test_reauth_cannot_connect(hass: HomeAssistant, sim: SimulatedMesh) -> None:
    """Connection problems during reauth keep the form open."""
    entry = _reauth_entry()
    entry.add_to_hass(hass)
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()
    sim.client_factory = AsyncMock(side_effect=BleakError("gone"))  # type: ignore[method-assign]

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MESH_PASSWORD: MESH_PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_MESH_PASSWORD] == "0000"
