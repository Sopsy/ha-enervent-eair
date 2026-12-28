"""Test all Enervent entity platforms against a mock Modbus unit."""

import asyncio
from datetime import UTC, datetime, time as dt_time
from typing import Any
from unittest.mock import patch

from modbus_connection import IllegalFunctionError, ModbusConnectionError
from modbus_connection.mock import MockModbusUnit, WriteEvent
import pytest

from custom_components.enervent_eair.catalog import Register
from custom_components.enervent_eair.const import CONF_ALLOW_WRITES, CONF_INSTALLER
from custom_components.enervent_eair.fan import EnerventFan
from custom_components.enervent_eair.select import EnerventSelect
from custom_components.enervent_eair.sensor import (
    _decode_ascii,
    _decode_ipv4,
    _efficiency,
    _scale_precision,
    _service_remaining,
)
from custom_components.enervent_eair.time import EnerventTime
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from tests.conftest import SetUp, entity_id

pytestmark = pytest.mark.asyncio

WRITABLE = {CONF_ALLOW_WRITES: True}
INSTALLER = {CONF_ALLOW_WRITES: True, CONF_INSTALLER: True}
# 2026-12-21 01:41:32 on the unit's RTC (hreg 37..42: sec, min, hour, day, month, year-2000).
UNIT_RTC: dict[int | str, int | bool] = {
    37: 32,
    38: 41,
    39: 1,
    40: 21,
    41: 12,
    42: 26,
}


def _local(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(
        year, month, day, hour, minute, second, tzinfo=dt_util.get_default_time_zone()
    )


def _utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return _local(year, month, day, hour, minute, second).astimezone(UTC)


async def _call(
    hass: HomeAssistant, domain: str, service: str, target: str, **data: Any
) -> None:
    await hass.services.async_call(
        domain, service, {"entity_id": target, **data}, blocking=True
    )


def _state(hass: HomeAssistant, platform: str, entry: ConfigEntry, key: str) -> Any:
    state = hass.states.get(entity_id(hass, platform, entry, key))
    assert state is not None
    return state


async def test_sensors_and_binary_sensors(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Present temperatures, humidity, fans, efficiency, step, bitfields and board I/O."""
    unit.load_raw(
        {
            "holding": {
                12: 345,  # return water 34.5 °C
                23: 65486,  # AI1 negative scaled result -50
                33: 65486,  # abs humidity output -50 %
                36: 84,  # absolute humidity 8.4 g/kg
                44: (1 << 14) | (1 << 15),  # summer night cooling + defrosting
                45: 4 | (1 << 14),  # heating + preheating active
                46: 221,  # room temp 22.1 °C
                47: 175,  # cascade setpoint 17.5 °C
                343: 1440,  # uptime 1440 min = 1 d
                774: 0xFFFF,  # absent circulation fan sentinel
                785: 0xFFFF,  # absent AO6 sentinel
                788: 0xFFFF,  # absent DI9 pulse counter sentinel
                789: 0x0005,  # DI1 + DI3
                798: 0x0002,  # DO2
            }
        }
    )
    entry = await setup_entry(
        features=[
            "heater",
            "water_heater",
            "preheater",
            "dehumidification",
            "room_sensor",
            "external_sensors",
            "circulation_fan",
            "board_io",
        ],
        enable=(
            "sensor.analog_input_1_value",
            "sensor.cascade_setpoint",
            "sensor.supply_air_absolute_humidity",
            "sensor.absolute_humidity_control_output",
            "sensor.analog_output_6_voltage",
            "sensor.di9_pulse_count",
            "binary_sensor.defrosting_active",
            "binary_sensor.preheating_active",
            "binary_sensor.digital_input_1",
            "binary_sensor.digital_input_2",
            "binary_sensor.digital_output_2",
        ),
    )
    # Enable uptime after registration so HA applies suggested_unit="d".
    er.async_get(hass).async_update_entity(
        entity_id(hass, "sensor", entry, "uptime"), disabled_by=None
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _state(hass, "sensor", entry, "fresh_air_temperature").state == "-2.0"
    assert _state(hass, "sensor", entry, "supply_air_temperature").state == "18.5"
    assert _state(hass, "sensor", entry, "extract_air_humidity").state == "42"
    assert _state(hass, "sensor", entry, "supply_fan_speed").state == "55"
    assert _state(hass, "sensor", entry, "extract_fan_speed").state == "52"
    assert (
        _state(hass, "sensor", entry, "heat_recovery_efficiency_supply").state == "78.7"
    )
    assert (
        _state(hass, "sensor", entry, "heat_recovery_efficiency_extract").state
        == "74.5"
    )
    assert _state(hass, "sensor", entry, "temperature_control_step").state == "heating"
    assert _state(hass, "sensor", entry, "return_water_temperature").state == "34.5"
    assert _state(hass, "sensor", entry, "analog_input_1_value").state == "-50"
    assert _state(hass, "sensor", entry, "room_temperature").state == "22.1"
    assert _state(hass, "sensor", entry, "cascade_setpoint").state == "17.5"
    # Absent 0xFFFF board I/O outputs decode to unknown rather than 6553.5 V / 65535.
    assert _state(hass, "sensor", entry, "circulation_fan_speed").state == STATE_UNKNOWN
    assert (
        _state(hass, "sensor", entry, "analog_output_6_voltage").state == STATE_UNKNOWN
    )
    assert _state(hass, "sensor", entry, "di9_pulse_count").state == STATE_UNKNOWN
    abs_hum = _state(hass, "sensor", entry, "supply_air_absolute_humidity")
    assert abs_hum.state == "8.4"
    assert abs_hum.attributes["unit_of_measurement"] == "g/kg"
    assert (
        _state(hass, "sensor", entry, "absolute_humidity_control_output").state == "-50"
    )
    uptime = _state(hass, "sensor", entry, "uptime")
    assert uptime.attributes["unit_of_measurement"] == "d"
    assert float(uptime.state) == pytest.approx(1.0)

    assert (
        _state(hass, "binary_sensor", entry, "heat_recovery_active").state == STATE_ON
    )
    assert (
        _state(hass, "binary_sensor", entry, "after_heater_active").state == STATE_OFF
    )
    assert _state(hass, "binary_sensor", entry, "defrosting_active").state == STATE_ON
    assert _state(hass, "binary_sensor", entry, "preheating_active").state == STATE_ON
    assert _state(hass, "binary_sensor", entry, "digital_input_1").state == STATE_ON
    assert _state(hass, "binary_sensor", entry, "digital_input_2").state == STATE_OFF
    assert _state(hass, "binary_sensor", entry, "digital_output_2").state == STATE_ON
    assert _scale_precision(0.1) == 1
    assert _scale_precision(0.01) == 2

    # Efficiency falls back to the unit register when outside ±2% tolerance,
    # near-zero indoor/outdoor delta, missing temperatures, or out of 0..100%.
    assert _efficiency(None, 2.7, 21.0, 18.0, 2.7) is None
    assert _efficiency(83, None, 21.0, 18.0, 2.7) == 83
    assert _efficiency(83, 20.5, 21.0, 20.9, 20.5) == 83
    assert _efficiency(96, 3.2, 21.3, 19.3, 3.2) == 96
    assert _efficiency(0, 2.7, 21.0, 2.5, 2.7) == 0
    assert _efficiency(83, 2.7, 21.0, 18.0, 2.7) == 83.6
    assert _efficiency(59, 2.7, 21.0, 21.0, 10.1) == 59.6

    # Live sensor falls back when unit register disagrees (e.g., HP TE31 or preheater TE02).
    unit.load_raw({"holding": {29: 96, 30: 13}})
    await entry.runtime_data.async_refresh()
    assert (
        _state(hass, "sensor", entry, "heat_recovery_efficiency_supply").state == "96"
    )
    assert (
        _state(hass, "sensor", entry, "heat_recovery_efficiency_extract").state == "13"
    )


async def test_clock_offset_and_set_clock(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Measure RTC clock offset across DST transitions and set RTC atomically via FC16."""
    await hass.config.async_set_time_zone("Europe/Helsinki")
    unit.load_raw({"holding": UNIT_RTC})
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 1, 40)):
        entry = await setup_entry(enable=("sensor.clock_offset", "button.set_clock"))

    offset = _state(hass, "sensor", entry, "clock_offset")
    assert offset.state == "2"
    assert offset.attributes["unit_of_measurement"] == "min"

    # Spring-forward: polled at 04:00:05+03:00 while unit clock is 70 s slow (02:58:55).
    tz = dt_util.get_default_time_zone()
    unit.load_raw({"holding": {37: 55, 38: 58, 39: 2, 40: 29, 41: 3, 42: 26}})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 3, 29, 4, 0, 5, tzinfo=tz)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-1"

    # Unit missed spring-forward (non-existent gap 03:30:00 while HA is 04:30:00+03:00).
    unit.load_raw({"holding": {37: 0, 38: 30, 39: 3, 40: 29, 41: 3, 42: 26}})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 3, 29, 4, 30, 0, tzinfo=tz)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-60"

    # Autumn fall-back: exact clock during fold=1 and fold=1 closer than fold=0.
    unit.load_raw({"holding": {37: 0, 38: 30, 39: 3, 40: 25, 41: 10, 42: 26}})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 10, 25, 3, 30, 0, tzinfo=tz, fold=1)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "0"
    unit.load_raw({"holding": {37: 5, 38: 1, 39: 3, 40: 25, 41: 10, 42: 26}})
    with patch.object(
        dt_util,
        "now",
        return_value=datetime(2026, 10, 25, 3, 59, 55, tzinfo=tz, fold=0),
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "1"

    # Year 0 (RTC reset to 2000-01-01) decodes as year 2000 rather than unknown.
    unit.load_raw({"holding": {37: 0, 38: 0, 39: 0, 40: 1, 41: 1, 42: 0}})
    with patch.object(
        dt_util, "now", return_value=datetime(2000, 1, 1, 0, 5, 0, tzinfo=tz)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-5"

    # Invalid month or missing component reports unknown.
    unit.load_raw({"holding": {41: 0}})
    await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == STATE_UNKNOWN
    entry.runtime_data.async_set_updated_data(
        {k: v for k, v in entry.runtime_data.data.items() if k != "clock_offset.year"}
    )
    assert _state(hass, "sensor", entry, "clock_offset").state == STATE_UNKNOWN

    # Set clock reads hreg 37 and writes hreg 582..586 via FC16 without allow_writes.
    button = entity_id(hass, "button", entry, "set_clock")
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    unit.load_raw({"holding": {37: 5}})
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 20)):
        await _call(hass, "button", "press", button)
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 582, [15, 2, 21, 12, 26])
    ]

    # Rounds against the unit's untouched seconds counter (not HA seconds alone).
    writes.clear()
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 59, 45)):
        await _call(hass, "button", "press", button)
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 582, [0, 3, 21, 12, 26])
    ]

    # HA :35 with unit seconds at :49 (+14 s phase) keeps minute 11 (+14 s), not 12 (+74 s).
    writes.clear()
    unit.load_raw({"holding": {37: 49}})
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 12, 11, 35)):
        await _call(hass, "button", "press", button)
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 582, [11, 12, 21, 12, 26])
    ]

    # Unit seconds at :59 pauses past rollover and re-reads hreg 37 before writing.
    writes.clear()
    unit.load_raw({"holding": {37: 59}})
    sleeps: list[float] = []

    async def _roll_over(delay: float) -> None:
        sleeps.append(delay)
        unit.load_raw({"holding": {37: 0}})

    with (
        patch.object(asyncio, "sleep", side_effect=_roll_over),
        patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 12, 11, 45)),
    ):
        await _call(hass, "button", "press", button)
    assert sleeps == [1.5]
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 582, [12, 12, 21, 12, 26])
    ]

    # Read error on hreg 37 and FC16 write error wrap cleanly as HomeAssistantError.
    unit.fail_read(37, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as read_err:
        await _call(hass, "button", "press", button)
    assert read_err.value.translation_key == "update_failed"
    unit.fail_read(37, None, register_type="holding")

    unit.fail_write(582, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "button", "press", button)
    assert err.value.translation_key == "write_failed"
    unit.fail_write(582, None, register_type="holding")


async def test_alarm_log_and_acknowledge_button(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Decode alarm log entries and acknowledge only active (state==2) entries."""
    unit.load_raw(
        {
            "coil": {41: True},
            "holding": {
                581: 3,
                # Slot 1: active TE05 cold alarm (2-digit year 26 -> 2026)
                385: 1,
                386: 0x0102,
                387: 26,
                388: 12,
                389: 28,
                390: 9,
                391: 5,
                # Slot 2: already acknowledged service reminder (4-digit year 2026)
                392: 14,
                393: 1,
                394: 2026,
                395: 11,
                396: 1,
                397: 14,
                398: 0,
                # Slot 3: active with unset RTC (year 0, month 0 -> occurred is None, status kept)
                399: 10,
                400: 2,
                401: 0,
                402: 0,
                403: 0,
                404: 0,
                405: 0,
            },
        }
    )
    entry = await setup_entry(features=["heater", "alarm_history"])

    log1 = _state(hass, "sensor", entry, "alarm_log_1")
    assert log1.state == "hrc_supply_air_cold"
    assert log1.attributes["status"] == "active"
    assert log1.attributes["occurred"].startswith("2026-12-28T09:05:00")

    log2 = _state(hass, "sensor", entry, "alarm_log_2")
    assert log2.state == "service_reminder"
    assert log2.attributes["status"] == "acknowledged"
    assert log2.attributes["occurred"].startswith("2026-11-01T14:00:00")

    log3 = _state(hass, "sensor", entry, "alarm_log_3")
    assert log3.state == "heat_recovery_wheel"
    assert log3.attributes["status"] == "active"
    assert log3.attributes["occurred"] is None

    # Empty slot 4 reports unknown with no attributes.
    log4 = _state(hass, "sensor", entry, "alarm_log_4")
    assert log4.state == STATE_UNKNOWN
    assert "status" not in log4.attributes

    # Acknowledge alarms button writes 1 ONLY to state==2 slots (386 and 400).
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    ack = entity_id(hass, "button", entry, "acknowledge_alarms")
    await _call(hass, "button", "press", ack)
    assert [(e.address, e.values) for e in writes] == [(386, [1]), (400, [1])]

    # Read or write failure during acknowledge wraps cleanly.
    unit.fail_read(385, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as read_err:
        await _call(hass, "button", "press", ack)
    assert read_err.value.translation_key == "update_failed"
    unit.fail_read(385, None, register_type="holding")

    unit.load_raw({"holding": {386: 2}})
    unit.fail_write(386, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as write_err:
        await _call(hass, "button", "press", ack)
    assert write_err.value.translation_key == "write_failed"
    unit.fail_write(386, None, register_type="holding")


async def test_clear_alarm_log_button(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Clear non-zero alarm log entries and hreg 581 only when allow_writes is enabled."""
    unit.load_raw(
        {
            "holding": {
                581: 2,
                385: 21,
                386: 0,
                387: 26,
                388: 12,
                389: 29,
                390: 20,
                391: 32,
                392: 20,
                393: 0,
                394: 26,
                395: 12,
                396: 29,
                397: 20,
                398: 32,
            }
        }
    )
    entry = await setup_entry(
        features=["heater", "alarm_history"],
        enable=("button.clear_alarm_log",),
    )
    clear_btn = entity_id(hass, "button", entry, "clear_alarm_log")

    # Refused while allow_writes is off, making zero writes.
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    with pytest.raises(ServiceValidationError) as disabled_err:
        await _call(hass, "button", "press", clear_btn)
    assert disabled_err.value.translation_key == "writes_disabled"
    assert not writes

    # With allow_writes enabled, zeros only non-zero log words and resets hreg 581.
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    await _call(hass, "button", "press", clear_btn)
    assert all(e.values == [0] for e in writes)
    written_addrs = [e.address for e in writes]
    assert 385 in written_addrs
    assert 386 not in written_addrs  # already zero
    assert 392 in written_addrs
    assert written_addrs[-1] == 581
    assert unit.holding[581] == 0
    assert all(unit.holding.get(a, 0) == 0 for a in range(385, 525))

    # Pressing again when already empty is a zero-write no-op.
    writes.clear()
    await _call(hass, "button", "press", clear_btn)
    assert writes == []

    # Modbus read error during clear wraps cleanly as HomeAssistantError.
    unit.fail_read(385, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as read_err:
        await _call(hass, "button", "press", clear_btn)
    assert read_err.value.translation_key == "update_failed"
    unit.fail_read(385, None, register_type="holding")


async def test_climate_modes_actions_and_presets(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Control setpoint, HVAC modes, HVAC actions and presets on the climate entity."""
    unit.load_raw({"coil": {54: True, 52: True}})
    entry = await setup_entry(features=["heater", "cooler"], options=WRITABLE)
    clim = entity_id(hass, "climate", entry, "climate")

    state = hass.states.get(clim)
    assert state is not None
    assert state.state == HVACMode.HEAT_COOL
    assert state.attributes["hvac_modes"] == [
        HVACMode.HEAT_COOL,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.FAN_ONLY,
        HVACMode.OFF,
    ]
    assert state.attributes["current_temperature"] == 18.5
    assert state.attributes["current_humidity"] == 42
    assert state.attributes["temperature"] == 19.0
    assert state.attributes["target_temp_step"] == 0.5
    assert state.attributes["preset_mode"] == "home"
    assert state.attributes["hvac_action"] == HVACAction.FAN

    # Fahrenheit system switches target_temp_step to 1.0 on next state update.
    hass.config.units = US_CUSTOMARY_SYSTEM
    unit.load_raw({"holding": {8: 190}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(clim)
    assert state is not None
    assert state.attributes["target_temp_step"] == 1.0

    # Set temperature + HVAC mode atomically.
    await _call(
        hass,
        "climate",
        "set_temperature",
        clim,
        temperature=68,
        hvac_mode=HVACMode.HEAT,
    )
    assert unit.coil[54] is True
    assert unit.coil[52] is False
    assert unit.holding[135] == 200  # 68 °F = 20.0 °C

    # Switch to COOL, FAN_ONLY, OFF and back ON.
    await _call(hass, "climate", "set_hvac_mode", clim, hvac_mode=HVACMode.COOL)
    assert (unit.coil[54], unit.coil[52]) == (False, True)
    await _call(hass, "climate", "set_hvac_mode", clim, hvac_mode=HVACMode.FAN_ONLY)
    assert (unit.coil[54], unit.coil[52]) == (False, False)
    await _call(hass, "climate", "turn_off", clim)
    assert unit.coil[0] is True
    assert hass.states.get(clim).state == HVACMode.OFF  # type: ignore[union-attr]
    assert hass.states.get(clim).attributes["hvac_action"] == HVACAction.OFF  # type: ignore[union-attr]
    # Calling turn_off while already stopped is a no-op.
    await _call(hass, "climate", "turn_off", clim)
    await _call(hass, "climate", "turn_on", clim)
    assert unit.coil[0] is False
    # Calling turn_on while running is a no-op.
    await _call(hass, "climate", "turn_on", clim)

    # Set HVAC mode from OFF starts unit and sets coils in one batch.
    await _call(hass, "climate", "set_hvac_mode", clim, hvac_mode=HVACMode.OFF)
    await _call(hass, "climate", "set_hvac_mode", clim, hvac_mode=HVACMode.HEAT_COOL)
    assert (unit.coil[0], unit.coil[54], unit.coil[52]) == (False, True, True)

    # HVAC actions: heating, cooling, drying, off when fans stop.
    unit.load_raw({"holding": {45: 4, 49: 150}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(clim)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.HEATING

    unit.load_raw({"holding": {45: 1, 49: 65486}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(clim)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.COOLING

    unit.load_raw({"holding": {45: 8, 49: 0}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(clim)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.DRYING

    unit.load_raw({"holding": {3: 0, 4: 0, 45: 2, 49: 0}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(clim)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.OFF
    unit.load_raw({"holding": {3: 55, 4: 52}})

    # Presets: timed impulses (boost, overpressure) preserve persistent away mode.
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="away")
    assert unit.coil[1] is True
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="boost")
    assert (unit.coil[1], unit.coil[10]) == (True, True)
    assert (
        _state(hass, "climate", entry, "climate").attributes["preset_mode"] == "boost"
    )
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="overpressure")
    assert (unit.coil[1], unit.coil[10], unit.coil[3]) == (True, False, True)
    assert (
        _state(hass, "climate", entry, "climate").attributes["preset_mode"]
        == "overpressure"
    )
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="max_heating")
    assert (unit.coil[1], unit.coil[3], unit.coil[6]) == (False, False, True)
    # Away -> Long away -> Home mirrors away_active cleanly with no preset flash.
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="away")
    assert (unit.coil[1], entry.runtime_data.data["away_active"]) == (True, True)
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="away_long")
    assert (unit.coil[1], unit.coil[2], entry.runtime_data.data["away_active"]) == (
        False,
        True,
        True,
    )
    assert (
        _state(hass, "climate", entry, "climate").attributes["preset_mode"]
        == "away_long"
    )
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="home")
    assert (unit.coil[2], entry.runtime_data.data["away_active"]) == (False, False)
    assert _state(hass, "climate", entry, "climate").attributes["preset_mode"] == "home"

    # Re-selecting home when already home is a no-op.
    await _call(hass, "climate", "set_preset_mode", clim, preset_mode="home")

    # Heater-only, cooler-only, heat_pump-only (implies cooler), and bare units expose exact matching hvac_modes.
    for feats, expected_modes in (
        (["heater"], [HVACMode.HEAT, HVACMode.FAN_ONLY, HVACMode.OFF]),
        (["cooler"], [HVACMode.COOL, HVACMode.FAN_ONLY, HVACMode.OFF]),
        (["heat_pump"], [HVACMode.COOL, HVACMode.FAN_ONLY, HVACMode.OFF]),
        ([], [HVACMode.FAN_ONLY, HVACMode.OFF]),
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "features": feats}
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        state = hass.states.get(clim)
        assert state is not None
        assert state.attributes["hvac_modes"] == expected_modes


async def test_fan_and_volatile_presets(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Allow volatile boost/overpressure without allow_writes and control fan power."""
    entry = await setup_entry()
    fan = entity_id(hass, "fan", entry, "fan")

    state = hass.states.get(fan)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes["preset_mode"] == "home"

    # Volatile presets boost & overpressure work even when allow_writes is off.
    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="boost")
    assert unit.coil[10] is True
    assert hass.states.get(fan).attributes["preset_mode"] == "boost"  # type: ignore[union-attr]

    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="overpressure")
    assert (unit.coil[10], unit.coil[3]) == (False, True)

    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="home")
    assert unit.coil[3] is False

    # Volatile presets work with allow_writes off even while Away or Silent is active,
    # leaving the persistent mode untouched and allowing cancellation back to it.
    unit.load_raw({"coil": {1: True, 47: True}, "holding": {44: 1 << 4}})
    await entry.runtime_data.async_refresh()
    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="boost")
    assert (unit.coil[1], unit.coil[47], unit.coil[10]) == (True, True, True)
    assert hass.states.get(fan).attributes["preset_mode"] == "boost"  # type: ignore[union-attr]
    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="overpressure")
    assert (unit.coil[1], unit.coil[47], unit.coil[10], unit.coil[3]) == (
        True,
        True,
        False,
        True,
    )
    # Selecting away cancels overpressure without touching away (fails only if clearing silent).
    unit.load_raw({"coil": {47: False}})
    await entry.runtime_data.async_refresh()
    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="away")
    assert (unit.coil[1], unit.coil[3]) == (True, False)
    unit.load_raw({"coil": {1: False}, "holding": {44: 0}})
    await entry.runtime_data.async_refresh()

    # Non-volatile away & turn_off require allow_writes.
    with pytest.raises(ServiceValidationError):
        await _call(hass, "fan", "set_preset_mode", fan, preset_mode="away")
    with pytest.raises(ServiceValidationError):
        await _call(hass, "fan", "turn_off", fan)

    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    await _call(hass, "fan", "turn_off", fan)
    assert unit.coil[0] is True
    state = hass.states.get(fan)
    assert state is not None
    assert state.state == STATE_OFF
    await _call(hass, "fan", "turn_off", fan)  # no-op when already stopped

    # Turning on a real stopped unit (fans still at 0% during ramp-up) shows ON immediately.
    unit.load_raw({"holding": {3: 0, 4: 0}})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(fan).state == STATE_OFF  # type: ignore[union-attr]
    await _call(hass, "fan", "turn_on", fan, preset_mode="silent")
    assert (unit.coil[0], unit.coil[47]) == (False, True)
    state = hass.states.get(fan)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes["preset_mode"] == "silent"
    await _call(hass, "fan", "turn_on", fan)  # no-op when already running

    # Class A alarm stop still reports fan OFF even when coil 0 is False.
    unit.load_raw({"holding": {44: 1 << 2}})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(fan).state == STATE_OFF  # type: ignore[union-attr]

    # Fan clears max_heating even when climate is disabled.
    unit.load_raw({"holding": {44: 0}, "coil": {6: True}})
    er.async_get(hass).async_update_entity(
        entity_id(hass, "climate", entry, "climate"),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _call(hass, "fan", "set_preset_mode", fan, preset_mode="away")
    assert (unit.coil[6], unit.coil[1]) == (False, True)


async def test_switch_number_select_and_time(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Exercise switch, number, select (holding + coil) and time entities."""
    unit.load_raw(
        {
            "holding": {
                172: 65516,  # -2.0 °C temperature decrease (increase)
                211: 7,
                212: 30,
                215: 1,  # away
                551: 50,  # HRC cold alarm limit 5.0 °C
                590: 2,  # CHG preheater
                640: 1,  # Modbus address 1
                667: 0,  # DHCP enabled
                733: 7,  # 19200 bps
                734: 1,  # parity none
            },
            "coil": {40: False, 72: False, 73: True},
        }
    )
    entry = await setup_entry(
        features=["heater", "preheater", "week_schedule"],
        options=INSTALLER,
        enable=(
            "number.service_reminder_interval",
            "number.temperature_decrease_value",
            "number.hrc_supply_cold_alarm_limit",
            "select.preheater_type",
            "select.temperature_control_mode",
            "select.extract_humidity_sensor_type",
            "sensor.modbus_address",
            "sensor.modbus_baud_rate",
            "sensor.modbus_parity",
            "sensor.modbus_interface",
            "sensor.dhcp_mode",
        ),
    )

    # Switch (coil 40: eco_mode) is a primary control (no entity_category).
    eco = entity_id(hass, "switch", entry, "eco_mode")
    eco_reg = er.async_get(hass).async_get(eco)
    assert eco_reg is not None
    assert eco_reg.entity_category is None
    assert _state(hass, "switch", entry, "eco_mode").state == STATE_OFF
    await _call(hass, "switch", "turn_on", eco)
    assert unit.coil[40] is True
    await _call(hass, "switch", "turn_off", eco)
    assert unit.coil[40] is False

    # Number: signed scaled, positive scaled, integer.
    decr = entity_id(hass, "number", entry, "temperature_decrease_value")
    assert (
        float(_state(hass, "number", entry, "temperature_decrease_value").state) == -2.0
    )
    await _call(hass, "number", "set_value", decr, value=3.5)
    assert unit.holding[172] == 35
    await _call(hass, "number", "set_value", decr, value=-1.5)
    assert unit.holding[172] == 65521

    service = entity_id(hass, "number", entry, "service_reminder_interval")
    await _call(hass, "number", "set_value", service, value=180)
    assert unit.holding[538] == 180
    assert _state(hass, "sensor", entry, "service_reminder_days").state == "180"

    # Select: holding register enum & coil-backed enum.
    pre_type = entity_id(hass, "select", entry, "preheater_type")
    assert _state(hass, "select", entry, "preheater_type").state == "chg"
    await _call(hass, "select", "select_option", pre_type, option="electric")
    assert unit.holding[590] == 1

    ctrl_mode = entity_id(hass, "select", entry, "temperature_control_mode")
    assert (
        _state(hass, "select", entry, "temperature_control_mode").state == "extract_air"
    )
    await _call(
        hass, "select", "select_option", ctrl_mode, option="room_temperature_average"
    )
    assert unit.holding[136] == 3
    await _call(hass, "select", "select_option", ctrl_mode, option="supply_air")
    assert unit.holding[136] == 1

    rht = entity_id(hass, "select", entry, "extract_humidity_sensor_type")
    assert (
        _state(hass, "select", entry, "extract_humidity_sensor_type").state
        == "enervent_rht30"
    )
    await _call(hass, "select", "select_option", rht, option="amphenol_telaire_rht30")
    assert unit.coil[72] is True

    # Read-only Modbus and DHCP diagnostic sensors (holding + coil enum).
    assert _state(hass, "sensor", entry, "modbus_address").state == "1"
    assert _state(hass, "sensor", entry, "modbus_baud_rate").state == "baud_19200"
    assert _state(hass, "sensor", entry, "modbus_parity").state == "none"
    assert _state(hass, "sensor", entry, "modbus_interface").state == "modbus_tcp"
    assert _state(hass, "sensor", entry, "dhcp_mode").state == "enabled"

    # Time: atomic FC16 write for adjacent hour+minute, and invalid hour -> unknown.
    start1 = entity_id(hass, "time", entry, "week_program_1_start")
    assert _state(hass, "time", entry, "week_program_1_start").state == "07:30:00"
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    await _call(hass, "time", "set_value", start1, time="08:45:00")
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 211, [8, 45])
    ]
    assert _state(hass, "time", entry, "week_program_1_start").state == "08:45:00"

    # Out-of-range hour renders unknown cleanly.
    unit.load_raw({"holding": {211: 99}})
    entry.runtime_data.invalidate_slow()
    await entry.runtime_data.async_refresh()
    assert _state(hass, "time", entry, "week_program_1_start").state == STATE_UNKNOWN

    # Non-adjacent minute falls back to async_write_many.
    non_adj = EnerventTime(
        entry.runtime_data,
        Register(
            key="week_program_1_start",
            address=211,
            minute=220,
            platform="time",
            kind="time",
        ),
    )
    with patch.object(entry.runtime_data, "async_write_many") as write_many:
        await non_adj.async_set_value(dt_time(6, 15))
    write_many.assert_awaited_once_with(
        [("week_program_1_start", 6), ("week_program_1_start.minute", 15)]
    )

    # Missing raw data reports unavailable on register & composite entities.
    entry.runtime_data.async_set_updated_data({})
    assert _state(hass, "switch", entry, "eco_mode").state == STATE_UNAVAILABLE
    assert _state(hass, "climate", entry, "climate").state == STATE_UNAVAILABLE
    assert _state(hass, "fan", entry, "fan").state == STATE_UNAVAILABLE
    assert _state(hass, "sensor", entry, "alarms").state == STATE_UNAVAILABLE
    assert non_adj.native_value is None
    assert (
        EnerventSelect(
            entry.runtime_data, entry.runtime_data.catalog.entities["preheater_type"]
        ).current_option
        is None
    )
    assert EnerventFan(entry.runtime_data).fans_running is True


async def test_identified_diagnostic_ipv4_ascii_and_calibration_entities(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Decode diagnostics and write panel-adjustable installer numbers and switches."""
    unit.load_raw(
        {
            "holding": {
                51: 50,
                52: 90,
                54: 80,
                55: 30,
                56: 10,
                58: 50,
                60: 50,
                62: 70,
                64: 100,
                66: 120,
                67: 80,
                68: 100,
                69: 55,
                70: 15,
                72: 70,
                74: 90,
                77: 90,
                79: 90,
                82: 9,
                83: 90,
                88: 90,
                89: 80,
                90: 100,
                91: 100,
                92: 100,
                93: 100,
                94: 210,
                95: 180,
                96: 10,
                97: 127,
                98: 22,
                99: 9,
                100: 20,
                101: 20,
                102: 50,
                104: 131,
                155: 70,
                156: 70,
                157: 80,
                162: 50,
                163: 50,
                164: 100,
                184: 10,
                185: 0,
                186: 37,
                196: 50,
                197: 150,
                198: 150,
                199: 1,
                330: 1,
                331: 2,
                333: 3,
                334: 4,
                335: 5,
                336: 6,
                338: 7,
                339: 8,
                340: 17,
                525: 600,
                544: 200,
                545: 200,
                554: 550,
                566: 0,
                567: 120,
                568: 95,
                574: 180,
                575: 180,
                576: 180,
                577: 180,
                578: 65535,
                588: 180,
                589: 180,
                591: 65386,  # -15.0 °C
                592: 50,  # 5.0 °C
                593: 10,  # 1.0 °C
                601: 65486,  # -5.0 °C
                602: 35,
                603: 1,
                604: 4,
                608: 100,  # 10.0 V
                620: 200,
                624: 250,
                625: 2,
                629: 300,  # 30.0 °C
                630: 20,  # 2.0 °C
                632: 10,
                637: 50,
                638: 50,
                641: 120,
                645: 25,
                646: 5,
                648: 2,
                654: 0xC0A8,  # 192.168
                655: 0x0BC4,  # .11.196
                658: 0xFFFF,  # 255.255
                659: 0xFF00,  # .255.0
                664: 4,  # connected
                666: 1,  # enabled
                669: 0x3368,  # '3h'
                670: 0x6264,  # 'bd'
                671: 0x6E00,  # 'n\0'
                672: 0x0000,
                673: 443,
                680: 180,
                681: 50,
                682: 50,
                683: 30,
                684: 100,
                685: 50,
                686: 150,
                687: 50,
                688: 200,
                689: 50,
                690: 200,
                691: 200,
                692: 30,
                693: 30,
                694: 180,
                695: 200,
                716: 220,  # 22.0 °C
                735: 60,
                737: 0x4D44,  # 'MD'
                758: 53,  # supply 50% -> 5.3 V
                771: 78,  # extract 90% -> 7.8 V
            },
            "coil": {24: True, 28: True, 29: True, 51: True},
        }
    )
    entry = await setup_entry(
        features=[
            "heater",
            "preheater",
            "cooler",
            "heat_pump",
            "room_sensor",
            "filter_pressure",
            "external_sensors",
            "cooker_hood",
            "vacuum_cleaner",
            "week_schedule",
        ],
        options=INSTALLER,
        enable=(
            "number.home_supply_fan_speed_setpoint",
            "number.home_extract_fan_speed_setpoint",
            "number.away_supply_fan_speed_setpoint",
            "number.away_extract_fan_speed_setpoint",
            "number.overpressure_supply_fan_speed_setpoint",
            "number.overpressure_duration",
            "number.overpressure_max_activations",
            "number.cooker_hood_supply_fan_speed_setpoint",
            "number.vacuum_cleaner_supply_fan_speed_setpoint",
            "number.cooker_hood_vacuum_supply_fan_speed_setpoint",
            "number.cooker_hood_vacuum_overpressure_supply_fan_speed_setpoint",
            "number.manual_boost_duration",
            "number.humidity_boost_winter_threshold",
            "number.humidity_boost_max_supply_fan_speed_setpoint",
            "number.co2_boost_max_supply_fan_speed_setpoint",
            "number.temperature_boost_max_supply_fan_speed_setpoint",
            "number.summer_night_cooling_supply_fan_speed_setpoint",
            "number.summer_night_cooling_extract_fan_speed_setpoint",
            "number.summer_night_cooling_supply_duct_pressure_setpoint",
            "number.home_supply_duct_pressure_setpoint",
            "number.away_supply_duct_pressure_setpoint",
            "number.manual_boost_supply_duct_pressure_setpoint",
            "number.overpressure_supply_duct_pressure_setpoint",
            "number.cooker_hood_supply_duct_pressure_setpoint",
            "number.humidity_boost_max_supply_duct_pressure_setpoint",
            "number.co2_boost_max_supply_duct_pressure_setpoint",
            "number.temperature_boost_max_supply_duct_pressure_setpoint",
            "number.hp_min_supply_fan_speed_setpoint",
            "number.hp_min_supply_duct_pressure_setpoint",
            "number.hp_max_compressor_control_signal",
            "number.hp_extract_air_temperature",
            "number.overtime_duration",
            "number.summer_night_cooling_outdoor_limit",
            "number.summer_night_cooling_start_temperature",
            "number.summer_night_cooling_stop_temperature",
            "number.summer_night_cooling_start_hour",
            "number.winter_boost_outdoor_limit",
            "number.cooling_outdoor_limit",
            "number.heating_outdoor_limit",
            "number.away_temperature_drop",
            "number.room_hot_alarm_limit",
            "number.supply_fan_pressure_alarm_delay",
            "number.extract_fan_pressure_alarm_delay",
            "number.supply_filter_alarm_limit",
            "number.extract_filter_alarm_limit",
            "number.service_reminder_threshold",
            "number.alarm_b_relay_start_hour",
            "number.electric_preheater_target_temperature",
            "number.chg_preheating_outdoor_limit",
            "number.silent_mode_outdoor_limit",
            "number.silent_mode_humidity_limit",
            "number.silent_mode_max_activations",
            "number.silent_mode_duration",
            "number.gwc_precooling_outdoor_limit",
            "number.gwc_precooling_hysteresis",
            "number.constant_pressure_alarm_limit",
            "number.constant_pressure_p_band",
            "number.constant_pressure_i_time",
            "number.constant_pressure_dead_zone",
            "number.heating_cooling_limitation_heating_limit",
            "number.heating_cooling_limitation_cooling_limit",
            "select.analog_input_1_sensor_type",
            "select.digital_input_1_function",
            "select.digital_input_3_function",
            "select.supply_filter_pressure_sensor_range",
            "select.extract_filter_pressure_sensor_range",
            "select.filter_guard_function",
            "select.temperature_boost_sensor",
            "select.use_mode",
            "switch.hrc_humidity_removal_boost",
            "switch.filter_guard_enabled",
            "switch.hp_after_heating_only_during_defrost",
            "switch.hp_extract_air_coil_enabled",
            "sensor.active_supply_duct_pressure_setpoint",
            "sensor.active_extract_duct_pressure_setpoint",
            "sensor.hrc_supply_cold_alarm_delay",
            "sensor.ip_address",
            "sensor.netmask",
            "sensor.cloud_status",
            "sensor.cloud_enabled",
            "sensor.cloud_pin",
            "sensor.cloud_port",
            "sensor.board_type_code",
            "sensor.supply_fan_voltage_50",
            "sensor.extract_fan_voltage_90",
        ),
    )

    assert (
        float(_state(hass, "number", entry, "home_supply_fan_speed_setpoint").state)
        == 50
    )
    assert (
        float(_state(hass, "number", entry, "home_extract_fan_speed_setpoint").state)
        == 90
    )
    assert (
        float(_state(hass, "number", entry, "away_supply_fan_speed_setpoint").state)
        == 20
    )
    assert (
        float(_state(hass, "number", entry, "away_extract_fan_speed_setpoint").state)
        == 50
    )
    assert (
        float(
            _state(
                hass, "number", entry, "overpressure_supply_fan_speed_setpoint"
            ).state
        )
        == 80
    )
    assert float(_state(hass, "number", entry, "overpressure_duration").state) == 10
    assert (
        float(
            _state(hass, "number", entry, "cooker_hood_supply_fan_speed_setpoint").state
        )
        == 50
    )
    assert (
        float(
            _state(
                hass, "number", entry, "vacuum_cleaner_supply_fan_speed_setpoint"
            ).state
        )
        == 50
    )
    assert (
        float(
            _state(
                hass, "number", entry, "cooker_hood_vacuum_supply_fan_speed_setpoint"
            ).state
        )
        == 70
    )
    assert (
        float(
            _state(
                hass,
                "number",
                entry,
                "cooker_hood_vacuum_overpressure_supply_fan_speed_setpoint",
            ).state
        )
        == 100
    )
    assert float(_state(hass, "number", entry, "manual_boost_duration").state) == 120
    assert (
        float(_state(hass, "number", entry, "humidity_boost_winter_threshold").state)
        == 55
    )
    assert (
        float(
            _state(
                hass, "number", entry, "humidity_boost_max_supply_fan_speed_setpoint"
            ).state
        )
        == 70
    )
    assert (
        float(
            _state(
                hass, "number", entry, "co2_boost_max_supply_fan_speed_setpoint"
            ).state
        )
        == 90
    )
    assert (
        float(
            _state(
                hass,
                "number",
                entry,
                "temperature_boost_max_supply_fan_speed_setpoint",
            ).state
        )
        == 90
    )
    assert (
        float(_state(hass, "number", entry, "winter_boost_outdoor_limit").state) == 8.0
    )
    assert float(_state(hass, "number", entry, "heating_outdoor_limit").state) == 5.0
    assert (
        float(_state(hass, "number", entry, "service_reminder_threshold").state) == 95
    )
    assert (
        float(_state(hass, "number", entry, "silent_mode_outdoor_limit").state) == -5.0
    )
    assert (
        float(_state(hass, "number", entry, "silent_mode_humidity_limit").state) == 35
    )
    assert (
        float(_state(hass, "number", entry, "silent_mode_max_activations").state) == 1
    )
    assert (
        float(_state(hass, "number", entry, "overpressure_max_activations").state) == 4
    )
    assert float(_state(hass, "number", entry, "silent_mode_duration").state) == 60
    assert (
        float(
            _state(
                hass, "number", entry, "heating_cooling_limitation_heating_limit"
            ).state
        )
        == 18.0
    )
    assert (
        float(
            _state(
                hass, "number", entry, "heating_cooling_limitation_cooling_limit"
            ).state
        )
        == 20.0
    )
    assert (
        _state(hass, "select", entry, "analog_input_1_sensor_type").state == "hp_aqua"
    )
    assert _state(hass, "select", entry, "digital_input_1_function").state == "boost"
    assert (
        _state(hass, "select", entry, "digital_input_3_function").state == "extra_time"
    )
    assert (
        _state(hass, "select", entry, "supply_filter_pressure_sensor_range").state
        == "range_0_200_pa"
    )
    assert (
        _state(hass, "select", entry, "extract_filter_pressure_sensor_range").state
        == "range_0_250_pa"
    )
    assert (
        _state(hass, "select", entry, "filter_guard_function").state == "extract_filter"
    )
    assert _state(hass, "switch", entry, "filter_guard_enabled").state == "on"
    assert (
        _state(hass, "number", entry, "supply_filter_alarm_limit").state
        == STATE_UNKNOWN
    )
    assert (
        float(_state(hass, "number", entry, "extract_filter_alarm_limit").state) == 120
    )
    assert (
        _state(hass, "number", entry, "alarm_b_relay_start_hour").state == STATE_UNKNOWN
    )
    assert (
        float(_state(hass, "number", entry, "supply_fan_pressure_alarm_delay").state)
        == 200
    )
    assert (
        float(_state(hass, "number", entry, "extract_fan_pressure_alarm_delay").state)
        == 200
    )
    assert (
        float(_state(hass, "number", entry, "constant_pressure_alarm_limit").state)
        == 10
    )
    assert float(_state(hass, "number", entry, "constant_pressure_p_band").state) == 25
    assert float(_state(hass, "number", entry, "constant_pressure_i_time").state) == 5
    assert (
        float(_state(hass, "number", entry, "constant_pressure_dead_zone").state) == 2
    )
    assert (
        float(
            _state(
                hass, "number", entry, "summer_night_cooling_supply_fan_speed_setpoint"
            ).state
        )
        == 80
    )
    assert (
        float(
            _state(
                hass, "number", entry, "summer_night_cooling_extract_fan_speed_setpoint"
            ).state
        )
        == 100
    )
    assert (
        float(
            _state(
                hass,
                "number",
                entry,
                "summer_night_cooling_supply_duct_pressure_setpoint",
            ).state
        )
        == 100
    )
    assert (
        float(_state(hass, "number", entry, "home_supply_duct_pressure_setpoint").state)
        == 50
    )
    assert (
        float(_state(hass, "number", entry, "away_supply_duct_pressure_setpoint").state)
        == 30
    )
    assert (
        float(
            _state(
                hass, "number", entry, "manual_boost_supply_duct_pressure_setpoint"
            ).state
        )
        == 200
    )
    assert (
        float(
            _state(
                hass, "number", entry, "overpressure_supply_duct_pressure_setpoint"
            ).state
        )
        == 180
    )
    assert (
        float(
            _state(
                hass, "number", entry, "cooker_hood_supply_duct_pressure_setpoint"
            ).state
        )
        == 50
    )
    assert (
        float(
            _state(
                hass,
                "number",
                entry,
                "humidity_boost_max_supply_duct_pressure_setpoint",
            ).state
        )
        == 180
    )
    assert (
        float(
            _state(
                hass, "number", entry, "co2_boost_max_supply_duct_pressure_setpoint"
            ).state
        )
        == 180
    )
    assert (
        float(
            _state(
                hass,
                "number",
                entry,
                "temperature_boost_max_supply_duct_pressure_setpoint",
            ).state
        )
        == 180
    )
    assert (
        float(_state(hass, "number", entry, "hp_min_supply_fan_speed_setpoint").state)
        == 70
    )
    assert (
        float(
            _state(hass, "number", entry, "hp_min_supply_duct_pressure_setpoint").state
        )
        == 150
    )
    assert (
        float(_state(hass, "number", entry, "hp_max_compressor_control_signal").state)
        == 10.0
    )
    assert (
        float(_state(hass, "number", entry, "hp_extract_air_temperature").state) == 22.0
    )
    assert float(_state(hass, "number", entry, "overtime_duration").state) == 120
    assert (
        _state(hass, "switch", entry, "hp_after_heating_only_during_defrost").state
        == "on"
    )
    assert _state(hass, "switch", entry, "hp_extract_air_coil_enabled").state == "on"
    assert (
        _state(hass, "sensor", entry, "active_supply_duct_pressure_setpoint").state
        == "50"
    )
    assert (
        _state(hass, "sensor", entry, "active_extract_duct_pressure_setpoint").state
        == "50"
    )
    assert float(_state(hass, "number", entry, "annual_program_1_start_day").state) == 1
    assert (
        float(_state(hass, "number", entry, "annual_program_1_start_month").state) == 2
    )
    assert _state(hass, "time", entry, "annual_program_1_start").state == "03:04:00"
    assert float(_state(hass, "number", entry, "annual_program_1_stop_day").state) == 5
    assert (
        float(_state(hass, "number", entry, "annual_program_1_stop_month").state) == 6
    )
    assert _state(hass, "time", entry, "annual_program_1_stop").state == "07:08:00"
    assert _state(hass, "select", entry, "annual_program_1_function").state == "boost"
    assert (
        _state(hass, "select", entry, "temperature_boost_sensor").state == "extract_air"
    )
    assert _state(hass, "select", entry, "use_mode").state == "home"
    assert _state(hass, "sensor", entry, "cloud_status").state == "connected"
    assert _state(hass, "sensor", entry, "cloud_enabled").state == "enabled"
    assert (
        float(_state(hass, "number", entry, "summer_night_cooling_outdoor_limit").state)
        == 10.0
    )
    assert (
        float(
            _state(
                hass, "number", entry, "summer_night_cooling_start_temperature"
            ).state
        )
        == 21.0
    )
    assert (
        float(
            _state(hass, "number", entry, "summer_night_cooling_stop_temperature").state
        )
        == 18.0
    )
    assert (
        float(_state(hass, "number", entry, "summer_night_cooling_start_hour").state)
        == 22
    )
    assert float(_state(hass, "number", entry, "cooling_outdoor_limit").state) == 10.0
    assert float(_state(hass, "number", entry, "away_temperature_drop").state) == 2.0
    assert float(_state(hass, "number", entry, "room_hot_alarm_limit").state) == 55.0
    assert (
        float(
            _state(hass, "number", entry, "electric_preheater_target_temperature").state
        )
        == -15.0
    )
    assert (
        float(_state(hass, "number", entry, "chg_preheating_outdoor_limit").state)
        == 5.0
    )
    assert (
        float(_state(hass, "number", entry, "gwc_precooling_outdoor_limit").state)
        == 30.0
    )
    assert (
        float(_state(hass, "number", entry, "gwc_precooling_hysteresis").state) == 2.0
    )
    assert _state(hass, "switch", entry, "hrc_humidity_removal_boost").state == "on"
    assert _state(hass, "sensor", entry, "hrc_supply_cold_alarm_delay").state == "600"
    assert _state(hass, "sensor", entry, "ip_address").state == "192.168.11.196"
    assert _state(hass, "sensor", entry, "netmask").state == "255.255.255.0"
    assert _state(hass, "sensor", entry, "cloud_pin").state == "3hbdn"
    assert _state(hass, "sensor", entry, "cloud_port").state == "443"
    assert _state(hass, "sensor", entry, "board_type_code").state == "MD"
    assert float(_state(hass, "sensor", entry, "supply_fan_voltage_50").state) == 5.3
    assert float(_state(hass, "sensor", entry, "extract_fan_voltage_90").state) == 7.8

    # Writing a slow-polled installer setting updates immediately and invalidates the
    # slow-poll cache so subsequent refreshes read back the new value instead of stale data.
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "home_supply_fan_speed_setpoint"),
        value=55,
    )
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "electric_preheater_target_temperature"),
        value=-12.5,
    )
    await _call(
        hass,
        "switch",
        "turn_off",
        entity_id(hass, "switch", entry, "hrc_humidity_removal_boost"),
    )
    await entry.runtime_data.async_refresh()
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x06, 51, [55]),
        (0x06, 591, [(-125) & 0xFFFF]),
        (0x05, 24, [0]),
    ]
    assert (
        float(_state(hass, "number", entry, "home_supply_fan_speed_setpoint").state)
        == 55
    )
    assert (
        float(
            _state(hass, "number", entry, "electric_preheater_target_temperature").state
        )
        == -12.5
    )
    assert _state(hass, "switch", entry, "hrc_humidity_removal_boost").state == "off"

    # Helper edge cases: missing words, unprogrammed 0xFFFF, non-printable bytes.
    assert _decode_ipv4({"ip": 0xC0A8}, "ip") is None
    assert _decode_ascii({"k": 0xFFFF}, "k", 1) is None
    assert _decode_ascii({"k": 0x4142}, "k", 2) is None
    assert _decode_ascii({"k": 0x0141}, "k", 1) == "A"


async def test_ewind_exposes_only_official_panel_presets(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Hide eAir-only presets and switches on eWind even with heater and cooler fitted."""
    entry = await setup_entry(
        controller="ewind",
        features=["heater", "cooler", "week_schedule"],
        options=INSTALLER,
    )
    expected_presets = ["home", "away", "boost", "overpressure"]
    assert (
        _state(hass, "climate", entry, "climate").attributes["preset_modes"]
        == expected_presets
    )
    assert (
        _state(hass, "fan", entry, "fan").attributes["preset_modes"] == expected_presets
    )
    registry = er.async_get(hass)
    keys = {
        reg.unique_id
        for reg in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    for hidden in (
        "silent_mode",
        "summer_night_cooling",
        "overtime",
        "temperature_boost_enabled",
        "temperature_decrease",
        "silent_mode_duration",
        "use_mode",
        "week_program_1_start",
    ):
        assert not any(uid.endswith(f"_{hidden}") for uid in keys), hidden
    assert any(uid.endswith("_home_supply_fan_speed_setpoint") for uid in keys)
    assert any(uid.endswith("_overpressure_duration") for uid in keys)


async def test_filter_replaced_button(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Reset elapsed filter days (hreg 710) and clear filter alarms without allow_writes."""
    # Direct unit test of _service_remaining edge cases.
    assert _service_remaining(None, 10) is None
    assert _service_remaining(180, None) == 180
    assert _service_remaining(180, 0xFFFF) == 180
    assert _service_remaining(180, 90) == 90
    assert _service_remaining(180, 200) == 0
    assert _service_remaining(312, 305) == 7

    # Start with allow_writes OFF, 180 d interval and 150 d elapsed (30 d left).
    unit.load_raw({"holding": {538: 180, 710: 150}})
    entry = await setup_entry(enable=("sensor.service_reminder_elapsed",))
    btn = entity_id(hass, "button", entry, "filter_replaced")

    assert _state(hass, "sensor", entry, "service_reminder_days").state == "30"
    assert _state(hass, "sensor", entry, "service_reminder_elapsed").state == "150"

    writes: list[WriteEvent] = []
    unit.on_write(writes.append)

    # Works without allow_writes: zeros hreg 710 only and leaves hreg 538 untouched.
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0])]
    assert _state(hass, "sensor", entry, "service_reminder_elapsed").state == "0"
    assert _state(hass, "sensor", entry, "service_reminder_days").state == "180"

    # Immediate repeat or within 7 days is refused with zero writes.
    writes.clear()
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "button", "press", btn)
    assert err.value.translation_key == "filter_replaced_too_soon"
    assert not writes

    unit.load_raw({"holding": {710: 6}})
    with pytest.raises(ServiceValidationError) as err2:
        await _call(hass, "button", "press", btn)
    assert err2.value.translation_key == "filter_replaced_too_soon"
    assert not writes

    # At exactly 7 days elapsed, reset is allowed again.
    unit.load_raw({"holding": {710: 7}})
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0])]

    # With allow_writes ON, guard shrinks to 1 day (0 refused, 1 allowed).
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    writes.clear()
    with pytest.raises(ServiceValidationError) as err3:
        await _call(hass, "button", "press", btn)
    assert err3.value.translation_key == "filter_replaced_too_soon"
    unit.load_raw({"holding": {710: 1}})
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0])]

    # Overdue with active alarm 14 (hreg 710 = 200 >= 180) + unrelated active alarm 10:
    # zeroing hreg 710 auto-clears alarm 14 without acking 386 (no +7 snooze) or touching 10.
    hass.config_entries.async_update_entry(entry, options={})
    unit.load_raw(
        {
            "coil": {42: True},
            "holding": {
                538: 180,
                710: 200,
                385: 14,
                386: 2,  # active service reminder
                392: 10,
                393: 2,  # unrelated active wheel alarm (must stay active)
                399: 16,
                400: 1,  # already acknowledged filter dirty alarm
            },
        }
    )
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0])]
    assert unit.holding[393] == 2

    # Active pressure-based dirty-filter alarm (16) on day 3 bypasses guard, zeros 710 & acks 16.
    unit.load_raw({"holding": {538: 180, 710: 3, 385: 16, 386: 2}})
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0]), (386, [1])]

    # Edge case: active alarm 14 while elapsed is already 0 acknowledges alarm 14.
    unit.load_raw({"holding": {538: 0, 710: 0, 385: 14, 386: 2}})
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(386, [1])]

    # Uninitialized hreg 710 (0xFFFF) shows elapsed as unknown, remaining as interval,
    # and Filter replaced initializes it to 0 cleanly.
    unit.load_raw({"holding": {538: 180, 710: 0xFFFF}, "coil": {42: False}})
    entry.runtime_data.invalidate_slow()
    await entry.runtime_data.async_refresh()
    assert (
        _state(hass, "sensor", entry, "service_reminder_elapsed").state == STATE_UNKNOWN
    )
    assert _state(hass, "sensor", entry, "service_reminder_days").state == "180"
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(710, [0])]

    # Older MD firmware rejecting hreg 710 with 0x01 skips writing 710 and still
    # acknowledges all active filter alarms (including alarm 14 and alarm 16).
    unit.load_raw(
        {
            "coil": {42: True},
            "holding": {385: 14, 386: 2, 392: 16, 393: 2, 399: 10, 400: 2},
        }
    )
    unit.fail_read(710, IllegalFunctionError(message="no 710"), register_type="holding")
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert [(e.address, e.values) for e in writes] == [(386, [1]), (393, [1])]
    assert unit.holding[400] == 2
    # With no active filter alarms on older firmware, pressing is a clean no-op.
    writes.clear()
    await _call(hass, "button", "press", btn)
    assert writes == []
    unit.fail_read(710, None, register_type="holding")

    # Modbus read error on hreg 710 wraps cleanly as HomeAssistantError.
    unit.fail_read(710, ModbusConnectionError("gone"), register_type="holding")
    with pytest.raises(HomeAssistantError) as read_err:
        await _call(hass, "button", "press", btn)
    assert read_err.value.translation_key == "update_failed"
    unit.fail_read(710, None, register_type="holding")


async def test_concurrent_climate_and_fan_writes_replan_under_lock(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Concurrent cross-platform control calls compute diffs under coordinator._io_lock."""
    entry = await setup_entry(options=WRITABLE)
    clim = entity_id(hass, "climate", entry, "climate")
    fan = entity_id(hass, "fan", entry, "fan")

    # Gate the first write_coil call so a concurrent call on the other platform queues
    # behind _io_lock before planning its coil diff.
    orig_write_coil = unit.write_coil
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    gated = True

    async def _gated_write_coil(address: int, value: bool) -> None:
        nonlocal gated
        if gated:
            gated = False
            first_entered.set()
            await release_first.wait()
        await orig_write_coil(address, value)

    # 1) climate boost + concurrent fan overpressure must clear boost, not leave both on.
    with patch.object(unit, "write_coil", side_effect=_gated_write_coil):
        t_boost = asyncio.create_task(
            _call(hass, "climate", "set_preset_mode", clim, preset_mode="boost")
        )
        await first_entered.wait()
        t_over = asyncio.create_task(
            _call(hass, "fan", "set_preset_mode", fan, preset_mode="overpressure")
        )
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(t_boost, t_over)

    assert unit.coil[10] is False  # manual_boost cleared
    assert unit.coil[3] is True  # overpressure active

    # 2) Starting from stop=True: fan.turn_on + concurrent climate.turn_off must stop
    #    the unit rather than reading stale stop=True and silently no-oping.
    await _call(hass, "climate", "turn_off", clim)
    assert unit.coil[0] is True
    first_entered.clear()
    release_first.clear()
    gated = True

    with patch.object(unit, "write_coil", side_effect=_gated_write_coil):
        t_on = asyncio.create_task(_call(hass, "fan", "turn_on", fan))
        await first_entered.wait()
        t_off = asyncio.create_task(_call(hass, "climate", "turn_off", clim))
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(t_on, t_off)

    assert unit.coil[0] is True
