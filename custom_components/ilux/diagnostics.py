"""Diagnostics support for the iLux integration."""

from __future__ import annotations

from dataclasses import fields
from enum import Enum
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from iluxpy import Light

from .const import CONF_MESH_PASSWORD
from .coordinator import IluxConfigEntry

TO_REDACT = {CONF_MESH_PASSWORD}


def _value(value: Any) -> Any:
    """Make a value JSON friendly, showing enum members by name."""
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, tuple):
        return [_value(item) for item in value]
    return value


def _light_diagnostics(light: Light) -> dict[str, Any]:
    """Return what is known about one lamp."""
    state = light.state
    details = light.details
    return {
        "address": f"{light.address:#06x}",
        "name": light.name,
        "online": light.online,
        "state": {
            field.name: _value(getattr(state, field.name)) for field in fields(state)
        },
        "details": (
            None
            if details is None
            else {
                "device_type": _value(details.device_type),
                "secondary_type": _value(details.secondary_type),
                "firmware_version": details.firmware_version,
                "mac": details.mac,
            }
        ),
        "groups": _value(light.groups),
        "scenes": _value(light.scenes),
        "power_on_memory": light.power_on_memory,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: IluxConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data: dict[str, Any] = {"entry": async_redact_data(entry.as_dict(), TO_REDACT)}

    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        data["coordinator"] = None
        return data

    mesh = coordinator.mesh
    data["coordinator"] = {
        "mesh_name": coordinator.mesh_name,
        "connected": coordinator.connected,
        "known_addresses": [
            f"{address:#06x}" for address in sorted(coordinator.known_addresses)
        ],
        "lights": [
            _light_diagnostics(light) for _, light in sorted(coordinator.lights.items())
        ],
    }
    if mesh is None:
        data["mesh"] = None
    else:
        data["mesh"] = {
            "connected": mesh.connected,
            "connected_through": mesh.address,
        }
    return data
