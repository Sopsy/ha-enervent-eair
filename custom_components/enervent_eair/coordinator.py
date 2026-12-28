"""Poll the holding registers and coils that enabled entities present."""

import asyncio
from collections.abc import (
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
import logging
from time import monotonic
from typing import Any, override

from modbus_connection import (
    GatewayPathUnavailableError,
    GatewayTargetError,
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusConnectionError,
    ModbusError,
    ModbusTimeoutError,
    ModbusUnit,
    ReadBlock,
)
from modbus_connection.model import (
    CoilField,
    ManualComponent,
    PackedBitsField,
    integer,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .catalog import (
    ALARM_LOG_BASE,
    ALARM_LOG_SLOTS,
    ALARM_LOG_STRIDE,
    Catalog,
    FieldSpec,
    Platform,
    Register,
    Space,
)
from .const import (
    CONF_ALLOW_WRITES,
    CONF_CONTROLLER,
    CONF_INSTALLER,
    DOMAIN,
    SCAN_INTERVAL,
)
from .identity import async_read_unit_version, describe

_LOGGER = logging.getLogger(__name__)

# Always read, so every poll checks the link (HREG_MODE, hreg 44).
PROBE = "mode"
ALARM_CLASS_A = "alarm_class_a"
ALARM_CLASS_B = "alarm_class_b"
ALARM_COUNT = "alarm_count"
# Ask for this key to also read active alarm codes from the alarm log when raised.
ACTIVE_ALARMS = "active_alarms"
# Captured when a poll reads RTC registers, so clock_offset stays stable between polls.
POLL_TIME = "poll_time"
# Alarm state values in the low byte of HREG_ALARM*_STATECLASS.
ALARM_STATE_ACKED = 1
ALARM_STATE_ON = 2
ALARM_RAISED_STATES = (ALARM_STATE_ON, ALARM_STATE_ACKED)
# Read only adjacent registers on fallback and one-shot reads.
MAX_GAP = 1
# Bridge moderate gaps on live Modbus polls, falling back permanently to MAX_GAP on 0x01/0x02.
LIVE_MAX_GAP = 50
# Alarm log entries are contiguous (stride 7); bridging reads 20 entries in 2 requests.
SLOW_MAX_GAP = 2
# Enervent eAir MD Modbus TCP caps FC03 at 123 registers (124+ times out).
MAX_SPAN = 120
# Poll this many seconds after a write, as writes change what sensors show.
REFRESH_DELAY = 1
# Slow-changing registers (alarm history, service reminder) refresh on startup,
# on alarm or service writes, and at this cadence.
SLOW_POLL_INTERVAL = 300.0
_SERVICE_WRITE_MIRRORS: dict[str, tuple[str, ...]] = {
    "service_reminder_interval": ("service_reminder_days",),
    "filter_replaced": ("service_reminder_elapsed",),
}
# Coils whose state is mirrored in HREG_MODE status bits.
_COIL_MODE_MIRRORS: dict[str, str] = {
    "stop": "stopped_by_request",
    "away": "away_active",
    "away_long": "away_active",
    "manual_boost": "manual_boost_active",
    "overpressure": "overpressure_active",
    "max_heating": "max_heating_active",
    "max_cooling": "max_cooling_active",
}
# Optional slow registers dropped automatically if older firmware rejects them (0x01/0x02).
_OPTIONAL_SLOW_KEYS: frozenset[str] = frozenset({"service_reminder_elapsed"})
# Enervent MD returns 0x01 (IllegalFunction) outside its map; standard Modbus uses 0x02.
_UNSUPPORTED_REGISTER_ERRORS = (IllegalDataAddressError, IllegalFunctionError)
_MISSING = object()
_UNREACHABLE_ERRORS = (
    ModbusConnectionError,
    ModbusTimeoutError,
    GatewayTargetError,
    GatewayPathUnavailableError,
)

# Composite entity register dependencies (filtered to keys present in the unit catalog).
CLIMATE_KEYS = (
    "supply_air_temperature",
    "extract_air_humidity",
    "temperature_setpoint",
    "mode",
    "stopped_by_alarm",
    "stopped_by_request",
    "away_active",
    "manual_boost_active",
    "overpressure_active",
    "max_heating_active",
    "max_cooling_active",
    "temperature_control_step",
    "temperature_controller_output",
    "supply_fan_speed",
    "extract_fan_speed",
    "stop",
    "away",
    "away_long",
    "overpressure",
    "manual_boost",
    "silent_mode",
    "max_heating",
    "max_cooling",
    "heating_enabled",
    "cooling_enabled",
    "after_heater_active",
)
FAN_KEYS = (
    "mode",
    "stopped_by_alarm",
    "stopped_by_request",
    "away_active",
    "manual_boost_active",
    "overpressure_active",
    "stop",
    "away",
    "away_long",
    "overpressure",
    "manual_boost",
    "silent_mode",
    "max_heating",
    "max_cooling",
)
COMPOSITE_ENTITIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("climate", "climate", CLIMATE_KEYS),
    ("fan", "fan", FAN_KEYS),
)

type EnerventConfigEntry = ConfigEntry[EnerventCoordinator]


def unique_id(entry: ConfigEntry, key: str) -> str:
    """Return the unique ID of an entity of the entry."""
    return f"{entry.unique_id or entry.entry_id}_{key}"


def register_keys(item: Register) -> tuple[str, ...]:
    """Return the coordinator keys read by an entity presenting ``item``."""
    # Buttons are commands or read live on press; none need periodic polling.
    if item.platform == "button":
        return ()
    keys = [*item.field_keys()]
    if item.kind == "alarms":
        keys += [ALARM_CLASS_A, ALARM_CLASS_B, ALARM_COUNT, ACTIVE_ALARMS]
    elif item.kind == "clock":
        keys.append(POLL_TIME)
    elif item.kind == "efficiency_supply":
        keys += [
            "fresh_air_temperature",
            "supply_air_after_hrc_temperature",
            "extract_air_temperature",
        ]
    elif item.kind == "efficiency_extract":
        keys += [
            "fresh_air_temperature",
            "exhaust_air_temperature",
            "extract_air_temperature",
        ]
    elif item.kind == "service_remaining":
        keys.append("service_reminder_elapsed")
    return tuple(keys)


def _add_to_component(
    component: ManualComponent, key: str, field: FieldSpec, space: Space
) -> None:
    """Add a holding register or coil field to a ManualComponent."""
    if isinstance(field, CoilField):
        component.add(key, field)
    else:
        assert space == "holding"
        component.add(key, field, space="holding")


class _BridgedModbusComponent:
    """ManualComponent that bridges small gaps and drops unsupported optional keys on 0x01/0x02."""

    __slots__ = (
        "_component",
        "_fields",
        "_gap",
        "_optional",
        "_unit",
        "_unsupported",
    )

    def __init__(
        self,
        unit: ModbusUnit,
        *,
        max_gap: int,
        optional: frozenset[str] = frozenset(),
    ) -> None:
        self._unit = unit
        self._gap = max_gap
        self._optional = optional
        self._unsupported: set[str] = set()
        self._fields: dict[str, tuple[FieldSpec, Space]] = {}
        self._component = ManualComponent(unit, max_gap=max_gap, max_span=MAX_SPAN)

    def add(self, key: str, field: FieldSpec, *, space: Space = "holding") -> None:
        if key in self._unsupported:
            return
        self._fields[key] = (field, space)
        _add_to_component(self._component, key, field, space)

    def remove(self, key: str) -> None:
        if self._fields.pop(key, None) is not None:
            self._component.remove(key)

    def _has_gap(self, block: ReadBlock) -> bool:
        end = block.address + block.count
        covered = {
            address
            for field, space in self._fields.values()
            if space == block.space
            for address in range(field.address, field.address + field.count)
            if block.address <= address < end
        }
        return len(covered) < block.count

    def _optional_in_block(self, block: ReadBlock | None) -> list[str]:
        if not self._optional:
            return []
        if block is None:
            return [key for key in self._fields if key in self._optional]
        end = block.address + block.count
        return [
            key
            for key, (field, space) in self._fields.items()
            if key in self._optional
            and space == block.space
            and field.address < end
            and field.address + field.count > block.address
        ]

    def _rebuild(self, gap: int) -> ManualComponent:
        rebuilt = ManualComponent(self._unit, max_gap=gap, max_span=MAX_SPAN)
        for key, (field, space) in self._fields.items():
            _add_to_component(rebuilt, key, field, space)
        return rebuilt

    async def async_update(self, *, notify: bool = False) -> dict[str, Any]:
        while True:
            try:
                return await self._component.async_update(notify=notify)
            except _UNSUPPORTED_REGISTER_ERRORS as err:
                active_err = err
                if self._gap > MAX_GAP and (
                    err.block is None or self._has_gap(err.block)
                ):
                    rebuilt = self._rebuild(MAX_GAP)
                    try:
                        result = await rebuilt.async_update(notify=notify)
                    except _UNSUPPORTED_REGISTER_ERRORS as retry_err:
                        active_err = retry_err
                    else:
                        _LOGGER.debug(
                            "Disabling Modbus gap bridging (max_gap=%s -> %s) after %s",
                            self._gap,
                            MAX_GAP,
                            type(err).__name__,
                        )
                        self._gap = MAX_GAP
                        self._component = rebuilt
                        return result
                drop = self._optional_in_block(active_err.block)
                if not drop:
                    if active_err is err:
                        raise
                    raise active_err from None
                for key in drop:
                    self._unsupported.add(key)
                    self.remove(key)
                _LOGGER.debug(
                    "Dropping unsupported optional Modbus registers %s after %s",
                    drop,
                    type(active_err).__name__,
                )


async def async_read_fields(
    unit: ModbusUnit, fields: Mapping[str, tuple[FieldSpec, Space]]
) -> dict[str, Any]:
    """Read fields once with adjacent-only block planning."""
    component = ManualComponent(unit, max_gap=MAX_GAP, max_span=MAX_SPAN)
    for key, (field, space) in fields.items():
        _add_to_component(component, key, field, space)
    return await component.async_update(notify=False)


def _update_failed(err: ModbusError) -> UpdateFailed:
    exc_type = (
        UpdateFailedUnreachable
        if isinstance(err, _UNREACHABLE_ERRORS)
        else UpdateFailed
    )
    return exc_type(
        translation_domain=DOMAIN,
        translation_key="update_failed",
        translation_placeholders={"error": str(err)},
    )


class WriteBatch:
    """Read and write registers or coils under one coordinator I/O lock."""

    __slots__ = ("_coordinator", "updates", "wrote")

    def __init__(self, coordinator: EnerventCoordinator) -> None:
        """Bind the batch to ``coordinator``."""
        self._coordinator = coordinator
        self.updates: dict[str, Any] = {}
        self.wrote = False

    async def read(
        self, keys: Iterable[str], *, optional: bool = False
    ) -> dict[str, Any]:
        """Read catalog keys while holding the coordinator's I/O lock."""
        coord = self._coordinator
        try:
            return await async_read_fields(
                coord.unit, {key: coord.field(key) for key in keys}
            )
        except ModbusError as err:
            if optional and isinstance(err, _UNSUPPORTED_REGISTER_ERRORS):
                return {}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def read_alarm_slots(self) -> list[tuple[int, int, int]]:
        """Read (stateclass_address, alarm_type, state) for all 20 alarm log slots."""
        coord = self._coordinator
        slots: list[tuple[int, int, int]] = []
        try:
            raw = await coord.async_read_alarm_status_words()
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        for index in range(ALARM_LOG_SLOTS):
            alarm_type = int(raw.get(f"slot_{index}_type", 0))
            stateclass = int(raw.get(f"slot_{index}_stateclass", 0))
            state_addr = ALARM_LOG_BASE + index * ALARM_LOG_STRIDE + 1
            slots.append((state_addr, alarm_type, stateclass & 0xFF))
        return slots

    async def read_raw_registers(self, address: int, count: int) -> list[int]:
        """Read contiguous raw holding registers while holding the I/O lock."""
        coord = self._coordinator
        try:
            return await coord.unit.read_holding_registers(address, count)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def write_raw_register(self, address: int, value: int) -> None:
        """Write one raw holding register address (for alarm actions)."""
        coord = self._coordinator
        try:
            await coord.unit.write_register(address, int(value) & 0xFFFF)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        coord.invalidate_slow()
        self.wrote = True

    async def write(self, key: str, value: Any, *, volatile: bool = False) -> None:
        """Write one holding register or coil."""
        coord = self._coordinator
        coord.check_writable(key, volatile=volatile)
        field, _ = coord.field(key)
        if isinstance(field, CoilField):
            flag = bool(value)
            try:
                await coord.unit.write_coil(field.address, flag)
            except ModbusError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            self.wrote = True
            coord.record_write(key, field, flag, self.updates)
            return
        assert not isinstance(field, PackedBitsField)
        words = field.encode(value)
        try:
            await coord.unit.write_register(field.address, words[0])
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.wrote = True
        coord.record_write(key, field, words, self.updates)

    async def write_registers(
        self,
        start_key: str,
        values: Sequence[int],
        *,
        keys: Sequence[str] = (),
        volatile: bool = False,
    ) -> None:
        """Write contiguous holding registers in one FC16 Modbus request."""
        coord = self._coordinator
        coord.check_writable(start_key, volatile=volatile)
        field, _ = coord.field(start_key)
        assert not isinstance(field, CoilField)
        words = [int(value) & 0xFFFF for value in values]
        try:
            await coord.unit.write_registers(field.address, words)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.wrote = True
        if keys:
            for key, word in zip(keys, words, strict=True):
                coord.record_write(key, coord.field(key)[0], [word], self.updates)


class EnerventCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Read the registers and coils entities listen to and write their settings."""

    config_entry: EnerventConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EnerventConfigEntry,
        unit: ModbusUnit,
        catalog: Catalog,
    ) -> None:
        """Prepare lazy register and coil polling for the ventilation unit."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=SCAN_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_DELAY, immediate=False
            ),
        )
        self.catalog = catalog
        self.unit = unit
        self.unit_version: dict[str, Any] = {}
        self.device_entry: dr.AnyDeviceEntry | None = None
        self._visible_by_platform: dict[Platform, tuple[Register, ...]] = {}
        self._fields: dict[str, tuple[FieldSpec, Space]] = {}
        self._poll = _BridgedModbusComponent(unit, max_gap=LIVE_MAX_GAP)
        self._alarms: _BridgedModbusComponent | None = None
        self._slow: _BridgedModbusComponent | None = None
        self._io_lock = asyncio.Lock()
        self._polled: set[str] = set()
        self._polled_slow: set[str] = set()
        self._slow_data: dict[str, Any] = {}
        self._slow_polled: float | None = None
        self._needs_alarms = False
        self._needs_poll_time = False
        self._has_alarm_logs = False
        self._alarm_digest: tuple[tuple[Any, Any], ...] | None = None
        self._initial_keys: set[str] | None = None
        self._subscriptions_dirty = False
        self._listener_seq = 0
        self._key_listeners: dict[str, dict[int, CALLBACK_TYPE]] = {}
        self._all_listeners: dict[int, CALLBACK_TYPE] = {}
        self._previous_data: dict[str, Any] | None = None
        self._previous_success = False

    def _owner(self, key: str) -> Register | None:
        """Return the catalog entry owning ``key`` (or ``None`` for synthetic keys)."""
        return self.catalog.entities.get(key.partition(".")[0])

    def field(self, key: str) -> tuple[FieldSpec, Space]:
        """Materialize and return the Modbus field specification for ``key``."""
        if key not in self._fields:
            owner = self._owner(key)
            assert owner is not None
            self._fields.update(owner.fields())
        return self._fields[key]

    def present_keys(self, keys: Iterable[str]) -> tuple[str, ...]:
        """Filter ``keys`` to those owned by entities in this unit's catalog."""
        return tuple(key for key in keys if self._owner(key) is not None)

    def _ensure_alarms(self) -> _BridgedModbusComponent:
        """Create the alarm-log scanner component on first active alarm."""
        if self._alarms is None:
            component = _BridgedModbusComponent(self.unit, max_gap=ALARM_LOG_STRIDE)
            for index in range(ALARM_LOG_SLOTS):
                base = ALARM_LOG_BASE + index * ALARM_LOG_STRIDE
                component.add(
                    f"slot_{index}_type", integer(base, signed=False), space="holding"
                )
                component.add(
                    f"slot_{index}_stateclass",
                    integer(base + 1, signed=False),
                    space="holding",
                )
            self._alarms = component
        return self._alarms

    async def async_read_alarm_status_words(self) -> dict[str, Any]:
        """Read ALMTYPE and STATECLASS for all 20 alarm log entries."""
        return await self._ensure_alarms().async_update(notify=False)

    def _sync_component(
        self,
        component: _BridgedModbusComponent,
        current: set[str],
        target: set[str],
    ) -> set[str]:
        """Keep ``component`` subscribed to exactly ``target`` keys."""
        if target != current:
            for key in current - target:
                component.remove(key)
            for key in target - current:
                field, space = self.field(key)
                component.add(key, field, space=space)
        return target

    @property
    def writes_allowed(self) -> bool:
        """Return whether changing persistent settings is allowed."""
        return bool(self.config_entry.options.get(CONF_ALLOW_WRITES, False))

    def _build_visible_by_platform(self) -> dict[Platform, tuple[Register, ...]]:
        """Group visible catalog entries by platform once per setup."""
        installer = self.config_entry.options.get(CONF_INSTALLER, False)
        grouped: dict[Platform, list[Register]] = {}
        for item in self.catalog.entities.values():
            if item.platform != "none" and (installer or not item.installer):
                grouped.setdefault(item.platform, []).append(item)
        return {platform: tuple(items) for platform, items in grouped.items()}

    def visible_for_platform(self, platform: Platform) -> tuple[Register, ...]:
        """Return visible catalog entries for ``platform``."""
        return self._visible_by_platform.get(platform, ())

    def entity_unique_ids(self) -> set[str]:
        """Return the unique IDs of every entity the entry creates."""
        entry = self.config_entry
        ids = {
            unique_id(entry, item.key)
            for items in self._visible_by_platform.values()
            for item in items
        }
        for _, key, _ in COMPOSITE_ENTITIES:
            ids.add(unique_id(entry, key))
        return ids

    def _compute_initial_keys(self) -> set[str]:
        """Return the keys of entities that will be enabled on platform setup."""
        registry = er.async_get(self.hass)
        entry = self.config_entry
        wanted: set[str] = {PROBE}

        def is_enabled(platform: str, key: str, default: bool) -> bool:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, unique_id(entry, key)
            )
            if entity_id is None:
                return default and not entry.pref_disable_new_entities
            reg_entry = registry.async_get(entity_id)
            return reg_entry is None or not reg_entry.disabled

        for platform, key, keys in COMPOSITE_ENTITIES:
            if is_enabled(platform, key, True):
                wanted.update(self.present_keys(keys))
        for platform, items in self._visible_by_platform.items():
            for item in items:
                if is_enabled(platform, item.key, item.enabled):
                    wanted.update(register_keys(item))
        return wanted

    @override
    async def _async_setup(self) -> None:
        """Describe the unit, register its device once, and plan the initial poll."""
        try:
            version = await async_read_unit_version(self.unit)
        except ModbusError as err:
            raise _update_failed(err) from err
        self.unit_version = version
        self._visible_by_platform = self._build_visible_by_platform()
        self._initial_keys = self._compute_initial_keys()
        entry = self.config_entry
        device_info = describe(
            DeviceInfo(
                identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
                manufacturer="Enervent",
                name=entry.title,
            ),
            entry.data[CONF_CONTROLLER],
            version,
        )
        self.device_entry = dr.async_get(self.hass).async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            device_info=device_info,
        )

    @callback
    @override
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Index listeners by subscribed register keys for O(changed) dispatch."""
        unsub = super().async_add_listener(update_callback, context)
        self._listener_seq += 1
        lid = self._listener_seq
        if isinstance(context, tuple):
            if context:
                for key in context:
                    self._key_listeners.setdefault(key, {})[lid] = update_callback
                self._subscriptions_dirty = True
        else:
            self._all_listeners[lid] = update_callback

        @callback
        def _remove() -> None:
            unsub()
            if isinstance(context, tuple):
                if context:
                    for key in context:
                        if bucket := self._key_listeners.get(key):
                            bucket.pop(lid, None)
                            if not bucket:
                                del self._key_listeners[key]
                    self._subscriptions_dirty = True
            else:
                self._all_listeners.pop(lid, None)

        return _remove

    def _sync_subscriptions(self) -> None:
        """Sync polling components when subscribed entity keys changed."""
        if self._initial_keys is not None:
            wanted: Iterable[str] = self._initial_keys
            self._initial_keys = None
        elif self._subscriptions_dirty:
            wanted = (PROBE, *self._key_listeners)
            self._subscriptions_dirty = False
        else:
            return
        live: set[str] = set()
        slow: set[str] = set()
        needs_alarms = False
        needs_poll_time = False
        has_alarm_logs = False
        for key in wanted:
            if key == ACTIVE_ALARMS:
                needs_alarms = True
            elif key == POLL_TIME:
                needs_poll_time = True
            elif (owner := self._owner(key)) is not None:
                if owner.slow:
                    slow.add(key)
                    if owner.kind == "alarm_log":
                        has_alarm_logs = True
                else:
                    live.add(key)
        self._needs_alarms = needs_alarms
        self._needs_poll_time = needs_poll_time
        self._has_alarm_logs = has_alarm_logs
        self._polled = self._sync_component(self._poll, self._polled, live)
        if slow:
            if self._slow is None:
                self._slow = _BridgedModbusComponent(
                    self.unit, max_gap=SLOW_MAX_GAP, optional=_OPTIONAL_SLOW_KEYS
                )
            if slow != self._polled_slow:
                if slow - self._polled_slow:
                    self._slow_polled = None
                self._slow_data = {
                    key: value for key, value in self._slow_data.items() if key in slow
                }
            self._polled_slow = self._sync_component(
                self._slow, self._polled_slow, slow
            )
        else:
            self._slow = None
            self._polled_slow = set()
            self._slow_data = {}
            self._slow_polled = None

    @callback
    @override
    def async_update_listeners(self) -> None:
        """Notify only listeners whose subscribed keys changed."""
        prev = self._previous_data
        curr = self.data
        success = self.last_update_success
        prev_success = self._previous_success
        self._previous_data = curr
        self._previous_success = success
        if prev is None or not success or not prev_success:
            super().async_update_listeners()
            return
        if prev == curr:
            return
        changed = [
            key for key, value in curr.items() if prev.get(key, _MISSING) != value
        ]
        if prev.keys() != curr.keys():
            changed.extend(prev.keys() - curr.keys())
        targets: dict[int, CALLBACK_TYPE] = {}
        key_listeners = self._key_listeners
        for key in changed:
            if bucket := key_listeners.get(key):
                targets.update(bucket)
        if self._all_listeners:
            targets.update(self._all_listeners)
        if not targets:
            return
        ordered = (
            targets.values()
            if len(targets) == 1
            else (cb for _, cb in sorted(targets.items()))
        )
        for update_callback in ordered:
            try:
                update_callback()
            except Exception:
                self.logger.exception(
                    "Unexpected error updating listener %s for %s",
                    id(update_callback),
                    self.name,
                )

    def _active_alarms_from(self, raw: Mapping[str, Any] | None) -> list[str]:
        """Extract raised alarm keys from alarm log words, unacknowledged first."""
        if raw is None:
            return []
        unacked: list[str] = []
        acked: list[str] = []
        alarms = self.catalog.alarms
        for index in range(ALARM_LOG_SLOTS):
            alarm_type = raw.get(f"slot_{index}_type")
            stateclass = raw.get(f"slot_{index}_stateclass")
            if alarm_type is None or stateclass is None:
                continue
            state = int(stateclass) & 0xFF
            if state not in ALARM_RAISED_STATES:
                continue
            name = alarms.get(int(alarm_type))
            if name is None:
                continue
            if state == ALARM_STATE_ON:
                if name not in unacked:
                    unacked.append(name)
                    if name in acked:
                        acked.remove(name)
            elif name not in unacked and name not in acked:
                acked.append(name)
        return [*unacked, *acked]

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        """Read the polled registers/coils, active alarms, and due slow registers."""
        async with self._io_lock:
            self._sync_subscriptions()
            prev = self._previous_data
            now = monotonic()
            has_slow = self._slow is not None
            slow_due = has_slow and (
                not self._previous_success
                or prev is None
                or self._slow_polled is None
                or now - self._slow_polled >= SLOW_POLL_INTERVAL
            )
            try:
                data = await self._poll.async_update(notify=False)
                if self._needs_poll_time:
                    data[POLL_TIME] = dt_util.now()
                any_alarm = bool(data.get(ALARM_CLASS_A) or data.get(ALARM_CLASS_B))
                alarm_digest: tuple[tuple[Any, Any], ...] | None = None
                if self._needs_alarms:
                    raw_alarms = (
                        await self.async_read_alarm_status_words()
                        if any_alarm
                        else None
                    )
                    if raw_alarms is not None:
                        alarm_digest = tuple(
                            (
                                raw_alarms.get(f"slot_{index}_type"),
                                raw_alarms.get(f"slot_{index}_stateclass"),
                            )
                            for index in range(ALARM_LOG_SLOTS)
                        )
                    data[ACTIVE_ALARMS] = self._active_alarms_from(raw_alarms)
                if has_slow:
                    alarm_changed = (
                        self._has_alarm_logs
                        and prev is not None
                        and (
                            data.get(ALARM_CLASS_A) != prev.get(ALARM_CLASS_A)
                            or data.get(ALARM_CLASS_B) != prev.get(ALARM_CLASS_B)
                            or data.get(ALARM_COUNT) != prev.get(ALARM_COUNT)
                            or (
                                self._needs_alarms
                                and alarm_digest != self._alarm_digest
                            )
                        )
                    )
                    if slow_due or alarm_changed:
                        assert self._slow is not None
                        self._slow_data = await self._slow.async_update(notify=False)
                        self._slow_polled = now
                    data |= self._slow_data
                if self._needs_alarms:
                    self._alarm_digest = alarm_digest
            except ModbusError as err:
                raise _update_failed(err) from err
            return data

    def check_writable(self, key: str, *, volatile: bool) -> None:
        """Raise ServiceValidationError if writing ``key`` wears memory while off."""
        owner = self._owner(key)
        assert owner is not None
        if not (volatile or owner.volatile or owner.occasional or self.writes_allowed):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="writes_disabled"
            )

    def invalidate_slow(self) -> None:
        """Force slow-polled registers (alarm history, service timer) to refresh next."""
        self._slow_polled = None

    def record_write(
        self,
        key: str,
        field: FieldSpec,
        written: list[int] | bool,
        updates: dict[str, Any],
    ) -> None:
        """Record optimistic state updates and slow-poll invalidation after a write."""
        if mirrors := _SERVICE_WRITE_MIRRORS.get(key):
            self._slow_polled = None
            assert not isinstance(field, CoilField)
            assert isinstance(written, list)
            decoded = field.decode(written)
            for target in mirrors:
                if target in self._polled_slow:
                    updates[target] = decoded
        if key in self._polled_slow:
            self._slow_polled = None
        if key in self._polled or key in self._polled_slow:
            if isinstance(field, CoilField):
                flag = bool(written)
                updates[key] = flag
                if (mirror := _COIL_MODE_MIRRORS.get(key)) and mirror in self._polled:
                    updates[mirror] = flag or any(
                        bool(updates.get(other, self.data.get(other)))
                        for other, target in _COIL_MODE_MIRRORS.items()
                        if target == mirror and other != key
                    )
            else:
                assert isinstance(written, list)
                updates[key] = field.decode(written)

    async def async_write(
        self,
        key: str,
        value: Any,
        *,
        volatile: bool = False,
    ) -> None:
        """Write one setting, unless it is persistent and writes are off."""
        await self.async_write_many([(key, value)], volatile=volatile)

    async def async_write_many(
        self,
        writes: Sequence[tuple[str, Any]],
        *,
        volatile: bool = False,
    ) -> None:
        """Write settings in order, checking permissions upfront."""
        for key, _ in writes:
            self.check_writable(key, volatile=volatile)
        async with self.async_write_batch() as batch:
            for key, value in writes:
                await batch.write(key, value, volatile=volatile)

    async def async_write_planned(
        self,
        plan: Callable[[], Sequence[tuple[str, Any]]],
        *,
        volatile: bool = False,
    ) -> None:
        """Compute and write settings under one I/O lock against fresh state."""
        async with self.async_write_batch() as batch:
            writes = plan()
            if not writes:
                return
            for key, _ in writes:
                self.check_writable(key, volatile=volatile)
            for key, value in writes:
                await batch.write(key, value, volatile=volatile)

    @asynccontextmanager
    async def async_write_batch(self) -> AsyncIterator[WriteBatch]:
        """Serialize reads and writes under one I/O lock and refresh after."""
        batch = WriteBatch(self)
        try:
            async with self._io_lock:
                yield batch
                if batch.updates and self.last_update_success:
                    self.data = self.data | batch.updates
                    self.async_update_listeners()
        finally:
            if batch.wrote:
                await self.async_request_refresh()
