# Enervent eAir & eWind for Home Assistant

Local Home Assistant integration for **Enervent** ventilation units with the **eAir** or **eWind** controller (MD motherboard: Pingvin, Pelican, Pandion, LTR, Salla, Svea, Pinion, Pallas and similar models).

Talks directly to the unit over **Modbus TCP** (eAir's built-in Ethernet server or an RS-485 gateway) or **Modbus RTU** (an RS-485 adapter wired to connector **X26** on the MD board), using Home Assistant's built-in [Modbus](https://www.home-assistant.io/integrations/modbus/) connection handling.

<!-- ha-marketplace:exclude-start -->
![Enervent eAir & eWind icon](custom_components/enervent_eair/brand/icon.png)
<!-- ha-marketplace:exclude-end -->

## Setup

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-enervent-eair&category=integration)
<!-- ha-marketplace:exclude-end -->

Requires **Home Assistant 2026.12.0+** and MD motherboard software **1.14+** (`1.18+` for board I/O diagnostics).

### On the ventilation unit

If you connect to an **eAir** unit directly over Ethernet (Modbus TCP), the display software must be **v2.08 or newer**. On the eAir panel, open **System configuration** with code **6143** and enable Modbus TCP (or open the service coil editor with code **1006** and set **coil 73** to `1`; `0` switches back to RS-485 Modbus RTU). Factory reset reverts Modbus to RTU at `19200` baud with TCP off.

> [!IMPORTANT]
> The eAir Modbus TCP server only accepts **one client at a time** and immediately closes any second connection. If you already have Home Assistant's YAML `modbus` integration (or another client) connected to the unit's IP, disable it before adding this integration.

For **Modbus RTU** (eWind, or eAir over RS-485), wire the adapter to connector **X26** on the MD board. The default link settings are address `1`, `19200` baud, 8 data bits, no parity, 1 stop bit (`8N1`). On eWind you only need to touch the panel if you want to change those defaults: from the basic display, hold the left and right buttons for 20 seconds to enter the T-menu, hold 20 seconds again for the P-menu (holding registers), and once more for the PC-menu (coils).

### In Home Assistant

1. Install **Enervent eAir & eWind** from **Settings → Marketplace → Add from link** using `https://github.com/Sopsy/ha-enervent-eair`.
2. Open **Settings → Devices & services → Add integration** and search for **Enervent**.
3. Pick **Modbus TCP** or **Modbus RTU** and enter your connection details.
4. Check the **Controller** (**eAir** or **eWind**) and **Installed options**. The setup probes the unit and preselects what it finds; tick anything else your unit has. **Week & annual time programs** (115 entities) and **Alarm history** (20 entities) are left off unless you opt in.

Use **Reconfigure** from the entry menu later to change the connection, controller or installed options; entities for deselected options are cleaned up automatically.

## Options

Both options live under **Configure** and start off:

- **Allow changing settings**: Persistent settings — temperature setpoint, modes, weekly schedules, feature toggles and installer parameters — are stored in the MD motherboard's non-volatile memory, which wears out over many writes. Keeping this off prevents runaway automations from wearing out the board. Temporary impulses (**Manual boost**, **Overpressure** and **Overtime**), **Set clock**, **Acknowledge alarms** and **Filter replaced** always work while this is off.
- **Show installer settings**: Adds service-menu and commissioning controls — preset fan speeds, constant duct pressure setpoints and durations (Home, Away, Overpressure, Overtime, Manual boost, Humidity/CO₂/Temperature boost, Summer night cooling, Silent mode, cooker hood, central vacuum), boost and night-cooling limits, supply air, heating/cooling limitation, winter boost and preheater/earth-duct limits, heat pump settings (min fan speeds/pressures, extract coil & temperature, compressor max signal, defrost-only after-heating), alarm temperature limits, service reminder threshold, Arctic mode, constant duct pressure control (PID, dead zone, alarm limit and delays), filter guard (function, sensor ranges and alarm limits), room-sensor and mode enables, application mode (Home/Office), preheater and extra-heater configuration, humidity sensor type, digital input 1–9 functions, analog input sensor types and scaling, and filter test schedule. Wrong values here can stop the unit or make it run poorly.

## Entities

Only the sensors and controls most people use day to day are enabled by default: the climate and ventilation fan entities, core temperatures and extract humidity, supply and extract fan speeds, heat recovery efficiencies, temperature control step and controller output, heat recovery and after-heater status, **Eco mode**, **Service reminder**, **Filter replaced**, **Alarms**, and **Acknowledge alarms** (plus primary sensors for optional hardware you tick, such as room temperature or filter pressures). Everything else is added disabled so you can turn on only what you want.

### Climate and ventilation

The **Climate** entity controls the temperature setpoint and shows supply air temperature, extract air humidity and live activity (heating, cooling, drying, fan or off). Available HVAC modes depend on whether your unit has heating and/or cooling fitted.

Airflow is controlled through presets on either the **Climate** entity or the **Ventilation fan** entity, since MD boards report supply and extract fan speeds as read-only percentages:

- **Home** and **Away** switch between normal and reduced ventilation profiles (**Long away** is also available on eAir).
- **Boost** starts manual boost and **Overpressure** starts fireplace mode; both are timed impulses that return to normal automatically.
- **Silent** is available on eAir (suppresses automatic boosting). **Max heating** and **Max cooling** are also available on the **Climate** entity on eAir when a heater or cooler is installed and run until the target temperature is reached.

### Sensors, alarms and other controls

| Group | Included entities |
| --- | --- |
| Temperatures & humidity | Fresh air, supply air after heat recovery, supply air, extract air, exhaust air, extract relative humidity (current and 48h average), 24h outdoor average, and sensors for optional room panels, water heating coil, heat pump, dehumidification or NTC inputs. |
| Fans & heat recovery | Supply, extract and optional circulation fan speeds, supply and extract heat recovery efficiencies, temperature control step, controller output, and heat recovery / after-heater status. |
| Functions & mode status | **Eco mode**, CO₂/humidity boost enables, active heating/cooling switches, and status sensors for active modes, boosts and defrosting. On eAir, also **Silent mode**, **Summer night cooling**, **Overtime**, **Boost temperature** and **Temperature decrease**. |
| Service reminder | Days remaining until the next filter change (computed from the unit's interval and elapsed counter, with long-term statistics), a diagnostic **Service reminder elapsed** counter, a **Filter replaced** button (resets the elapsed counter, auto-clears the service reminder alarm and clears dirty-filter alarms without enabling persistent writes, refusing repeats within 7 days — or 1 day when writes are allowed), and a **Service reminder interval** configuration number. |
| Alarms | **Alarms** reports `"No alarms"` or the newest raised alarm, prioritizing unacknowledged alarms, with active alarm details in its attributes. Also includes **Alarm Class A**, **Alarm Class B**, an **Acknowledge alarms** button, a disabled-by-default **Clear alarm log** button (requires **Allow changing settings**), and optional 20-entry **Alarm history**. |
| Clock & diagnostics | **Clock offset** (minutes ahead of Home Assistant) and **Set clock**, uptime, active time programs, active duct pressure targets, eAir network and eAir web status, board code, fan 0–10 V calibration curves, alarm delays, and MD 1.18+ board I/O. |
| Time programs | Optional 20 weekly schedule slots and 5 annual schedule slots on eAir (weekdays/dates, start time, stop time and function). |

Polling runs every 10 seconds and reads only enabled entities. The alarm log is only scanned while a Class A or Class B alarm is raised, slow diagnostic values refresh every 5 minutes, and writes trigger a follow-up poll about a second later.

### Automation examples

Boost ventilation when bathroom humidity spikes:

```yaml
alias: Boost Enervent during high humidity
triggers:
  - trigger: numeric_state
    entity_id: sensor.bathroom_humidity
    above: 70
actions:
  - action: climate.set_preset_mode
    target:
      entity_id: climate.enervent_eair
    data:
      preset_mode: boost
```

Trigger fireplace overpressure from a button:

```yaml
alias: Enervent fireplace mode
triggers:
  - trigger: state
    entity_id: input_button.light_fireplace
actions:
  - action: fan.set_preset_mode
    target:
      entity_id: fan.enervent_eair_ventilation
    data:
      preset_mode: overpressure
```

## Good to know

- MD boards report their family, hardware, software, bootloader versions and (when programmed at `hreg 706–708`) 10-digit serial number. Units are identified in Home Assistant by their connection details.
- Weekday bitmask registers (**Week program weekdays**, **Summer night cooling weekdays**, **Alarm Class B relay weekdays** and **Filter test weekdays**) are **Sunday-first**: `1` = Sun, `2` = Mon, `4` = Tue, `8` = Wed, `16` = Thu, `32` = Fri, `64` = Sat (`127` = all days, `62` = Mon–Fri).
- The unit's writable clock does not have a seconds register and leaves the running seconds counter untouched, so **Set clock** sets the closest minute (within ±30 s) and **Clock offset** is reported in minutes.
- The uptime counter wraps back to zero after roughly 45 days.
- Modbus and network parameters (address, baud rate, parity, TCP/RTU interface, DHCP, IP/gateway/mask/DNS) and factory-level diagnostics (fan 0–10 V calibration curves, alarm trigger delays and board code) are read-only and disabled by default so remote changes cannot cut off communication.
- `hreg 34` (`HREG_NWK_STATUS`, Ethernet fault/link bitfield in Enervent's sheet) is intentionally not exposed: on live MD Rev.C hardware (SW 1.44) it stays stuck at `0x0001` (`EMAC_STATUS_FAIL`, link bit `0`) even while Ethernet Modbus TCP and eAir web are working normally.

## Troubleshooting

- **The unit does not respond**: Verify the IP/port or serial device, Modbus address (`1`), baud rate (`19200`) and parity (`none`). For eAir TCP, check display SW v2.08+, coil 73 = `1` in menu `1006`, and make sure no other Modbus TCP client is connected. For RS-485, check A/B wiring on **X26**.
- **Modbus device is already in use**: Another integration is using the same gateway or serial port with different link settings. Match the settings in both.
- **Changes are refused**: Enable **Allow changing settings** in the device options.
- **Reporting an issue**: Use **Download diagnostics** from the entry menu and attach the file. Your host, serial path, IP addresses, unit serial number and eAir web PIN are automatically redacted.

## Development

All 0-based holding registers and coils live in [`registers.yaml`](custom_components/enervent_eair/registers.yaml), entity names in [`translations/en.json`](custom_components/enervent_eair/translations/en.json), and icons in [`icons.json`](custom_components/enervent_eair/icons.json).

Run lint, strict type checks and the test suite with Python 3.14:

```sh
python -m pip install -r tests/requirements.txt
ruff check custom_components tests
ruff format --check custom_components tests
python -m mypy --strict --explicit-package-bases custom_components/enervent_eair tests
python -m coverage run --branch --source=custom_components/enervent_eair -m pytest tests
python -m coverage report --show-missing
```

### Undocumented registers

A full read-only scan (`0–65535`) of an eAir MD Rev.C unit (SW 1.44, bootloader 101) showed contiguous readable maps of `hreg 0–799` (FC03) and `coil 0–79` (FC01); everything outside those ranges, as well as FC02, FC04 and FC43, returns exception `0x01`. The built-in TCP server times out on FC03 reads larger than 123 registers, so [`coordinator.py`](custom_components/enervent_eair/coordinator.py) caps each request at 120 registers. Unconnected NTC inputs read `-36.2 °C` (`65174`) and absent board outputs read `0xFFFF`, both ignored during feature auto-detection.

Registers and coils confirmed against Enervent's eWind `c1–c32` parameter mappings, eAir manuals, KNX/Modbus tables or alarm-code indexing are declared in [`registers.yaml`](custom_components/enervent_eair/registers.yaml). Panel-adjustable settings are exposed as `installer` entities (requiring **Allow changing settings** to write), while calibration curves, alarm delays and network/board metadata remain read-only.

The remaining unexposed addresses did not change over a 77-minute capture and appear to hold EEPROM configuration, calibration or factory metadata (do not write to them without Enervent documentation):

| Address | Likely content |
| --- | --- |
| `hreg 34` | Documented `HREG_NWK_STATUS` bitfield; omitted because MD Rev.C SW 1.44 always reports `0x0001` (fault=1, link=0) even over working Ethernet |
| `hreg 43` | Static firmware/EEPROM checksum or tag between RTC (`37–42`) and `HREG_MODE` (`44`) |
| `hreg 50, 53, 57, 103` | Live active supply fan speed target (`50`), auxiliary fan / overrun / away slots (`53, 57, 103`) |
| `hreg 71, 73, 75, 78, 80–81, 84–87` | RH, CO₂ and temperature boost PI tuning (P-bands, I-times, hysteresis) |
| `hreg 140–154, 158–161, 165–171` | Cascade factor, temperature PI tuning, HRC defrost hysteresis and 48h RH averaging parameters |
| `hreg 173–183, 193–195` | Internal thresholds, Eco/defrost parameters and factory-wired DI10–DI12 functions (`193–195`) |
| `hreg 381` | Unused stop-year slot in Annual program 5 |
| `hreg 539–543, 546–550, 569–573` | Extended alarm delays/thresholds (codes 15–19, 22–28) and fan rotation guard (`542, 569, 570`) |
| `hreg 600, 605–607, 609–619, 621–623, 626–628, 631, 633–636, 639` | Secondary preheater/defrost/compressor parameters (`606`), filter pressure auxiliary thresholds (`618, 622`) and factory constants (`633–634`) |
| `hreg 642–644, 647, 649–652` | Auxiliary constant duct pressure / VAV PID parameters |
| `hreg 665, 668, 674–679` | eAir cloud detail code (`665`: `900` connected, `901` disabled, `906` timeout, `6` needs pairing), network state (`668` transitions `1 → 2` after boot) and cloud/timezone flags (`674–675`) |
| `hreg 701, 704, 709, 711–715, 717–721, 724–726, 732` | Extra-heater parameter, Initial Setup wizard screen selector (`704`), EEPROM backup/setup command (`724`: `"SA"`/`"KU"`), high-temperature cutoffs, 5-point ramp and Modbus bus timing |
| `hreg 738–754, 773, 775–779` | Unused / unprogrammed EEPROM (`0xFFFF`, `753` set to `0x6000` when eAir web activates); `hreg 799` is the documented eAir connection-test ping register (`0xFFFF` idle, `1` after web ping) |
| `coil 13, 16, 17, 22, 27, 33, 38, 39, 44–46, 53, 64–67, 70–71, 74–79` | Internal mode/feature/eAir flags (`coil 17` = initial setup required flag, clears on wizard completion; `coil 27` pulses during airflow setup; `coil 33` stays `1` without preheater; `coil 38` = emergency stop switch type; `coil 45` mirrors supply/room vs extract control mode; `coil 53` = `COIL_LTO_EN`, unused on MD; `74–79` padding) |
