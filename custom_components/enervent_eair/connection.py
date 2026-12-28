"""Open the configured Modbus link to the Enervent unit."""

from collections.abc import Mapping
import ipaddress
from typing import Any

from modbus_connection import ModbusSerialParams, ModbusTcpParams, ModbusUnit
from yarl import URL

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_BAUDRATE,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    PARITIES,
    TRANSPORT_TCP,
)

# Read to check the link: HREG_MODE (hreg 44), present on all MD firmware >= 1.14.
PROBE_ADDRESS = 44


def _ipv6(text: str, original: str) -> str:
    """Return a canonical IPv6 literal (with optional validated ASCII scope)."""
    address, sep, scope = text.partition("%")
    ip = ipaddress.IPv6Address(address)
    if sep and (
        not scope
        or not scope.isascii()
        or any(
            not char.isprintable() or char.isspace() or char in "/?#@[]%:\\"
            for char in scope
        )
    ):
        raise ValueError(f"Invalid IPv6 scope: {original!r}")
    return f"{ip}%{scope}" if sep else str(ip)


def normalize_modbus_host(host: str) -> str:
    """Validate and normalize a Modbus TCP host (no port, no brackets)."""
    raw = host.strip()
    if not raw or any(
        not char.isprintable() or char.isspace() or char in "/?#@\\" for char in raw
    ):
        raise ValueError(f"Invalid host: {host!r}")
    if raw.startswith("["):
        if not raw.endswith("]"):
            raise ValueError(f"Invalid host: {host!r}")
        return _ipv6(raw[1:-1].replace("%25", "%", 1), host)
    if raw.count(":") > 1:
        return _ipv6(raw, host)
    if ":" in raw or "%" in raw:
        raise ValueError(f"Invalid host: {host!r}")
    parsed = URL.build(scheme="http", host=raw)
    assert parsed.raw_host is not None
    return parsed.raw_host


def modbus_params(data: Mapping[str, Any]) -> ModbusTcpParams | ModbusSerialParams:
    """Return the Modbus link parameters of a Modbus TCP or RTU entry."""
    if data[CONF_TRANSPORT] == TRANSPORT_TCP:
        return ModbusTcpParams(host=data[CONF_HOST], port=data[CONF_PORT])
    return ModbusSerialParams(
        device=data[CONF_DEVICE],
        baudrate=data[CONF_BAUDRATE],
        parity=PARITIES[data[CONF_PARITY]],
    )


@callback
def async_create_unit(hass: HomeAssistant, entry: ConfigEntry) -> ModbusUnit:
    """Return the unit of a config entry, held until the entry unloads."""
    return async_get_unit(
        hass, entry, modbus_params(entry.data), entry.data[CONF_UNIT_ID]
    )
