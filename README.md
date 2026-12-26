# kermi-ha-bridge

*Local API bridge for the Kermi x-change heat pump — full Home Assistant control, no cloud, no Modbus.*

![Version](https://img.shields.io/badge/version-v0.15.0-blue) ![License](https://img.shields.io/badge/license-MIT-green) ![Tests](https://img.shields.io/badge/tests-634%20passing-brightgreen) ![AppDaemon](https://img.shields.io/badge/AppDaemon-4.x-orange)

AppDaemon app that bridges the **Kermi x-change dynamic** heat pump (x-center Interfacemodul) to Home Assistant via its local HTTP API. Publishes 20+ `sensor.kermi_*` entities and six control services — with no Modbus adapter, no cloud dependency, and no third-party middleware.

Works with both firmware families:
- **Classic** (`HP_*` GUIDs) — original x-change dynamic firmware; 20 sensors
- **Rubin / x-change dynamic pro** (`Rubin_*` / `BufferSystem_*` GUIDs) — newer firmware; 26 sensors including 6 additional heat pump metrics

The bridge auto-detects firmware at startup via WellKnownName resolution and selects the correct datapoint GUIDs automatically. No manual configuration is needed for firmware type.

> **Note:** Requires the Kermi x-center Interfacemodul reachable on your LAN and AppDaemon 4.x running alongside Home Assistant.

---

## Contents

- [Prerequisites](#prerequisites)
- [Installation](#installation)
  - [Manual installation (recommended)](#manual-installation-recommended)
  - [Via HACS (experimental)](#via-hacs-experimental)
  - [Updating](#updating)
- [Config reference](#config-reference)
- [Verifying the installation](#verifying-the-installation)
- [Firmware variants](#firmware-variants)
- [Write readback](#write-readback)
- [Published entities](#published-entities)
- [Available services](#available-services)
- [Events fired](#events-fired)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

---

## Prerequisites

Before installing, confirm:

- **Kermi x-center Interfacemodul** is reachable from the HA host on port 80.
  Check with: `nc -zv <ip> 80`
- **x-center web UI password** — shown on the unit sticker (typically the last 4 characters of the serial number). Confirm by logging in to `http://<ip>` in a browser.
- **AppDaemon 4.x** is installed and running alongside Home Assistant.
- *(Optional)* **MQTT broker** — only needed if you want MQTT Discovery entities. The Mosquitto broker add-on works. If you use AppDaemon's native `set_state()` path, no MQTT broker is required.

---

## Installation

### Manual installation (recommended)

> **AppDaemon must be installed first.** This is an AppDaemon app — it is **not** a standard Home Assistant integration.

**Step 1 — Copy files**

> **Important:** Copy only the `apps/kermi_bridge/` subdirectory — not the repository root. The `kermi_bridge/` directory (underscored, not hyphenated) must sit directly inside AppDaemon's `app_dir`. Find it by checking the AppDaemon log for the `Import paths:` line.

```bash
git clone <repo-url>
# Common locations for <apps_dir>:
#   /root/addon_configs/a0d7b954_appdaemon/apps  (AppDaemon add-on default)
#   /config/appdaemon/apps                        (if app_dir points to HA config)
cp -r kermi-ha-bridge/apps/kermi_bridge <apps_dir>/
```

No extra Python packages are needed beyond AppDaemon's bundled `aiohttp` and `pyyaml`.

**Step 2 — Register the app**

Add to `<apps_dir>/apps.yaml`:

```yaml
kermi_bridge:
  module: kermi_bridge.kermi_bridge
  class: KermiBridge
  em_config_path: <apps_dir>/kermi_bridge/config.yaml
  # mqtt_discovery: true   # Uncomment to enable MQTT Discovery (requires MQTT broker)
```

**Step 3 — Create the config file**

Create `<apps_dir>/kermi_bridge/config.yaml`:

```yaml
kermi_bridge:
  host: 192.168.1.121
  password: "1234"
  poll_interval_s: 30
  circuits: [MK1, MK2]
```

See [Config reference](#config-reference) for all options.

**Step 4 — Restart AppDaemon**

Then verify: see [Verifying the installation](#verifying-the-installation).

---

### Via HACS (experimental)

> **Note:** HACS installation of AppDaemon apps can be unreliable depending on the HACS version and AppDaemon add-on configuration. Manual installation above is more predictable.

> **AppDaemon must be installed first.**

**Step 1 — Add the custom repository**

1. In HACS → three-dot menu → **Custom repositories**
2. Paste the repository URL
3. Set the **Category to "AppDaemon"** — not "Integration" (that will fail with a compliance error)
4. Click **ADD**, then find and install "Kermi HA Bridge"

**Step 2 — Register the app in `apps.yaml`**

Add to `/config/appdaemon/apps/apps.yaml`:

```yaml
kermi_bridge:
  module: kermi_bridge.kermi_bridge
  class: KermiBridge
  em_config_path: /config/appdaemon/apps/kermi_bridge/config.yaml
  # mqtt_discovery: true   # Uncomment to enable MQTT Discovery (requires MQTT broker)
```

**Step 3 — Create the config file**

Copy `apps/kermi_bridge/config.yaml.example` to `/config/appdaemon/apps/kermi_bridge/config.yaml`, then edit it:

```yaml
kermi_bridge:
  host: 192.168.1.121        # x-center IP address
  password: "1234"           # web UI password (see unit sticker)
  poll_interval_s: 30
  circuits: [MK1, MK2]
```

See [Config reference](#config-reference) for all options.

**Step 4 — Restart AppDaemon**

Then verify: see [Verifying the installation](#verifying-the-installation).

### Updating

Replace all `*.py` files in `<apps_dir>/kermi_bridge/`, keep your `config.yaml`, and restart AppDaemon. Read "Upgrading" in the [changelog](CHANGELOG.md) first.

---

## Config reference

All keys go under the `kermi_bridge:` mapping in `config.yaml`.

| Key | Required | Default | Description |
|---|---|---|---|
| `host` | **yes** | — | x-center IP address (e.g. `192.168.1.121`) |
| `password` | **yes** | — | Web UI password (see unit sticker) |
| `circuits` | **yes** | — | Heating circuits to expose; valid values: `MK1`, `MK2`, `HK` |
| `poll_interval_s` | no | `30` | Poll interval in seconds (minimum `10`) |
| `max_failures` | no | `5` | Consecutive failures before `kermi_bridge_connection_error` fires |
| `timeout_s` | no | `10` | Per-request HTTP timeout in seconds |
| `readback_delay_s` | no | `2.0` | Seconds to wait before reading a written control value back (1-60); see [Write readback](#write-readback) |
| `device_id` | no | auto | x-center device GUID — omit to let the bridge discover it |

The following keys go in `apps.yaml` (not `config.yaml`), under the `kermi_bridge:` app registration:

| Key | Default | Description |
|---|---|---|
| `mqtt_discovery` | `false` | Set to `true` to publish MQTT Discovery messages. Requires an MQTT broker configured in AppDaemon. When `false`, the bridge uses AppDaemon's `set_state()` API instead. |
| `mqtt_discovery_prefix` | `homeassistant` | MQTT discovery topic prefix. Change only if your broker uses a non-standard prefix. |

> **`device_id`:** Omit this in almost all cases — the bridge discovers it from the x-center at startup. To find it manually: `GET http://<ip>/api/Device/GetAllDevices/00000000-0000-0000-0000-000000000000`

---

## Verifying the installation

After restarting AppDaemon, check the following in **HA Developer Tools → States**:

- [ ] `sensor.kermi_bridge_status` = `ok`
- [ ] `sensor.kermi_outside_temp` shows a plausible value (not `unknown` or `unavailable`)
- [ ] All `sensor.kermi_*` entities are present and updating

Test a service call in **Developer Tools → Services**:

```yaml
service: kermi_bridge/set_energy_mode
data:
  mode: COMFORT
```

Confirm `sensor.kermi_energy_mode_mk1` changes to `COMFORT`.

If using MQTT Discovery (`mqtt_discovery: true`), also verify that entities appear in the HA device registry under **"Kermi x-change"**.

---

## Firmware variants

The bridge supports two Kermi firmware families. It detects which one is running at startup by resolving WellKnownNames from the x-center API, then selects the correct datapoint GUIDs automatically.

| Firmware | GUID prefix | Sensors |
|---|---|---|
| Classic (original x-change dynamic) | `HP_*` | 20 (all classic sensors) |
| Rubin / x-change dynamic pro | `Rubin_*`, `BufferSystem_*` | 26 (20 classic + 6 Rubin-only) |

**Rubin-only sensors** (see [Published entities](#published-entities)) report no value on classic firmware (`unknown`, or `unavailable` for text sensors, see [Missing values](#missing-values)) — this is expected. They become active only when the x-center identifies as Rubin/BufferSystem firmware.

**x-change dynamic pro (Rubin with two power modules), experimental:** the bridge maps outside temperature, MK1 flow temperature and setpoint, WEZ 1/2 status (raw integer codes, not yet verified on this firmware), global alarm and temperature spread. When exactly one heating power module is identified (WizardAnswer `PowermoduleFunctionType` 1), heating-side DeviceType 95 values (buffer temperature, heating setpoint, MK1 flow temperature and setpoint, WEZ 2 status) are read from it; this applies to DeviceType 95 only. If the heating module cannot be identified, MK1 flow temperature/setpoint and WEZ 2 status stay without a value rather than being read from a possibly wrong module; WEZ 1 status does the same when the DHW module cannot be identified. Not available on this firmware: kWh counters, SCOP, average COP, EVU status, alarm number, fan power, MK2 flow temperature, quiet mode and PV available power (they stay without a value). Writable controls (energy mode, curve shift, WEZ mode), WEZ operating hours and per-module heater power are not supported yet. Re-mapped or re-routed datapoints (outside temperature only if its device changes) are read on probation in a request of their own until confirmed on real hardware, so datapoints the device does not know can never blank them.

If GUID resolution fails at startup (e.g. the x-center is temporarily unreachable), the bridge falls back to the hardcoded classic GUIDs and logs a warning. It asks again for the missing part after an hour, then at growing intervals up to a day, without a restart.

---

## Write readback

Every control write is read back from the x-center after `kermi_bridge.readback_delay_s`. If the value is unchanged the write is retried once; the outcome is recorded per key.

**Verified keys:** `energy_mode_mk1|mk2|hk`, `wez_mode_1|2`, `heating_curve_shift_mk1|mk2|hk`, `dhw_setpoint`, `quiet_mode`. The DHW one-shot setpoint and trigger are not verified.

**Record states:** `pending`, `ok`, `ok_clamped` (DHW setpoint held at the 60 °C firmware maximum), `overridden` (device holds neither the expected nor the previous value; never retried), `failed` (no effect after one retry, or the write or retry write raised an error), `unverifiable` (readback unavailable or the write was cancelled). An `ok` record whose device value later changes (e.g. edited on the touchscreen) becomes `overridden` ("changed after verify") at the next poll.

**`kermi_bridge.readback_delay_s`** (float, 1-60, default `2.0`) is set in `config.yaml` with the other `kermi_bridge:` keys.

**`kermi_write_verify` sensor:** state is the number of failures in the last 24 h; attributes are `schema` (currently `1`), `records` (per-key record) and `last_failure`. With MQTT discovery the poll also publishes device truth for the curve-shift numbers, the DHW setpoint number and the quiet-mode switch (legacy mode publishes no control truth and no `kermi_write_verify` sensor, so verify and drift outcomes appear only in the log).

> The live entity id is only known after first discovery; HA typically adds a `heizungskeller_` prefix (e.g. `sensor.heizungskeller_em_kermi_bridge_kermi_write_verify`). Check Developer Tools -> States.

---

## Published entities

### Missing values

When the heat pump does not deliver a value, or delivers an invalid number, numeric sensors (anything with a unit or state class, e.g.
temperatures, power, COP) and binary sensors (EVU lock, global alarm) show `unknown`. Text sensors (HP state,
WEZ status, defrosting, bridge status) show `unavailable`. HA rejects any non-numeric text on a numeric sensor
and would otherwise keep showing the last reading.

The same happens to all sensors when the heat pump cannot be read: after `max_failures` failed polls in a row, or at once
when the login is rejected. Controls (energy modes, WEZ modes, setpoints, curve shift, quiet mode) keep their last value.
`sensor.kermi_bridge_status` stays available and shows the reason.

Sensors available on **all firmware**:

| Entity | Description |
|---|---|
| `sensor.kermi_outside_temp` | Outside temperature (°C) |
| `sensor.kermi_outside_temp_avg` | Average outside temperature (°C) |
| `sensor.kermi_flow_temp_mk1` / `_mk2` | Flow temperatures, circuits MK1/MK2 (°C) |
| `sensor.kermi_hot_water_temp` | DHW tank temperature (°C) |
| `sensor.kermi_buffer_temp` | Buffer temperature (°C) |
| `sensor.kermi_heating_setpoint` | Global heating setpoint (°C) |
| `sensor.kermi_setpoint_mk1` | MK1 circuit setpoint (°C) |
| `sensor.kermi_compressor_power_kw` | Compressor power draw (kW) |
| `sensor.kermi_heating_output_kw` | Heating output power (kW) |
| `sensor.kermi_cop` | Instantaneous COP |
| `sensor.kermi_cop_heating_avg` | Average heating COP |
| `sensor.kermi_scop` | Seasonal COP |
| `sensor.kermi_lifetime_electricity_kwh` | Lifetime electricity consumed (kWh) |
| `sensor.kermi_lifetime_heat_kwh` | Lifetime heat produced (kWh) |
| `sensor.kermi_electricity_heating_kwh` | Electricity used for heating (kWh) |
| `sensor.kermi_electricity_dhw_kwh` | Electricity used for DHW (kWh) |
| `sensor.kermi_hp_state` | Heat pump state (int; 1 = active) |
| `sensor.kermi_smart_grid_status` | Smart grid status (int; 2 = normal) |
| `binary_sensor.kermi_evu_lock` | EVU lock active |
| `binary_sensor.kermi_global_alarm` | Heat pump alarm active (`alarm_number` attribute holds the fault code) |
| `sensor.kermi_fan_power` | Fan power draw (%) |
| `sensor.kermi_energy_mode_mk1` / `_mk2` / `_hk` | EnergyMode per circuit (ECO/NORMAL/COMFORT/CUSTOM) |
| `sensor.kermi_bridge_status` | Bridge health (`ok` / `unavailable` / `auth_error`) |
| `sensor.kermi_write_verify` | Write readback outcomes: state = failures in the last 24 h; attributes `schema`, `records`, `last_failure` (MQTT mode only; see Write readback) |

Sensors available on **Rubin / x-change dynamic pro firmware only** (no value on classic):

| Entity | Description |
|---|---|
| `sensor.kermi_is_defrosting` | Defrost cycle active (`true` / `false`) |
| `sensor.kermi_compressor_hours` | Compressor run hours (h, total_increasing) |
| `sensor.kermi_modulation_pct` | Compressor modulation (%) |
| `sensor.kermi_temp_spread` | Flow/return temperature spread (K) |
| `sensor.kermi_pv_available_power` | PV power available to the heat pump (kW) |
| `sensor.kermi_heater_power` | Electric heater power draw (kW) |

**DHW one-shot setpoint (number control):** `number.heizungskeller_em_kermi_bridge_kermi_dhw_one_shot_setpoint` (°C, 0–85, step 0.5; write via `number.set_value` in MQTT mode; the `heizungskeller_` prefix is the device's HA area and differs per install). It only stores the target and does not start a cycle; use the `trigger_dhw_oneshot` service or its button entity. Per the controller's documentation (not live-tested), once "TWE Einmalladung" is active the tank heats to this setpoint and the function then deactivates itself. Confirmed on classic firmware (`HP_TWESollEinmal`); the Rubin datapoint (`BufferSystem_OneTimeTweSetpoint`) is listed in Kermi's public WKN master file but not live-verified. The bridge does not clamp; the ~54 °C heat-pump-only ceiling is a caller concern.

---

## Available services

| Service | Key parameters | Notes |
|---|---|---|
| `kermi_bridge/set_energy_mode` | `mode` (ECO/NORMAL/COMFORT/CUSTOM), `circuits` (optional: one name or a list; default: the configured `circuits`) | Primary control lever for heat pump optimiser |
| `kermi_bridge/refresh` | — | Force an immediate poll |
| `kermi_bridge/set_dhw_setpoint` | `temperature` (float, °C) | Sets DHW tank setpoint (0–85 °C) |
| `kermi_bridge/trigger_dhw_oneshot` | — | Triggers a one-shot DHW heat cycle |
| `kermi_bridge/set_dhw_oneshot_setpoint` | `temperature` (float, °C) | Sets the one-shot DHW target (0–85 °C). Legacy mode only (`mqtt_discovery: false`); in MQTT mode use `number.heizungskeller_em_kermi_bridge_kermi_dhw_one_shot_setpoint`. Does not start a cycle — use `trigger_dhw_oneshot`. Heat-pump-only ceiling (~54 °C) is a caller concern |
| `kermi_bridge/set_quiet_mode` | `enabled` (bool) | Enables/disables compressor quiet mode |
| `kermi_bridge/set_heating_curve_shift` | `shift` (int, K), `circuits` (optional: one name or a list; default: the configured `circuits`) | Parallel-shifts the heating curve for the specified circuit(s) |

**EnergyMode values:**

| Mode | Effect | When to use |
|---|---|---|
| ECO (1) | 0 K offset — efficiency priority | Default |
| NORMAL (2) | 0 K offset | Normal operation |
| COMFORT (3) | +2 K offset — preheat buffer | Solar surplus available |
| CUSTOM (4) | Configurable offset | Reserved |

---

## Events fired

| Event | Meaning |
|---|---|
| `kermi_bridge_connection_error` | Consecutive failures reached `max_failures`; polling continues |
| `kermi_bridge_auth_error` | Login rejected (once per streak); the bridge tries again after 5 min, then every 30 min |

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `No module named 'kermi_bridge'` in AppDaemon log | Files are in the wrong directory or named with hyphens. Check the `Import paths:` line in the log to find the expected app dir, then verify `kermi_bridge/` (underscored) exists directly inside it. |
| `sensor.kermi_bridge_status` = `auth_error` | Wrong password or x-center blocked the session — check unit sticker. Retried after 5 min, then every 30 min; a manual refresh tries at once |
| `sensor.kermi_bridge_status` = `unavailable` | Host unreachable; check IP and `nc -zv <ip> 80` |
| All sensors `unknown` / `unavailable` after poll | Device ID mismatch; try omitting `device_id` to force auto-discovery |
| Log info `N datapoint(s) not confirmed by the device catalogue, read separately (DeviceType 0 is not consulted): …` | Informational. The device does not list those datapoints (DeviceType 0 is not consulted), so the bridge reads them in a second request that cannot affect the other sensors. This costs one extra request per poll. |
| Log warning `unconfirmed datapoint(s) rejected by the device, retrying in 60 min: …` | The device really does not know those datapoints. They stay without a value and are retried hourly; every other sensor is unaffected. Open an issue with the listed names and your firmware if you expected them to exist. |
| Log warning `datapoint listed in the device catalogue but rejected, reading it separately: <key>` | That datapoint is in the main batch (normally because the device catalogue lists it) but the device rejected it, which would otherwise fail the whole read. The bridge now reads it in the separate request until the bridge (AppDaemon app) restarts, so every other sensor keeps working. If that request is rejected too, the datapoint is handled like an unconfirmed one (no value, retried hourly). Open an issue with the name and your firmware if you expected it to exist. |
| Log warning `device rejected too many catalogue-listed datapoints in one read (N) — treating as a read failure` | The device rejected many datapoints of the main batch at once, which points to a temporary device or session problem rather than unknown datapoints. Nothing is moved to the separate request; the read fails and is retried on the next poll. If it persists, run `diagnose_kermi.py` and open an issue with its output. |
| Log warning `read of unconfirmed datapoints (probation) rejected, not an unknown GUID: …` (or `(unconfirmed)`) | The device rejected the separate request for a reason other than an unknown datapoint. Only the datapoints read separately are skipped (logged once per streak and per request, i.e. probation and other unconfirmed datapoints separately; INFO `reads of unconfirmed datapoints (probation) recovered` on recovery); every other sensor is unaffected. |
| Log info `N datapoint(s) on probation (new mapping), read separately: …` | Informational. Those datapoints were re-mapped or re-routed for your firmware (x-change dynamic pro), so they are read in a request of their own; if one is wrong only that sensor is lost, and unknown datapoints cannot affect them. This costs one more request per poll. |
| Log info `cannot identify a single heating power module (N found among M)` | x-change dynamic pro with several power modules: the bridge could not tell which one is the heating module (WizardAnswer missing, or more than one heating module). Heating-side datapoints are not re-routed; MK1 flow temperature/setpoint and WEZ 2 status stay without a value rather than being read from a possibly wrong module. Open an issue with the `Device/GetAllDevices` output (`diagnose_kermi.py` section 2). |
| Rubin-only sensors always `unknown` / `unavailable` | x-center is running classic firmware — this is expected; those sensors only exist on Rubin/x-change dynamic pro firmware |
| Bridge not appearing in HA at all | AppDaemon log error — check `em_config_path` in `apps.yaml` is an absolute path and the file exists |
| MQTT entities not appearing | `mqtt_discovery: true` is set but no MQTT broker is configured in AppDaemon — check AppDaemon's `appdaemon.yaml` for a `plugins.MQTT` block |

AppDaemon log location: `/config/appdaemon/logs/appdaemon.log`

---

## Development

```bash
pip install -r requirements.txt
python -m pytest tests/ -v
```

---

## Licence

[MIT](LICENSE) © 2026 Martin Zenker
