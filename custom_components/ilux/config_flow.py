"""Config flow for the iLux integration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from iluxpy import (
    AuthenticationError,
    IluxAdvertisement,
    IluxError,
    IluxMesh,
    InvalidCredentialsError,
    derive_password,
    parse_advertisement,
)
import probatio

from .const import CONF_MESH_NAME, CONF_MESH_PASSWORD, DOMAIN

_LOGGER = logging.getLogger(__name__)

# Seconds to allow for connecting to and logging in to a lamp while validating.
VALIDATION_TIMEOUT = 30


def _parse(
    service_info: BluetoothServiceInfoBleak,
    hass: HomeAssistant | None = None,
) -> IluxAdvertisement | None:
    """Parse an advertisement, checking all connectable scanners for full scan-response data."""
    parsed = parse_advertisement(service_info.device, service_info.advertisement)
    if hass is not None and (parsed is None or parsed.mesh_address is None):
        for dev in bluetooth.async_scanner_devices_by_address(
            hass, service_info.address, connectable=True
        ):
            candidate = parse_advertisement(dev.ble_device, dev.advertisement)
            if candidate is not None and candidate.mesh_name:
                if candidate.mesh_address is not None:
                    return candidate
                if parsed is None:
                    parsed = candidate
    if parsed is None or not parsed.mesh_name:
        return None
    return parsed


def _rssi(service_info: BluetoothServiceInfoBleak) -> int:
    """Return the signal strength, treating unknown as very weak."""
    return service_info.rssi if service_info.rssi is not None else -999


class IluxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for iLux.

    One config entry is created per mesh; the lamp used to validate the credentials is only
    remembered for the duration of the flow.
    """

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._advertisement: IluxAdvertisement | None = None
        self._mesh_name: str | None = None
        self._discovered: dict[
            str, tuple[BluetoothServiceInfoBleak, IluxAdvertisement]
        ] = {}

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a lamp found by Bluetooth discovery."""
        if (
            parsed := _parse(discovery_info, self.hass)
        ) is None or parsed.mesh_name is None:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(parsed.mesh_name)
        self._abort_if_unique_id_configured()
        self._select(discovery_info, parsed)
        return await self._async_step_mesh_selected()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick one of the meshes in range."""
        if user_input is not None:
            mesh_name: str = user_input[CONF_MESH_NAME]
            service_info, parsed = self._discovered[mesh_name]
            await self.async_set_unique_id(mesh_name, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._select(service_info, parsed)
            return await self._async_step_mesh_selected()

        current_ids = self._async_current_ids(include_ignore=False)
        self._discovered = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            if (adv := _parse(info, self.hass)) is None or adv.mesh_name is None:
                continue
            name = adv.mesh_name
            if name in current_ids:
                continue
            known = self._discovered.get(name)
            if known is None or _rssi(info) > _rssi(known[0]):
                self._discovered[name] = (info, adv)

        if not self._discovered:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_MESH_NAME): probatio.In(
                        sorted(self._discovered)
                    )
                }
            ),
        )

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm setting up a mesh whose password can be derived from its name."""
        assert self._mesh_name is not None
        password = derive_password(self._mesh_name)
        assert password is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = await self._async_validate(self._mesh_name, password)
            if not errors:
                return self._async_create_mesh_entry(password)
            if errors.get("base") in ("invalid_auth", "invalid_password"):
                # The mesh uses a different password than the app would have given it.
                return self._async_show_password_form(errors)

        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._mesh_name},
            errors=errors,
        )

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the mesh password."""
        assert self._mesh_name is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            password: str = user_input[CONF_MESH_PASSWORD]
            errors = await self._async_validate(self._mesh_name, password)
            if not errors:
                return self._async_create_mesh_entry(password)

        return self._async_show_password_form(errors, user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a rejected mesh password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new mesh password."""
        reauth_entry = self._get_reauth_entry()
        mesh_name: str = reauth_entry.data[CONF_MESH_NAME]
        errors: dict[str, str] = {}

        if user_input is not None:
            password: str = user_input[CONF_MESH_PASSWORD]
            if (best := self._async_best_lamp(mesh_name)) is None:
                errors["base"] = "not_in_range"
            else:
                self._discovery_info, self._advertisement = best
                errors = await self._async_validate(mesh_name, password)
            if not errors:
                return self.async_update_reload_and_abort(
                    reauth_entry, data_updates={CONF_MESH_PASSWORD: password}
                )

        suggested = (
            user_input[CONF_MESH_PASSWORD]
            if user_input is not None
            else derive_password(mesh_name)
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_MESH_PASSWORD): str}),
                {CONF_MESH_PASSWORD: suggested} if suggested else {},
            ),
            description_placeholders={"name": mesh_name},
            errors=errors,
        )

    def _select(
        self, service_info: BluetoothServiceInfoBleak, parsed: IluxAdvertisement
    ) -> None:
        """Remember the chosen mesh and the lamp to validate through."""
        assert parsed.mesh_name is not None
        self._discovery_info = service_info
        self._advertisement = parsed
        self._mesh_name = parsed.mesh_name
        self.context["title_placeholders"] = {"name": parsed.mesh_name}

    async def _async_step_mesh_selected(self) -> ConfigFlowResult:
        """Continue with confirmation or the password, depending on the mesh name."""
        assert self._mesh_name is not None
        if derive_password(self._mesh_name) is not None:
            return await self.async_step_bluetooth_confirm()
        return await self.async_step_password()

    def _async_show_password_form(
        self,
        errors: dict[str, str],
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show the password form, prefilled with the derived password if there is one."""
        assert self._mesh_name is not None
        suggested = (
            user_input[CONF_MESH_PASSWORD]
            if user_input is not None
            else derive_password(self._mesh_name)
        )
        return self.async_show_form(
            step_id="password",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_MESH_PASSWORD): str}),
                {CONF_MESH_PASSWORD: suggested} if suggested else {},
            ),
            description_placeholders={"name": self._mesh_name},
            errors=errors,
        )

    def _async_create_mesh_entry(self, password: str) -> ConfigFlowResult:
        """Create the config entry for the selected mesh."""
        assert self._mesh_name is not None
        return self.async_create_entry(
            title=self._mesh_name,
            data={CONF_MESH_NAME: self._mesh_name, CONF_MESH_PASSWORD: password},
        )

    def _async_best_lamp(
        self, mesh_name: str
    ) -> tuple[BluetoothServiceInfoBleak, IluxAdvertisement] | None:
        """Return the connectable lamp of ``mesh_name`` with the strongest signal."""
        best: tuple[BluetoothServiceInfoBleak, IluxAdvertisement] | None = None
        for service_info in async_discovered_service_info(self.hass, connectable=True):
            parsed = _parse(service_info, self.hass)
            if parsed is None or parsed.mesh_name != mesh_name:
                continue
            if best is None or _rssi(service_info) > _rssi(best[0]):
                best = (service_info, parsed)
        return best

    async def _async_validate(self, mesh_name: str, password: str) -> dict[str, str]:
        """Log in to the mesh through the selected lamp; return form errors."""
        assert self._discovery_info is not None
        ble_device = (
            bluetooth.async_ble_device_from_address(
                self.hass, self._discovery_info.address, connectable=True
            )
            or self._discovery_info.device
        )
        try:
            mesh = IluxMesh(
                ble_device, mesh_name, password, advertisement=self._advertisement
            )
        except InvalidCredentialsError:
            return {"base": "invalid_password"}
        try:
            async with asyncio.timeout(VALIDATION_TIMEOUT):
                await mesh.connect()
        except InvalidCredentialsError:
            return {"base": "invalid_password"}
        except AuthenticationError:
            return {"base": "invalid_auth"}
        except (IluxError, BleakError, TimeoutError) as err:
            _LOGGER.warning("Could not connect to mesh %s: %s", mesh_name, err)
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error connecting to mesh %s", mesh_name)
            return {"base": "unknown"}
        finally:
            await mesh.disconnect()
        return {}
