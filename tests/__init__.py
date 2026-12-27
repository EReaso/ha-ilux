"""Tests for the iLux integration."""

import time

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.components.bluetooth import (
    SOURCE_LOCAL,
    BluetoothServiceInfoBleak,
    async_get_advertisement_callback,
)
from homeassistant.core import HomeAssistant
from iluxpy.const import VENDOR_ID
from pytest_homeassistant_custom_component.common import MockConfigEntry

MESH_NAME = "191430"
"""An app-generated mesh name; its password can be derived."""
MESH_PASSWORD = "3053"
CUSTOM_MESH_NAME = "Garden"
"""A mesh name whose password cannot be derived."""
CUSTOM_MESH_PASSWORD = "2468"

CONNECT_ADDRESS = "A4:C1:38:00:00:01"
"""Bluetooth address of the lamp Home Assistant connects through (``SimulatedMesh.connect_mac``)."""
OTHER_ADDRESS = "A4:C1:38:00:00:02"
DESK_MAC = "A4:C1:38:00:00:81"
SPOT_MAC = "A4:C1:38:00:00:82"


def manufacturer_payload(
    address: str, mesh_address: int = 0x81, status: int = 0x01
) -> bytes:
    """Telink manufacturer data for a lamp: uuid, MAC (4 bytes), product, status, mesh address."""
    mac = bytes.fromhex(address.replace(":", ""))
    return (
        b"\x01\x00"  # mesh UUID
        + mac[2:][::-1]  # low four MAC bytes, least significant first
        + b"\x04\x00"  # product UUID
        + bytes([status])
        + mesh_address.to_bytes(2, "little")
    )


def make_service_info(
    name: str | None = MESH_NAME,
    address: str = CONNECT_ADDRESS,
    *,
    mesh_address: int = 0x81,
    status: int = 0x01,
    rssi: int = -60,
    manufacturer_data: dict[int, bytes] | None = None,
    connectable: bool = True,
) -> BluetoothServiceInfoBleak:
    """Return a ``BluetoothServiceInfoBleak`` as an iLUX lamp would advertise it."""
    if manufacturer_data is None:
        manufacturer_data = {
            VENDOR_ID: manufacturer_payload(address, mesh_address, status)
        }
    advertisement = AdvertisementData(
        local_name=name,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        tx_power=-127,
        rssi=rssi,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak(
        name=name or address,
        address=address,
        rssi=rssi,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        source=SOURCE_LOCAL,
        device=BLEDevice(address, name, {}),
        advertisement=advertisement,
        connectable=connectable,
        time=time.monotonic(),
        tx_power=-127,
    )


def inject_service_info(hass: HomeAssistant, info: BluetoothServiceInfoBleak) -> None:
    """Feed an advertisement into Home Assistant's Bluetooth manager."""
    async_get_advertisement_callback(hass)(
        BluetoothServiceInfoBleak(
            name=info.name,
            address=info.address,
            rssi=info.rssi,
            manufacturer_data=info.manufacturer_data,
            service_data=info.service_data,
            service_uuids=info.service_uuids,
            source=info.source,
            device=info.device,
            advertisement=info.advertisement,
            connectable=info.connectable,
            time=time.monotonic(),
            tx_power=info.tx_power,
        )
    )


SERVICE_INFO = make_service_info()
CUSTOM_SERVICE_INFO = make_service_info(CUSTOM_MESH_NAME)
UNPROVISIONED_SERVICE_INFO = make_service_info("LEMesh", OTHER_ADDRESS)
NOT_ILUX_SERVICE_INFO = make_service_info(
    "Something else", OTHER_ADDRESS, manufacturer_data={0x0A0B: bytes(11)}
)


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add ``entry``, make its lamp visible over Bluetooth and set it up."""
    entry.add_to_hass(hass)
    inject_service_info(hass, SERVICE_INFO)
    await hass.async_block_till_done()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
