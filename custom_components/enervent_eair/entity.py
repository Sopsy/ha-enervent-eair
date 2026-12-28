"""Shared base classes for Enervent eAir & eWind entities."""

from collections.abc import Callable, Iterable
from typing import Any, override

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .catalog import Platform, Register
from .coordinator import (
    ACTIVE_ALARMS,
    EnerventConfigEntry,
    EnerventCoordinator,
    register_keys,
    unique_id,
)

# Preset name -> writable mode coil key (in registers.yaml).
PRESET_HOME = "home"
PRESET_COILS: dict[str, str] = {
    "away": "away",
    "away_long": "away_long",
    "boost": "manual_boost",
    "overpressure": "overpressure",
    "silent": "silent_mode",
    "max_heating": "max_heating",
    "max_cooling": "max_cooling",
}
# Timed impulses that override persistent base modes and return automatically.
VOLATILE_PRESET_COILS: frozenset[str] = frozenset({"manual_boost", "overpressure"})
# Priority order when multiple mode indicators are active simultaneously.
_PRESET_PRIORITY: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("overpressure", ("overpressure_active", "overpressure")),
    ("boost", ("manual_boost_active", "manual_boost")),
    ("max_heating", ("max_heating_active", "max_heating")),
    ("max_cooling", ("max_cooling_active", "max_cooling")),
    ("away_long", ("away_long",)),
    ("away", ("away", "away_active")),
    ("silent", ("silent_mode",)),
)


class EnerventEntity(CoordinatorEntity[EnerventCoordinator]):
    """An entity of the ventilation unit, reading the registers in ``keys``."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: EnerventCoordinator, key: str, keys: Iterable[str]
    ) -> None:
        """Listen to the registers the entity reads."""
        super().__init__(coordinator, context=tuple(keys))
        self._attr_unique_id = unique_id(coordinator.config_entry, key)
        self.device_entry = coordinator.device_entry

    def reading(self, key: str) -> Any:
        """Return the latest value of a register or coil, if it was read."""
        return self.coordinator.data.get(key)

    async def write(self, key: str, value: Any, *, volatile: bool = False) -> None:
        """Write a register or coil."""
        await self.coordinator.async_write(key, value, volatile=volatile)


class EnerventControlEntity(EnerventEntity):
    """Shared stop and situation-preset controls for climate and fan entities."""

    @property
    def unit_stopped(self) -> bool:
        """Return whether the unit is stopped by request or by a class A alarm."""
        return bool(
            self.reading("stop")
            or self.reading("stopped_by_request")
            or self.reading("stopped_by_alarm")
        )

    @property
    def fans_running(self) -> bool:
        """Return whether at least one fan is running and the unit is not stopped."""
        if self.unit_stopped:
            return False
        supply = self.reading("supply_fan_speed")
        extract = self.reading("extract_fan_speed")
        if supply is None and extract is None:
            return True
        return bool(supply or extract)

    def current_preset(self, allowed: Iterable[str]) -> str:
        """Return the active preset mode from ``allowed``, defaulting to home."""
        allowed_set = set(allowed)
        for preset, sources in _PRESET_PRIORITY:
            if preset in allowed_set and any(self.reading(key) for key in sources):
                return preset
        return PRESET_HOME

    def preset_writes(self, preset: str) -> list[tuple[str, bool]]:
        """Compute minimal coil writes to activate ``preset`` (or home)."""
        target_coil = PRESET_COILS.get(preset)
        entities = self.coordinator.catalog.entities
        # Activating a timed impulse only clears the other impulse coil so it
        # does not touch persistent base modes (keeping impulses usable while
        # allow_writes is off and letting the unit return to the base mode).
        clear_coils = (
            VOLATILE_PRESET_COILS
            if target_coil in VOLATILE_PRESET_COILS
            else PRESET_COILS.values()
        )
        writes = [
            (coil_key, False)
            for coil_key in clear_coils
            if coil_key != target_coil
            and coil_key in entities
            and self.reading(coil_key)
        ]
        if target_coil is not None and not self.reading(target_coil):
            writes.append((target_coil, True))
        return writes

    async def async_apply_preset(self, preset: str) -> None:
        """Switch to ``preset``, clearing only currently active conflicting coils."""
        await self.coordinator.async_write_planned(lambda: self.preset_writes(preset))


class RegisterEntity(EnerventEntity):
    """An entity presenting one catalog entry."""

    def __init__(self, coordinator: EnerventCoordinator, item: Register) -> None:
        """Apply the catalog's presentation."""
        super().__init__(coordinator, item.key, register_keys(item))
        self.item = item
        self._attr_translation_key = item.translation_key
        self._attr_translation_placeholders = item.placeholders
        if item.category:
            self._attr_entity_category = EntityCategory(item.category)
        self._attr_entity_registry_enabled_default = item.enabled

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the register or coil was read."""
        return super().available and self.item.key in self.coordinator.data

    @property
    def raw(self) -> Any:
        """Return the entry's own register or coil value."""
        return self.reading(self.item.key)

    def active_alarms(self) -> list[str]:
        """Return the raised alarm keys read from the alarm log."""
        active: list[str] = self.reading(ACTIVE_ALARMS) or []
        return active


def register_platform(
    platform: Platform, entity_type: Callable[[EnerventCoordinator, Register], Any]
) -> Callable[
    [HomeAssistant, EnerventConfigEntry, AddConfigEntryEntitiesCallback], Any
]:
    """Build the setup of a platform that presents catalog entries."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: EnerventConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        coordinator = entry.runtime_data
        async_add_entities(
            entity_type(coordinator, item)
            for item in coordinator.visible_for_platform(platform)
        )

    return async_setup_entry
