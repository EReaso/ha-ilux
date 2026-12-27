"""Light platform for iLux lamps."""

from __future__ import annotations

import itertools
import logging
from typing import Any

from bleak.exc import BleakError
from homeassistant.components import light as light_component
from homeassistant.components.light import (
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
    brightness_supported,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from iluxpy import DataType, DeviceType, Effect, IluxError, IluxMesh, Light
from iluxpy.color import bytes_to_hs
from iluxpy.const import (
    BUNCH_EFFECTS,
    CCT_MAX,
    EFFECT_NAMES,
    LIGHT_EFFECTS,
    LIGHT_TYPES,
)

from .const import (
    COLOR_TEMP_ZERO_IS_WARM,
    EMULATED_MAX_COLOR_TEMP_KELVIN,
    EMULATED_MIN_COLOR_TEMP_KELVIN,
    MAX_COLOR_TEMP_KELVIN,
    MIN_COLOR_TEMP_KELVIN,
    SIGNAL_NEW_LIGHT,
)
from .coordinator import IluxConfigEntry, IluxMeshCoordinator
from .entity import IluxEntity

_LOGGER = logging.getLogger(__name__)

# HA 2027.1+ deprecates ATTR_* in favor of LightServiceArgument; prefer it when present.
_LIGHT_ARGS: Any = getattr(light_component, "LightServiceArgument", None)
_ARG_BRIGHTNESS: str = (
    _LIGHT_ARGS.BRIGHTNESS
    if _LIGHT_ARGS is not None
    else light_component.ATTR_BRIGHTNESS
)
_ARG_COLOR_TEMP_KELVIN: str = (
    _LIGHT_ARGS.COLOR_TEMP_KELVIN
    if _LIGHT_ARGS is not None
    else light_component.ATTR_COLOR_TEMP_KELVIN
)
_ARG_EFFECT: str = (
    _LIGHT_ARGS.EFFECT if _LIGHT_ARGS is not None else light_component.ATTR_EFFECT
)
_ARG_HS_COLOR: str = (
    _LIGHT_ARGS.HS_COLOR if _LIGHT_ARGS is not None else light_component.ATTR_HS_COLOR
)

PARALLEL_UPDATES = 0

DEFAULT_COLOR_MODES = {ColorMode.HS, ColorMode.COLOR_TEMP}
_DATA_TYPE_COLOR_MODES: dict[int, ColorMode] = {
    DataType.SWITCH: ColorMode.ONOFF,
    DataType.LEVEL: ColorMode.BRIGHTNESS,
    DataType.COLOR: ColorMode.HS,
    DataType.CCT: ColorMode.COLOR_TEMP,
}
_COLOR_MODE_PRIORITY = (
    ColorMode.COLOR_TEMP,
    ColorMode.HS,
    ColorMode.BRIGHTNESS,
    ColorMode.ONOFF,
)
_COMMAND_ERRORS = (IluxError, BleakError, TimeoutError)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IluxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a light for every lamp of the mesh, now and as new lamps appear."""
    coordinator = entry.runtime_data
    added: set[int] = set()

    @callback
    def _async_add_lights(addresses: list[int]) -> None:
        if coordinator.stopping:
            return
        entities: list[IluxLight] = []
        for address in addresses:
            if address in added:
                continue
            added.add(address)
            if not is_light(coordinator.get_light(address)):
                _LOGGER.debug(
                    "%s: %#06x is not a light", coordinator.mesh_name, address
                )
                continue
            entities.append(IluxLight(coordinator, address))
        if entities:
            async_add_entities(entities)

    @callback
    def _async_new_light(address: int) -> None:
        _async_add_lights([address])

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_NEW_LIGHT.format(entry.entry_id), _async_new_light
        )
    )
    _async_add_lights(sorted(coordinator.known_addresses))


def is_light(light: Light | None) -> bool:
    """Return False only for mesh devices known not to be lights (remotes, sensors...)."""
    if light is None or light.details is None:
        return True
    device_type = light.details.device_type
    if not isinstance(device_type, DeviceType):
        return True
    return device_type in LIGHT_TYPES or device_type == DeviceType.LIGHT_SWITCH


def kelvin_to_color_temp(kelvin: float) -> int:
    """Convert kelvin to iluxpy's 0-255 colour temperature scale."""
    kelvin = min(max(kelvin, MIN_COLOR_TEMP_KELVIN), MAX_COLOR_TEMP_KELVIN)
    span = MAX_COLOR_TEMP_KELVIN - MIN_COLOR_TEMP_KELVIN
    value = round((kelvin - MIN_COLOR_TEMP_KELVIN) * CCT_MAX / span)
    return value if COLOR_TEMP_ZERO_IS_WARM else CCT_MAX - value


def color_temp_to_kelvin(value: int) -> int:
    """Convert iluxpy's 0-255 colour temperature scale to kelvin."""
    value = min(max(value, 0), CCT_MAX)
    if not COLOR_TEMP_ZERO_IS_WARM:
        value = CCT_MAX - value
    span = MAX_COLOR_TEMP_KELVIN - MIN_COLOR_TEMP_KELVIN
    return round(MIN_COLOR_TEMP_KELVIN + value * span / CCT_MAX)


# Calibrated (kelvin, hue_byte, sat_byte) anchor points for RGB-only iLUX lamps,
# matched against a calibrated CCT bulb. On these fixtures, low sat_byte carries a
# strong blue/magenta cast (weak green LED), so neutral-to-warm whites sit along
# hue_byte 32..54 and sat_byte 138..245 rather than standard sRGB blackbody HS.
_EMULATED_CT_ANCHORS: tuple[tuple[int, int, int], ...] = (
    (1000, 21, 255),
    (1800, 32, 245),
    (2000, 36, 232),
    (2500, 42, 216),
    (3000, 45, 200),
    (4000, 48, 178),
    (5000, 51, 156),
    (6500, 54, 138),
)


def kelvin_to_emulated_hs_bytes(kelvin: float) -> tuple[int, int]:
    """Map a kelvin colour temperature to calibrated lamp (hue, sat) bytes."""
    kelvin = min(
        max(kelvin, EMULATED_MIN_COLOR_TEMP_KELVIN), EMULATED_MAX_COLOR_TEMP_KELVIN
    )
    mired = 1_000_000.0 / kelvin
    for (k_lo, h_lo, s_lo), (k_hi, h_hi, s_hi) in itertools.pairwise(
        _EMULATED_CT_ANCHORS
    ):
        if kelvin <= k_hi:
            m_lo = 1_000_000.0 / k_lo
            m_hi = 1_000_000.0 / k_hi
            t = (m_lo - mired) / (m_lo - m_hi) if m_lo != m_hi else 0.0
            return round(h_lo + t * (h_hi - h_lo)), round(s_lo + t * (s_hi - s_lo))
    _, hue, sat = _EMULATED_CT_ANCHORS[-1]
    return hue, sat


def uses_emulated_color_temp(light: Light | None) -> bool:
    """Return True for RGB-only lamps that emulate colour temperature over RGB."""
    details = light.details if light is not None else None
    return (
        details is not None
        and details.supports_color
        and not details.supports_color_temp
    )


def _hs_bytes_match(actual: tuple[int, int], expected: tuple[int, int]) -> bool:
    """Return True if two lamp (hue, sat) byte pairs match within rounding tolerance."""
    h1, s1 = actual
    h2, s2 = expected
    if abs(s1 - s2) > 1:
        return False
    if s1 <= 1 and s2 <= 1:
        return True
    hue_diff = min((h1 - h2) % 256, (h2 - h1) % 256)
    return hue_diff <= 1


def supported_color_modes(light: Light | None) -> set[ColorMode]:
    """Return the colour modes a lamp supports, from its device details.

    Color-only lamps (such as ``LIGHT_RGB`` floodlights) also expose ``COLOR_TEMP``
    by emulating colour temperature over RGB.
    """
    details = light.details if light is not None else None
    if details is None:
        return set(DEFAULT_COLOR_MODES)
    if details.supports_color:
        return {ColorMode.HS, ColorMode.COLOR_TEMP}
    if details.supports_color_temp:
        return {ColorMode.COLOR_TEMP}
    if details.supports_brightness:
        return {ColorMode.BRIGHTNESS}
    return {ColorMode.ONOFF}


def supported_effects(light: Light | None) -> tuple[Effect, ...]:
    """Return the effects the app offers for a lamp."""
    details = light.details if light is not None else None
    if details is None:
        return LIGHT_EFFECTS
    if details.device_type == DeviceType.LIGHT_BUNCH:
        return BUNCH_EFFECTS
    if details.supports_color:
        return LIGHT_EFFECTS
    return ()


def effect_name(effect: Effect | int) -> str:
    """Return the app's name for an effect."""
    if isinstance(effect, Effect) and effect in EFFECT_NAMES:
        return EFFECT_NAMES[effect]
    return f"Effect {int(effect)}"


class IluxLight(IluxEntity, LightEntity):
    """One iLUX lamp."""

    _attr_name = None
    _attr_min_color_temp_kelvin = MIN_COLOR_TEMP_KELVIN
    _attr_max_color_temp_kelvin = MAX_COLOR_TEMP_KELVIN

    def __init__(self, coordinator: IluxMeshCoordinator, address: int) -> None:
        """Initialize the light."""
        super().__init__(coordinator, address)
        self._effects: dict[str, Effect | int] = {}
        # Effects the lamp reported running that the app doesn't list for its type.
        self._extra_effects: dict[str, Effect | int] = {}
        # Last emulated colour temperature requested on an RGB-only lamp, and the
        # (hue, sat) bytes sent for it so matching reports keep COLOR_TEMP mode.
        self._emulated_color_temp_kelvin: int | None = None
        self._emulated_color_temp_hs: tuple[int, int] | None = None
        self._async_update_attrs(self.light)

    @callback
    def _clear_emulated_color_temp(self) -> None:
        self._emulated_color_temp_kelvin = None
        self._emulated_color_temp_hs = None

    @callback
    def _async_light_updated(self, light: Light) -> None:
        self._async_update_attrs(light)

    @callback
    def _async_update_attrs(self, light: Light | None) -> None:
        """Set the entity attributes from the lamp's capabilities and last reported state."""
        modes = supported_color_modes(light)
        self._attr_supported_color_modes = modes
        emulated_ct = uses_emulated_color_temp(light)
        if emulated_ct:
            self._attr_min_color_temp_kelvin = EMULATED_MIN_COLOR_TEMP_KELVIN
            self._attr_max_color_temp_kelvin = EMULATED_MAX_COLOR_TEMP_KELVIN
        else:
            self._attr_min_color_temp_kelvin = MIN_COLOR_TEMP_KELVIN
            self._attr_max_color_temp_kelvin = MAX_COLOR_TEMP_KELVIN
            self._clear_emulated_color_temp()
        effects: dict[str, Effect | int] = {
            effect_name(effect): effect for effect in supported_effects(light)
        }
        state = light.state if light is not None else None
        if effects and state is not None and state.effect_active:
            self._async_remember_effect(effects, state.effect)
        if effects:
            effects.update(self._extra_effects)
        self._effects = effects
        if self._effects:
            self._attr_effect_list = [EFFECT_OFF, *self._effects]
            self._attr_supported_features = LightEntityFeature.EFFECT
        else:
            self._attr_effect_list = None
            self._attr_supported_features = LightEntityFeature(0)

        if state is None:
            self._attr_color_mode = self._fallback_color_mode(modes)
            return
        self._attr_is_on = state.is_on
        self._attr_brightness = state.brightness
        if state.effect_active and self._effects and state.effect is not None:
            self._clear_emulated_color_temp()
            self._attr_hs_color = state.hs_color
            self._attr_color_temp_kelvin = (
                color_temp_to_kelvin(state.color_temp)
                if state.color_temp is not None
                else None
            )
            self._attr_effect = self._effect_name_for(state.effect)
            self._attr_color_mode = self._effect_color_mode(modes)
            return
        # Lamps without effects that report one anyway get a regular colour mode.
        self._attr_effect = EFFECT_OFF if self._effects else None
        if emulated_ct and self._emulated_color_temp_kelvin is not None:
            if (
                state.data_type == DataType.COLOR
                and state.hue is not None
                and state.saturation is not None
                and self._emulated_color_temp_hs is not None
                and not _hs_bytes_match(
                    (state.hue, state.saturation), self._emulated_color_temp_hs
                )
            ):
                # An external colour change (app/remote) left emulated CT mode.
                self._clear_emulated_color_temp()
            else:
                self._attr_color_mode = ColorMode.COLOR_TEMP
                self._attr_color_temp_kelvin = self._emulated_color_temp_kelvin
                self._attr_hs_color = None
                return
        self._attr_hs_color = state.hs_color
        self._attr_color_temp_kelvin = (
            color_temp_to_kelvin(state.color_temp)
            if state.color_temp is not None and not emulated_ct
            else None
        )
        wanted = (
            _DATA_TYPE_COLOR_MODES.get(state.data_type) if state.data_type else None
        )
        if wanted is not None and wanted in modes:
            self._attr_color_mode = wanted
        else:
            self._attr_color_mode = self._fallback_color_mode(modes)

    def _async_remember_effect(
        self, effects: dict[str, Effect | int], effect: Effect | int | None
    ) -> None:
        """Make sure a running effect has a name in the effect list."""
        if effect is None or effect in effects.values():
            return
        if effect in self._extra_effects.values():
            return
        name = effect_name(effect)
        if name in effects or name in self._extra_effects or name == EFFECT_OFF:
            name = f"{name} ({int(effect)})"
        self._extra_effects[name] = effect

    def _effect_name_for(self, effect: Effect | int) -> str:
        """Return the effect-list name of a running effect."""
        for name, value in self._effects.items():
            if value == effect:
                return name
        return effect_name(effect)

    @staticmethod
    def _effect_color_mode(modes: set[ColorMode]) -> ColorMode:
        """While an effect runs, only brightness (or nothing) can be adjusted."""
        return ColorMode.BRIGHTNESS if brightness_supported(modes) else ColorMode.ONOFF

    def _fallback_color_mode(self, modes: set[ColorMode]) -> ColorMode:
        """Keep the current colour mode if it is still valid, else pick the best supported."""
        current = self._attr_color_mode
        if isinstance(current, ColorMode) and current in modes:
            return current
        return next(mode for mode in _COLOR_MODE_PRIORITY if mode in modes)

    def _require_mesh(self) -> IluxMesh:
        mesh = self.coordinator.mesh
        if mesh is None or not self.coordinator.connected:
            raise HomeAssistantError(
                f"Mesh {self.coordinator.mesh_name} is not connected"
            )
        return mesh

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the lamp on, optionally setting brightness, colour or an effect."""
        brightness: int | None = kwargs.get(_ARG_BRIGHTNESS)
        hs_color: tuple[float, float] | None = kwargs.get(_ARG_HS_COLOR)
        kelvin: int | None = kwargs.get(_ARG_COLOR_TEMP_KELVIN)
        effect: str | None = kwargs.get(_ARG_EFFECT)
        if effect is not None and effect != EFFECT_OFF and effect not in self._effects:
            raise ServiceValidationError(
                f"Unknown effect {effect!r} for {self.entity_id}"
            )

        mesh = self._require_mesh()
        address = self.address
        modes = self.supported_color_modes or set()
        effect_running = self.effect not in (None, EFFECT_OFF)
        try:
            if effect is not None and effect != EFFECT_OFF:
                self._clear_emulated_color_temp()
                if not self.is_on:
                    await mesh.turn_on(address)
                await mesh.set_effect(self._effects[effect], address)
                if brightness is not None:
                    await mesh.set_brightness(brightness, address)
                self._attr_effect = effect
                self._attr_color_mode = self._effect_color_mode(modes)
            else:
                if effect == EFFECT_OFF and effect_running:
                    await mesh.stop_effect(address)
                if hs_color is not None:
                    self._clear_emulated_color_temp()
                    await mesh.turn_on(address, brightness=brightness, hs=hs_color)
                    self._attr_hs_color = hs_color
                    self._attr_color_temp_kelvin = None
                    self._attr_color_mode = ColorMode.HS
                elif kelvin is not None:
                    if uses_emulated_color_temp(self.light):
                        target_kelvin = round(
                            min(
                                max(kelvin, EMULATED_MIN_COLOR_TEMP_KELVIN),
                                EMULATED_MAX_COLOR_TEMP_KELVIN,
                            )
                        )
                        hue_byte, sat_byte = kelvin_to_emulated_hs_bytes(target_kelvin)
                        await mesh.turn_on(
                            address,
                            brightness=brightness,
                            hs=bytes_to_hs(hue_byte, sat_byte),
                        )
                        self._emulated_color_temp_kelvin = target_kelvin
                        self._emulated_color_temp_hs = (hue_byte, sat_byte)
                        self._attr_color_temp_kelvin = target_kelvin
                        self._attr_hs_color = None
                        self._attr_color_mode = ColorMode.COLOR_TEMP
                    else:
                        self._clear_emulated_color_temp()
                        color_temp = kelvin_to_color_temp(kelvin)
                        await mesh.turn_on(
                            address, brightness=brightness, color_temp=color_temp
                        )
                        self._attr_color_temp_kelvin = color_temp_to_kelvin(color_temp)
                        self._attr_hs_color = None
                        self._attr_color_mode = ColorMode.COLOR_TEMP
                else:
                    await mesh.turn_on(address, brightness=brightness)
                if effect_running and (effect == EFFECT_OFF or hs_color or kelvin):
                    self._attr_effect = EFFECT_OFF
                    if self._attr_color_mode not in modes:
                        self._attr_color_mode = self._fallback_color_mode(modes)
        except _COMMAND_ERRORS as err:
            raise HomeAssistantError(
                f"Failed to turn on {self.entity_id}: {err}"
            ) from err

        # Optimistic; the lamp's next status report overwrites this.
        self._attr_is_on = True
        if brightness is not None:
            self._attr_brightness = brightness
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the lamp off."""
        mesh = self._require_mesh()
        try:
            await mesh.turn_off(self.address)
        except _COMMAND_ERRORS as err:
            raise HomeAssistantError(
                f"Failed to turn off {self.entity_id}: {err}"
            ) from err
        self._attr_is_on = False
        self.async_write_ha_state()
