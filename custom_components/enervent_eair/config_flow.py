"""Config flow for Enervent eAir & eWind ventilation units."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, override

from modbus_connection import (
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusError,
    ModbusUnit,
)
import probatio

from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OperationNotAllowed,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SerialPortSelector,
    TextSelector,
)

from .catalog import FieldSpec, Space, async_load_catalog
from .connection import PROBE_ADDRESS, modbus_params, normalize_modbus_host
from .const import (
    CONF_ALLOW_WRITES,
    CONF_BAUDRATE,
    CONF_CONTROLLER,
    CONF_FEATURES,
    CONF_INSTALLER,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    CONTROLLER_LABELS,
    CONTROLLERS,
    DEFAULT_FEATURES,
    DOMAIN,
    FEATURES,
    PARITIES,
    TRANSPORT_SERIAL,
    TRANSPORT_TCP,
    TRANSPORTS,
)
from .coordinator import async_read_fields

DEFAULT_TITLE = "Enervent"
# Coil 73 (eAir only: Modbus TCP/IP active) and hreg 34 (Ethernet block status).
_EAIR_TCP_COIL = 73
_EAIR_NWK_STATUS_HREG = 34
_EMAC_OK_OR_LINK = 0x0002 | 0x0010


@dataclass(frozen=True, slots=True)
class _ProbeResult:
    """Controller and hardware preselection read while probing a connection."""

    controller: str | None = None
    features: tuple[str, ...] = DEFAULT_FEATURES


def _integer(minimum: int, maximum: int) -> probatio.All[int]:
    return probatio.All(
        NumberSelector(
            NumberSelectorConfig(min=minimum, max=maximum, mode=NumberSelectorMode.BOX)
        ),
        probatio.Coerce(int),
    )


def _select(
    options: list[str],
    key: str,
    *,
    mode: SelectSelectorMode = SelectSelectorMode.DROPDOWN,
    multiple: bool = False,
) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=options, translation_key=key, mode=mode, multiple=multiple
        )
    )


_UNIT_ID = {probatio.Required(CONF_UNIT_ID, default=1): _integer(1, 247)}
CONNECTION_SCHEMAS = {
    TRANSPORT_TCP: probatio.Schema(
        {
            probatio.Required(CONF_HOST): TextSelector(),
            probatio.Required(CONF_PORT, default=502): _integer(1, 65535),
            **_UNIT_ID,
        }
    ),
    TRANSPORT_SERIAL: probatio.Schema(
        {
            probatio.Required(CONF_DEVICE): SerialPortSelector(),
            probatio.Required(CONF_BAUDRATE, default=19200): _integer(1200, 115200),
            probatio.Required(CONF_PARITY, default="none"): _select(
                list(PARITIES), CONF_PARITY
            ),
            **_UNIT_ID,
        }
    ),
}
UNIT_SCHEMA = {
    probatio.Required(CONF_CONTROLLER): _select(
        list(CONTROLLERS), CONF_CONTROLLER, mode=SelectSelectorMode.LIST
    ),
    probatio.Required(CONF_FEATURES, default=[]): _select(
        list(FEATURES), CONF_FEATURES, mode=SelectSelectorMode.LIST, multiple=True
    ),
}
MODBUS_IDENTITY = {
    TRANSPORT_TCP: (CONF_HOST, CONF_PORT, CONF_UNIT_ID),
    TRANSPORT_SERIAL: (CONF_DEVICE, CONF_UNIT_ID),
}
CONNECTION_KEYS = {
    TRANSPORT_TCP: (CONF_HOST, CONF_PORT, CONF_UNIT_ID),
    TRANSPORT_SERIAL: (CONF_DEVICE, CONF_BAUDRATE, CONF_PARITY, CONF_UNIT_ID),
}
OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_INSTALLER, default=False): BooleanSelector(),
        probatio.Required(CONF_ALLOW_WRITES, default=False): BooleanSelector(),
    }
)


def _clean_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize host input before matching, probing and storing."""
    if CONF_HOST not in user_input:
        return user_input
    return {**user_input, CONF_HOST: normalize_modbus_host(user_input[CONF_HOST])}


async def _async_read_optional(
    unit: ModbusUnit, fields: Mapping[str, tuple[FieldSpec, Space]]
) -> dict[str, Any]:
    """Read optional detection fields, falling back per unique span on misses."""
    try:
        return await async_read_fields(unit, fields)
    except IllegalDataAddressError, IllegalFunctionError:
        values: dict[str, Any] = {}
        cache: dict[tuple[int, int, Space], list[int] | list[bool] | None] = {}
        for key, (field, space) in fields.items():
            slot = (field.address, field.count, space)
            if slot not in cache:
                try:
                    if space == "coil":
                        cache[slot] = await unit.read_coils(field.address, field.count)
                    else:
                        cache[slot] = await unit.read_holding_registers(
                            field.address, field.count
                        )
                except IllegalDataAddressError, IllegalFunctionError:
                    cache[slot] = None
                except ModbusError:
                    return values
            if (raw := cache[slot]) is not None:
                values[key] = field.decode([int(item) for item in raw])
        return values
    except ModbusError:
        return {}


async def _async_detect_controller(unit: ModbusUnit) -> str | None:
    """Preselect eAir when Ethernet or eAir-only coil 73 reports active, else None."""
    try:
        tcp_coil = await unit.read_coils(_EAIR_TCP_COIL, 1)
    except IllegalDataAddressError, IllegalFunctionError:
        tcp_coil = []
    except ModbusError:
        return None
    if tcp_coil and tcp_coil[0]:
        return "eair"
    try:
        nwk = await unit.read_holding_registers(_EAIR_NWK_STATUS_HREG, 1)
    except IllegalDataAddressError, IllegalFunctionError, ModbusError:
        return None
    if nwk and (nwk[0] & _EMAC_OK_OR_LINK):
        return "eair"
    return None


class EnerventOptionsFlow(OptionsFlowWithReload):
    """Show installer settings and allow writes."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save device options, reloading only when installer visibility changes."""
        if user_input is not None:
            self.automatic_reload = user_input[
                CONF_INSTALLER
            ] != self.config_entry.options.get(CONF_INSTALLER, False)
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )


class EnerventConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an Enervent eAir or eWind ventilation unit over Modbus."""

    VERSION = 1

    def __init__(self) -> None:
        """Start without a connection."""
        self._data: dict[str, Any] = {}
        self._probe = _ProbeResult()

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Show installer settings and allow writes."""
        return EnerventOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how Home Assistant reaches the unit."""
        return self.async_show_menu(step_id="user", menu_options=list(TRANSPORTS))

    async def async_step_modbus_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect through eAir Ethernet Modbus TCP or a Modbus gateway."""
        return await self._async_step_connection(TRANSPORT_TCP, user_input)

    async def async_step_modbus_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect through an RS-485 adapter."""
        return await self._async_step_connection(TRANSPORT_SERIAL, user_input)

    def _abort_if_modbus_configured(self, data: Mapping[str, Any]) -> None:
        """Abort when another entry already uses this Modbus unit."""
        transport = data[CONF_TRANSPORT]
        self._async_abort_entries_match(
            {key: data[key] for key in MODBUS_IDENTITY[transport]}
        )

    async def _async_step_connection(
        self, transport: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = {
                    CONF_TRANSPORT: transport,
                    **_clean_input(user_input),
                }
            except ValueError:
                errors["base"] = "cannot_connect"
            else:
                self._abort_if_modbus_configured(data)
                error, probe = await self._async_probe(data, detect=True)
                if probe is not None:
                    self._data = data
                    self._probe = probe
                    return await self.async_step_unit()
                assert error is not None
                errors["base"] = error
        return self.async_show_form(
            step_id=transport,
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMAS[transport], user_input
            ),
            errors=errors,
        )

    async def async_step_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Describe the controller variant and the installed hardware options."""
        if user_input is not None:
            self._abort_if_modbus_configured(self._data)
            controller = user_input[CONF_CONTROLLER]
            title = f"{DEFAULT_TITLE} {CONTROLLER_LABELS[controller]}"
            return self.async_create_entry(title=title, data=self._data | user_input)
        return self.async_show_form(
            step_id="unit",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(UNIT_SCHEMA),
                {
                    CONF_CONTROLLER: self._probe.controller,
                    CONF_FEATURES: list(self._probe.features),
                },
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection, the controller or the installed options."""
        entry = self._get_reconfigure_entry()
        transport = entry.data[CONF_TRANSPORT]
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = entry.data | _clean_input(user_input)
            except ValueError:
                errors["base"] = "cannot_connect"
            else:
                if all(
                    data[key] == entry.data[key] for key in CONNECTION_KEYS[transport]
                ):
                    return self.async_update_reload_and_abort(
                        entry,
                        data=data,
                        reload_even_if_entry_is_unchanged=False,
                    )
                error = await self._async_reconfigure_modbus(entry, data)
                if not error:
                    return self.async_update_reload_and_abort(entry, data=data)
                errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMAS[transport].extend(UNIT_SCHEMA),
                user_input or entry.data,
            ),
            errors=errors,
        )

    async def _async_reconfigure_modbus(
        self, entry: ConfigEntry, data: dict[str, Any]
    ) -> str | None:
        """Probe new Modbus settings, releasing the link if endpoint settings changed."""
        self._abort_if_modbus_configured(data)
        unload: asyncio.Task[bool] | None = None
        was_retry = False
        if modbus_params(data) != modbus_params(entry.data):
            if entry.state in (
                ConfigEntryState.SETUP_IN_PROGRESS,
                ConfigEntryState.UNLOAD_IN_PROGRESS,
            ):
                async with entry.setup_lock:
                    pass
            was_retry = entry.state is ConfigEntryState.SETUP_RETRY
            if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                unload = self.hass.async_create_task(
                    self.hass.config_entries.async_unload(entry.entry_id)
                )
        restore = unload is not None
        try:
            try:
                if unload is not None:
                    try:
                        unloaded = await asyncio.shield(unload)
                    except OperationNotAllowed as err:
                        restore = False
                        raise AbortFlow("unload_failed") from err
                    if not unloaded:
                        restore = False
                        raise AbortFlow("unload_failed")
                error, _ = await self._async_probe(data, detect=False)
            except asyncio.CancelledError:
                if unload is not None:
                    self._async_schedule_restore(entry, unload, schedule=was_retry)
                restore = False
                raise
            if not error:
                self._abort_if_modbus_configured(data)
                self.hass.config_entries.flow.async_get(self.flow_id)
                if (
                    self.hass.config_entries.async_get_entry(entry.entry_id)
                    is not entry
                ):
                    restore = False
                    raise AbortFlow("entry_removed")
                restore = False
            return error
        finally:
            if restore and unload is not None:
                await asyncio.shield(
                    self._async_schedule_restore(entry, unload, schedule=was_retry)
                )

    @callback
    def _async_schedule_restore(
        self, entry: ConfigEntry, unload: asyncio.Task[bool], *, schedule: bool
    ) -> asyncio.Task[None]:
        """Start restoring an entry unloaded for a connection probe."""
        return self.hass.async_create_task(
            self._async_restore(entry, unload, schedule=schedule)
        )

    async def _async_restore(
        self, entry: ConfigEntry, unload: asyncio.Task[bool], *, schedule: bool
    ) -> None:
        """Reload an entry that was unloaded to probe new Modbus settings."""
        try:
            unloaded = await unload
        except OperationNotAllowed:
            return
        if (
            not unloaded
            or self.hass.is_stopping
            or self.hass.config_entries.async_get_entry(entry.entry_id) is not entry
        ):
            return
        if schedule:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        else:
            await self.hass.config_entries.async_reload(entry.entry_id)

    async def _async_probe(
        self, data: Mapping[str, Any], *, detect: bool
    ) -> tuple[str | None, _ProbeResult | None]:
        """Probe a Modbus TCP or RTU unit and optionally detect its options."""
        try:
            async with async_get_temporary_unit(
                self.hass, modbus_params(data), data[CONF_UNIT_ID]
            ) as unit:
                await unit.read_holding_registers(PROBE_ADDRESS, 1)
                if not detect:
                    return None, _ProbeResult()
                controller = await _async_detect_controller(unit)
                features = await self._async_detect_features(unit)
        except ModbusError, OSError, ValueError:
            return "cannot_connect", None
        except HomeAssistantError:
            return "device_in_use", None
        return None, _ProbeResult(controller=controller, features=features)

    async def _async_detect_features(self, unit: ModbusUnit) -> tuple[str, ...]:
        """Preselect the options whose sensors or coils the unit reports."""
        catalog = await async_load_catalog(self.hass)
        values = await _async_read_optional(
            unit,
            {
                key: spec
                for feature, detection in catalog.detect.items()
                for key, spec in detection.fields(feature).items()
            },
        )
        if not values:
            return DEFAULT_FEATURES
        found = {
            feature
            for feature, detection in catalog.detect.items()
            if detection.found(feature, values)
        }
        return tuple(feature for feature in FEATURES if feature in found)
