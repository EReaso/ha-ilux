"""Connection manager for one iLUX mesh."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import threading
import time
from typing import Any

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from iluxpy import (
    AuthenticationError,
    IluxAdvertisement,
    IluxError,
    IluxMesh,
    InvalidCredentialsError,
    Light,
    parse_advertisement,
)

from .const import (
    CONF_MESH_NAME,
    CONF_MESH_PASSWORD,
    RECONNECT_INITIAL_DELAY,
    RECONNECT_MAX_DELAY,
    SIGNAL_NEW_LIGHT,
    STARTUP_LIGHT_TIMEOUT,
    TELINK_MANUFACTURER_ID,
)

_LOGGER = logging.getLogger(__name__)

type IluxConfigEntry = ConfigEntry[IluxMeshCoordinator]

# Seconds to wait for a lamp to answer a details or name query.
INFO_QUERY_TIMEOUT = 3.0
# Upper bound for fetching details and names of all lamps during setup.
INFO_FETCH_TIMEOUT = 20.0
# Query lamps one at a time so responses do not collide on the Telink mesh relay.
INFO_FETCH_CONCURRENCY = 1
# Attempts per lamp for details during a single query pass.
INFO_DETAILS_ATTEMPTS = 2
INFO_DETAILS_RETRY_DELAY = 0.2
# Upper bound for connecting and logging in to the mesh.
CONNECT_TIMEOUT = 30.0
# During setup, stop waiting for lamps once none has reported for this long.
LIGHT_SETTLE_TIME = 1.0
# Lamps not heard from for this long are only used if no fresher lamp of the mesh is known.
STALE_ADVERTISEMENT_SECONDS = 120.0
# Lamps we failed to connect to are tried last for this long.
FAILED_DEVICE_PENALTY_SECONDS = 300.0
# Minimum interval between retries when a lamp's details or name were missed.
INFO_RETRY_COOLDOWN = 30.0

CONNECT_ERRORS = (IluxError, BleakError, TimeoutError)


class IluxMeshCoordinator:
    """Owns the Bluetooth connection to one mesh and fans state out to entities.

    The mesh is reached through whichever lamp of the mesh has the best signal. When that
    connection drops, a reconnect is scheduled with exponential backoff; each attempt picks
    the best lamp again, so a lamp that disappears is replaced by another one of the mesh.
    """

    def __init__(self, hass: HomeAssistant, entry: IluxConfigEntry) -> None:
        """Initialize the coordinator; nothing connects until :meth:`async_start`."""
        self.hass = hass
        self.entry = entry
        self.mesh_name: str = entry.data[CONF_MESH_NAME]
        self._mesh_password: str = entry.data[CONF_MESH_PASSWORD]
        self.mesh: IluxMesh | None = None

        self._lights: dict[int, Light] = {}
        self._known_addresses: set[int] = set()
        self._pending_addresses: set[int] = set()
        self._listeners: list[Callable[[], None]] = []
        self._light_listeners: dict[int, list[Callable[[Light], None]]] = {}

        self._mesh_unsubs: list[Callable[[], None]] = []
        self._bluetooth_unsub: CALLBACK_TYPE | None = None
        self._reconnect_unsub: CALLBACK_TYPE | None = None
        self._reconnect_job = HassJob(
            self._async_reconnect_timer, cancel_on_shutdown=True
        )
        self._info_retry_unsub: CALLBACK_TYPE | None = None
        self._info_retry_job = HassJob(
            self._async_info_retry_timer, cancel_on_shutdown=True
        )
        self._reconnect_delay = RECONNECT_INITIAL_DELAY
        self._connect_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._failed_addresses: dict[str, float] = {}
        self._waiting_for_device = False
        self._started = False
        self._startup_done = False
        self._stopping = False
        self._ble_addresses: dict[int, str] = {}
        self._info_semaphore = asyncio.Semaphore(INFO_FETCH_CONCURRENCY)
        self._fetching_info: set[int] = set()
        self._info_retry_at: dict[int, float] = {}

    # --- Public API ------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        """Return True while logged in to the mesh."""
        return self.mesh is not None and self.mesh.connected

    @property
    def known_addresses(self) -> set[int]:
        """Mesh addresses reported at startup or announced through SIGNAL_NEW_LIGHT."""
        return set(self._known_addresses)

    @property
    def lights(self) -> dict[int, Light]:
        """Every lamp heard from, by mesh address (kept across reconnects)."""
        return dict(self._lights)

    @property
    def connected_address(self) -> str | None:
        """Bluetooth address of the lamp used to reach the mesh, if any."""
        return self.mesh.address if self.mesh is not None else None

    @property
    def stopping(self) -> bool:
        """Return True once the coordinator is shutting down."""
        return self._stopping

    def get_light(self, address: int) -> Light | None:
        """Return the last known information about one lamp."""
        return self._lights.get(address)

    def ble_address(self, address: int) -> str | None:
        """Return the Bluetooth address lamp ``address`` advertises with, if seen."""
        return self._ble_addresses.get(address)

    @callback
    def async_add_listener(
        self, update_callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Call ``update_callback()`` when the connection (availability) changes."""
        self._listeners.append(update_callback)

        @callback
        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def async_add_light_listener(
        self, address: int, update_callback: Callable[[Light], None]
    ) -> Callable[[], None]:
        """Call ``update_callback(light)`` when lamp ``address`` reports anything."""
        self._light_listeners.setdefault(address, []).append(update_callback)

        @callback
        def _remove() -> None:
            listeners = self._light_listeners.get(address, [])
            with contextlib.suppress(ValueError):
                listeners.remove(update_callback)
            if not listeners:
                self._light_listeners.pop(address, None)

        return _remove

    async def async_start(self) -> None:
        """Connect to the mesh and learn its lamps; raise if setup should be retried."""
        self._stopping = False
        service_info = self._async_best_service_info()
        if service_info is None:
            raise ConfigEntryNotReady(f"No lamp of mesh {self.mesh_name} is in range")
        try:
            await self._async_connect(service_info)
            assert self.mesh is not None
            await self.mesh.refresh()
            lights = await self._async_wait_for_lights(self.mesh)
            for address, light in lights.items():
                self._async_store_light(light)
                self._known_addresses.add(address)
            # From here on, lamps we haven't seen yet are announced via SIGNAL_NEW_LIGHT.
            self._started = True
            await self._async_fetch_all_info(list(lights))
            if self.connected:
                with contextlib.suppress(*CONNECT_ERRORS):
                    await self.mesh.refresh()
        except (AuthenticationError, InvalidCredentialsError) as err:
            await self.async_stop()
            raise ConfigEntryAuthFailed(
                f"Mesh {self.mesh_name} rejected the password: {err}"
            ) from err
        except CONNECT_ERRORS as err:
            await self.async_stop()
            raise ConfigEntryNotReady(
                f"Could not connect to mesh {self.mesh_name} through "
                f"{service_info.address}: {err}"
            ) from err
        except BaseException:
            await self.async_stop()
            raise

        _LOGGER.debug(
            "%s: connected through %s, lamps %s",
            self.mesh_name,
            service_info.address,
            ", ".join(f"{a:#06x}" for a in sorted(lights)) or "none",
        )

        self._bluetooth_unsub = bluetooth.async_register_callback(
            self.hass,
            self._async_handle_bluetooth_event,
            BluetoothCallbackMatcher(
                manufacturer_id=TELINK_MANUFACTURER_ID, connectable=True
            ),
            BluetoothScanningMode.PASSIVE,
        )
        self._startup_done = True
        if not self.connected:
            # The connection dropped while we were fetching details.
            self._async_schedule_reconnect()
        else:
            self._async_schedule_missing_info_timer()

    @callback
    def async_begin_shutdown(self) -> list[asyncio.Task[None]]:
        """Stop reconnecting and adding lamps; return the tasks that were cancelled."""
        self._stopping = True
        self._started = False
        self._startup_done = False
        if self._bluetooth_unsub is not None:
            self._bluetooth_unsub()
            self._bluetooth_unsub = None
        self._async_cancel_reconnect_timer()
        self._async_cancel_info_retry_timer()
        tasks = list(self._tasks)
        if self._connect_task is not None:
            tasks.append(self._connect_task)
        for task in tasks:
            task.cancel()
        self._tasks.clear()
        self._connect_task = None
        self._pending_addresses.clear()
        self._fetching_info.clear()
        return tasks

    async def async_stop(self) -> None:
        """Disconnect and release everything; safe to call more than once."""
        tasks = self.async_begin_shutdown()
        if tasks:
            # return_exceptions collects the tasks' own CancelledErrors; if *we* are
            # cancelled while waiting, that still propagates.
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._async_close_mesh()

    # --- Startup helpers -------------------------------------------------------------------------

    async def _async_wait_for_lights(self, mesh: IluxMesh) -> dict[int, Light]:
        """Wait for lamps to report, finishing early once they stop arriving."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        deadline = start + STARTUP_LIGHT_TIMEOUT
        count, last_change = 0, start
        while (now := loop.time()) < deadline:
            if (new_count := len(mesh.lights)) != count:
                count, last_change = new_count, now
            elif count and now - last_change >= LIGHT_SETTLE_TIME:
                break
            await asyncio.sleep(0.1)
        return mesh.lights

    async def _async_fetch_all_info(self, addresses: list[int]) -> None:
        """Best effort: fetch details and names of ``addresses``, bounded in time."""
        try:
            async with asyncio.timeout(INFO_FETCH_TIMEOUT):
                await asyncio.gather(
                    *(self._async_fetch_info(address) for address in addresses)
                )
        except TimeoutError:
            _LOGGER.debug("%s: gave up fetching lamp details and names", self.mesh_name)

    # --- Device selection ------------------------------------------------------------------------

    @callback
    def _async_parse(
        self, service_info: BluetoothServiceInfoBleak
    ) -> IluxAdvertisement | None:
        """Return the advertisement if it comes from a lamp of our mesh."""
        adv = parse_advertisement(service_info.device, service_info.advertisement)
        if adv is None or adv.mesh_address is None:
            for dev in bluetooth.async_scanner_devices_by_address(
                self.hass, service_info.address, connectable=True
            ):
                candidate = parse_advertisement(dev.ble_device, dev.advertisement)
                if candidate is not None and candidate.mesh_name == self.mesh_name:
                    if candidate.mesh_address is not None:
                        return candidate
                    if adv is None:
                        adv = candidate
        if adv is None or adv.mesh_name != self.mesh_name:
            return None
        return adv

    @callback
    def _async_has_proxy_path(self, address: str) -> bool:
        """Return True if a remote Bluetooth proxy (e.g. ESPHome) can reach ``address``."""
        return any(
            getattr(dev.scanner, "connector", None) is not None
            for dev in bluetooth.async_scanner_devices_by_address(
                self.hass, address, connectable=True
            )
        )

    @callback
    def _async_best_service_info(self) -> BluetoothServiceInfoBleak | None:
        """Return the most promising connectable lamp of the mesh, if any is known."""
        candidates: list[BluetoothServiceInfoBleak] = []
        for info in bluetooth.async_discovered_service_info(
            self.hass, connectable=True
        ):
            if (adv := self._async_parse(info)) is not None:
                self._async_learn_ble_address(adv)
                candidates.append(info)
        if not candidates:
            return None
        now = time.monotonic()
        fresh = [
            info for info in candidates if now - info.time < STALE_ADVERTISEMENT_SECONDS
        ]
        pool = fresh or candidates

        def _rank(info: BluetoothServiceInfoBleak) -> tuple[bool, bool, int]:
            failed_at = self._failed_addresses.get(info.address)
            recently_failed = (
                failed_at is not None
                and now - failed_at < FAILED_DEVICE_PENALTY_SECONDS
            )
            rssi = info.rssi if info.rssi is not None else -127
            return (not recently_failed, self._async_has_proxy_path(info.address), rssi)

        return max(pool, key=_rank)

    # --- Connecting ------------------------------------------------------------------------------

    async def _async_connect(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Connect through ``service_info``'s lamp, replacing the mesh object if needed."""
        mesh = self.mesh
        if mesh is None or mesh.address.upper() != service_info.address.upper():
            # IluxMesh encrypts with the MAC of the lamp it connects through, so a different
            # lamp needs a new mesh object.
            await self._async_close_mesh()
            # Cached lamps belong to the old connection; they are offline until they
            # report through the new one.
            for light in self._lights.values():
                light.state.online = False
            mesh = IluxMesh(
                service_info.device,
                self.mesh_name,
                self._mesh_password,
                advertisement=self._async_parse(service_info),
            )
            self._mesh_unsubs = [
                mesh.register_connection_callback(self._handle_connection),
                mesh.register_light_callback(self._handle_light),
            ]
            self.mesh = mesh
        else:
            mesh.set_ble_device(service_info.device)
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await mesh.connect()
        except CONNECT_ERRORS:
            self._failed_addresses[service_info.address] = time.monotonic()
            raise
        self._failed_addresses.pop(service_info.address, None)

    async def _async_close_mesh(self) -> None:
        """Unsubscribe from and disconnect the current mesh object."""
        mesh, self.mesh = self.mesh, None
        for unsub in self._mesh_unsubs:
            with contextlib.suppress(ValueError, KeyError):
                unsub()
        self._mesh_unsubs = []
        if mesh is not None:
            await mesh.disconnect()  # iluxpy swallows Bluetooth errors here
            self._async_notify_listeners()

    @callback
    def _async_schedule_reconnect(self, delay: float | None = None) -> None:
        """Schedule a reconnect attempt unless one is already pending or running."""
        if (
            self._stopping
            or not self._started
            or self.hass.is_stopping
            or self._reconnect_unsub is not None
            or self._connect_task is not None
            or self.connected
        ):
            return
        if delay is None:
            delay = self._reconnect_delay
            self._reconnect_delay = min(self._reconnect_delay * 2, RECONNECT_MAX_DELAY)
        _LOGGER.debug("%s: reconnecting in %.0f s", self.mesh_name, delay)
        self._reconnect_unsub = async_call_later(self.hass, delay, self._reconnect_job)

    @callback
    def _async_cancel_reconnect_timer(self) -> None:
        if self._reconnect_unsub is not None:
            self._reconnect_unsub()
            self._reconnect_unsub = None

    @callback
    def _async_reconnect_timer(self, _now: Any) -> None:
        self._reconnect_unsub = None
        self._async_reconnect_now()

    @callback
    def _async_reconnect_now(self) -> None:
        """Start a reconnect attempt in the background."""
        if self._stopping or self._connect_task is not None or self.connected:
            return
        task = self.entry.async_create_background_task(
            self.hass, self._async_reconnect(), f"ilux {self.mesh_name} reconnect"
        )
        # Tasks start eagerly and may already have finished (and cleared _connect_task).
        if not task.done():
            self._connect_task = task

    async def _async_reconnect(self) -> None:
        try:
            await self._async_try_reconnect()
        except Exception:
            _LOGGER.exception("%s: unexpected error while reconnecting", self.mesh_name)
        finally:
            self._connect_task = None
        if not self.connected:
            self._async_schedule_reconnect()

    async def _async_try_reconnect(self) -> None:
        service_info = self._async_best_service_info()
        if service_info is None:
            _LOGGER.debug("%s: no lamp of the mesh in range", self.mesh_name)
            self._waiting_for_device = True
            return
        self._waiting_for_device = False
        try:
            await self._async_connect(service_info)
            assert self.mesh is not None
            await self.mesh.refresh()
        except AuthenticationError, InvalidCredentialsError:
            _LOGGER.warning("%s: the mesh password was rejected", self.mesh_name)
            self._stopping = True  # stop retrying until the user fixes the password
            self.entry.async_start_reauth(self.hass)
        except CONNECT_ERRORS as err:
            _LOGGER.debug(
                "%s: reconnect through %s failed: %s",
                self.mesh_name,
                service_info.address,
                err,
            )
        else:
            _LOGGER.debug(
                "%s: reconnected through %s", self.mesh_name, service_info.address
            )
            for address in list(self._known_addresses):
                self._async_maybe_schedule_info_retry(address)

    # --- Callbacks (all run in the event loop) ---------------------------------------------------

    def _in_loop(self) -> bool:
        return self.hass.loop_thread_id == threading.get_ident()

    def _handle_connection(self, connected: bool) -> None:
        """Handle a connection change from iluxpy."""
        if not self._in_loop():
            self.hass.loop.call_soon_threadsafe(
                self._async_handle_connection, connected
            )
            return
        self._async_handle_connection(connected)

    @callback
    def _async_handle_connection(self, connected: bool) -> None:
        if connected:
            self._reconnect_delay = RECONNECT_INITIAL_DELAY
            self._async_cancel_reconnect_timer()
        else:
            _LOGGER.debug("%s: connection lost", self.mesh_name)
            self._async_cancel_info_retry_timer()
            self._async_schedule_reconnect()
        self._async_notify_listeners()

    def _handle_light(self, light: Light) -> None:
        """Handle a lamp update from iluxpy."""
        if not self._in_loop():
            self.hass.loop.call_soon_threadsafe(self._async_handle_light, light)
            return
        self._async_handle_light(light)

    @callback
    def _async_handle_light(self, light: Light) -> None:
        self._async_store_light(light)
        self._async_notify_light(light)
        address = light.address
        if (
            self._started
            and address not in self._known_addresses
            and address not in self._pending_addresses
        ):
            self._pending_addresses.add(address)
            task = self.entry.async_create_background_task(
                self.hass,
                self._async_add_new_light(address),
                f"ilux {self.mesh_name} new lamp {address:#06x}",
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif self._started and address in self._known_addresses:
            self._async_maybe_schedule_info_retry(address)

    @callback
    def _async_notify_light(self, light: Light) -> None:
        for listener in list(self._light_listeners.get(light.address, ())):
            try:
                listener(light)
            except Exception:
                _LOGGER.exception("Error in iLux light listener")

    @callback
    def _async_store_light(self, light: Light) -> None:
        """Remember ``light``, keeping details and name learned through an earlier mesh object."""
        old = self._lights.get(light.address)
        if old is not None and old is not light:
            if light.details is None:
                light.details = old.details
            if light.name is None:
                light.name = old.name
        self._lights[light.address] = light

    @callback
    def _async_notify_listeners(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Error in iLux connection listener")

    @callback
    def _async_handle_bluetooth_event(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        """Keep the BLEDevice fresh and react when a lamp of the mesh comes back."""
        if (adv := self._async_parse(service_info)) is None:
            return
        self._async_learn_ble_address(adv)
        mesh = self.mesh
        if self.connected or self._connect_task is not None:
            return
        if mesh is not None and mesh.address.upper() == service_info.address.upper():
            mesh.set_ble_device(service_info.device)
        if self._waiting_for_device:
            # Last attempt found no lamp at all; don't wait out the backoff now one is back.
            self._waiting_for_device = False
            self._async_cancel_reconnect_timer()
            self._async_reconnect_now()

    @callback
    def _async_learn_ble_address(self, adv: IluxAdvertisement) -> None:
        """Remember which Bluetooth address a lamp of the mesh advertises with."""
        address = adv.mesh_address
        if not address or self._ble_addresses.get(address) == adv.address:
            return
        self._ble_addresses[address] = adv.address
        if (light := self._lights.get(address)) is not None:
            # Lets the entity add the Bluetooth connection to its device.
            self._async_notify_light(light)

    # --- Lamp information ------------------------------------------------------------------------

    async def _async_fetch_info(self, address: int) -> None:
        """Best effort: ask one lamp for its details and name."""
        async with self._info_semaphore:
            await self._async_query_info(address)

    async def _async_query_info(self, address: int) -> None:
        mesh = self.mesh
        if mesh is None:
            return
        light = mesh.get_light(address) or self._lights.get(address)
        if light is None or light.details is None:
            for attempt in range(INFO_DETAILS_ATTEMPTS):
                try:
                    await mesh.get_details(address, timeout=INFO_QUERY_TIMEOUT)
                    break
                except CONNECT_ERRORS as err:
                    _LOGGER.debug(
                        "%s: no details from %#06x (attempt %d/%d): %s",
                        self.mesh_name,
                        address,
                        attempt + 1,
                        INFO_DETAILS_ATTEMPTS,
                        err,
                    )
                    if (
                        attempt + 1 < INFO_DETAILS_ATTEMPTS
                        and self.connected
                        and not self._stopping
                    ):
                        await asyncio.sleep(INFO_DETAILS_RETRY_DELAY)
        if light is None or light.name is None:
            try:
                await mesh.get_name(address, timeout=INFO_QUERY_TIMEOUT)
            except CONNECT_ERRORS as err:
                _LOGGER.debug(
                    "%s: no name from %#06x: %s", self.mesh_name, address, err
                )
        if (current := mesh.get_light(address)) is not None:
            self._async_store_light(current)

    @callback
    def _async_cancel_info_retry_timer(self) -> None:
        if self._info_retry_unsub is not None:
            self._info_retry_unsub()
            self._info_retry_unsub = None

    @callback
    def _async_schedule_missing_info_timer(self) -> None:
        """Schedule a periodic retry if any known online lamp is still missing details."""
        if (
            self._stopping
            or not self._startup_done
            or self.hass.is_stopping
            or not self.connected
            or self._info_retry_unsub is not None
        ):
            return
        if not any(
            (light := self._lights.get(addr)) is not None
            and light.online
            and light.details is None
            for addr in self._known_addresses
        ):
            return
        self._info_retry_unsub = async_call_later(
            self.hass, INFO_RETRY_COOLDOWN, self._info_retry_job
        )

    @callback
    def _async_info_retry_timer(self, _now: Any) -> None:
        self._info_retry_unsub = None
        for address in list(self._known_addresses):
            light = self._lights.get(address)
            if light is not None and light.online and light.details is None:
                self._async_maybe_schedule_info_retry(address)

    @callback
    def _async_maybe_schedule_info_retry(self, address: int) -> None:
        """Retry fetching details/name if a known online lamp is still missing them."""
        if (
            self._stopping
            or not self._startup_done
            or not self.connected
            or address in self._pending_addresses
            or address in self._fetching_info
        ):
            return
        light = self._lights.get(address)
        if light is None or not light.online:
            return
        if light.details is not None and light.name is not None:
            return
        now = time.monotonic()
        last = self._info_retry_at.get(address)
        if last is not None and now - last < INFO_RETRY_COOLDOWN:
            return
        self._info_retry_at[address] = now
        self._fetching_info.add(address)
        task = self.entry.async_create_background_task(
            self.hass,
            self._async_refetch_info(address),
            f"ilux {self.mesh_name} info {address:#06x}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _async_refetch_info(self, address: int) -> None:
        try:
            await self._async_fetch_info(address)
        finally:
            self._fetching_info.discard(address)
        if not self._stopping and (light := self._lights.get(address)) is not None:
            self._async_notify_light(light)
        self._async_schedule_missing_info_timer()

    async def _async_add_new_light(self, address: int) -> None:
        try:
            await self._async_fetch_info(address)
            if self.connected and self.mesh is not None:
                with contextlib.suppress(*CONNECT_ERRORS):
                    await self.mesh.refresh(address)
        finally:
            self._pending_addresses.discard(address)
        if self._stopping:
            return
        self._known_addresses.add(address)
        _LOGGER.debug("%s: new lamp %#06x", self.mesh_name, address)
        async_dispatcher_send(
            self.hass, SIGNAL_NEW_LIGHT.format(self.entry.entry_id), address
        )
