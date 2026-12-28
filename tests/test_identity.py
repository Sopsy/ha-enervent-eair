"""Test reading and formatting Enervent MD identity registers."""

from modbus_connection import IllegalDataAddressError, IllegalFunctionError
from modbus_connection.mock import MockModbusConnection
import pytest

from custom_components.enervent_eair.const import DOMAIN
from custom_components.enervent_eair.identity import (
    BOOTLOADER_VERSION,
    FAMILY_TYPE,
    HW_VERSION,
    SERIAL_NUMBER,
    SW_VERSION,
    async_read_unit_version,
    describe,
    format_hw_version,
    format_serial_number,
    format_sw_version,
)
from homeassistant.helpers.device_registry import DeviceInfo


def test_version_formatters() -> None:
    """Decode MD hardware revision letters and software version scaling."""
    assert format_hw_version(0) is None
    assert format_hw_version(0xFFFF) is None
    assert format_hw_version(1) == "Rev.A"
    assert format_hw_version(3) == "Rev.C"
    assert format_hw_version(26) == "Rev.Z"
    assert format_hw_version(27) == "27"

    assert format_sw_version(0) is None
    assert format_sw_version(0xFFFF) is None
    assert format_sw_version(114) == "1.14"
    assert format_sw_version(118) == "1.18"
    assert format_sw_version(205) == "2.05"

    assert format_serial_number(2012, 0, 19426) == "2012019426"
    assert format_serial_number(2024, 1, 0) == "2024065536"
    assert format_serial_number(0, 0, 19426) is None
    assert format_serial_number(2012, 0, 0) is None
    assert format_serial_number(2012, 0xFFFF, 19426) is None
    assert format_serial_number(2012, 20, 0) is None


@pytest.mark.asyncio
async def test_read_unit_version_block_and_fallback() -> None:
    """Read identity registers in one block and fall back individually on gaps."""
    unit = MockModbusConnection().for_unit(1)
    unit.load_raw(
        {
            "holding": {
                354: 5,
                597: 14,
                598: 2,
                599: 130,
                706: 2012,
                707: 0,
                708: 19426,
            }
        }
    )
    version = await async_read_unit_version(unit)
    assert version == {
        FAMILY_TYPE: 14,
        HW_VERSION: "Rev.B",
        SW_VERSION: "1.30",
        BOOTLOADER_VERSION: "5",
        SERIAL_NUMBER: "2012019426",
    }

    # Unprogrammed 0xFFFF identity registers are ignored instead of fake versions.
    unit.load_raw(
        {
            "holding": {
                354: 0xFFFF,
                597: 0xFFFF,
                598: 0xFFFF,
                599: 0xFFFF,
                706: 0xFFFF,
                707: 0xFFFF,
                708: 0xFFFF,
            }
        }
    )
    assert await async_read_unit_version(unit) == {}

    # Block 597..599 fails when 597 is missing; fallback still reads 598 & 599.
    unit.load_raw({"holding": {354: 5, 597: 14, 598: 2, 599: 130}})
    unit.fail_read(
        597, IllegalDataAddressError(message="missing"), register_type="holding"
    )
    unit.fail_read(
        354, IllegalFunctionError(message="unsupported"), register_type="holding"
    )
    unit.fail_read(
        706, IllegalFunctionError(message="unsupported"), register_type="holding"
    )
    fallback = await async_read_unit_version(unit)
    assert fallback == {HW_VERSION: "Rev.B", SW_VERSION: "1.30"}

    # All identity registers missing returns empty dict cleanly.
    for addr in (598, 599):
        unit.fail_read(
            addr, IllegalDataAddressError(message="missing"), register_type="holding"
        )
    assert await async_read_unit_version(unit) == {}


def test_describe_device_info() -> None:
    """Populate DeviceInfo for eAir and eWind across full and partial version dicts."""
    base = DeviceInfo(identifiers={(DOMAIN, "1")}, manufacturer="Enervent", name="Unit")

    full = describe(
        base,
        "eair",
        {
            FAMILY_TYPE: 12,
            HW_VERSION: "Rev.C",
            SW_VERSION: "1.30",
            BOOTLOADER_VERSION: "4",
            SERIAL_NUMBER: "2012019426",
        },
    )
    assert full["model"] == "eAir"
    assert full["model_id"] == "Family 12"
    assert full["serial_number"] == "2012019426"
    assert full["sw_version"] == "1.30 (bootloader 4)"
    assert full["hw_version"] == "Rev.C"

    sw_only = describe(base, "ewind", {SW_VERSION: "1.18"})
    assert sw_only["model"] == "eWind"
    assert sw_only["model_id"] is None
    assert sw_only["sw_version"] == "1.18"

    boot_only = describe(base, "ewind", {BOOTLOADER_VERSION: "2"})
    assert boot_only["sw_version"] == "bootloader 2"

    empty = describe(base, "eair", {})
    assert empty["model"] == "eAir"
    assert empty["sw_version"] is None
    assert empty["hw_version"] is None
