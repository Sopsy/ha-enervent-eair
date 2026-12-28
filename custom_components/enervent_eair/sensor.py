"""Sensors of the Enervent ventilation unit."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.util import dt as dt_util

from .catalog import Register
from .coordinator import (
    ALARM_CLASS_A,
    ALARM_CLASS_B,
    ALARM_COUNT,
    POLL_TIME,
    EnerventCoordinator,
)
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 0

ALARM_STATUSES = {0: "inactive", 1: "acknowledged", 2: "active"}
NO_ALARM = "none"
OTHER_ALARM = "other"
PERCENTAGE_PRECISION = 1
EFFICIENCY_TOLERANCE = 2.0
EFFICIENCY_MIN_DELTA = 1.0


def _efficiency(
    raw: Any,
    fresh: Any,
    extract: Any,
    numerator_a: Any,
    numerator_b: Any,
) -> int | float | None:
    """Return EN 308 efficiency to 0.1% when it agrees with the unit register."""
    if raw is None:
        return None
    if fresh is None or extract is None or numerator_a is None or numerator_b is None:
        return int(raw)
    denom = float(extract) - float(fresh)
    if abs(denom) < EFFICIENCY_MIN_DELTA:
        return int(raw)
    calculated = (float(numerator_a) - float(numerator_b)) / denom * 100.0
    if (
        0.0 <= calculated <= 100.0
        and abs(calculated - float(raw)) <= EFFICIENCY_TOLERANCE
    ):
        return round(calculated, PERCENTAGE_PRECISION)
    return int(raw)


def _service_remaining(interval: Any, elapsed: Any) -> int | None:
    """Return days remaining until the service reminder (hreg 538 - hreg 710)."""
    if interval is None:
        return None
    if elapsed is None or int(elapsed) == 0xFFFF:
        return int(interval)
    return max(0, int(interval) - int(elapsed))


def _scale_precision(scale: float) -> int:
    """Return the decimal places implied by a scale factor < 1."""
    exponent = Decimal(str(scale)).normalize().as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def _normalize_year(raw_year: int) -> int:
    """Convert years-since-2000 (0..99) to a 4-digit year, keeping 4-digit years as-is."""
    return raw_year + 2000 if 0 <= raw_year < 100 else raw_year


def _decode_ipv4(values: Mapping[str, Any], key: str) -> str | None:
    """Decode two big-endian 16-bit holding registers as a dotted IPv4 address."""
    high = values.get(key)
    low = values.get(f"{key}.low")
    if high is None or low is None:
        return None
    hi = int(high)
    lo = int(low)
    return f"{(hi >> 8) & 0xFF}.{hi & 0xFF}.{(lo >> 8) & 0xFF}.{lo & 0xFF}"


def _decode_ascii(values: Mapping[str, Any], key: str, length: int) -> str | None:
    """Decode big-endian 16-bit holding registers into a null/0xFF-terminated ASCII string."""
    chars: list[str] = []
    for index in range(length):
        word = values.get(key if index == 0 else f"{key}.{index}")
        if word is None:
            return None
        val = int(word)
        for byte in ((val >> 8) & 0xFF, val & 0xFF):
            if byte in (0x00, 0xFF):
                return "".join(chars) or None
            if 32 <= byte <= 126:
                chars.append(chr(byte))
    return "".join(chars) or None


def _clock_offset(values: Mapping[str, Any], key: str) -> int | None:
    """Return how many minutes the unit's RTC is ahead of the poll time."""
    second = values.get(key)
    polled: datetime | None = values.get(POLL_TIME)
    minute = values.get(f"{key}.minute")
    hour = values.get(f"{key}.hour")
    day = values.get(f"{key}.day")
    month = values.get(f"{key}.month")
    raw_year = values.get(f"{key}.year")
    if (
        second is None
        or polled is None
        or minute is None
        or hour is None
        or day is None
        or month is None
        or raw_year is None
    ):
        return None
    try:
        clock = datetime(
            _normalize_year(int(raw_year)),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=dt_util.get_default_time_zone(),
        )
    except ValueError:
        return None
    polled_utc = polled.astimezone(UTC)
    alt = clock.replace(fold=1)
    off0, off1 = clock.utcoffset(), alt.utcoffset()
    if off0 != off1 and off0 is not None and off1 is not None:
        if off0 < off1:
            # Non-existent spring-forward gap: align to polled's side of the jump.
            clock = clock if polled.utcoffset() == off0 else alt
        elif abs(alt.astimezone(UTC) - polled_utc) < abs(
            clock.astimezone(UTC) - polled_utc
        ):
            clock = alt
    return round((clock.astimezone(UTC) - polled_utc).total_seconds() / 60)


class EnerventSensor(RegisterEntity, SensorEntity):
    """A holding register reading or derived alarm/clock sensor."""

    def __init__(self, coordinator: EnerventCoordinator, item: Register) -> None:
        """Apply the reading's unit and classes."""
        super().__init__(coordinator, item)
        self._attr_native_unit_of_measurement = item.unit
        self._attr_suggested_unit_of_measurement = item.suggested_unit
        if item.state_class:
            self._attr_state_class = SensorStateClass(item.state_class)
        if item.device_class:
            self._attr_device_class = SensorDeviceClass(item.device_class)
        if item.scale < 1:
            precision = _scale_precision(item.scale)
            self._attr_suggested_display_precision = (
                min(precision, PERCENTAGE_PRECISION) if item.unit == "%" else precision
            )
        if item.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(item.options.values())
        if item.kind == "clock":
            self._attr_suggested_display_precision = 0
        if item.kind in ("efficiency_supply", "efficiency_extract"):
            self._attr_suggested_display_precision = PERCENTAGE_PRECISION
        if item.kind == "alarms":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [
                NO_ALARM,
                *coordinator.catalog.alarms.values(),
                OTHER_ALARM,
            ]

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the backing registers were read."""
        if self.item.kind == "alarms":
            return (
                self.coordinator.last_update_success
                and self.reading(ALARM_CLASS_A) is not None
                and self.reading(ALARM_CLASS_B) is not None
            )
        return super().available

    @property
    @override
    def native_value(self) -> Any:
        """Return the reading, its enum option, clock offset or active alarm."""
        if self.item.kind == "alarm_log" and not self.raw:
            return None
        if self.item.options is not None:
            return self.item.options.get(self.raw)
        if self.item.kind == "clock":
            return _clock_offset(self.coordinator.data, self.item.key)
        if self.item.kind == "ipv4":
            return _decode_ipv4(self.coordinator.data, self.item.key)
        if self.item.kind == "ascii":
            return _decode_ascii(self.coordinator.data, self.item.key, self.item.length)
        if self.item.kind == "efficiency_supply":
            return _efficiency(
                self.raw,
                self.reading("fresh_air_temperature"),
                self.reading("extract_air_temperature"),
                self.reading("supply_air_after_hrc_temperature"),
                self.reading("fresh_air_temperature"),
            )
        if self.item.kind == "efficiency_extract":
            return _efficiency(
                self.raw,
                self.reading("fresh_air_temperature"),
                self.reading("extract_air_temperature"),
                self.reading("extract_air_temperature"),
                self.reading("exhaust_air_temperature"),
            )
        if self.item.kind == "service_remaining":
            return _service_remaining(
                self.raw, self.reading("service_reminder_elapsed")
            )
        if self.item.kind == "alarms":
            return self._alarm()
        return self.raw

    def _alarm(self) -> str:
        """Return the newest active alarm, or none."""
        if not (self.reading(ALARM_CLASS_A) or self.reading(ALARM_CLASS_B)):
            return NO_ALARM
        active = self.active_alarms()
        return active[0] if active else OTHER_ALARM

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """List active alarms and classes, or describe a logged alarm entry."""
        if self.item.kind == "alarms":
            return {
                "active_alarms": self.active_alarms(),
                "alarm_class_a": bool(self.reading(ALARM_CLASS_A)),
                "alarm_class_b": bool(self.reading(ALARM_CLASS_B)),
                "log_count": self.reading(ALARM_COUNT),
            }
        if self.item.kind != "alarm_log":
            return None
        if not self.raw:
            return None
        key = self.item.key
        stateclass = self.reading(f"{key}.stateclass")
        raw_year = self.reading(f"{key}.year")
        month = self.reading(f"{key}.month")
        day = self.reading(f"{key}.day")
        hour = self.reading(f"{key}.hour")
        minute = self.reading(f"{key}.minute")
        if (
            stateclass is None
            or raw_year is None
            or month is None
            or day is None
            or hour is None
            or minute is None
        ):
            return None
        status = ALARM_STATUSES.get(int(stateclass) & 0xFF)
        try:
            occurred: str | None = datetime(
                _normalize_year(int(raw_year)),
                int(month),
                int(day),
                int(hour),
                int(minute),
                tzinfo=dt_util.get_default_time_zone(),
            ).isoformat()
        except ValueError:
            occurred = None
        return {"status": status, "occurred": occurred}


async_setup_entry = register_platform("sensor", EnerventSensor)
