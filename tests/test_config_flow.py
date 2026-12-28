"""Test the config, reconfigure and options flows."""

import asyncio
from collections.abc import Iterator
from typing import Any, NoReturn
from unittest.mock import patch

from modbus_connection import (
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusConnectionError,
    ModbusSerialParams,
    ModbusTcpParams,
)
from modbus_connection.mock import MockModbusUnit
from modbus_connection.model import integer
import probatio
import pytest

from custom_components.enervent_eair.config_flow import (
    CONNECTION_SCHEMAS,
    OPTIONS_SCHEMA,
    UNIT_SCHEMA,
    EnerventConfigFlow,
    _async_detect_controller,
    _async_read_optional,
)
from custom_components.enervent_eair.connection import normalize_modbus_host
from custom_components.enervent_eair.const import (
    CONF_ALLOW_WRITES,
    CONF_BAUDRATE,
    CONF_CONTROLLER,
    CONF_FEATURES,
    CONF_INSTALLER,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DOMAIN,
    TRANSPORT_SERIAL,
    TRANSPORT_TCP,
)
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
    OperationNotAllowed,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from tests.conftest import TCP_DATA, ProbeRecorder, make_entry

UNIT_INPUT = {
    CONF_CONTROLLER: "eair",
    CONF_FEATURES: ["heater", "cooler"],
}
TCP_INPUT = {CONF_HOST: "192.0.2.10", CONF_PORT: 502, CONF_UNIT_ID: 1}
SERIAL_INPUT = {
    CONF_DEVICE: "/dev/ttyUSB0",
    CONF_BAUDRATE: 19200,
    CONF_PARITY: "none",
    CONF_UNIT_ID: 1,
}
SERIAL_DATA = {CONF_TRANSPORT: TRANSPORT_SERIAL, **SERIAL_INPUT, **UNIT_INPUT}


@pytest.fixture(autouse=True)
def no_setup() -> Iterator[None]:
    """Create entries without setting them up."""
    with patch("custom_components.enervent_eair.async_setup_entry", return_value=None):
        yield


async def _start(hass: HomeAssistant, transport: str) -> ConfigFlowResult:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": transport}
    )


async def _submit(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any]
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def _reconfigure(hass: HomeAssistant, entry: ConfigEntry) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


def _suggested(result: ConfigFlowResult, key: str) -> Any:
    schema = result["data_schema"]
    assert schema is not None
    for marker in schema.schema:
        if marker == key:
            return (marker.description or {}).get("suggested_value")
    raise KeyError(key)


@pytest.mark.asyncio
async def test_schemas_serialize() -> None:
    """Serialize every flow schema cleanly for the Home Assistant frontend."""
    for schema in (
        *CONNECTION_SCHEMAS.values(),
        *(schema.extend(UNIT_SCHEMA) for schema in CONNECTION_SCHEMAS.values()),
        probatio.Schema(UNIT_SCHEMA),
        OPTIONS_SCHEMA,
    ):
        assert probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)


def test_normalize_modbus_host() -> None:
    """Validate hostnames, IPv4, IPv6 and scoped IPv6 addresses."""
    assert normalize_modbus_host(" 192.0.2.10 ") == "192.0.2.10"
    assert normalize_modbus_host("EAIR.local") == "eair.local"
    assert normalize_modbus_host("[2001:0db8::0010]") == "2001:db8::10"
    assert normalize_modbus_host("2001:0db8::0010") == "2001:db8::10"
    assert normalize_modbus_host("[fe80::1%25eth0]") == "fe80::1%eth0"
    assert normalize_modbus_host("fe80::1%eth0") == "fe80::1%eth0"

    for bad in (
        "",
        "   ",
        "http://192.0.2.10",
        "192.0.2.10:502",
        "192.0.2.10/path",
        "[2001:db8::1",
        "[2001:db8::1]:502",
        "fe80::1%",
        "fe80::1%eth/0",
        "fe80::1%\u00e9",
        "bad%host",
    ):
        with pytest.raises(ValueError):
            normalize_modbus_host(bad)


@pytest.mark.asyncio
async def test_modbus_tcp_setup_and_detection(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Create a Modbus TCP entry, preselecting eAir and detected options."""
    unit.load_raw(
        {
            "coil": {73: True, 54: True},
            "holding": {
                12: 350,
                16: 140,  # TE07 -> heat_pump
                46: 215,
                14: 45,
                590: 2,  # CHG preheater -> preheater
                774: 60,
                599: 130,
            },
        }
    )
    result = await _start(hass, TRANSPORT_TCP)
    assert result["step_id"] == TRANSPORT_TCP

    # Invalid host syntax is rejected cleanly on the form.
    bad = await _submit(hass, result, {**TCP_INPUT, CONF_HOST: "http://192.0.2.10"})
    assert bad["errors"] == {"base": "cannot_connect"}

    result = await _submit(hass, bad, {**TCP_INPUT, CONF_HOST: " 192.0.2.10 "})
    assert result["step_id"] == "unit"
    assert modbus_probes.calls[-1] == (ModbusTcpParams(host="192.0.2.10", port=502), 1)
    assert _suggested(result, CONF_CONTROLLER) == "eair"
    assert _suggested(result, CONF_FEATURES) == [
        "heater",
        "water_heater",
        "preheater",
        "heat_pump",
        "room_sensor",
        "filter_pressure",
        "circulation_fan",
        "board_io",
    ]

    # A concurrent flow for the same Modbus unit aborts at the unit step too.
    raced = await _start(hass, TRANSPORT_TCP)
    raced = await _submit(hass, raced, TCP_INPUT)
    assert raced["step_id"] == "unit"

    created = await _submit(hass, result, UNIT_INPUT)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == "Enervent eAir"
    assert created["data"] == {**TCP_DATA, **UNIT_INPUT}

    raced_done = await _submit(hass, raced, UNIT_INPUT)
    assert raced_done["type"] is FlowResultType.ABORT
    assert raced_done["reason"] == "already_configured"

    dup = await _start(hass, TRANSPORT_TCP)
    dup = await _submit(hass, dup, TCP_INPUT)
    assert dup["type"] is FlowResultType.ABORT
    assert dup["reason"] == "already_configured"

    # Hostname case and IPv6 formatting normalize before duplicate matching.
    named = await _start(hass, TRANSPORT_TCP)
    named = await _submit(hass, named, {**TCP_INPUT, CONF_HOST: "EAIR.local"})
    named = await _submit(
        hass, named, {CONF_CONTROLLER: "ewind", CONF_FEATURES: ["heater"]}
    )
    assert named["title"] == "Enervent eWind"
    assert named["data"][CONF_HOST] == "eair.local"

    dup_case = await _start(hass, TRANSPORT_TCP)
    dup_case = await _submit(hass, dup_case, {**TCP_INPUT, CONF_HOST: "eair.local"})
    assert dup_case["type"] is FlowResultType.ABORT
    assert dup_case["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_controller_and_optional_detection_edge_cases(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Handle missing registers, eAir Ethernet status and partial disconnects."""
    # Coil 73 unsupported -> fall back to hreg 34 Ethernet status OK bit.
    unit.fail_read(
        73, IllegalDataAddressError(message="no coil 73"), register_type="coil"
    )
    unit.load_raw({"holding": {34: 0x0012}})
    assert await _async_detect_controller(unit) == "eair"

    # Neither coil 73 nor Ethernet status active -> leave controller unselected.
    unit.load_raw({"holding": {34: 0}})
    assert await _async_detect_controller(unit) is None

    # Ethernet status unsupported -> None.
    unit.fail_read(
        34, IllegalFunctionError(message="no reg 34"), register_type="holding"
    )
    assert await _async_detect_controller(unit) is None

    # Connection error on coil 73 -> None immediately.
    unit.fail_read(73, ModbusConnectionError("gone"), register_type="coil")
    assert await _async_detect_controller(unit) is None
    unit.fail_read(73, None, register_type="coil")
    unit.fail_read(34, None, register_type="holding")

    # Partial register misses fall back per unique span, including coils & holding regs.
    unit.fail_read(
        34, IllegalDataAddressError(message="no coil 34"), register_type="coil"
    )
    unit.fail_read(
        774, IllegalDataAddressError(message="no hreg 774"), register_type="holding"
    )
    unit.load_raw({"coil": {54: True}, "holding": {36: 85}})
    result = await _start(hass, TRANSPORT_TCP)
    result = await _submit(hass, result, TCP_INPUT)
    assert result["step_id"] == "unit"
    assert _suggested(result, CONF_FEATURES) == ["heater", "dehumidification"]

    # Mid-fallback connection error stops immediately while keeping earlier values.
    # Failing hreg 11 with IllegalDataAddressError makes the initial batch read fall
    # back to per-span reads; water_heater (hreg 12) is read before preheater
    # (hreg 590) fails with a connection error, and dehumidification (hreg 36) after
    # it is skipped.
    unit.fail_read(
        11, IllegalDataAddressError(message="no hreg 11"), register_type="holding"
    )
    unit.fail_read(590, ModbusConnectionError("gone"), register_type="holding")
    unit.load_raw({"coil": {54: True}, "holding": {12: 300, 36: 85}})
    dropped = await _start(hass, TRANSPORT_TCP)
    dropped = await _submit(hass, dropped, {**TCP_INPUT, CONF_HOST: "192.0.2.11"})
    assert dropped["step_id"] == "unit"
    assert _suggested(dropped, CONF_FEATURES) == ["heater", "water_heater"]

    # Open-NTC (-36.2 °C = 65174), absent-option (0xFFFF = 65535), and factory-On coils
    # (coil 58 / coil 52) do not falsely trigger preheater, cooler, heat_pump, water_heater,
    # external_sensors or circulation_fan when hardware registers show none fitted.
    unit.fail_read(11, None, register_type="holding")
    unit.fail_read(590, None, register_type="holding")
    unit.fail_read(34, None, register_type="coil")
    unit.fail_read(774, None, register_type="holding")
    unit.load_raw(
        {
            "coil": {54: True, 58: True, 52: True, 73: True},
            "holding": {
                11: 65174,  # unconnected TE31 (-36.2 °C)
                12: 65174,  # unconnected TE45 (-36.2 °C)
                16: 0,  # unconnected TE07
                32: 65174,  # unconnected NTC X7 (-36.2 °C)
                36: 0,
                590: 0,  # preheater_type = none
                599: 144,  # SW 1.44 -> board_io
                774: 65535,  # absent circulation fan (0xFFFF)
            },
        }
    )
    sentinel_res = await _start(hass, TRANSPORT_TCP)
    sentinel_res = await _submit(
        hass, sentinel_res, {**TCP_INPUT, CONF_HOST: "192.0.2.19"}
    )
    assert sentinel_res["step_id"] == "unit"
    assert _suggested(sentinel_res, CONF_FEATURES) == ["heater", "board_io"]

    # Immediate connection error during detection falls back to DEFAULT_FEATURES.
    with patch(
        "custom_components.enervent_eair.config_flow.async_read_fields",
        side_effect=ModbusConnectionError("lost"),
    ):
        err_res = await _start(hass, TRANSPORT_TCP)
        err_res = await _submit(hass, err_res, {**TCP_INPUT, CONF_HOST: "192.0.2.12"})
    assert err_res["step_id"] == "unit"
    assert _suggested(err_res, CONF_FEATURES) == ["heater"]

    # Duplicate span deduplication in _async_read_optional.
    unit.fail_read(
        99, IllegalDataAddressError(message="missing"), register_type="holding"
    )
    fields = {
        "a": (integer(12, signed=False), "holding"),
        "b": (integer(12, signed=False), "holding"),
        "c": (integer(99, signed=False), "holding"),
    }
    unit.load_raw({"holding": {12: 200}})
    unit.read_events.clear()
    vals = await _async_read_optional(unit, fields)  # type: ignore[arg-type]
    assert vals == {"a": 200, "b": 200}
    assert (
        sum(1 for e in unit.read_events if e.address == 12) == 2
    )  # 1 batch + 1 single


@pytest.mark.asyncio
async def test_serial_setup_and_probe_errors(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Connect over Modbus RTU and surface connection and device-in-use errors."""
    result = await _start(hass, TRANSPORT_SERIAL)
    assert result["step_id"] == TRANSPORT_SERIAL

    unit.fail_requests(ModbusConnectionError("timeout"))
    err = await _submit(hass, result, SERIAL_INPUT)
    assert err["errors"] == {"base": "cannot_connect"}
    unit.fail_requests(None)

    def _in_use(*_args: Any) -> NoReturn:
        raise HomeAssistantError("busy")

    modbus_probes.on_probe = _in_use
    busy = await _submit(hass, err, SERIAL_INPUT)
    assert busy["errors"] == {"base": "device_in_use"}
    modbus_probes.on_probe = None

    ok = await _submit(hass, busy, SERIAL_INPUT)
    assert ok["step_id"] == "unit"
    assert modbus_probes.calls[-1] == (
        ModbusSerialParams(device="/dev/ttyUSB0", baudrate=19200, parity="N"),
        1,
    )
    created = await _submit(hass, ok, UNIT_INPUT)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"] == SERIAL_DATA


@pytest.mark.asyncio
async def test_options_flow(hass: HomeAssistant) -> None:
    """Reload only when installer visibility changes, not when toggling allow_writes."""
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    with patch.object(hass.config_entries, "async_reload") as reload_mock:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        assert flow["step_id"] == "init"
        done = await hass.config_entries.options.async_configure(
            flow["flow_id"], {CONF_INSTALLER: False, CONF_ALLOW_WRITES: True}
        )
        assert done["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        reload_mock.assert_not_awaited()

        flow2 = await hass.config_entries.options.async_init(entry.entry_id)
        done2 = await hass.config_entries.options.async_configure(
            flow2["flow_id"], {CONF_INSTALLER: True, CONF_ALLOW_WRITES: True}
        )
        assert done2["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        reload_mock.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_reconfigure_tcp(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Reconfigure TCP options without probing unchanged connections, and probe changes."""
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    # Changing features alone skips Modbus probing.
    result = await _reconfigure(hass, entry)
    assert result["step_id"] == "reconfigure"
    modbus_probes.calls.clear()
    updated = await _submit(
        hass,
        result,
        {
            **TCP_INPUT,
            CONF_CONTROLLER: "ewind",
            CONF_FEATURES: ["heater", "cooler"],
        },
    )
    assert updated["type"] is FlowResultType.ABORT
    assert updated["reason"] == "reconfigure_successful"
    assert not modbus_probes.calls
    assert entry.data[CONF_CONTROLLER] == "ewind"

    # Changing unit_id alone keeps endpoint params equal -> probes while LOADED.
    seen_tcp_state: list[ConfigEntryState] = []
    modbus_probes.on_probe = lambda *_args: seen_tcp_state.append(entry.state)
    result = await _reconfigure(hass, entry)
    ok_uid = await _submit(hass, result, {**TCP_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT})
    modbus_probes.on_probe = None
    assert ok_uid["reason"] == "reconfigure_successful"
    assert seen_tcp_state == [ConfigEntryState.LOADED]

    # Invalid host syntax on reconfigure shows form error.
    result = await _reconfigure(hass, entry)
    bad = await _submit(
        hass, result, {**TCP_INPUT, CONF_HOST: "http://bad", **UNIT_INPUT}
    )
    assert bad["errors"] == {"base": "cannot_connect"}

    # Changing host unloads first (freeing eAir's single TCP slot) and restores on failure.
    seen_tcp_state.clear()
    modbus_probes.on_probe = lambda *_args: seen_tcp_state.append(entry.state)
    unit.fail_requests(ModbusConnectionError("gone"))
    failed = await _submit(
        hass, bad, {**TCP_INPUT, CONF_HOST: "192.0.2.20", **UNIT_INPUT}
    )
    modbus_probes.on_probe = None
    assert failed["errors"] == {"base": "cannot_connect"}
    assert seen_tcp_state == [ConfigEntryState.NOT_LOADED]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    unit.fail_requests(None)

    # Successful host change updates entry.
    ok = await _submit(
        hass, failed, {**TCP_INPUT, CONF_HOST: "192.0.2.20", **UNIT_INPUT}
    )
    assert ok["type"] is FlowResultType.ABORT
    assert ok["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.0.2.20"


@pytest.mark.asyncio
async def test_reconfigure_serial_unload_restore_and_edges(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Release serial port before probing changed link settings and restore on failure."""
    entry = make_entry(SERIAL_DATA)
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # Changing only unit_id keeps serial params equal -> probes while still LOADED.
    seen_state: list[ConfigEntryState] = []
    modbus_probes.on_probe = lambda *_args: seen_state.append(entry.state)
    result = await _reconfigure(hass, entry)
    ok = await _submit(hass, result, {**SERIAL_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT})
    modbus_probes.on_probe = None
    assert ok["reason"] == "reconfigure_successful"
    assert seen_state == [ConfigEntryState.LOADED]

    # Changing baudrate unloads first; probe error restores the entry via reload.
    unit.fail_requests(ModbusConnectionError("wrong baud"))
    result = await _reconfigure(hass, entry)
    err = await _submit(
        hass,
        result,
        {**SERIAL_INPUT, CONF_BAUDRATE: 9600, CONF_UNIT_ID: 2, **UNIT_INPUT},
    )
    assert err["errors"] == {"base": "cannot_connect"}
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    unit.fail_requests(None)

    # Successful baudrate change saves new settings.
    ok2 = await _submit(
        hass,
        err,
        {**SERIAL_INPUT, CONF_BAUDRATE: 9600, CONF_UNIT_ID: 2, **UNIT_INPUT},
    )
    assert ok2["reason"] == "reconfigure_successful"
    assert entry.data[CONF_BAUDRATE] == 9600

    # Unload raising OperationNotAllowed aborts cleanly.
    result = await _reconfigure(hass, entry)
    with patch.object(
        hass.config_entries,
        "async_unload",
        side_effect=OperationNotAllowed("locked"),
    ):
        aborted = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_BAUDRATE: 115200, CONF_UNIT_ID: 2, **UNIT_INPUT},
        )
    assert aborted["type"] is FlowResultType.ABORT
    assert aborted["reason"] == "unload_failed"

    # Unload returning False aborts cleanly.
    result = await _reconfigure(hass, entry)
    with patch.object(hass.config_entries, "async_unload", return_value=False):
        aborted2 = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_BAUDRATE: 115200, CONF_UNIT_ID: 2, **UNIT_INPUT},
        )
    assert aborted2["type"] is FlowResultType.ABORT
    assert aborted2["reason"] == "unload_failed"

    # Entry in SETUP_RETRY restores via async_schedule_reload on probe error.
    entry._async_set_state(hass, ConfigEntryState.SETUP_RETRY, None)
    unit.fail_requests(ModbusConnectionError("still down"))
    result = await _reconfigure(hass, entry)
    with (
        patch.object(hass.config_entries, "async_unload", return_value=True),
        patch.object(hass.config_entries, "async_schedule_reload") as sched_mock,
    ):
        retry_err = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_BAUDRATE: 115200, CONF_UNIT_ID: 2, **UNIT_INPUT},
        )
        await hass.async_block_till_done()
    assert retry_err["errors"] == {"base": "cannot_connect"}
    sched_mock.assert_called_once_with(entry.entry_id)
    unit.fail_requests(None)

    # Entry in SETUP_IN_PROGRESS waits on entry.setup_lock before checking state.
    entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
    result = await _reconfigure(hass, entry)
    done_in_prog = await _submit(
        hass,
        result,
        {**SERIAL_INPUT, CONF_BAUDRATE: 115200, CONF_UNIT_ID: 2, **UNIT_INPUT},
    )
    assert done_in_prog["reason"] == "reconfigure_successful"
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)

    # Entry removed mid-probe aborts with entry_removed.
    async def _remove_entry(*_args: Any) -> None:
        await hass.config_entries.async_remove(entry.entry_id)

    modbus_probes.on_probe = _remove_entry
    result = await _reconfigure(hass, entry)
    removed = await _submit(
        hass,
        result,
        {**SERIAL_INPUT, CONF_BAUDRATE: 19200, CONF_UNIT_ID: 2, **UNIT_INPUT},
    )
    modbus_probes.on_probe = None
    assert removed["type"] is FlowResultType.ABORT
    assert removed["reason"] == "entry_removed"


@pytest.mark.asyncio
async def test_reconfigure_serial_cancel_and_restore_guards(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Schedule restore on CancelledError and guard against stopping/failed unload."""
    entry = make_entry(SERIAL_DATA)
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    probe_entered = asyncio.Event()
    gate = asyncio.Event()

    async def _hang(*_args: Any) -> None:
        probe_entered.set()
        await gate.wait()

    modbus_probes.on_probe = _hang
    result = await _reconfigure(hass, entry)
    task = asyncio.create_task(
        _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_BAUDRATE: 9600, **UNIT_INPUT},
        )
    )
    await probe_entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    modbus_probes.on_probe = None
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # Cancelling a reconfigure without unload (TCP unit_id change) propagates cleanly.
    tcp_entry = make_entry()
    await hass.config_entries.async_add(tcp_entry)
    await hass.async_block_till_done()
    probe_entered.clear()
    modbus_probes.on_probe = _hang
    tcp_res = await _reconfigure(hass, tcp_entry)
    tcp_task = asyncio.create_task(
        _submit(hass, tcp_res, {**TCP_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT})
    )
    await probe_entered.wait()
    tcp_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tcp_task
    modbus_probes.on_probe = None

    # _async_restore exits cleanly when unload raises OperationNotAllowed or returns False.
    flow = EnerventConfigFlow()
    flow.hass = hass

    async def _raise_not_allowed() -> bool:
        raise OperationNotAllowed("no")

    bad_unload = asyncio.create_task(_raise_not_allowed())
    await flow._async_restore(entry, bad_unload, schedule=False)

    ok_unload = asyncio.create_task(asyncio.sleep(0, result=False))
    await flow._async_restore(entry, ok_unload, schedule=False)
