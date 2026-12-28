"""Diagnostics for Enervent eAir & eWind."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import HomeAssistant

from .coordinator import EnerventConfigEntry
from .identity import SERIAL_NUMBER

TO_REDACT = {CONF_DEVICE, CONF_HOST}
UNIT_VERSION_TO_REDACT = {SERIAL_NUMBER}
REGISTERS_TO_REDACT = {
    "cloud_pin",
    "cloud_pin.1",
    "cloud_pin.2",
    "cloud_pin.3",
    "ip_address",
    "ip_address.low",
    "gateway_address",
    "gateway_address.low",
    "dns_address",
    "dns_address.low",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EnerventConfigEntry
) -> dict[str, Any]:
    """Return the configuration and the latest register values."""
    coordinator = entry.runtime_data
    return {
        "data": async_redact_data(entry.data, TO_REDACT),
        "options": dict(entry.options),
        "unit_version": async_redact_data(
            coordinator.unit_version, UNIT_VERSION_TO_REDACT
        ),
        "registers": async_redact_data(coordinator.data, REGISTERS_TO_REDACT),
    }
