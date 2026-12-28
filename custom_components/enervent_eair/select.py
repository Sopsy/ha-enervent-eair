"""Choice settings of the Enervent ventilation unit."""

from typing import override

from homeassistant.components.select import SelectEntity

from .catalog import Register
from .coordinator import EnerventCoordinator
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 1


class EnerventSelect(RegisterEntity, SelectEntity):
    """A holding register or coil with named values."""

    def __init__(self, coordinator: EnerventCoordinator, item: Register) -> None:
        """Offer the named values."""
        super().__init__(coordinator, item)
        assert item.options is not None
        self._options = item.options
        self._values = {name: raw for raw, name in self._options.items()}
        self._attr_options = list(self._values)

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected value."""
        if (raw := self.raw) is None:
            return None
        return self._options.get(int(raw))

    @override
    async def async_select_option(self, option: str) -> None:
        """Select a value."""
        await self.write(self.item.key, self._values[option])


async_setup_entry = register_platform("select", EnerventSelect)
