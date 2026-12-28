"""Read MD motherboard hardware, software and family identity registers."""

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from modbus_connection import (
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusUnit,
)

from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONTROLLER_LABELS

# Documented read-only holding registers on Enervent MD boards (0-based).
BOOTLOADER_VERSION_ADDRESS = 354
FAMILY_TYPE_ADDRESS = 597
HW_VERSION_ADDRESS = 598
SW_VERSION_ADDRESS = 599
# Observed 3-word serial number: year (706) + big-endian uint32 sequence (707..708).
SERIAL_NUMBER_ADDRESS = 706

FAMILY_TYPE = "Family type"
HW_VERSION = "MD HW version"
SW_VERSION = "MD SW version"
BOOTLOADER_VERSION = "Bootloader version"
SERIAL_NUMBER = "Serial number"


async def _read_holding(unit: ModbusUnit, address: int, count: int) -> list[int]:
    """Read holding registers, returning an empty list if unsupported."""
    try:
        return await unit.read_holding_registers(address, count)
    except IllegalDataAddressError, IllegalFunctionError:
        return []


def format_hw_version(raw: int) -> str | None:
    """Decode HREG_HW_VERSION: 1 = Rev.A .. 26 = Rev.Z (0 / 0xFFFF = unset)."""
    if raw <= 0 or raw >= 0xFFFF:
        return None
    if raw <= 26:
        return f"Rev.{chr(ord('A') + raw - 1)}"
    return str(raw)


def format_sw_version(raw: int) -> str | None:
    """Decode HREG_SW_VERSION (multiplier 100, e.g. 118 -> '1.18')."""
    if raw <= 0 or raw >= 0xFFFF:
        return None
    return f"{raw // 100}.{raw % 100:02d}"


def format_serial_number(year: int, high: int, low: int) -> str | None:
    """Decode the 10-digit Enervent serial number from hreg 706..708."""
    if not (1990 <= year <= 2099) or high >= 0xFFFF or low >= 0xFFFF:
        return None
    seq = (high << 16) | low
    if not (0 < seq <= 999_999):
        return None
    return f"{year:04d}{seq:06d}"


async def async_read_unit_version(unit: ModbusUnit) -> dict[str, Any]:
    """Read MD family, hardware, software and bootloader versions."""
    version: dict[str, Any] = {}
    if block := await _read_holding(unit, FAMILY_TYPE_ADDRESS, 3):
        family, hw_raw, sw_raw = block
    else:
        family_words = await _read_holding(unit, FAMILY_TYPE_ADDRESS, 1)
        hw_words = await _read_holding(unit, HW_VERSION_ADDRESS, 1)
        sw_words = await _read_holding(unit, SW_VERSION_ADDRESS, 1)
        family = family_words[0] if family_words else 0
        hw_raw = hw_words[0] if hw_words else 0
        sw_raw = sw_words[0] if sw_words else 0
    if 0 < family < 0xFFFF:
        version[FAMILY_TYPE] = family
    if hw := format_hw_version(hw_raw):
        version[HW_VERSION] = hw
    if sw := format_sw_version(sw_raw):
        version[SW_VERSION] = sw
    if boot := await _read_holding(unit, BOOTLOADER_VERSION_ADDRESS, 1):
        if 0 < boot[0] < 0xFFFF:
            version[BOOTLOADER_VERSION] = str(boot[0])
    if serial_words := await _read_holding(unit, SERIAL_NUMBER_ADDRESS, 3):
        if serial := format_serial_number(*serial_words):
            version[SERIAL_NUMBER] = serial
    return version


def describe(
    device_info: DeviceInfo, controller: str, version: Mapping[str, Any]
) -> DeviceInfo:
    """Populate DeviceInfo with controller model, serial and MD board versions."""
    model = CONTROLLER_LABELS.get(controller, "eAir")
    sw = version.get(SW_VERSION)
    boot = version.get(BOOTLOADER_VERSION)
    sw_text: str | None
    if sw and boot:
        sw_text = f"{sw} (bootloader {boot})"
    elif sw:
        sw_text = str(sw)
    elif boot:
        sw_text = f"bootloader {boot}"
    else:
        sw_text = None
    family = version.get(FAMILY_TYPE)
    return replace(
        device_info,
        model=model,
        model_id=f"Family {family}" if family else None,
        serial_number=version.get(SERIAL_NUMBER),
        sw_version=sw_text,
        hw_version=version.get(HW_VERSION),
    )
