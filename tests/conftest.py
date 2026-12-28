"""Run the integration against a real Home Assistant and a mock Modbus unit."""

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
import inspect
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from modbus_connection import ModbusSerialParams, ModbusTcpParams
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
import pytest
import pytest_asyncio

from custom_components.enervent_eair.const import (
    CONF_CONTROLLER,
    CONF_FEATURES,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DOMAIN,
    TRANSPORT_TCP,
)
from homeassistant import loader
from homeassistant.config_entries import SOURCE_USER, ConfigEntries, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    deprecation,
    device_registry as dr,
    entity_registry as er,
    frame,
    restore_state,
)
from homeassistant.util import dt as dt_util

TCP_DATA = {
    CONF_TRANSPORT: TRANSPORT_TCP,
    CONF_HOST: "192.0.2.10",
    CONF_PORT: 502,
    CONF_UNIT_ID: 1,
    CONF_CONTROLLER: "eair",
    CONF_FEATURES: ["heater"],
}

# Raw words and coils of a running Enervent eAir MD unit, by 0-based address.
REGISTERS: dict[str, dict[int | str, int | bool]] = {
    "holding": {
        3: 55,  # supply fan speed 55 %
        4: 52,  # extract fan speed 52 %
        6: 65516,  # fresh air -2.0 °C
        7: 165,  # supply air after HRC 16.5 °C
        8: 185,  # supply air 18.5 °C
        9: 40,  # exhaust air 4.0 °C
        10: 215,  # extract air 21.5 °C
        13: 42,  # extract air humidity 42 %
        29: 79,  # supply heat recovery efficiency 79 %
        30: 74,  # extract heat recovery efficiency 74 %
        44: 0,  # HREG_MODE: home / normal
        45: 2,  # HREG_EXTMODE: heat recovery (LTO)
        49: 85,  # controller output 85 % (heat recovery)
        135: 190,  # supply air temperature setpoint 19.0 °C
        136: 2,  # temperature control mode: extract air
        538: 120,  # service reminder threshold 120 days
        581: 0,  # alarm log count
        710: 0,  # days since last service/filter reset
    },
    "coil": {
        0: False,  # COIL_STOP
        1: False,  # COIL_AWAY
        2: False,  # COIL_AWAYL
        3: False,  # COIL_OVERPRESSURE
        6: False,  # COIL_MAX_H
        7: False,  # COIL_MAX_C
        10: False,  # COIL_M_BOOST
        30: True,  # COIL_LTO_ON
        32: False,  # COIL_HEAT_ON
        40: False,  # COIL_ECO_MODE
        41: False,  # COIL_ALARM_A
        42: False,  # COIL_ALARM_B
        47: False,  # COIL_SILENT_MODE
        54: True,  # COIL_HEATING_EN
    },
}

# Identity registers of an MD board (SW 1.30, HW Rev.C, family 12, bootloader 4).
IDENTITY: dict[str, dict[int | str, int | bool]] = {
    "holding": {
        354: 4,  # bootloader version
        597: 12,  # family type
        598: 3,  # HW Rev.C
        599: 130,  # SW 1.30
    }
}


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    """Run Home Assistant with registries, finding the custom integration."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    # SerialPortSelector declares a usb dependency whose HTTP/websocket stack
    # is not started in this lightweight test harness.
    instance.config.components.add("usb")
    frame.async_setup(instance)
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {})
    await instance.config_entries.async_initialize()
    dr.async_setup(instance)
    await dr.async_load(instance, load_empty=True)
    await er.async_load(instance, load_empty=True)
    await restore_state.async_load(instance, load_empty=True)
    await instance.async_start()
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)
        frame._hass.hass = None
        dt_util.set_default_time_zone(dt_util.UTC)


@pytest.fixture(autouse=True)
def no_deprecated_usage(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail when Home Assistant reports deprecated API use or unit warnings."""
    frame._REPORTED_INTEGRATIONS.clear()
    deprecation._REPORTED_DEPRECATED_CONSTANTS.clear()
    deprecation._REPORTED_DEPRECATED_ENTITY_USAGE.clear()
    yield
    markers = (
        f"integration '{DOMAIN}'",
        f"from {DOMAIN}.",
        f"custom_components.{DOMAIN}.",
        "This will stop working in Home Assistant",
    )
    reports = [
        message
        for record in caplog.records
        if any(marker in (message := record.getMessage()) for marker in markers)
    ]
    assert not reports


class ProbeRecorder:
    """Record ``async_get_temporary_unit`` calls and run an optional probe hook."""

    def __init__(self) -> None:
        """Start with no recorded probes."""
        self.calls: list[tuple[ModbusTcpParams | ModbusSerialParams, int]] = []
        self.on_probe: (
            Callable[[ModbusTcpParams | ModbusSerialParams, int], Any] | None
        ) = None


@pytest.fixture
def modbus_probes() -> ProbeRecorder:
    """Track temporary Modbus unit probes during config flows."""
    return ProbeRecorder()


@pytest.fixture
def unit(modbus_probes: ProbeRecorder) -> Iterator[MockModbusUnit]:
    """Serve a running unit wherever the integration asks for a Modbus unit."""
    mock = MockModbusConnection().for_unit(1)
    mock.load_raw(REGISTERS)

    @asynccontextmanager
    async def temporary_unit(
        _hass: HomeAssistant,
        params: ModbusTcpParams | ModbusSerialParams,
        unit_id: int,
    ) -> AsyncIterator[MockModbusUnit]:
        modbus_probes.calls.append((params, unit_id))
        if modbus_probes.on_probe is not None:
            result = modbus_probes.on_probe(params, unit_id)
            if inspect.isawaitable(result):
                await result
        yield mock

    with (
        patch(
            "custom_components.enervent_eair.connection.async_get_unit",
            return_value=mock,
        ),
        patch(
            "custom_components.enervent_eair.config_flow.async_get_temporary_unit",
            temporary_unit,
        ),
    ):
        yield mock


def make_entry(
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    unique_id: str | None = None,
    *,
    pref_disable_new_entities: bool = False,
) -> ConfigEntry:
    """Build a Modbus TCP entry, or one with other data."""
    return ConfigEntry(
        data=data or TCP_DATA,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options=options or {},
        pref_disable_new_entities=pref_disable_new_entities,
        source=SOURCE_USER,
        subentries_data=None,
        title="Enervent eAir",
        unique_id=unique_id,
        version=1,
    )


type SetUp = Callable[..., Any]


@pytest.fixture
def setup_entry(hass: HomeAssistant, unit: MockModbusUnit) -> SetUp:
    """Add and set up an entry, enabling the given entity keys first."""

    async def setup(
        *,
        data: dict[str, Any] | None = None,
        controller: str | None = None,
        features: list[str] | None = None,
        options: dict[str, Any] | None = None,
        unique_id: str | None = None,
        enable: tuple[str, ...] = (),
    ) -> ConfigEntry:
        entry_data = dict(data or TCP_DATA)
        if controller is not None:
            entry_data[CONF_CONTROLLER] = controller
        if features is not None:
            entry_data[CONF_FEATURES] = features
        entry = make_entry(data=entry_data, options=options, unique_id=unique_id)
        prefix = entry.unique_id or entry.entry_id
        for platform_key in enable:
            platform, key = platform_key.split(".")
            er.async_get(hass).async_get_or_create(platform, DOMAIN, f"{prefix}_{key}")
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        return entry

    return setup


def entity_id(hass: HomeAssistant, platform: str, entry: ConfigEntry, key: str) -> str:
    """Look up an entity by its catalog key."""
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.unique_id or entry.entry_id}_{key}"
    )
    assert found is not None, key
    return found
