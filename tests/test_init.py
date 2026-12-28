"""Test setup, polling, writes, alarms, diagnostics and unloading."""

import asyncio
from datetime import timedelta
from typing import Any, Literal
from unittest.mock import patch

from modbus_connection import (
    GatewayTargetError,
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusConnectionError,
    ModbusSerialParams,
    ModbusTcpParams,
    ModbusTimeoutError,
)
from modbus_connection.mock import MockModbusUnit, ReadEvent
import pytest

from custom_components.enervent_eair.connection import modbus_params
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
)
from custom_components.enervent_eair.coordinator import (
    MAX_SPAN,
    SLOW_POLL_INTERVAL,
    _update_failed,
)
from custom_components.enervent_eair.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_DEVICE, EVENT_STATE_REPORTED, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from tests.conftest import IDENTITY, TCP_DATA, SetUp, entity_id, make_entry

pytestmark = pytest.mark.asyncio


def _entry_state(entry: ConfigEntry) -> ConfigEntryState:
    return entry.state


def _covers(events: list[ReadEvent], register_type: str, address: int) -> bool:
    """Return whether any Modbus read event covered ``(register_type, address)``."""
    return any(
        e.register_type == register_type and e.address <= address < e.address + e.count
        for e in events
    )


async def test_setup_reads_enabled_registers_and_falls_back(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Poll enabled registers and coils efficiently, falling back on 0x02 gaps."""
    entry = await setup_entry()
    assert entry.state is ConfigEntryState.LOADED

    fresh = hass.states.get(entity_id(hass, "sensor", entry, "fresh_air_temperature"))
    assert fresh is not None
    assert float(fresh.state) == -2.0

    # Startup polls HREG_MODE (44) once and reads slow service_reminder_days (538).
    assert (
        sum(
            1
            for e in unit.read_events
            if e.register_type == "holding" and e.address <= 44 < e.address + e.count
        )
        == 1
    )
    assert _covers(unit.read_events, "holding", 538)

    # Regular live poll bridges gaps: hreg 3..49, hreg 135, hreg 581, coils 0..54 = 4 reads.
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert len(unit.read_events) == 4
    # Disabled blocks & buttons are never polled.
    assert not _covers(unit.read_events, "holding", 343)
    assert not _covers(unit.read_events, "holding", 582)
    assert not _covers(unit.read_events, "holding", 385)

    # A missing subscribed register in an unbridged block fails without retrying.
    unit.fail_read(
        135, IllegalDataAddressError(message="missing"), register_type="holding"
    )
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert type(entry.runtime_data.last_exception) is UpdateFailed
    assert len(unit.read_events) <= 4
    unit.fail_read(135, None, register_type="holding")
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success

    # A missing subscribed register inside a bridged block retries once, propagates the
    # narrowed retry error (not the bridged span), and keeps gap bridging enabled.
    unit.fail_read(
        8, IllegalDataAddressError(message="missing"), register_type="holding"
    )
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert "address 6" in str(entry.runtime_data.last_exception) or "address 8" in str(
        entry.runtime_data.last_exception
    )
    assert "address 3 (count 47)" not in str(entry.runtime_data.last_exception)
    unit.fail_read(8, None, register_type="holding")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert _covers(unit.read_events, "holding", 20)

    # A gap register failing with 0x01 (IllegalFunctionError, as MD returns outside its
    # map) permanently drops gap bridging to max_gap=1.
    unit.fail_read(20, IllegalFunctionError(message="gap"), register_type="holding")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert not _covers(unit.read_events, "holding", 20)
    unit.fail_read(20, None, register_type="holding")

    # Older firmware rejecting optional slow register hreg 710 with 0x01 (IllegalFunction)
    # drops it cleanly and falls back to hreg 538.
    unit.fail_read(710, IllegalFunctionError(message="no 710"), register_type="holding")
    entry.runtime_data.invalidate_slow()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert (
        hass.states.get(entity_id(hass, "sensor", entry, "service_reminder_days")).state  # type: ignore[union-attr]
        == "120"
    )
    # Unsupported optional register is not re-polled on later slow refreshes.
    unit.read_events.clear()
    entry.runtime_data.invalidate_slow()
    await entry.runtime_data.async_refresh()
    assert not _covers(unit.read_events, "holding", 710)
    unit.fail_read(710, None, register_type="holding")

    # Disabling composite entities stops polling their exclusive registers on reload.
    registry = er.async_get(hass)
    for platform in ("climate", "fan"):
        registry.async_update_entity(
            entity_id(hass, platform, entry, platform),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    unit.read_events.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not _covers(unit.read_events, "holding", 135)

    # With pref_disable_new_entities=True, startup polls only probe hreg 44.
    disabled_entry = make_entry(
        {**TCP_DATA, CONF_UNIT_ID: 2}, pref_disable_new_entities=True
    )
    unit.read_events.clear()
    await hass.config_entries.async_add(disabled_entry)
    await hass.async_block_till_done()
    assert _covers(unit.read_events, "holding", 44)
    assert not _covers(unit.read_events, "holding", 6)
    # A poll whose only changed key has zero listeners exits cleanly.
    unit.load_raw({"holding": {44: 16}})
    await disabled_entry.runtime_data.async_refresh()
    unit.load_raw({"holding": {44: 0}})


async def test_modbus_describes_the_unit(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Populate DeviceInfo and diagnostics from MD board identity registers."""
    unit.load_raw(IDENTITY)
    entry = await setup_entry()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    assert device.manufacturer == "Enervent"
    assert device.model == "eAir"
    assert device.model_id == "Family 12"
    assert device.sw_version == "1.30 (bootloader 4)"
    assert device.hw_version == "Rev.C"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["unit_version"]["MD SW version"] == "1.30"


async def test_controller_features_and_installer_entities(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Filter entities by controller, features and installer option, pruning removed ones."""
    entry = await setup_entry()
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_"

    assert registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{prefix}after_heater_active"
    )
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}cloud_status")
    assert not registry.async_get_entity_id(
        "switch", DOMAIN, f"{prefix}extra_heater_enabled"
    )
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}return_water_temperature"
    )

    # Enable installer + water_heater: installer and water_heater entities appear.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_FEATURES: ["heater", "water_heater"]},
        options={CONF_INSTALLER: True},
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id(
        "switch", DOMAIN, f"{prefix}extra_heater_enabled"
    )
    assert registry.async_get_entity_id("select", DOMAIN, f"{prefix}extra_heater_type")
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}modbus_interface")
    assert registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}return_water_temperature"
    )

    # Switch to eWind and disable installer: eAir-only and installer entities removed.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_CONTROLLER: "ewind", CONF_FEATURES: ["heater"]},
        options={},
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}cloud_status")
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}modbus_interface"
    )
    assert not registry.async_get_entity_id(
        "switch", DOMAIN, f"{prefix}extra_heater_enabled"
    )
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}return_water_temperature"
    )


async def test_alarms_and_slow_poll_refresh(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Scan alarm log only while Class A or Class B alarm coil is active."""
    entry = await setup_entry(features=["heater", "alarm_history"])
    alarms_eid = entity_id(hass, "sensor", entry, "alarms")
    assert hass.states.get(alarms_eid).state == "none"  # type: ignore[union-attr]

    # Raise Class B alarm with slot 1 acked (supply_filter_dirty) & slot 2 active (service_reminder).
    unit.load_raw(
        {
            "coil": {42: True},
            "holding": {
                581: 2,
                385: 16,
                386: 1,  # acknowledged
                387: 26,
                388: 12,
                389: 28,
                390: 10,
                391: 15,
                392: 14,
                393: 2,  # active (unacknowledged)
                394: 26,
                395: 12,
                396: 28,
                397: 11,
                398: 30,
                399: 14,
                400: 2,  # duplicate code deduplicated
                406: 999,
                407: 2,  # unknown alarm code ignored
                413: 16,
                414: 2,  # older unacked slot promotes code 16 ahead of acked slot 1
            },
        }
    )
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(alarms_eid)
    assert alarms is not None
    # Unacknowledged alarms sorted before acknowledged, even if an older slot is unacked.
    assert alarms.state == "service_reminder"
    assert alarms.attributes["active_alarms"] == [
        "service_reminder",
        "supply_filter_dirty",
    ]
    assert alarms.attributes["alarm_class_b"] is True
    assert alarms.attributes["alarm_class_a"] is False
    assert alarms.attributes["log_count"] == 2

    # With slot 1 acked (16) and slot 2 acked (14) while slot 5 is unacked (16),
    # unacked 16 takes priority over acked 14.
    unit.load_raw({"holding": {393: 1, 400: 1}})
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(alarms_eid)
    assert alarms is not None
    assert alarms.state == "supply_filter_dirty"
    assert alarms.attributes["active_alarms"] == [
        "supply_filter_dirty",
        "service_reminder",
    ]
    log5 = hass.states.get(entity_id(hass, "sensor", entry, "alarm_log_5"))
    assert log5 is not None
    assert log5.attributes["status"] == "active"

    # Panel-side ack of slot 5 (state 2 -> 1) does not change active_alarms order
    # or ALARM_CLASS_B, yet still refreshes alarm_log_5 immediately via raw digest.
    unit.load_raw({"holding": {414: 1}})
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(alarms_eid)
    assert alarms is not None
    assert alarms.attributes["active_alarms"] == [
        "supply_filter_dirty",
        "service_reminder",
    ]
    log5 = hass.states.get(entity_id(hass, "sensor", entry, "alarm_log_5"))
    assert log5 is not None
    assert log5.attributes["status"] == "acknowledged"

    # Alarm coil active with no active log slots reports "other".
    unit.load_raw({"holding": {386: 0, 393: 0, 400: 0, 407: 0, 414: 0}})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(alarms_eid).state == "other"  # type: ignore[union-attr]

    # Slow poll cadence triggers again after SLOW_POLL_INTERVAL.
    unit.load_raw({"coil": {42: False}, "holding": {538: 90}})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(alarms_eid).state == "none"  # type: ignore[union-attr]
    entry.runtime_data._slow_polled -= SLOW_POLL_INTERVAL + 1
    await entry.runtime_data.async_refresh()
    service = hass.states.get(entity_id(hass, "sensor", entry, "service_reminder_days"))
    assert service is not None
    assert float(service.state) == 90.0


async def test_writes_permissions_optimistic_and_errors(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Enforce allow_writes on persistent settings while allowing volatile actions."""
    entry = await setup_entry(enable=("switch.overtime",))
    coordinator = entry.runtime_data

    # Persistent setting refused while allow_writes is off.
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_write("eco_mode", True)
    assert err.value.translation_key == "writes_disabled"
    assert unit.coil[40] is False

    # Mixed volatile + persistent multi-write rejects upfront without sending volatile write.
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_many([("overtime", True), ("eco_mode", True)])
    assert unit.coil.get(37, False) is False

    # Volatile switch works while allow_writes is off.
    await coordinator.async_write("overtime", True)
    assert unit.coil[37] is True
    assert coordinator.data["overtime"] is True

    # Enable allow_writes -> persistent coil and holding writes succeed.
    hass.config_entries.async_update_entry(entry, options={CONF_ALLOW_WRITES: True})
    await coordinator.async_write("eco_mode", True)
    assert unit.coil[40] is True
    assert coordinator.data["eco_mode"] is True

    # Writing service_reminder_interval invalidates slow poll cache and updates sensor.
    coordinator._slow_polled = 12345.0
    await coordinator.async_write("service_reminder_interval", 180)
    assert unit.holding[538] == 180
    assert coordinator._slow_polled is None
    assert coordinator.data["service_reminder_days"] == 180

    # No-op optimistic write skips notifying listeners.
    hits: list[str] = []
    unsub = coordinator.async_add_listener(lambda: hits.append("hit"))
    await coordinator.async_write("eco_mode", True)
    unsub()
    assert not hits

    # Scaled holding write quantizes to register resolution.
    await coordinator.async_write("temperature_setpoint", 20.14)
    assert coordinator.data["temperature_setpoint"] == 20.1

    # Optimistic coil write mirrors into HREG_MODE bit and reverts on overlapping poll.
    write_started = asyncio.Event()
    finish_write = asyncio.Event()
    orig_write_coil = unit.write_coil

    async def slow_write_coil(address: int, value: bool) -> None:
        write_started.set()
        await finish_write.wait()
        await orig_write_coil(address, value)

    seen_boost: list[bool] = []
    unsub = coordinator.async_add_listener(
        lambda: seen_boost.append(bool(coordinator.data.get("manual_boost_active")))
    )
    with patch.object(unit, "write_coil", side_effect=slow_write_coil):
        write_task = asyncio.create_task(coordinator.async_write("manual_boost", True))
        await write_started.wait()
        poll_task = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        finish_write.set()
        await asyncio.gather(write_task, poll_task)
    unsub()
    assert seen_boost == [True, False]

    # Partial multi-write failure schedules refresh without publishing partial updates.
    unit.fail_write(135, ModbusConnectionError("gone"), register_type="holding")
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as write_err,
    ):
        await coordinator.async_write_many(
            [("eco_mode", False), ("temperature_setpoint", 22.0)]
        )
    assert write_err.value.translation_key == "write_failed"
    assert coordinator.data["eco_mode"] is True
    refresh.assert_awaited_once()
    unit.fail_write(135, None, register_type="holding")

    # Coil write failure wraps cleanly and skips refresh when nothing was written.
    unit.fail_write(40, ModbusConnectionError("gone"), register_type="coil")
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as coil_err,
    ):
        await coordinator.async_write("eco_mode", False)
    assert coil_err.value.translation_key == "write_failed"
    refresh.assert_not_awaited()
    unit.fail_write(40, None, register_type="coil")

    # Writing while unavailable does not mutate stale data or notify listeners.
    unit.fail_requests(ModbusConnectionError("gone"))
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    unit.fail_requests(None)
    with patch.object(coordinator, "async_update_listeners") as notify:
        await coordinator.async_write("eco_mode", False)
    assert not coordinator.last_update_success
    assert coordinator.data["eco_mode"] is True
    notify.assert_not_called()


async def test_batch_read_and_lost_unit(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Wrap batch read errors, skip unchanged notifications and mark unavailable."""
    entry = await setup_entry()
    fresh = entity_id(hass, "sensor", entry, "fresh_air_temperature")
    ack_btn = entity_id(hass, "button", entry, "acknowledge_alarms")

    # Only extract_air_humidity changed: unrelated sensor & button skip state writes.
    reported: list[str] = []

    def _on_report(event: Event[Any]) -> None:
        reported.append(event.data["entity_id"])

    unsub = hass.bus.async_listen(
        EVENT_STATE_REPORTED, _on_report, event_filter=callback(lambda _: True)
    )
    unit.load_raw({"holding": {13: 48}})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert fresh not in reported
    assert ack_btn not in reported
    unsub()

    # Failing listener logs without stopping other listeners.
    def _boom() -> None:
        raise RuntimeError("boom")

    unsub_boom = entry.runtime_data.async_add_listener(_boom)
    unit.load_raw({"holding": {6: 100}})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    unsub_boom()
    assert float(hass.states.get(fresh).state) == 10.0  # type: ignore[union-attr]

    # Batch read error wraps cleanly.
    unit.fail_requests(ModbusConnectionError("gone"))
    with pytest.raises(HomeAssistantError) as err:
        async with entry.runtime_data.async_write_batch() as batch:
            await batch.read(["mode"])
    assert err.value.translation_key == "update_failed"

    # Lost unit makes entities unavailable, then recovers.
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    for eid in (fresh, ack_btn):
        assert hass.states.get(eid).state == STATE_UNAVAILABLE  # type: ignore[union-attr]

    unit.fail_requests(None)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get(fresh).state) == 10.0  # type: ignore[union-attr]


async def test_setup_retry_error_unload_and_serial(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Retry setup when unreachable, fail when device in use, unload & map serial."""
    unit.fail_requests(ModbusConnectionError("gone"))
    retry_entry = make_entry({**TCP_DATA, CONF_UNIT_ID: 5})
    await hass.config_entries.async_add(retry_entry)
    assert retry_entry.state is ConfigEntryState.SETUP_RETRY
    unit.fail_requests(None)

    in_use_entry = make_entry({**TCP_DATA, CONF_UNIT_ID: 6})
    with patch(
        "custom_components.enervent_eair.connection.async_get_unit",
        side_effect=HomeAssistantError("in use"),
    ):
        await hass.config_entries.async_add(in_use_entry)
    assert in_use_entry.state is ConfigEntryState.SETUP_ERROR

    assert modbus_params(TCP_DATA) == ModbusTcpParams(host="192.0.2.10", port=502)
    parities: tuple[tuple[str, Literal["N", "E"]], ...] = (
        ("none", "N"),
        ("even", "E"),
    )
    for parity, code in parities:
        serial = {
            CONF_TRANSPORT: TRANSPORT_SERIAL,
            CONF_DEVICE: "/dev/ttyUSB0",
            CONF_BAUDRATE: 19200,
            CONF_PARITY: parity,
            CONF_UNIT_ID: 3,
            CONF_CONTROLLER: "ewind",
            CONF_FEATURES: ["heater"],
        }
        assert modbus_params(serial) == ModbusSerialParams(
            device="/dev/ttyUSB0", baudrate=19200, parity=code
        )
    serial_entry = make_entry(serial)
    with patch(
        "custom_components.enervent_eair.connection.async_get_unit",
        return_value=unit,
    ) as get_unit:
        await hass.config_entries.async_add(serial_entry)
        await hass.async_block_till_done()
    assert _entry_state(serial_entry) is ConfigEntryState.LOADED
    get_unit.assert_called_once_with(
        hass,
        serial_entry,
        ModbusSerialParams(device="/dev/ttyUSB0", baudrate=19200, parity="E"),
        3,
    )
    diag = await async_get_config_entry_diagnostics(hass, serial_entry)
    assert diag["data"][CONF_DEVICE] == "**REDACTED**"
    assert await hass.config_entries.async_unload(serial_entry.entry_id)
    assert _entry_state(serial_entry) is ConfigEntryState.NOT_LOADED

    # eAir MD Modbus TCP times out above 123 registers; MAX_SPAN must stay <= 123.
    assert MAX_SPAN <= 123

    # Diagnostics redacts unit serial number, cloud_pin and network IP registers.
    unit.load_raw(
        {
            "holding": {
                654: 0xC0A8,
                655: 0x0BC4,
                669: 0x3368,
                670: 0x6264,
                671: 0x6E00,
                672: 0x0000,
                706: 2012,
                707: 0,
                708: 19426,
            }
        }
    )
    redacted_entry = await setup_entry(enable=("sensor.cloud_pin", "sensor.ip_address"))
    redacted_diag = await async_get_config_entry_diagnostics(hass, redacted_entry)
    assert redacted_diag["unit_version"]["Serial number"] == "**REDACTED**"
    assert redacted_diag["registers"]["cloud_pin"] == "**REDACTED**"
    assert redacted_diag["registers"]["cloud_pin.1"] == "**REDACTED**"
    assert redacted_diag["registers"]["ip_address"] == "**REDACTED**"
    assert redacted_diag["registers"]["ip_address.low"] == "**REDACTED**"
    await hass.config_entries.async_unload(redacted_entry.entry_id)

    # Polling follows enabled/removed entities dynamically.
    entry = await setup_entry()
    registry = er.async_get(hass)
    uptime_eid = entity_id(hass, "sensor", entry, "uptime")
    registry.async_update_entity(uptime_eid, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert _covers(unit.read_events, "holding", 343)
    assert entry.runtime_data.update_interval == timedelta(seconds=10)

    registry.async_remove(uptime_eid)
    await hass.async_block_till_done()
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert not _covers(unit.read_events, "holding", 343)


async def test_unreachable_vs_protocol_update_errors() -> None:
    """Use UpdateFailedUnreachable for transport outages and UpdateFailed for protocol errors."""
    for err in (
        ModbusConnectionError("gone"),
        ModbusTimeoutError("timeout"),
        GatewayTargetError(message="disconnected"),
    ):
        assert isinstance(_update_failed(err), UpdateFailedUnreachable)
    assert type(_update_failed(IllegalDataAddressError(message="bad"))) is UpdateFailed
