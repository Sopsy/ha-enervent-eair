"""Commands of the Enervent ventilation unit."""

import asyncio
from datetime import timedelta
from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .catalog import ALARM_LOG_BASE, ALARM_LOG_SLOTS, ALARM_LOG_STRIDE
from .const import DOMAIN
from .coordinator import ALARM_COUNT, ALARM_STATE_ACKED, ALARM_STATE_ON
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 1

# HREG_C_MIN_RTC..HREG_C_YEAR_RTC have minute precision and leave hreg 37
# (seconds) untouched; round against the unit's seconds counter and pause
# past an imminent :58..:59 rollover so it cannot increment the minute mid-write.
CLOCK_ROUND = timedelta(seconds=30)
CLOCK_ROLLOVER_GUARD = 58
CLOCK_ROLLOVER_MARGIN = 0.5

# Alarm codes cleared by the Filter replaced button:
# 14 = service_reminder, 16 = supply_filter_dirty,
# 17 = extract_filter_dirty, 28 = service_constant_duct_pressure.
SERVICE_REMINDER_ALARM = 14
FILTER_ALARM_CODES = frozenset({SERVICE_REMINDER_ALARM, 16, 17, 28})
# Refuse to reset the counter again this soon when no filter alarm is active,
# which is more likely a slip than a second filter change.
FILTER_GUARD_DAYS = 7
FILTER_GUARD_DAYS_ALLOWED = 1


class EnerventButton(RegisterEntity, ButtonEntity):
    """An on-press command action on the ventilation unit."""

    @property
    @override
    def available(self) -> bool:
        """Report available while the unit answers; buttons are not polled."""
        return self.coordinator.last_update_success

    @override
    async def async_press(self) -> None:
        """Send the command."""
        match self.item.kind:
            case "clock_set":
                await self._set_clock()
            case "acknowledge_alarms":
                await self._acknowledge_alarms()
            case "clear_alarm_log":
                await self._clear_alarm_log()
            case "filter_replaced":
                await self._filter_replaced()

    async def _set_clock(self) -> None:
        """Set the unit's RTC atomically via FC16 (min, hour, day, month, year-2000)."""
        async with self.coordinator.async_write_batch() as batch:
            unit_sec = int((await batch.read(("clock_offset",)))["clock_offset"])
            if CLOCK_ROLLOVER_GUARD <= unit_sec < 60:
                await asyncio.sleep(60 - unit_sec + CLOCK_ROLLOVER_MARGIN)
                unit_sec = int((await batch.read(("clock_offset",)))["clock_offset"])
            local = dt_util.as_local(
                dt_util.utcnow() - timedelta(seconds=unit_sec % 60) + CLOCK_ROUND
            )
            await batch.write_registers(
                self.item.key,
                [
                    local.minute,
                    local.hour,
                    local.day,
                    local.month,
                    local.year - 2000,
                ],
                volatile=True,
            )

    async def _acknowledge_alarms(self) -> None:
        """Acknowledge every active (unacknowledged) entry in the 20-slot alarm log."""
        async with self.coordinator.async_write_batch() as batch:
            for state_addr, alarm_type, state in await batch.read_alarm_slots():
                if alarm_type and state == ALARM_STATE_ON:
                    await batch.write_raw_register(state_addr, ALARM_STATE_ACKED)

    async def _clear_alarm_log(self) -> None:
        """Zero all non-zero alarm log entries (hreg 385..524) and reset hreg 581."""
        self.coordinator.check_writable(self.item.key, volatile=False)
        total = ALARM_LOG_SLOTS * ALARM_LOG_STRIDE
        half = total // 2
        async with self.coordinator.async_write_batch() as batch:
            words = [
                *(await batch.read_raw_registers(ALARM_LOG_BASE, half)),
                *(await batch.read_raw_registers(ALARM_LOG_BASE + half, total - half)),
            ]
            count_addr = self.coordinator.field(ALARM_COUNT)[0].address
            count = (await batch.read_raw_registers(count_addr, 1))[0]
            for offset, word in enumerate(words):
                if word != 0:
                    await batch.write_raw_register(ALARM_LOG_BASE + offset, 0)
            if count != 0:
                await batch.write_raw_register(count_addr, 0)

    async def _filter_replaced(self) -> None:
        """Reset elapsed filter days (hreg 710) and clear active filter alarms."""
        guard = (
            FILTER_GUARD_DAYS_ALLOWED
            if self.coordinator.writes_allowed
            else FILTER_GUARD_DAYS
        )
        async with self.coordinator.async_write_batch() as batch:
            values = await batch.read(("service_reminder_elapsed",), optional=True)
            counter_supported = "service_reminder_elapsed" in values
            raw_elapsed = values.get("service_reminder_elapsed")
            elapsed = None if raw_elapsed is None else int(raw_elapsed)
            active_filter_slots = [
                (state_addr, alarm_type)
                for state_addr, alarm_type, state in await batch.read_alarm_slots()
                if alarm_type in FILTER_ALARM_CODES and state == ALARM_STATE_ON
            ]
            if not active_filter_slots and elapsed is not None and elapsed < guard:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="filter_replaced_too_soon",
                    translation_placeholders={
                        "elapsed": str(elapsed),
                        "guard": str(guard),
                    },
                )
            if counter_supported and elapsed != 0:
                # Zeroing hreg 710 resets the service counter and auto-clears an active
                # alarm 14 without triggering the firmware's +7 day snooze on hreg 538.
                await batch.write(self.item.key, 0)
            for state_addr, alarm_type in active_filter_slots:
                if (
                    alarm_type != SERVICE_REMINDER_ALARM
                    or not counter_supported
                    or elapsed == 0
                ):
                    await batch.write_raw_register(state_addr, ALARM_STATE_ACKED)


async_setup_entry = register_platform("button", EnerventButton)
