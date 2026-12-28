"""Temperature, HVAC mode and situation preset control of the Enervent unit."""

from typing import Any, cast, override

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_HALVES,
    PRECISION_WHOLE,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CLIMATE_KEYS, EnerventConfigEntry, EnerventCoordinator
from .entity import PRESET_COILS, PRESET_HOME, EnerventControlEntity

PARALLEL_UPDATES = 1

BASE_PRESETS = (
    PRESET_HOME,
    "away",
    "away_long",
    "boost",
    "overpressure",
    "silent",
)
# HREG_EXTMODE bits 0..3 temperature control steps.
_STEP_COOLING = 1
_STEP_HEATING = 4
_STEP_DEHUMIDIFICATION = 8


class EnerventClimate(EnerventControlEntity, ClimateEntity):
    """Set the supply air temperature setpoint, HVAC mode and situation preset."""

    _attr_name = None
    _attr_translation_key = "unit"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 5
    _attr_max_temp = 40
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: EnerventCoordinator) -> None:
        """Listen to the setpoint, mode, temperatures, humidity and activity."""
        super().__init__(coordinator, "climate", coordinator.present_keys(CLIMATE_KEYS))
        entities = coordinator.catalog.entities
        self._has_heater = "heating_enabled" in entities
        self._has_cooler = "cooling_enabled" in entities

        self._attr_preset_modes = [
            preset
            for preset in (*BASE_PRESETS, "max_heating", "max_cooling")
            if preset == PRESET_HOME or PRESET_COILS[preset] in entities
        ]

        modes: list[HVACMode] = []
        if self._has_heater and self._has_cooler:
            modes.append(HVACMode.HEAT_COOL)
        if self._has_heater:
            modes.append(HVACMode.HEAT)
        if self._has_cooler:
            modes.append(HVACMode.COOL)
        modes.extend((HVACMode.FAN_ONLY, HVACMode.OFF))
        self._attr_hvac_modes = modes

    @property
    @override
    def target_temperature_step(self) -> float:
        """Step by 0.5 °C in Celsius and 1 °F in Fahrenheit to match display precision."""
        if self.hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS:
            return PRECISION_HALVES
        return PRECISION_WHOLE

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the setpoint and stop coil were read."""
        return (
            super().available
            and self.reading("temperature_setpoint") is not None
            and self.reading("stop") is not None
        )

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return the active HVAC mode from stop, heating and cooling coils."""
        if self.unit_stopped:
            return HVACMode.OFF
        heating = self._has_heater and bool(self.reading("heating_enabled"))
        cooling = self._has_cooler and bool(self.reading("cooling_enabled"))
        if heating and cooling:
            return HVACMode.HEAT_COOL
        if heating:
            return HVACMode.HEAT
        if cooling:
            return HVACMode.COOL
        return HVACMode.FAN_ONLY

    @property
    @override
    def native_current_temperature(self) -> float | None:
        """Return the supply air temperature (TE10)."""
        return cast("float | None", self.reading("supply_air_temperature"))

    @property
    @override
    def current_humidity(self) -> float | None:
        """Return the extract air relative humidity (RH30)."""
        return cast("float | None", self.reading("extract_air_humidity"))

    @property
    @override
    def native_target_temperature(self) -> float | None:
        """Return the supply air temperature setpoint."""
        return cast("float | None", self.reading("temperature_setpoint"))

    @property
    @override
    def preset_mode(self) -> str:
        """Return the active situation preset."""
        assert self._attr_preset_modes is not None
        return self.current_preset(self._attr_preset_modes)

    @property
    @override
    def hvac_action(self) -> HVACAction:
        """Return what the unit's fans and thermal stages are currently doing."""
        if not self.fans_running:
            return HVACAction.OFF
        step = self.reading("temperature_control_step")
        output = self.reading("temperature_controller_output")
        if (
            step == _STEP_HEATING
            or self.reading("after_heater_active")
            or (output is not None and output > 100)
        ):
            return HVACAction.HEATING
        if step == _STEP_COOLING or (output is not None and output < 0):
            return HVACAction.COOLING
        if step == _STEP_DEHUMIDIFICATION:
            return HVACAction.DRYING
        return HVACAction.FAN

    def _hvac_mode_writes(self, hvac_mode: HVACMode) -> list[tuple[str, Any]]:
        if hvac_mode == HVACMode.OFF:
            return [] if self.reading("stop") else [("stop", True)]
        writes: list[tuple[str, Any]] = []
        if self.reading("stop"):
            writes.append(("stop", False))
        want_heat = hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL)
        want_cool = hvac_mode in (HVACMode.COOL, HVACMode.HEAT_COOL)
        if self._has_heater and bool(self.reading("heating_enabled")) != want_heat:
            writes.append(("heating_enabled", want_heat))
        if self._has_cooler and bool(self.reading("cooling_enabled")) != want_cool:
            writes.append(("cooling_enabled", want_cool))
        return writes

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Change the temperature setpoint, and optionally the HVAC mode, atomically."""
        hvac_mode: HVACMode | None = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None:
            self._valid_mode_or_raise("hvac", hvac_mode, self.hvac_modes)
        temperature = kwargs[ATTR_TEMPERATURE]
        await self.coordinator.async_write_planned(
            lambda: [
                *(self._hvac_mode_writes(hvac_mode) if hvac_mode is not None else ()),
                ("temperature_setpoint", temperature),
            ]
        )

    @override
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Activate a situation preset."""
        await self.async_apply_preset(preset_mode)

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Start/stop the unit and enable or disable active heating and cooling."""
        await self.coordinator.async_write_planned(
            lambda: self._hvac_mode_writes(hvac_mode)
        )

    @override
    async def async_turn_on(self) -> None:
        """Start the unit if stopped, keeping its heating and cooling settings."""
        await self.coordinator.async_write_planned(
            lambda: [("stop", False)] if self.reading("stop") else ()
        )

    @override
    async def async_turn_off(self) -> None:
        """Stop the unit."""
        await self.coordinator.async_write_planned(
            lambda: [("stop", True)] if not self.reading("stop") else ()
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnerventConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the climate entity."""
    async_add_entities([EnerventClimate(entry.runtime_data)])
