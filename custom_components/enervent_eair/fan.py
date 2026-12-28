"""Ventilation power and preset control of the Enervent unit."""

from typing import Any, override

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import FAN_KEYS, EnerventConfigEntry, EnerventCoordinator
from .entity import PRESET_COILS, PRESET_HOME, EnerventControlEntity

PARALLEL_UPDATES = 1

FAN_PRESETS = (
    PRESET_HOME,
    "away",
    "away_long",
    "boost",
    "overpressure",
    "silent",
)


class EnerventFan(EnerventControlEntity, FanEntity):
    """Control ventilation run/stop and airflow situation presets."""

    _attr_translation_key = "ventilation"
    _attr_supported_features = (
        FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: EnerventCoordinator) -> None:
        """Listen to the stop coil and mode indicators."""
        super().__init__(coordinator, "fan", coordinator.present_keys(FAN_KEYS))
        entities = coordinator.catalog.entities
        self._attr_preset_modes = [
            preset
            for preset in FAN_PRESETS
            if preset == PRESET_HOME or PRESET_COILS[preset] in entities
        ]

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the stop coil was read."""
        return super().available and self.reading("stop") is not None

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the unit is running (not stopped by request or alarm)."""
        return not self.unit_stopped

    @property
    @override
    def preset_mode(self) -> str:
        """Return the active airflow preset."""
        assert self._attr_preset_modes is not None
        return self.current_preset(self._attr_preset_modes)

    @override
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Switch to an airflow preset."""
        await self.async_apply_preset(preset_mode)

    @override
    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Start the unit, optionally activating a preset mode."""
        await self.coordinator.async_write_planned(
            lambda: [
                *([("stop", False)] if self.reading("stop") else ()),
                *(self.preset_writes(preset_mode) if preset_mode is not None else ()),
            ]
        )

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the ventilation unit."""
        await self.coordinator.async_write_planned(
            lambda: [("stop", True)] if not self.reading("stop") else ()
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnerventConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the fan entity."""
    async_add_entities([EnerventFan(entry.runtime_data)])
