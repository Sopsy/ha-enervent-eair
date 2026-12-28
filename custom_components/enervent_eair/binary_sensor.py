"""Binary sensors of the Enervent ventilation unit."""

from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)

from .catalog import Register
from .coordinator import EnerventCoordinator
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 0


class EnerventBinarySensor(RegisterEntity, BinarySensorEntity):
    """A coil or status bit that is on when set."""

    def __init__(self, coordinator: EnerventCoordinator, item: Register) -> None:
        """Apply the device class."""
        super().__init__(coordinator, item)
        if item.device_class:
            self._attr_device_class = BinarySensorDeviceClass(item.device_class)

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the coil or status bit is set."""
        return bool(self.raw)


async_setup_entry = register_platform("binary_sensor", EnerventBinarySensor)
