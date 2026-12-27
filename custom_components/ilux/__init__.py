"""The iLux integration: iLUX Mesh Bluetooth lights."""

from __future__ import annotations

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant

from .coordinator import IluxConfigEntry, IluxMeshCoordinator

PLATFORMS: list[Platform] = [Platform.LIGHT]


async def async_setup_entry(hass: HomeAssistant, entry: IluxConfigEntry) -> bool:
    """Set up an iLUX mesh from a config entry."""
    coordinator = IluxMeshCoordinator(hass, entry)
    await coordinator.async_start()
    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_stop)

    async def _async_hass_stop(_event: Event) -> None:
        await coordinator.async_stop()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _async_hass_stop)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: IluxConfigEntry) -> bool:
    """Unload a config entry; the coordinator is stopped by the on-unload callbacks."""
    # Stop reconnecting and announcing new lamps before the platforms go away.
    entry.runtime_data.async_begin_shutdown()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
