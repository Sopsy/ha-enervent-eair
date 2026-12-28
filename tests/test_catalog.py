"""Test the register catalog against its schema, invariants, translations and icons."""

import json
from pathlib import Path
import re
from typing import get_args

import probatio
import pytest
import yaml

from custom_components.enervent_eair.catalog import (
    Catalog,
    Detection,
    Kind,
    Platform,
    Register,
    Space,
    async_load_catalog,
    load_catalog,
)
from custom_components.enervent_eair.climate import BASE_PRESETS
from custom_components.enervent_eair.const import (
    CONTROLLERS,
    DOMAIN,
    FEATURE_IMPLIES,
    FEATURES,
    PARITIES,
    TRANSPORTS,
)
from custom_components.enervent_eair.fan import FAN_PRESETS
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.number.const import (
    DEVICE_CLASS_UNITS as NUMBER_UNITS,
    NumberDeviceClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS as SENSOR_UNITS,
    STATE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import icon, translation
from homeassistant.loader import async_get_integration

# Registers that intentionally host multiple bitfield/bit-slice entities.
_BITFIELD_ADDRESSES = {
    ("holding", 44),  # HREG_MODE
    ("holding", 45),  # HREG_EXTMODE
    ("holding", 789),  # HREG_DI_BITMAP
    ("holding", 798),  # HREG_DO_BITMAP
}
# Intentional shared register pairs in registers.yaml.
_ALLOWED_SHARED_REGISTERS = {
    frozenset({"service_reminder_days", "service_reminder_interval"}),
    frozenset({"service_reminder_elapsed", "filter_replaced"}),
}


def test_catalog_filters_by_controller_and_features() -> None:
    """Keep only the hardware and controller capabilities the unit has."""
    catalog = load_catalog()
    ewind_bare = catalog.for_unit("ewind", [])
    eair_full = catalog.for_unit("eair", FEATURES)

    # eAir-only entities and panel modes are excluded on eWind even with all features.
    ewind_full = catalog.for_unit("ewind", FEATURES)
    for key in (
        "extra_heater_enabled",
        "extra_heater_type",
        "modbus_interface",
        "dhcp_mode",
        "away_long",
        "silent_mode",
        "silent_mode_feature_enabled",
        "silent_mode_duration",
        "silent_mode_outdoor_limit",
        "max_heating",
        "max_cooling",
        "max_heat_cool_mode_enabled",
        "summer_night_cooling",
        "summer_night_cooling_block_cooling",
        "summer_night_cooling_supply_fan_speed_setpoint",
        "summer_night_cooling_extract_fan_speed_setpoint",
        "summer_night_cooling_supply_duct_pressure_setpoint",
        "summer_night_cooling_extract_duct_pressure_setpoint",
        "summer_night_cooling_start_temperature",
        "overtime",
        "overtime_duration",
        "temperature_boost_enabled",
        "temperature_boost_sensor",
        "temperature_boost_max_supply_fan_speed_setpoint",
        "temperature_boost_max_supply_duct_pressure_setpoint",
        "temperature_decrease",
        "temperature_decrease_value",
        "use_mode",
        "cloud_status",
        "cloud_enabled",
        "week_program_1_start",
        "annual_program_1_start",
        "clock_program_active",
    ):
        assert key in eair_full.entities
        assert key not in ewind_full.entities

    # Feature-gated entities stay absent until enabled.
    assert "after_heater_active" not in ewind_bare.entities
    assert "return_water_temperature" not in ewind_bare.entities
    assert "preheater_type" not in ewind_bare.entities
    assert "cooling_enabled" not in ewind_bare.entities
    # Cooling outdoor limit also governs HRC free cooling on units without an active cooler.
    assert "cooling_outdoor_limit" in ewind_bare.entities
    # CG/CW cooling coil (cooler) gets basic cooling without HP/MDX registers, while
    # heat_pump implies cooler and adds HP/MDX sensors and settings.
    eair_cooler = catalog.for_unit("eair", ["cooler"])
    eair_hp = catalog.for_unit("eair", ["heat_pump"])
    for key in (
        "cooling_enabled",
        "away_cooling_enabled",
        "max_cooling",
        "max_cooling_active",
        "cooling_alarm_delay",
    ):
        assert key in eair_cooler.entities
        assert key in eair_hp.entities
    for key in (
        "extract_air_before_hrc_temperature",
        "hp_supply_air_temperature",
        "hp_defrosting_active",
        "hp_compressor_limited",
        "aqua_mode_active",
        "hp_min_supply_fan_speed_setpoint",
        "hp_min_extract_fan_speed_setpoint",
        "heat_pump_alarm_delay",
        "hp_max_compressor_control_signal",
        "hp_extract_air_temperature",
        "hp_after_heating_only_during_defrost",
        "hp_extract_air_coil_enabled",
    ):
        assert key not in eair_cooler.entities
        assert key in eair_hp.entities
    assert (
        "aqua_mode_active"
        not in catalog.for_unit("eair", ["dehumidification"]).entities
    )
    # Eco mode is a primary front-page control, not a configuration entity.
    assert catalog.entities["eco_mode"].category is None
    assert "supply_air_absolute_humidity" not in ewind_bare.entities
    assert "room_temperature" not in ewind_bare.entities
    assert "room_hot_alarm_delay" not in ewind_bare.entities
    assert "room_hot_alarm_limit" not in ewind_bare.entities
    # Cascade setpoint is used by extract cascade even without a room sensor.
    assert "cascade_setpoint" in ewind_bare.entities
    assert "supply_filter_pressure" not in ewind_bare.entities
    assert "circulation_fan_speed" not in ewind_bare.entities
    assert "analog_input_1_voltage" not in ewind_bare.entities
    assert "cooker_hood_active" not in ewind_bare.entities
    assert "vacuum_cleaner_active" not in ewind_bare.entities
    # Combined cooker-hood + central-vacuum entities require both features.
    assert (
        "cooker_hood_vacuum_supply_fan_speed_setpoint"
        not in catalog.for_unit("eair", ["cooker_hood"]).entities
    )
    assert (
        "cooker_hood_vacuum_supply_fan_speed_setpoint"
        not in catalog.for_unit("eair", ["vacuum_cleaner"]).entities
    )
    assert (
        "cooker_hood_vacuum_supply_fan_speed_setpoint"
        in catalog.for_unit("eair", ["cooker_hood", "vacuum_cleaner"]).entities
    )
    assert "digital_input_1" not in ewind_bare.entities
    assert "week_program_1_start" not in ewind_bare.entities
    # Active time program diagnostics exist on eAir even without week_schedule, and
    # week_schedule adds 80 weekly + 35 annual schedule entities (115 total).
    eair_bare = catalog.for_unit("eair", [])
    eair_week = catalog.for_unit("eair", ["week_schedule"])
    assert "active_week_programs" in eair_bare.entities
    assert "active_extended_programs" in eair_bare.entities
    assert len(eair_week.entities) - len(eair_bare.entities) == 115
    assert "alarm_log_1" not in ewind_bare.entities
    assert eair_full.entities.keys() == catalog.entities.keys()


def test_catalog_names_known_features() -> None:
    """Only require installed options that the setup form offers."""
    catalog = load_catalog()
    known = set(FEATURES)
    for item in catalog.entities.values():
        features = (item.feature,) if isinstance(item.feature, str) else item.feature
        assert set(features or ()) <= known, item.key
    assert catalog.detect.keys() <= known
    assert FEATURE_IMPLIES.keys() <= known
    for implied in FEATURE_IMPLIES.values():
        assert set(implied) <= known


@pytest.mark.asyncio
async def test_async_load_catalog_cold_and_warm(hass: HomeAssistant) -> None:
    """Offload initial YAML parsing to the executor and reuse the cache thereafter."""
    load_catalog.cache_clear()
    cold = await async_load_catalog(hass)
    warm = await async_load_catalog(hass)
    assert cold is warm
    assert "mode" in cold.entities


def test_detection_matching_rules() -> None:
    """Exercise value-list, range, signed/exclude, truthy and missing-key rules."""
    by_val = Detection(addresses=[590], values=[1, 2])
    assert by_val.found("preheater", {"preheater.590": 2})
    assert not by_val.found("preheater", {"preheater.590": 3})
    assert not by_val.found("preheater", {})

    by_min = Detection(addresses=[599], min_value=118, max_value=9999)
    assert by_min.found("board_io", {"board_io.599": 144})
    assert not by_min.found("board_io", {"board_io.599": 114})
    assert not by_min.found("board_io", {"board_io.599": 65535})

    # Signed NTC detection ignores open-circuit -36.2 °C (-362), 0 and 0xFFFF (-1).
    by_signed = Detection(
        addresses=[12], signed=True, min_value=-300, max_value=1200, exclude=[0, -1]
    )
    assert by_signed.found("water_heater", {"water_heater.12": 350})
    assert not by_signed.found("water_heater", {"water_heater.12": -362})
    assert not by_signed.found("water_heater", {"water_heater.12": 0})
    assert not by_signed.found("water_heater", {"water_heater.12": -1})

    # Boolean values are never treated as int range matches.
    assert not by_min.found("board_io", {"board_io.599": True})

    # Dehumidification detection accepts negative hreg 33 (dehumidifying) and ignores 0/-1.
    dehum = load_catalog().detect["dehumidification"]
    assert dehum.found("dehumidification", {"dehumidification.33": -50})
    assert dehum.found("dehumidification", {"dehumidification.36": 80})
    assert not dehum.found("dehumidification", {"dehumidification.33": 0})
    assert not dehum.found("dehumidification", {"dehumidification.33": -1})


def test_catalog_schema_and_invariants() -> None:
    """Validate every bundled registers.yaml row against schema and invariants."""
    register_schema = probatio.DataclassSchema(
        Register,
        additional_constraints={
            "platform": probatio.In(get_args(Platform.__value__)),
            "kind": probatio.In(get_args(Kind.__value__)),
            "space": probatio.In(get_args(Space.__value__)),
        },
    )
    detection_schema = probatio.DataclassSchema(
        Detection,
        additional_constraints={"space": probatio.In(get_args(Space.__value__))},
    )
    raw_path = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / DOMAIN
        / "registers.yaml"
    )
    document = yaml.safe_load(raw_path.read_text(encoding="utf-8"))
    for key, row in document["entities"].items():
        platform = row.get("platform") or (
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
        register_schema({**row, "key": key, "platform": platform})
    for row in document["detect"].values():
        detection_schema(row)

    catalog = load_catalog()
    for key, item in catalog.entities.items():
        assert "." not in key, key
        fields = item.fields()
        assert item.field_keys() == tuple(fields), key
        if item.kind in ("alarms", "acknowledge_alarms", "clear_alarm_log"):
            assert item.address is None, key
            assert not fields, key
        else:
            assert item.address is not None and item.address >= 0, key
        assert item.minute is None or item.minute >= 0, key
        if item.platform in ("number", "select", "switch", "time", "button") and (
            item.kind not in ("acknowledge_alarms", "clear_alarm_log")
        ):
            assert not item.read_only, key
        if item.bit is not None:
            assert item.space == "holding" and 0 <= item.bit <= 15, key
        if item.bits is not None:
            assert item.space == "holding" and len(item.bits) == 2, key
        if item.nan is not None:
            assert item.space == "holding" and item.bit is None and item.bits is None, (
                key
            )
        if item.platform in ("sensor", "binary_sensor"):
            assert item.category != "config", key
        if item.platform == "number":
            assert item.min is not None and item.max is not None, key
            assert item.min < item.max, key
            if item.min < 0:
                assert item.signed, key
        if item.platform == "select":
            assert item.options is not None, key
            if item.space == "coil":
                assert set(item.options) == {0, 1}, key
        if item.kind == "time":
            assert item.minute is not None, key


def test_catalog_register_spans() -> None:
    """Verify no unintended overlapping register or coil addresses."""
    catalog = load_catalog()
    owners_by_addr: dict[tuple[str, int], set[str]] = {}
    for key, item in catalog.entities.items():
        for field, space in item.fields().values():
            for address in range(field.address, field.address + field.count):
                owners_by_addr.setdefault((space, address), set()).add(key)

    for slot, keys in owners_by_addr.items():
        if len(keys) > 1:
            assert (
                slot in _BITFIELD_ADDRESSES
                or frozenset(keys) in _ALLOWED_SHARED_REGISTERS
            ), (slot, keys)


@pytest.mark.asyncio
async def test_every_entity_is_named_and_drawn(hass: HomeAssistant) -> None:
    """Validate translations, placeholders, icons and HA classes/units for every entity."""
    await async_get_integration(hass, DOMAIN)
    strings = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    raw_translations = json.loads(
        (
            Path(__file__).resolve().parent.parent
            / "custom_components"
            / DOMAIN
            / "translations"
            / "en.json"
        ).read_text(encoding="utf-8")
    )
    catalog: Catalog = load_catalog()
    used: dict[str, set[str]] = {"climate": {"unit"}, "fan": {"ventilation"}}
    rendered_names: dict[str, set[str]] = {}
    expected_states: dict[tuple[str, str], set[str]] = {}
    for item in catalog.entities.values():
        if item.platform == "none":
            continue
        used.setdefault(item.platform, set()).add(item.translation_key)
        prefix = f"component.{DOMAIN}.entity.{item.platform}.{item.translation_key}"
        name = strings.get(f"{prefix}.name")
        assert name, item.key
        assert set(re.findall(r"\{(\w+)\}", name)) == set(item.placeholders), item.key
        rendered = name.format(**item.placeholders)
        platform_names = rendered_names.setdefault(item.platform, set())
        assert rendered not in platform_names, (item.platform, rendered, item.key)
        platform_names.add(rendered)
        if item.options:
            expected_states.setdefault(
                (item.platform, item.translation_key), set()
            ).update(item.options.values())
            assert len(set(item.options.values())) == len(item.options), item.key
            for option in item.options.values():
                assert strings.get(f"{prefix}.state.{option}"), (item.key, option)
        assert icons[item.platform][item.translation_key]["default"], item.key

        if item.platform == "sensor":
            if item.device_class:
                dc = SensorDeviceClass(item.device_class)
                valid = SENSOR_UNITS.get(dc)
                assert valid is None or item.unit in valid, item.key
                if item.suggested_unit is not None and valid is not None:
                    assert item.suggested_unit in valid, item.key
                if item.state_class:
                    allowed_sc = DEVICE_CLASS_STATE_CLASSES.get(dc)
                    assert (
                        allowed_sc is None
                        or SensorStateClass(item.state_class) in allowed_sc
                    ), item.key
            if item.state_class:
                valid = STATE_CLASS_UNITS.get(SensorStateClass(item.state_class))
                assert valid is None or item.unit in valid, item.key
        elif item.platform == "number" and item.device_class:
            valid = NUMBER_UNITS.get(NumberDeviceClass(item.device_class))
            assert valid is None or item.unit in valid, item.key
        elif item.platform == "binary_sensor" and item.device_class:
            BinarySensorDeviceClass(item.device_class)

    expected_states[("sensor", "alarms")] = {
        "none",
        *catalog.alarms.values(),
        "other",
    }
    expected_states[("fan", "ventilation")] = {"on", "off"}

    for platform, platform_icons in icons.items():
        assert set(platform_icons) == used[platform], platform
        for key, icon_entry in platform_icons.items():
            if "state" in icon_entry:
                assert set(icon_entry["state"]) <= expected_states.get(
                    (platform, key), set()
                ), (platform, key)

    all_climate_presets = {*BASE_PRESETS, "max_heating", "max_cooling"}
    climate_icons = icons["climate"]["unit"]["state_attributes"]["preset_mode"]["state"]
    assert set(climate_icons) == all_climate_presets
    fan_icons = icons["fan"]["ventilation"]["state_attributes"]["preset_mode"]["state"]
    assert set(fan_icons) == set(FAN_PRESETS)

    climate_tr = raw_translations["entity"]["climate"]["unit"]["state_attributes"][
        "preset_mode"
    ]["state"]
    assert set(climate_tr) == all_climate_presets
    fan_tr = raw_translations["entity"]["fan"]["ventilation"]["state_attributes"][
        "preset_mode"
    ]["state"]
    assert set(fan_tr) == set(FAN_PRESETS)

    for platform, platform_strings in raw_translations["entity"].items():
        assert set(platform_strings) == used[platform], platform
        for key, entity_strings in platform_strings.items():
            if "state" in entity_strings:
                assert set(entity_strings["state"]) == expected_states.get(
                    (platform, key), set()
                ), (platform, key)

    prefix = f"component.{DOMAIN}.entity.sensor.alarms"
    for alarm in ("none", *catalog.alarms.values(), "other"):
        assert strings.get(f"{prefix}.state.{alarm}"), alarm

    assert set(raw_translations["config"]["step"]["user"]["menu_options"]) == set(
        TRANSPORTS
    )
    assert set(raw_translations["config"]["error"]) == {
        "cannot_connect",
        "device_in_use",
    }
    assert set(raw_translations["config"]["abort"]) == {
        "already_configured",
        "entry_removed",
        "unload_failed",
    }
    assert set(raw_translations["options"]["step"]["init"]["data"]) == {
        "installer",
        "allow_writes",
    }
    selectors = raw_translations["selector"]
    assert set(selectors["controller"]["options"]) == set(CONTROLLERS)
    assert set(selectors["features"]["options"]) == set(FEATURES)
    assert set(selectors["parity"]["options"]) == set(PARITIES)
    assert set(raw_translations["exceptions"]) == {
        "update_failed",
        "write_failed",
        "writes_disabled",
        "filter_replaced_too_soon",
        "device_in_use",
    }
