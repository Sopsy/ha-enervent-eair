"""Numeric settings of the Enervent ventilation unit."""

from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
)

from .catalog import Register
from .coordinator import EnerventCoordinator
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 1


class EnerventNumber(RegisterEntity, NumberEntity):
    """A numeric holding register with static bounds and unit."""

    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: EnerventCoordinator, item: Register) -> None:
        """Apply the setting's unit, bounds, step and device class."""
        super().__init__(coordinator, item)
        assert item.min is not None and item.max is not None
        self._attr_native_unit_of_measurement = item.unit
        self._attr_native_min_value = float(item.min)
        self._attr_native_max_value = float(item.max)
        if item.step != 1:
            self._attr_native_step = item.step
        if item.device_class:
            self._attr_device_class = NumberDeviceClass(item.device_class)

    @property
    @override
    def native_value(self) -> float | None:
        """Return the setting."""
        return None if (raw := self.raw) is None else float(raw)

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Change the setting."""
        await self.write(self.item.key, value if self.item.scale < 1 else round(value))


async_setup_entry = register_platform("number", EnerventNumber)
