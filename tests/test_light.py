"""Tests for iLux lights."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_EFFECT_LIST,
    ATTR_HS_COLOR,
    ATTR_MAX_COLOR_TEMP_KELVIN,
    ATTR_MIN_COLOR_TEMP_KELVIN,
    ATTR_SUPPORTED_COLOR_MODES,
    DOMAIN as LIGHT_DOMAIN,
    EFFECT_OFF,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    ColorMode,
    LightEntityFeature,
)
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import homeassistant.util.dt as dt_util
from iluxpy import (
    DataType,
    DeviceDetails,
    DeviceType,
    Effect,
    IluxMesh,
    Light,
    LightState,
    ResponseTimeoutError,
)
from iluxpy.color import hs_to_bytes
from iluxpy.const import (
    BUNCH_EFFECTS,
    CCT_MAX,
    EFFECT_NAMES,
    LIGHT_EFFECTS,
    Opcode,
    QueryType,
)
from iluxpy.simulator import SimulatedLamp, SimulatedMesh
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ilux.color_calibration import (
    bytes_to_calibrated_hs,
    calibrated_hs_to_bytes,
)
from custom_components.ilux.const import (
    DOMAIN,
    EMULATED_MAX_COLOR_TEMP_KELVIN,
    EMULATED_MIN_COLOR_TEMP_KELVIN,
    MANUFACTURER,
    MAX_COLOR_TEMP_KELVIN,
    MIN_COLOR_TEMP_KELVIN,
    RECONNECT_INITIAL_DELAY,
)
from custom_components.ilux.light import (
    color_temp_to_kelvin,
    kelvin_to_color_temp,
    kelvin_to_emulated_hs_bytes,
    supported_color_modes,
    uses_emulated_color_temp,
)

from . import (
    CONNECT_ADDRESS,
    DESK_MAC,
    MESH_NAME,
    OTHER_ADDRESS,
    inject_service_info,
    make_service_info,
    setup_entry,
)

LIGHT_EFFECT_NAMES = [EFFECT_NAMES[effect] for effect in LIGHT_EFFECTS]
BUNCH_EFFECT_NAMES = [EFFECT_NAMES[effect] for effect in BUNCH_EFFECTS]


def _entity_id(entity_registry: er.EntityRegistry, address: int) -> str:
    entity_id = entity_registry.async_get_entity_id(
        LIGHT_DOMAIN, DOMAIN, f"{MESH_NAME}-{address:04x}"
    )
    assert entity_id is not None, f"no entity for {address:#06x}"
    return entity_id


@pytest.fixture
def desk(entity_registry: er.EntityRegistry, init_integration: MockConfigEntry) -> str:
    """Entity ID of the RGBWC lamp at 0x81."""
    return _entity_id(entity_registry, 0x81)


@pytest.fixture
def spot(entity_registry: er.EntityRegistry, init_integration: MockConfigEntry) -> str:
    """Entity ID of the CCT lamp at 0x82."""
    return _entity_id(entity_registry, 0x82)


async def _call(hass: HomeAssistant, service: str, entity_id: str, **data) -> None:
    await hass.services.async_call(
        LIGHT_DOMAIN, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


def _push(
    sim: SimulatedMesh, lamp: SimulatedLamp, opcode: Opcode = Opcode.DEVICE_STATE
) -> None:
    """Make a lamp send a status report, as if changed from the app or a remote."""
    assert sim.client is not None
    sim.client.push(lamp.address, opcode, lamp.status_block())


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


# --- Entities and devices -------------------------------------------------------------------


async def test_entities(hass: HomeAssistant, desk: str, spot: str) -> None:
    """Each lamp gets a light with its initial state."""
    assert desk == "light.desk"
    state = hass.states.get(desk)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes[ATTR_BRIGHTNESS] == 100
    assert set(state.attributes[ATTR_SUPPORTED_COLOR_MODES]) == {
        ColorMode.HS,
        ColorMode.COLOR_TEMP,
    }
    assert state.attributes[ATTR_SUPPORTED_FEATURES] == LightEntityFeature.EFFECT
    assert state.attributes[ATTR_EFFECT_LIST] == [EFFECT_OFF, *LIGHT_EFFECT_NAMES]
    assert state.attributes[ATTR_EFFECT] in (None, EFFECT_OFF)
    assert state.attributes[ATTR_MIN_COLOR_TEMP_KELVIN] == MIN_COLOR_TEMP_KELVIN
    assert state.attributes[ATTR_MAX_COLOR_TEMP_KELVIN] == MAX_COLOR_TEMP_KELVIN
    assert state.attributes[ATTR_COLOR_MODE] in (ColorMode.HS, ColorMode.COLOR_TEMP)

    state = hass.states.get(spot)
    assert state is not None
    assert state.state == STATE_OFF
    assert state.attributes[ATTR_SUPPORTED_COLOR_MODES] == [ColorMode.COLOR_TEMP]
    assert state.attributes[ATTR_SUPPORTED_FEATURES] == 0
    assert ATTR_EFFECT_LIST not in state.attributes


async def test_devices(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Each lamp is a device with information from its details and name."""
    entry_id = init_integration.entry_id
    desk = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0081"), entry_id
    )
    assert desk is not None
    assert desk.name == "Desk"
    assert desk.manufacturer == MANUFACTURER
    assert desk.model == "Light RGBWC"
    assert desk.sw_version == "17"
    # The Bluetooth connection comes from the lamp's advertisement (SERVICE_INFO
    # advertises mesh address 0x81 from CONNECT_ADDRESS), not from its details.
    assert desk.connections == {(dr.CONNECTION_BLUETOOTH, CONNECT_ADDRESS.lower())}
    assert desk.config_entry_id == entry_id

    spot = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0082"), entry_id
    )
    assert spot is not None
    assert spot.name == "iLux 0x0082"
    assert spot.model == "Light CCT"
    assert spot.connections == set()

    # Once the spot advertises, its device gets the Bluetooth connection.
    inject_service_info(
        hass, make_service_info(MESH_NAME, OTHER_ADDRESS, mesh_address=0x82)
    )
    await hass.async_block_till_done()
    spot = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0082"), entry_id
    )
    assert spot is not None
    assert spot.connections == {(dr.CONNECTION_BLUETOOTH, OTHER_ADDRESS.lower())}


@pytest.mark.parametrize(
    ("device_type", "color_modes", "effects"),
    [
        (
            DeviceType.LIGHT_RGBWC,
            {ColorMode.HS, ColorMode.COLOR_TEMP},
            LIGHT_EFFECT_NAMES,
        ),
        (
            DeviceType.LIGHT_RGBW,
            {ColorMode.HS, ColorMode.COLOR_TEMP},
            LIGHT_EFFECT_NAMES,
        ),
        (
            DeviceType.LIGHT_RGB,
            {ColorMode.HS, ColorMode.COLOR_TEMP},
            LIGHT_EFFECT_NAMES,
        ),
        (
            DeviceType.LIGHT_BELT,
            {ColorMode.HS, ColorMode.COLOR_TEMP},
            LIGHT_EFFECT_NAMES,
        ),
        (
            DeviceType.LIGHT_BUNCH,
            {ColorMode.HS, ColorMode.COLOR_TEMP},
            BUNCH_EFFECT_NAMES,
        ),
        (DeviceType.LIGHT_CCT, {ColorMode.COLOR_TEMP}, None),
        (DeviceType.LIGHT_DIMMABLE, {ColorMode.BRIGHTNESS}, None),
        (DeviceType.LIGHT_POWER_LI, {ColorMode.BRIGHTNESS}, None),
        (DeviceType.LIGHT_SWITCH, {ColorMode.ONOFF}, None),
    ],
)
async def test_color_modes_per_device_type(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
    lamps: list[SimulatedLamp],
    device_type: DeviceType,
    color_modes: set[ColorMode],
    effects: list[str] | None,
) -> None:
    """Colour modes and effects follow the lamp's device type."""
    # ``lamps`` is the list the simulator uses.
    lamps[:] = [SimulatedLamp(0x81, mac=DESK_MAC, device_type=device_type, is_on=True)]
    await setup_entry(hass, config_entry)
    state = hass.states.get(_entity_id(entity_registry, 0x81))
    assert state is not None
    assert set(state.attributes[ATTR_SUPPORTED_COLOR_MODES]) == color_modes
    assert state.attributes[ATTR_COLOR_MODE] in color_modes
    if effects is None:
        assert ATTR_EFFECT_LIST not in state.attributes
    else:
        assert state.attributes[ATTR_EFFECT_LIST] == [EFFECT_OFF, *effects]


@pytest.mark.parametrize(
    "lamps",
    [
        [
            SimulatedLamp(0x81, mac=DESK_MAC, device_type=DeviceType.LIGHT_RGB),
            SimulatedLamp(0x90, device_type=DeviceType.ONE_KEY),
            SimulatedLamp(0x91, device_type=DeviceType.SENSOR_MOTION),
        ]
    ],
)
async def test_non_lights_are_skipped(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Remotes and sensors in the mesh do not become lights."""
    entities = er.async_entries_for_config_entry(
        entity_registry, init_integration.entry_id
    )
    assert [e.unique_id for e in entities] == [f"{MESH_NAME}-0081"]


def test_helpers() -> None:
    """Kelvin conversion and colour modes for lamps whose details are unknown."""
    assert kelvin_to_color_temp(MIN_COLOR_TEMP_KELVIN) == 0
    assert kelvin_to_color_temp(MAX_COLOR_TEMP_KELVIN) == CCT_MAX
    assert kelvin_to_color_temp(4600) == round(CCT_MAX / 2)
    assert kelvin_to_color_temp(1000) == 0
    assert kelvin_to_color_temp(10000) == CCT_MAX
    assert color_temp_to_kelvin(0) == MIN_COLOR_TEMP_KELVIN
    assert color_temp_to_kelvin(CCT_MAX) == MAX_COLOR_TEMP_KELVIN
    for value in range(CCT_MAX + 1):
        assert kelvin_to_color_temp(color_temp_to_kelvin(value)) == value

    unknown = Light(address=0x81, state=LightState(address=0x81))
    assert supported_color_modes(unknown) == {ColorMode.HS, ColorMode.COLOR_TEMP}
    assert supported_color_modes(None) == {ColorMode.HS, ColorMode.COLOR_TEMP}
    assert not uses_emulated_color_temp(unknown)
    known = Light(
        address=0x81,
        state=LightState(address=0x81),
        details=DeviceDetails(0x81, DeviceType.LIGHT_CCT, 1, 17, DESK_MAC, b"\0" * 6),
    )
    assert supported_color_modes(known) == {ColorMode.COLOR_TEMP}
    assert not uses_emulated_color_temp(known)
    rgb_only = Light(
        address=0x81,
        state=LightState(address=0x81),
        details=DeviceDetails(0x81, DeviceType.LIGHT_RGB, 4, 7, DESK_MAC, b"\0" * 6),
    )
    assert supported_color_modes(rgb_only) == {ColorMode.HS, ColorMode.COLOR_TEMP}
    assert uses_emulated_color_temp(rgb_only)

    # Emulated colour temperature is monotonic in both hue (warmer -> cooler) and sat.
    assert kelvin_to_emulated_hs_bytes(1000) == (14, 255)
    assert kelvin_to_emulated_hs_bytes(2000) == (22, 255)
    assert kelvin_to_emulated_hs_bytes(4000) == (42, 184)
    assert kelvin_to_emulated_hs_bytes(6500) == (48, 155)
    assert kelvin_to_emulated_hs_bytes(500) == (14, 255)
    assert kelvin_to_emulated_hs_bytes(9000) == (48, 155)
    # Older fw <= 5 RGB floodlights apply a hue offset to compensate for stronger green.
    assert kelvin_to_emulated_hs_bytes(4000, firmware_version=7) == (42, 184)
    assert kelvin_to_emulated_hs_bytes(4000, firmware_version=5) == (39, 184)
    assert kelvin_to_emulated_hs_bytes(2000, firmware_version=5) == (19, 255)
    prev_h, prev_s = 0, 256
    for kelvin in (
        1000,
        1800,
        2000,
        2200,
        2500,
        2700,
        3000,
        3500,
        4000,
        4500,
        5000,
        5500,
        6500,
    ):
        h_val, s_val = kelvin_to_emulated_hs_bytes(kelvin)
        assert h_val >= prev_h and s_val <= prev_s
        prev_h, prev_s = h_val, s_val

    # Calibrated 2D HS wheel maps primaries, secondaries, white and pastels accurately.
    assert calibrated_hs_to_bytes(0, 100) == (0, 255)
    assert calibrated_hs_to_bytes(120, 100) == (72, 255)
    assert calibrated_hs_to_bytes(240, 100) == (170, 255)
    assert calibrated_hs_to_bytes(0, 0) == (48, 156)
    assert bytes_to_calibrated_hs(48, 156)[1] < 3.0
    for target_h, target_s in (
        (0, 100),
        (60, 100),
        (120, 100),
        (180, 100),
        (240, 100),
        (300, 100),
        (0, 50),
        (60, 50),
        (180, 50),
        (240, 50),
        (300, 50),
    ):
        hb, sb = calibrated_hs_to_bytes(target_h, target_s)
        rt_h, rt_s = bytes_to_calibrated_hs(hb, sb)
        hue_err = min((rt_h - target_h) % 360.0, (target_h - rt_h) % 360.0)
        assert hue_err <= 5.0, (target_h, target_s, (hb, sb), (rt_h, rt_s))
        assert abs(rt_s - target_s) <= 4.0, (target_h, target_s, (hb, sb), (rt_h, rt_s))


# --- Commands -------------------------------------------------------------------------------


async def test_turn_on_off(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """Turning on and off reaches the lamp."""
    lamp = sim.lamp(0x81)
    assert lamp is not None

    await _call(hass, SERVICE_TURN_OFF, desk)
    assert not lamp.is_on
    assert hass.states.get(desk).state == STATE_OFF

    await _call(hass, SERVICE_TURN_ON, desk)
    assert lamp.is_on
    assert hass.states.get(desk).state == STATE_ON
    # Only the addressed lamp was switched.
    assert not sim.lamp(0x82).is_on


async def test_brightness(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """Brightness is sent as 0-255, like Home Assistant uses."""
    lamp = sim.lamp(0x81)
    await _call(hass, SERVICE_TURN_OFF, desk)
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_BRIGHTNESS: 128})
    assert lamp.is_on
    assert lamp.brightness == 128
    state = hass.states.get(desk)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_BRIGHTNESS] == 128


async def test_hs_color(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """HS colour is sent in lamp units and reported back."""
    lamp = sim.lamp(0x81)
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_HS_COLOR: (120, 50)})
    assert (lamp.hue, lamp.saturation) == hs_to_bytes(120, 50)
    assert lamp.data_type == DataType.COLOR
    state = hass.states.get(desk)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS
    hue, sat = state.attributes[ATTR_HS_COLOR]
    assert hue == pytest.approx(120, abs=1)
    assert sat == pytest.approx(50, abs=1)

    await _call(
        hass, SERVICE_TURN_ON, desk, **{ATTR_HS_COLOR: (240, 100), ATTR_BRIGHTNESS: 50}
    )
    assert (lamp.hue, lamp.saturation) == hs_to_bytes(240, 100)
    assert lamp.brightness == 50
    assert hass.states.get(desk).attributes[ATTR_BRIGHTNESS] == 50


async def test_color_temp(
    hass: HomeAssistant, desk: str, spot: str, sim: SimulatedMesh
) -> None:
    """Colour temperature is mapped from kelvin to the lamp's 0-255 scale."""
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_COLOR_TEMP_KELVIN: 4600})
    lamp = sim.lamp(0x81)
    assert lamp.color_temp == kelvin_to_color_temp(4600)
    assert lamp.data_type == DataType.CCT
    state = hass.states.get(desk)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == color_temp_to_kelvin(
        lamp.color_temp
    )

    await _call(
        hass,
        SERVICE_TURN_ON,
        spot,
        **{ATTR_COLOR_TEMP_KELVIN: MAX_COLOR_TEMP_KELVIN, ATTR_BRIGHTNESS: 200},
    )
    lamp = sim.lamp(0x82)
    assert lamp.is_on
    assert lamp.color_temp == CCT_MAX
    assert lamp.brightness == 200
    state = hass.states.get(spot)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == MAX_COLOR_TEMP_KELVIN
    assert state.attributes[ATTR_BRIGHTNESS] == 200


@pytest.mark.parametrize(
    "lamps",
    [
        [
            SimulatedLamp(
                0x81,
                mac=DESK_MAC,
                name="Floodlight",
                device_type=DeviceType.LIGHT_RGB,
                is_on=True,
                data_type=DataType.COLOR,
                brightness=100,
                hue=85,
                saturation=255,
            )
        ]
    ],
)
async def test_emulated_color_temp_on_rgb_lamp(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    sim: SimulatedMesh,
) -> None:
    """RGB-only lamps emulate colour temperature over RGB and keep COLOR_TEMP mode."""
    entity_id = _entity_id(entity_registry, 0x81)
    lamp = sim.lamp(0x81)
    assert lamp is not None

    state = hass.states.get(entity_id)
    assert state is not None
    assert set(state.attributes[ATTR_SUPPORTED_COLOR_MODES]) == {
        ColorMode.HS,
        ColorMode.COLOR_TEMP,
    }
    assert (
        state.attributes[ATTR_MIN_COLOR_TEMP_KELVIN] == EMULATED_MIN_COLOR_TEMP_KELVIN
    )
    assert (
        state.attributes[ATTR_MAX_COLOR_TEMP_KELVIN] == EMULATED_MAX_COLOR_TEMP_KELVIN
    )

    # Setting a warm colour temperature sends calibrated (hue, sat) and stays in COLOR_TEMP.
    await _call(
        hass,
        SERVICE_TURN_ON,
        entity_id,
        **{ATTR_COLOR_TEMP_KELVIN: 2000, ATTR_BRIGHTNESS: 90},
    )
    expected_hs = kelvin_to_emulated_hs_bytes(
        2000, firmware_version=lamp.firmware_version
    )
    assert lamp.data_type == DataType.COLOR
    assert (lamp.hue, lamp.saturation, lamp.brightness) == (*expected_hs, 90)
    state = hass.states.get(entity_id)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2000
    assert state.attributes[ATTR_BRIGHTNESS] == 90

    # A real-lamp 0xDC report with placeholder hue=0, sat=255 must keep emulated COLOR_TEMP.
    assert sim.client is not None
    sim.client.push(0x81, Opcode.ONLINE_STATUS, bytes.fromhex("819703015a00ff810000"))
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2000
    assert state.attributes[ATTR_BRIGHTNESS] == 0x5A

    # Adjusting brightness alone preserves emulated COLOR_TEMP.
    await _call(hass, SERVICE_TURN_ON, entity_id, **{ATTR_BRIGHTNESS: 150})
    state = hass.states.get(entity_id)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2000
    assert state.attributes[ATTR_BRIGHTNESS] == 150

    # An external colour change (0xDB with a different colour) leaves emulated COLOR_TEMP.
    lamp.hue, lamp.saturation = hs_to_bytes(240, 100)
    _push(sim, lamp, Opcode.DEVICE_STATE)
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS
    assert state.attributes[ATTR_HS_COLOR][0] == pytest.approx(240, abs=1)

    # Setting hs_color directly also clears emulated COLOR_TEMP and uses calibrated HS.
    await _call(hass, SERVICE_TURN_ON, entity_id, **{ATTR_COLOR_TEMP_KELVIN: 2700})
    assert (
        hass.states.get(entity_id).attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    )
    await _call(hass, SERVICE_TURN_ON, entity_id, **{ATTR_HS_COLOR: (180, 50)})
    assert (lamp.hue, lamp.saturation) == calibrated_hs_to_bytes(180, 50)
    state = hass.states.get(entity_id)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS
    assert state.attributes[ATTR_HS_COLOR] == pytest.approx((180, 50), abs=2)

    # Pure white on the HS wheel sends the calibrated D65 white point (not sat_byte=0 violet).
    await _call(hass, SERVICE_TURN_ON, entity_id, **{ATTR_HS_COLOR: (0, 0)})
    assert (lamp.hue, lamp.saturation) == (48, 156)
    assert hass.states.get(entity_id).attributes[ATTR_HS_COLOR][1] < 3.0


async def test_effect(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """Effects start and stop on the lamp."""
    lamp = sim.lamp(0x81)
    await _call(hass, SERVICE_TURN_OFF, desk)
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: "7 colors"})
    assert lamp.is_on
    assert lamp.data_type == DataType.DYNAMIC
    assert lamp.effect == Effect.SEVEN_COLORS
    state = hass.states.get(desk)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_EFFECT] == "7 colors"
    # While an effect runs only brightness can be adjusted (allowed by HA for effects).
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.BRIGHTNESS

    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: EFFECT_OFF})
    assert lamp.data_type != DataType.DYNAMIC
    state = hass.states.get(desk)
    assert state.attributes[ATTR_EFFECT] in (None, EFFECT_OFF)


async def test_effect_stopped_by_color(
    hass: HomeAssistant, desk: str, sim: SimulatedMesh
) -> None:
    """Setting a colour ends a running effect."""
    lamp = sim.lamp(0x81)
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: "Random colors"})
    assert lamp.effect == Effect.RANDOM_COLORS
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_HS_COLOR: (0, 100)})
    assert lamp.data_type == DataType.COLOR
    state = hass.states.get(desk)
    assert state.attributes[ATTR_EFFECT] in (None, EFFECT_OFF)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS


@pytest.mark.parametrize(
    "lamps",
    [
        [
            SimulatedLamp(
                0x81, mac=DESK_MAC, name="Desk", device_type=DeviceType.LIGHT_BUNCH
            )
        ]
    ],
)
async def test_bunch_effect(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """String lights use their own effects."""
    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: "Fireworks"})
    assert sim.lamp(0x81).effect == Effect.BUNCH_FIREWORKS
    assert hass.states.get(desk).attributes[ATTR_EFFECT] == "Fireworks"


async def test_unknown_effect(hass: HomeAssistant, desk: str) -> None:
    """Effects the lamp does not offer are rejected."""
    with pytest.raises(ServiceValidationError):
        await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: "Fireworks"})


async def test_command_error(
    hass: HomeAssistant, desk: str, sim: SimulatedMesh
) -> None:
    """Bluetooth errors while sending are reported to the caller."""
    assert sim.client is not None
    sim.client.write_gatt_char = AsyncMock(side_effect=BleakError("write failed"))  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await _call(hass, SERVICE_TURN_OFF, desk)
    with pytest.raises(HomeAssistantError):
        await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_BRIGHTNESS: 10})
    assert hass.states.get(desk).state == STATE_ON


@pytest.fixture
def quiet_sim(sim: SimulatedMesh) -> SimulatedMesh:
    """Make the simulated lamps stay silent after commands."""
    sim.report_on_change = False
    return sim


async def test_optimistic_state(
    hass: HomeAssistant, quiet_sim: SimulatedMesh, desk: str
) -> None:
    """State is updated right away even if the lamp does not report back."""
    await _call(hass, SERVICE_TURN_OFF, desk)
    assert hass.states.get(desk).state == STATE_OFF

    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_BRIGHTNESS: 42})
    state = hass.states.get(desk)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_BRIGHTNESS] == 42

    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_HS_COLOR: (300, 80)})
    state = hass.states.get(desk)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS
    assert state.attributes[ATTR_HS_COLOR] == pytest.approx((300, 80))

    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_COLOR_TEMP_KELVIN: 2700})
    state = hass.states.get(desk)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == 2700

    await _call(hass, SERVICE_TURN_ON, desk, **{ATTR_EFFECT: "3 colors"})
    assert hass.states.get(desk).attributes[ATTR_EFFECT] == "3 colors"

    # The lamp's next real report wins.
    lamp = quiet_sim.lamp(0x81)
    lamp.data_type, lamp.is_on = DataType.LEVEL, False
    _push(quiet_sim, lamp)
    await hass.async_block_till_done()
    state = hass.states.get(desk)
    assert state.state == STATE_OFF
    assert state.attributes[ATTR_EFFECT] is None


# --- Push updates and availability ----------------------------------------------------------


async def test_push_update(hass: HomeAssistant, desk: str, sim: SimulatedMesh) -> None:
    """Changes made elsewhere (app, remote) show up without polling."""
    lamp = sim.lamp(0x81)
    lamp.is_on, lamp.data_type, lamp.brightness = True, DataType.COLOR, 30
    lamp.hue, lamp.saturation = hs_to_bytes(60, 100)
    _push(sim, lamp)
    await hass.async_block_till_done()

    state = hass.states.get(desk)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_BRIGHTNESS] == 30
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.HS
    assert state.attributes[ATTR_HS_COLOR][0] == pytest.approx(60, abs=1)

    lamp.data_type, lamp.color_temp = DataType.CCT, 0
    _push(sim, lamp)
    await hass.async_block_till_done()
    state = hass.states.get(desk)
    assert state.attributes[ATTR_COLOR_MODE] == ColorMode.COLOR_TEMP
    assert state.attributes[ATTR_COLOR_TEMP_KELVIN] == MIN_COLOR_TEMP_KELVIN

    lamp.data_type, lamp.effect = DataType.DYNAMIC, Effect.THREE_COLORS
    _push(sim, lamp)
    await hass.async_block_till_done()
    assert hass.states.get(desk).attributes[ATTR_EFFECT] == "3 colors"

    lamp.data_type, lamp.is_on = DataType.LEVEL, False
    _push(sim, lamp)
    await hass.async_block_till_done()
    assert hass.states.get(desk).state == STATE_OFF


async def test_lamp_offline(
    hass: HomeAssistant, desk: str, spot: str, sim: SimulatedMesh
) -> None:
    """A lamp the mesh reports offline (e.g. switched off at the wall) is unavailable."""
    lamp = sim.lamp(0x82)
    lamp.online = False
    _push(sim, lamp)
    await hass.async_block_till_done()
    assert hass.states.get(spot).state == STATE_UNAVAILABLE
    assert hass.states.get(desk).state == STATE_ON

    lamp.online = True
    _push(sim, lamp)
    await hass.async_block_till_done()
    assert hass.states.get(spot).state == STATE_OFF


async def test_disconnect_and_reconnect(
    hass: HomeAssistant, desk: str, spot: str, sim: SimulatedMesh
) -> None:
    """Losing the connection makes every lamp unavailable until it is re-established."""
    first_client = sim.client
    assert first_client is not None
    first_client.drop_connection()
    await hass.async_block_till_done()
    assert hass.states.get(desk).state == STATE_UNAVAILABLE
    assert hass.states.get(spot).state == STATE_UNAVAILABLE

    # Changes while disconnected are picked up after reconnecting.
    sim.lamp(0x81).is_on = False
    await _advance(hass, RECONNECT_INITIAL_DELAY + 1)
    assert sim.client is not first_client and sim.client.is_connected
    assert hass.states.get(desk).state == STATE_OFF
    assert hass.states.get(spot).state == STATE_OFF

    # Commands work over the new connection.
    await _call(hass, SERVICE_TURN_ON, desk)
    assert sim.lamp(0x81).is_on


async def test_reconnect_backoff(
    hass: HomeAssistant, desk: str, sim: SimulatedMesh
) -> None:
    """Failed reconnects are retried with increasing delays."""
    real_factory = sim.client_factory
    failing = AsyncMock(side_effect=BleakError("out of range"))
    sim.client_factory = failing  # type: ignore[method-assign]
    sim.client.drop_connection()
    await hass.async_block_till_done()

    await _advance(hass, RECONNECT_INITIAL_DELAY + 0.5)
    assert failing.call_count == 1
    assert hass.states.get(desk).state == STATE_UNAVAILABLE

    # The next attempt waits twice as long.
    await _advance(hass, RECONNECT_INITIAL_DELAY + 0.5)
    assert failing.call_count == 1
    sim.client_factory = real_factory  # type: ignore[method-assign]
    await _advance(hass, 2 * RECONNECT_INITIAL_DELAY + 0.5)
    assert sim.client.is_connected
    assert hass.states.get(desk).state == STATE_ON


async def test_reconnect_auth_failure_starts_reauth(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    desk: str,
    sim: SimulatedMesh,
) -> None:
    """If the mesh password changed meanwhile, the user is asked for the new one."""
    sim.mesh_password = "7777"
    sim.client.drop_connection()
    await hass.async_block_till_done()
    await _advance(hass, RECONNECT_INITIAL_DELAY + 1)

    assert hass.states.get(desk).state == STATE_UNAVAILABLE
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_new_lamp(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    sim: SimulatedMesh,
) -> None:
    """A lamp that joins the mesh later gets a light too."""
    lamp = SimulatedLamp(
        0x83, name="Shelf", device_type=DeviceType.LIGHT_RGB, is_on=True, brightness=7
    )
    sim.lamps.append(lamp)
    _push(sim, lamp)
    await hass.async_block_till_done(wait_background_tasks=True)

    entity_id = _entity_id(entity_registry, 0x83)
    assert entity_id == "light.shelf"
    state = hass.states.get(entity_id)
    assert state.state == STATE_ON
    assert state.attributes[ATTR_BRIGHTNESS] == 7
    assert set(state.attributes[ATTR_SUPPORTED_COLOR_MODES]) == {
        ColorMode.HS,
        ColorMode.COLOR_TEMP,
    }
    assert 0x83 in init_integration.runtime_data.known_addresses
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0083"), init_integration.entry_id
    )
    assert device is not None and device.model == "Light RGB"

    await _call(hass, SERVICE_TURN_OFF, entity_id)
    assert not lamp.is_on

    # Further reports from the new lamp do not create duplicates.
    _push(sim, lamp)
    await hass.async_block_till_done(wait_background_tasks=True)
    entities = er.async_entries_for_config_entry(
        entity_registry, init_integration.entry_id
    )
    assert len(entities) == 3


async def test_new_non_light_is_ignored(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    sim: SimulatedMesh,
) -> None:
    """A remote joining the mesh does not become a light."""
    remote = SimulatedLamp(0x90, device_type=DeviceType.ONE_KEY)
    sim.lamps.append(remote)
    _push(sim, remote)
    await hass.async_block_till_done(wait_background_tasks=True)
    entities = er.async_entries_for_config_entry(
        entity_registry, init_integration.entry_id
    )
    assert len(entities) == 2


async def test_reconnect_when_lamp_comes_back_in_range(
    hass: HomeAssistant, desk: str, sim: SimulatedMesh
) -> None:
    """If no lamp was in range, an advertisement triggers a reconnect without waiting."""
    sim.client.drop_connection()
    await hass.async_block_till_done()
    with patch(
        "custom_components.ilux.coordinator.bluetooth.async_discovered_service_info",
        return_value=[],
    ):
        await _advance(hass, RECONNECT_INITIAL_DELAY + 1)
    assert not sim.client.is_connected
    assert hass.states.get(desk).state == STATE_UNAVAILABLE

    # The lamp advertises again (Home Assistant only passes on advertisements whose
    # content changed, as happens when a device comes back after being unavailable);
    # no need to wait for the (now longer) backoff.
    inject_service_info(
        hass, make_service_info(MESH_NAME, CONNECT_ADDRESS, status=0x02, rssi=-55)
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sim.client.is_connected
    assert hass.states.get(desk).state == STATE_ON


async def test_lamp_renamed(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    sim: SimulatedMesh,
) -> None:
    """A new name reported by a lamp updates its device."""
    sim.client.push(
        0x82, Opcode.QUERY_RESPONSE, bytes([QueryType.DEVICE_NAME]) + b"Bedroom"
    )
    await hass.async_block_till_done()
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0082"), init_integration.entry_id
    )
    assert device is not None
    assert device.name == "Bedroom"


async def test_name_and_details_unavailable(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Lamps that do not answer name queries still get a light, named after their address."""
    with patch.object(
        IluxMesh, "get_name", side_effect=ResponseTimeoutError("no answer")
    ):
        await setup_entry(hass, config_entry)

    entity_id = _entity_id(entity_registry, 0x81)
    assert entity_id == "light.ilux_0x0081"
    assert hass.states.get(entity_id).state == STATE_ON
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0081"), config_entry.entry_id
    )
    assert device.name == "iLux 0x0081"
    assert device.model == "Light RGBWC"


async def test_missing_details_retried_and_model_preserved(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    sim: SimulatedMesh,
) -> None:
    """Missing details at startup are retried when the lamp reports in."""
    with patch.object(
        IluxMesh, "get_details", side_effect=ResponseTimeoutError("no answer")
    ):
        await setup_entry(hass, config_entry)

    entity_id = _entity_id(entity_registry, 0x81)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0081"), config_entry.entry_id
    )
    assert device is not None
    assert device.model is None

    # Next status report triggers a background retry of get_details.
    _push(sim, sim.lamp(0x81), Opcode.ONLINE_STATUS)
    await hass.async_block_till_done(wait_background_tasks=True)

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{MESH_NAME}-0081"), config_entry.entry_id
    )
    assert device is not None
    assert device.model == "Light RGBWC"
    assert hass.states.get(entity_id).state == STATE_ON


@pytest.mark.parametrize(
    "lamps",
    [
        [
            SimulatedLamp(
                0x81,
                mac=DESK_MAC,
                name="Floodlight",
                device_type=DeviceType.LIGHT_RGB,
                firmware_version=7,
                is_on=True,
            )
        ]
    ],
)
async def test_missing_details_retried_by_timer_without_unsolicited_reports(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_ilux_mesh: list[IluxMesh],
    entity_registry: er.EntityRegistry,
    sim: SimulatedMesh,
) -> None:
    """Missing details at startup are retried automatically even if the lamp stays silent."""
    from custom_components.ilux.coordinator import INFO_RETRY_COOLDOWN

    with patch.object(
        IluxMesh, "get_details", side_effect=ResponseTimeoutError("no answer")
    ):
        await setup_entry(hass, config_entry)

    entity_id = _entity_id(entity_registry, 0x81)
    assert hass.states.get(entity_id).attributes[ATTR_MIN_COLOR_TEMP_KELVIN] == (
        MIN_COLOR_TEMP_KELVIN
    )

    # Without any lamp notification, the retry timer fetches details and enables emulated CT.
    await _advance(hass, INFO_RETRY_COOLDOWN + 1)
    assert hass.states.get(entity_id).attributes[ATTR_MIN_COLOR_TEMP_KELVIN] == (
        EMULATED_MIN_COLOR_TEMP_KELVIN
    )
