"""Constants for the Enervent eAir & eWind integration."""

from datetime import timedelta
from typing import Literal

DOMAIN = "enervent_eair"

CONF_TRANSPORT = "transport"
CONF_UNIT_ID = "unit_id"
CONF_BAUDRATE = "baudrate"
CONF_PARITY = "parity"
CONF_CONTROLLER = "controller"
CONF_FEATURES = "features"
CONF_INSTALLER = "installer"
CONF_ALLOW_WRITES = "allow_writes"

TRANSPORT_TCP = "modbus_tcp"
TRANSPORT_SERIAL = "modbus_serial"
TRANSPORTS = (TRANSPORT_TCP, TRANSPORT_SERIAL)
# Parity as stored in the entry, and the letter the serial link takes.
PARITIES: dict[str, Literal["N", "E"]] = {"none": "N", "even": "E"}

CONTROLLERS = ("eair", "ewind")
CONTROLLER_LABELS = {"eair": "eAir", "ewind": "eWind"}

FEATURES = (
    "heater",
    "water_heater",
    "preheater",
    "cooler",
    "heat_pump",
    "dehumidification",
    "room_sensor",
    "filter_pressure",
    "circulation_fan",
    "external_sensors",
    "cooker_hood",
    "vacuum_cleaner",
    "board_io",
    "week_schedule",
    "alarm_history",
)
# Composite hardware options also enable the base capabilities they include.
FEATURE_IMPLIES: dict[str, tuple[str, ...]] = {
    "heat_pump": ("cooler",),
}
DEFAULT_FEATURES = ("heater",)

SCAN_INTERVAL = timedelta(seconds=10)
