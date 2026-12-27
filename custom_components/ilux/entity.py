"""Base entity for iLux lamps."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, typing as ha_typing
from homeassistant.helpers.device_registry import DeviceCollisionError, DeviceInfo
from homeassistant.helpers.entity import Entity
from iluxpy import DeviceType, Light

from .const import DOMAIN, MANUFACTURER
from .coordinator import IluxMeshCoordinator

_LOGGER = logging.getLogger(__name__)

_ACRONYMS = {"RGB", "RGBW", "RGBWC", "CCT", "LI"}
# HA 2027.12+ replaces UNDEFINED with Undefined; look up Undefined first to avoid
# triggering the deprecation warning on newer HA while staying compatible with 2026.10.
_UNDEFINED: Any = getattr(ha_typing, "Undefined", None)
if _UNDEFINED is None:
    _UNDEFINED = ha_typing.UNDEFINED


def lamp_unique_id(mesh_name: str, address: int) -> str:
    """Return the unique ID (and device identifier) of a lamp."""
    return f"{mesh_name}-{address:04x}"


def model_name(device_type: DeviceType | int) -> str:
    """Return a readable model for a device type, e.g. ``Light RGBWC``."""
    if not isinstance(device_type, DeviceType):
        return f"Type {device_type:#04x}"
    return " ".join(
        word if word in _ACRONYMS else word.capitalize()
        for word in device_type.name.split("_")
    )


def lamp_name(light: Light | None, address: int) -> str:
    """Return the lamp's own name, or a name made from its mesh address."""
    if light is not None and light.name:
        return light.name
    return f"iLux {address:#06x}"


def lamp_device_info(mesh_name: str, address: int, light: Light | None) -> DeviceInfo:
    """Build the device registry entry for a lamp (without Bluetooth connections).

    The Bluetooth address is added separately, from advertisements (see
    :meth:`IluxEntity._async_update_device`); the MAC in the lamp's details is not used
    because real lamps send it byte-reversed.
    """
    details = light.details if light is not None else None
    if details is not None:
        return DeviceInfo(
            identifiers={(DOMAIN, lamp_unique_id(mesh_name, address))},
            manufacturer=MANUFACTURER,
            name=lamp_name(light, address),
            model=model_name(details.device_type),
            sw_version=str(details.firmware_version),
        )
    return DeviceInfo(
        identifiers={(DOMAIN, lamp_unique_id(mesh_name, address))},
        manufacturer=MANUFACTURER,
        name=lamp_name(light, address),
    )


class IluxEntity(Entity):
    """An entity for one lamp, updated by push from the mesh coordinator."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: IluxMeshCoordinator, address: int) -> None:
        """Initialize the entity."""
        self.coordinator = coordinator
        self.address = address
        self._attr_unique_id = lamp_unique_id(coordinator.mesh_name, address)
        light = coordinator.get_light(address)
        self._attr_device_info = lamp_device_info(coordinator.mesh_name, address, light)
        self._device_info_key: tuple[object, ...] | None = None

    @property
    def light(self) -> Light | None:
        """Return the latest information about this lamp."""
        return self.coordinator.get_light(self.address)

    @property
    def available(self) -> bool:
        """Return True if the mesh is connected and the lamp is online."""
        light = self.light
        return self.coordinator.connected and light is not None and light.online

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_listener(self._handle_connection_update)
        )
        self.async_on_remove(
            self.coordinator.async_add_light_listener(
                self.address, self._handle_light_update
            )
        )
        # Add the Bluetooth connection, and anything learned since the entity was created.
        self._async_update_device(self.light)

    @callback
    def _handle_connection_update(self) -> None:
        self.async_write_ha_state()

    @callback
    def _handle_light_update(self, light: Light) -> None:
        self._async_update_device(light)
        self._async_light_updated(light)
        self.async_write_ha_state()

    @callback
    def _async_light_updated(self, light: Light) -> None:
        """Update cached attributes from a lamp report (for subclasses)."""

    @callback
    def _async_update_device(self, light: Light | None) -> None:
        """Update the device registry when the lamp's name, details or address change."""
        ble_address = self.coordinator.ble_address(self.address)
        key = (
            light.name if light is not None else None,
            light.details if light is not None else None,
            ble_address,
        )
        if key == self._device_info_key or self.device_entry is None:
            return
        self._device_info_key = key
        details = light.details if light is not None else None
        name: Any = light.name if light is not None and light.name else _UNDEFINED
        model: Any = (
            model_name(details.device_type) if details is not None else _UNDEFINED
        )
        sw_version: Any = (
            str(details.firmware_version) if details is not None else _UNDEFINED
        )
        self._attr_device_info = lamp_device_info(
            self.coordinator.mesh_name, self.address, light
        )
        device_registry = dr.async_get(self.hass)
        device_id = self.device_entry.id
        connections: Any = _UNDEFINED
        if ble_address is not None:
            connection = (dr.CONNECTION_BLUETOOTH, dr.format_mac(ble_address))
            owner = device_registry.async_get_device_by_connection(
                connection, self.coordinator.entry.entry_id
            )
            if owner is None or owner.id == device_id:
                connections = {connection}
        try:
            device_registry.async_update_device(
                device_id,
                name=name,
                model=model,
                sw_version=sw_version,
                new_connections=connections,
            )
        except DeviceCollisionError as err:
            _LOGGER.debug("Could not update device of %s: %s", self.entity_id, err)
