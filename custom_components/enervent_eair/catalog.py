"""Load the register catalog and describe its Modbus fields."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from modbus_connection.model import (
    CoilField,
    RegisterField,
    bit,
    bits,
    coil,
    gauge,
    integer,
)
import yaml

from homeassistant.core import HomeAssistant

from .const import FEATURE_IMPLIES

type Platform = Literal[
    "sensor",
    "binary_sensor",
    "number",
    "select",
    "switch",
    "button",
    "time",
    "none",
]
type Kind = Literal[
    "value",
    "time",
    "clock",
    "clock_set",
    "alarm_log",
    "alarms",
    "acknowledge_alarms",
    "clear_alarm_log",
    "filter_replaced",
    "service_remaining",
    "ipv4",
    "ascii",
    "efficiency_supply",
    "efficiency_extract",
]
type Space = Literal["holding", "coil"]
type FieldSpec = RegisterField[Any] | CoilField

# Alarm log entries (7 holding registers per slot starting at ALMTYPE):
# +0 type, +1 state/class, +2 year, +3 month, +4 day, +5 hour, +6 minute.
ALARM_LOG_FIELDS = {
    "stateclass": 1,
    "year": 2,
    "month": 3,
    "day": 4,
    "hour": 5,
    "minute": 6,
}
ALARM_LOG_SLOTS = 20
ALARM_LOG_BASE = 385
ALARM_LOG_STRIDE = 7

# Read-only RTC registers starting at hreg 37 (seconds).
CLOCK_READ_FIELDS = {
    "minute": 1,
    "hour": 2,
    "day": 3,
    "month": 4,
    "year": 5,
}
# Writable RTC registers starting at hreg 582 (minutes).
CLOCK_WRITE_FIELDS = {
    "hour": 1,
    "day": 2,
    "month": 3,
    "year": 4,
}
_EMPTY_MAP: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True, kw_only=True, slots=True)
class Register:
    """One catalog entry: a 0-based holding register or coil and its HA entity."""

    key: str
    address: int | None = None
    space: Space = "holding"
    read_only: bool = False
    bit: int | None = None
    bits: Sequence[int] | None = None
    platform: Platform = "sensor"
    kind: Kind = "value"
    name: str | None = None
    placeholders: Mapping[str, str] = _EMPTY_MAP
    scale: int | float = 1
    signed: bool = False
    minute: int | None = None
    length: int = 1
    options: Mapping[int, str] | None = None
    unit: str | None = None
    suggested_unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    category: Literal["config", "diagnostic"] | None = None
    min: int | float | None = None
    max: int | float | None = None
    step: int | float = 1
    nan: int | None = None
    enabled: bool = False
    slow: bool = False
    installer: bool = False
    volatile: bool = False
    occasional: bool = False
    feature: str | Sequence[str] | None = None
    controller: Literal["eair", "ewind"] | None = None

    @property
    def translation_key(self) -> str:
        """Return the translation key that names the entity."""
        return self.name or self.key

    def field_keys(self) -> tuple[str, ...]:
        """Return the coordinator keys this entry reads without building fields."""
        match self.kind:
            case "alarms" | "acknowledge_alarms" | "clear_alarm_log":
                return ()
            case "time":
                return (self.key, f"{self.key}.minute")
            case "alarm_log":
                return (self.key, *(f"{self.key}.{part}" for part in ALARM_LOG_FIELDS))
            case "clock":
                return (
                    self.key,
                    *(f"{self.key}.{part}" for part in CLOCK_READ_FIELDS),
                )
            case "clock_set":
                return (
                    self.key,
                    *(f"{self.key}.{part}" for part in CLOCK_WRITE_FIELDS),
                )
            case "ipv4":
                return (self.key, f"{self.key}.low")
            case "ascii":
                return (self.key, *(f"{self.key}.{i}" for i in range(1, self.length)))
        return (self.key,)

    def fields(self) -> dict[str, tuple[FieldSpec, Space]]:
        """Return the Modbus fields this entry reads, keyed for the coordinator."""
        if self.kind in ("alarms", "acknowledge_alarms", "clear_alarm_log"):
            return {}
        assert self.address is not None
        base = self.address
        writable = not self.read_only
        if self.space == "coil":
            return {self.key: (coil(base, writable=writable), "coil")}

        def word(offset: int = 0) -> RegisterField[Any]:
            return integer(
                base + offset,
                signed=self.signed,
                nan=self.nan,
                writable=writable,
            )

        match self.kind:
            case "time":
                assert self.minute is not None
                minute = integer(self.minute, signed=False, writable=writable)
                return {
                    self.key: (word(), "holding"),
                    f"{self.key}.minute": (minute, "holding"),
                }
            case "alarm_log":
                return {self.key: (word(), "holding")} | {
                    f"{self.key}.{part}": (word(offset), "holding")
                    for part, offset in ALARM_LOG_FIELDS.items()
                }
            case "clock":
                return {self.key: (word(), "holding")} | {
                    f"{self.key}.{part}": (word(offset), "holding")
                    for part, offset in CLOCK_READ_FIELDS.items()
                }
            case "clock_set":
                return {self.key: (word(), "holding")} | {
                    f"{self.key}.{part}": (word(offset), "holding")
                    for part, offset in CLOCK_WRITE_FIELDS.items()
                }
            case "ipv4":
                return {
                    self.key: (word(), "holding"),
                    f"{self.key}.low": (word(1), "holding"),
                }
            case "ascii":
                return {self.key: (word(), "holding")} | {
                    f"{self.key}.{i}": (word(i), "holding")
                    for i in range(1, self.length)
                }
        value: RegisterField[Any]
        if self.bit is not None:
            value = bit(self.address, self.bit, writable=writable)
        elif self.bits is not None:
            value = bits(self.address, self.bits[0], self.bits[1], writable=writable)
        elif self.scale != 1:
            value = gauge(
                self.address,
                self.scale,
                signed=self.signed,
                nan=self.nan,
                writable=writable,
            )
        else:
            value = word()
        return {self.key: (value, "holding")}


@dataclass(frozen=True, kw_only=True, slots=True)
class Detection:
    """Registers or coils that indicate an optional feature is installed."""

    addresses: Sequence[int]
    space: Space = "holding"
    signed: bool = False
    values: Sequence[int] | None = None
    min_value: int | None = None
    max_value: int | None = None
    exclude: Sequence[int] | None = None

    def fields(self, feature: str) -> dict[str, tuple[FieldSpec, Space]]:
        """Return the fields to read, keyed by feature and address."""
        if self.space == "coil":
            return {
                f"{feature}.{address}": (coil(address), "coil")
                for address in self.addresses
            }
        return {
            f"{feature}.{address}": (integer(address, signed=self.signed), "holding")
            for address in self.addresses
        }

    def found(self, feature: str, values: Mapping[str, Any]) -> bool:
        """Tell whether the values read from ``fields`` show the feature."""
        for address in self.addresses:
            key = f"{feature}.{address}"
            if key not in values:
                continue
            val = values[key]
            if self.exclude is not None and val in self.exclude:
                continue
            if self.values is not None:
                if val in self.values:
                    return True
            elif self.min_value is not None or self.max_value is not None:
                if (
                    isinstance(val, int)
                    and not isinstance(val, bool)
                    and (self.min_value is None or val >= self.min_value)
                    and (self.max_value is None or val <= self.max_value)
                ):
                    return True
            elif bool(val):
                return True
        return False


@dataclass(frozen=True, slots=True)
class Catalog:
    """The registers, coils and alarm codes that apply to one unit."""

    entities: dict[str, Register]
    alarms: Mapping[int, str]
    detect: Mapping[str, Detection] = MappingProxyType({})

    def for_unit(self, controller: str, features: Collection[str]) -> Catalog:
        """Keep the entries that the unit's controller and installed features have."""
        installed = set(features)
        for feature in list(installed):
            installed.update(FEATURE_IMPLIES.get(feature, ()))

        def applies(item: Register) -> bool:
            needs = (item.feature,) if isinstance(item.feature, str) else item.feature
            return item.controller in (None, controller) and (
                not needs or all(feature in installed for feature in needs)
            )

        return Catalog(
            {key: item for key, item in self.entities.items() if applies(item)},
            self.alarms,
        )


def _register(key: str, row: dict[str, Any]) -> Register:
    platform: Platform = row.get("platform") or (
        ("binary_sensor" if row.get("read_only") else "switch")
        if row.get("space") == "coil"
        else "binary_sensor"
        if row.get("bit") is not None
        else "sensor"
        if row.get("read_only")
        else "select"
        if row.get("options")
        else "number"
    )
    return Register(**{**row, "key": key, "platform": platform})


_YAML_LOADER: type[yaml.SafeLoader | yaml.CSafeLoader] = getattr(
    yaml, "CSafeLoader", yaml.SafeLoader
)


@cache
def load_catalog() -> Catalog:
    """Load the bundled register catalog."""
    with Path(__file__).with_name("registers.yaml").open(encoding="utf-8") as file:
        document = yaml.load(file, Loader=_YAML_LOADER)
    return Catalog(
        {key: _register(key, row) for key, row in document["entities"].items()},
        MappingProxyType(dict(document["alarms"])),
        MappingProxyType(
            {key: Detection(**row) for key, row in document["detect"].items()}
        ),
    )


async def async_load_catalog(hass: HomeAssistant) -> Catalog:
    """Return the bundled register catalog, loading off the event loop once."""
    if load_catalog.cache_info().currsize:
        return load_catalog()
    return await hass.async_add_executor_job(load_catalog)
