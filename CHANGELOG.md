# Changelog

All notable changes to kermi-ha-bridge are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

Versions align with the kermi_bridge subsystem releases in `ha-energy-manager`.

## [Unreleased]

## [0.15.0] — 2026-12-31

New installations work again without extra Python packages, a heat pump that does not know some datapoints no longer loses all its sensors, and every control write is checked on the device.

### Upgrading

Replace all `*.py` files in `apps/kermi_bridge/`, keep your `config.yaml`, and restart AppDaemon. No setting has to change. Check these if you use them in automations or dashboards:

- **Outages are visible.** After `max_failures` failed polls, or at once when the login is rejected, all sensors go to `unknown` (text sensors to `unavailable`). Before, they kept the last reading. An automation that reads a temperature must handle this. Controls keep their value.
- **EVU lock** (`binary_sensor.kermi_evu_lock`) shows On and Off instead of Locked and Unlocked. The state values `on` and `off` are the same.
- **Legacy mode only** (`mqtt_discovery: false`): `set_heating_curve_shift` without `circuits` writes all circuits in your `config.yaml`, including HK. Before, it wrote MK1 and MK2.
- **New sensor** `kermi_write_verify` (MQTT mode): the number of writes in the last 24 hours that had no effect.

The mappings for the x-change dynamic pro are **experimental**: they are read-only, come from one device's datapoint list and have not been confirmed on hardware. Reports are welcome in issue #5.

### Added
- Write readback: every control write (`energy_mode_mk1|mk2|hk`, `wez_mode_1|2`, `heating_curve_shift_mk1|mk2|hk`, `dhw_setpoint`, `quiet_mode`) is read back after `readback_delay_s`, retried once if it had no effect, and reported on the new `kermi_write_verify` sensor (state = failures in 24 h; attributes `schema`, `records`, `last_failure`). Record states: `pending`, `ok`, `ok_clamped` (DHW max 60 °C), `overridden`, `failed`, `unverifiable`. Verification runs in tracked background tasks after the awaited write; they are cancelled on `terminate()`, and a cancelled write records `unverifiable`.
- `write_verifier.py` — async verifier with per-key generation, so a newer command never gets overwritten by an older retry; the repeat-check only coalesces when no newer command is mid-write.
- Poll publishes device truth for the curve-shift numbers, DHW setpoint number and quiet-mode switch (MQTT mode only; legacy mode has no control truth and no verify sensor, outcomes are logged only), skipping keys with a verify in flight. Drift detection: an `ok` record whose device value changes becomes `overridden` ("changed after verify").
- `kermi_bridge.readback_delay_s` config key (float 1-60, default 2.0).
- x-change dynamic pro (Rubin, two power modules) read-only mappings: `outside_temp` (`LuftTemperatur`), `flow_temp_mk1` (`HeatingCircuit_TemperatureActualValue`), `setpoint_mk1` (`HeatingCircuit_TemperatureSetpoint`), `wez1_status` (`BufferSystem_BivalenceStateDetailTwe`), `wez2_status` (`BufferSystem_BivalenceStateDetailHeating`). WEZ status values are passed through as raw integers; their codes are not verified on this firmware. `global_alarm` and `temp_spread` fall back to known GUIDs when the device has no well-known name for them (INFO line reports the count).
- Re-mapped or re-routed datapoints start on probation: keys whose GUID or device the new mapping changed (`outside_temp` only if its device changes) are read in a `ReadValues` request of their own until confirmed, separate from both the main batch and the other unconfirmed datapoints. A wrong mapping can only cost that one sensor, and datapoints the device does not know can never blank a probation sensor (INFO `… on probation (new mapping), read separately: …`). Cost while on probation: one more request per read.

### Changed
- `kermi_client.py` — `ReadValues` responses with `StatusCode != 0` raise `KermiReadError` (a `KermiConnectionError`); a missing `StatusCode` is tolerated. New separate control read (`read_control`).
- `kermi_client.py` — 401 re-login is single-flight (one login for concurrent 401s).
- Legacy `_svc_*` handlers route through the `_do_set_*` coroutines, so both paths get readback.
- The DHW one-shot is not verified.

### Fixed
- `kermi_client.py` — a 401 on the device list logs in again and retries once, like every other request. Before, one dropped
  session while connecting stopped polling until AppDaemon was restarted.
- `kermi_client.py` — a reply with malformed or empty JSON is now a connection error, so the poll reports `unavailable` and
  counts it. Before, the poll stopped with an unhandled exception and `kermi_bridge_status` kept its old value.
- `kermi_client.py` — one value the bridge cannot parse now costs only its own sensor instead of the whole poll.
- `kermi_client.py` — concurrent calls connect only once, and a call during a re-login waits for it. Before, a second full
  connect could reset the resolved datapoint GUIDs while another request was using them.
  Calls that wait for a connect share its failure, and none of them reconnects after the app was stopped.
- `kermi_bridge.py` — `kermi_write_verify` falls back when a failure is older than 24 h; before, the old count stayed until
  the next control write.
- `kermi_bridge.py` — `set_quiet_mode` reads the texts `off`, `false` and `0` as off (they switched quiet mode on) and
  rejects anything that is not on/off, by service and by MQTT, with an ERROR line.
- `diagnose_kermi.py` — sections 4 and 5 no longer stop at a datapoint without a well-known name, display name or sort order.
- `mqtt_mixin.py` — a missing value on a numeric sensor (unit or state class, e.g. `kermi_cop`, `kermi_cop_heating_live`,
  `kermi_cop_dhw_live`, temperatures, power) or on a binary sensor (`kermi_evu_lock`, `kermi_global_alarm`) is now
  published as `None`, which HA shows as `unknown`. Before, the bridge sent `unavailable`, which HA rejected with a
  "Value error" in its log while keeping the last reading. **Behaviour change:** these entities now go `unknown`
  instead of freezing. Text sensors still show `unavailable`. See README "Missing values".
- `config_loader` no longer requires voluptuous (regression of the v0.10.3 fix, reintroduced by a sync) — fresh installs failed with `ModuleNotFoundError`. Validation is pure Python again, with unchanged behaviour. New guard tests: `test_config_loader_imports_without_voluptuous` (fresh interpreter with voluptuous blocked) and `test_app_modules_import_only_allowed_third_party` (AST scan: app modules may import only stdlib, `aiohttp`, `yaml`, `appdaemon`).
- Issue #5: a heat pump that does not know one of the bridge's hardcoded read GUIDs rejects the whole `ReadValues` batch (`EX_LO_DATAPOINT_005`), which left every sensor unavailable. `_resolve_guids` now classifies read/control datapoints whose GUID a healthy live catalogue does not list as *unconfirmed* and reads them in a **separate** `ReadValues` request after the confirmed one, so a rejection can no longer affect the confirmed sensors. This works the same on classic and Rubin firmware; a valid GUID that is merely unlisted (e.g. classic datapoints with no WKN alias, or ones that only exist on DeviceType 0, which is not consulted) is still read.
- When the separate request is rejected with `EX_LO_DATAPOINT_005`, the GUID named in `ExceptionData.Data.ConfigId` is dropped and the rest re-sent (the device names only the first unknown GUID, so this repeats; at most 12 further requests per read, shared with the fallback below). Bisection is now only the fallback, used when the rejection names no usable `ConfigId` or it matches no key or several. Any other `ErrorCode` stops the search without backing off anything further. Only keys proven invalid back off, per key, for one hour, and valid unconfirmed datapoints keep updating. If the 12-request limit is hit, the unchecked keys are not backed off and the search resumes on the next poll. The backoff only starts if any `ReadValues` request (confirmed, separate or re-send) succeeded within the last 10 minutes, so a session problem reported through `StatusCode` is not mistaken for an unknown GUID. Control reads and write verification are never suppressed by a sensor rejection, and vice versa. Datapoints that are backing off are absent from the sensor read (`unavailable`) and are not refreshed for the control entities (these keep their last published state); their write readback is `unverifiable`. If the device answers an unknown GUID with an HTTP error instead of `StatusCode != 0`, the unconfirmed datapoints are simply not read (one WARNING per failure streak) and the confirmed sensors are unaffected; the same applies when the separate request is rejected with an `ErrorCode` other than `EX_LO_DATAPOINT_005` (WARNING `read of unconfirmed datapoints (probation|unconfirmed) rejected, not an unknown GUID`, once per streak, INFO `reads of unconfirmed datapoints (probation|unconfirmed) recovered` on recovery). The streak is tracked per request (probation vs. the other unconfirmed datapoints), so one request recovering never ends or repeats the other's WARNING, and a connection failure of one of them is logged as `read of unconfirmed datapoints (…) failed` on the same terms. Cost: one extra `ReadValues` request per read (the sensor read and the control read each) on devices that have unconfirmed datapoints, so typically 4 requests per poll instead of 2, plus up to 12 extra requests per read after a rejection, and one re-send of the main batch per newly demoted datapoint on the poll it is first rejected (see below).
- Nothing is classified (one request, as before) when any catalogue fetch failed, returned an error status, or came back empty; an INFO line says so.
- A datapoint in the main batch that the device still rejects no longer fails the whole read: when the rejection (`EX_LO_DATAPOINT_005`) names exactly one key of the main batch, that key is moved to the separate request until the bridge (AppDaemon app) restarts and the main batch is re-sent, with a WARNING (`datapoint listed in the device catalogue but rejected, reading it separately: <key>`). At most half the main batch (at least 1, at most 12) is moved per read: if the device rejects more at once, it is treated as a device problem rather than bad GUIDs, nothing is moved, the read fails as a whole with one WARNING (`device rejected too many catalogue-listed datapoints in one read (N)`) and is retried on the next poll. Right after a (re)connect, before a full poll has succeeded, a single-datapoint read of such a key (write verification) costs two requests and is not backed off yet.
- `diagnose_kermi.py` no longer fails as a whole on a device that rejects one of its hardcoded GUIDs: it drops the rejected GUIDs (printing `Dropped (not on this device): <name> (<guid>)`) and retries the read.
- x-change dynamic pro with two or more DeviceType 95 power modules: heating-side DeviceType 95 datapoints (buffer temperature, heating setpoint, MK1 flow temperature and setpoint, WEZ 2 status) are now read from the heating power module (WizardAnswer `PowermoduleFunctionType` 1) instead of the first module, which can be the DHW one. This happens only when exactly one heating module is identified, and only for DeviceType 95 datapoints. Otherwise (missing WizardAnswer, or more than one heating module) nothing is re-routed, MK1 flow temperature/setpoint and WEZ 2 status stay `unavailable` rather than being read from a possibly wrong module, and an INFO line says `cannot identify a single heating power module`. Likewise WEZ 1 status stays `unavailable` when the DHW module (`PowermoduleFunctionType` 2) cannot be identified. Writable controls are never re-routed.

- `scripts/deploy.py` — an existing `config.yaml` is never changed; before, every run replaced it and dropped settings such as
  `device_id`. The `KERMI_*` variables are needed only for a first install, where `KERMI_CIRCUITS` no longer defaults to MK1.
  Overwritten files are saved to `temp/`, only changed files are uploaded and each is read back, `apps.yaml` with `!secret`
  no longer stops the script, and a new entry points to the folder the script writes to. If ha-energy-manager is installed,
  nothing is uploaded (exit 3) or restarted (exit 4) during a legionella cycle.
- `config_loader.py` — a YAML syntax error in `config.yaml` logs only its position. Before, the text could include the password.
- `kermi_client.py`, `mqtt_mixin.py` — a value that is not a number (NaN, infinity) counts as missing. Before, it was
  published as 0.0, which distorts energy statistics; an infinite curve shift ended the whole poll.
- `binary_sensor.kermi_evu_lock` — no device class any more: Home Assistant showed "Unlocked" while the utility lock was
  active. It now shows On and Off; the state values are unchanged.
- `kermi_bridge.py` — setting a value, changing it and setting it back within 5 s no longer loses the last command. Only a
  true repeat of the last accepted value is dropped (the limit from 0.10 dropped any value seen in the last 5 s).
  One-shot hot-water setpoints are written in the order they came.
- `kermi_bridge.py` — service calls (legacy mode only): `set_heating_curve_shift` without `circuits` writes the configured
  circuits, not always MK1 and MK2 (**behaviour change**: this includes HK if configured). `circuits` may be a single name;
  anything that is not a name or a list of names is an error and nothing is written.
- `kermi_bridge.py` — when the heat pump cannot be read, the sensors now show no value instead of the last reading: after
  `max_failures` failed polls, or at once when the login is rejected. Controls keep their value. **Behaviour change:** energy
  managers see `unknown` during an outage; ha-energy-manager aborts a running legionella cycle after 30 min without a tank
  reading and alerts (`legionella_revert_unconfirmed`) if its reset cannot be confirmed.
- `kermi_bridge.py` — a rejected login no longer stops polling until AppDaemon restarts: next try after 5 min, then every
  30 min, or at once with a refresh. `kermi_bridge_status` stays available, so `auth_error` is visible in MQTT mode.
- `kermi_bridge.py` — polls no longer overlap, nothing is published after the app stopped, and the cleanup of old curve-shift
  topics also covers the lower-case names.
- `kermi_client.py` — a datapoint catalogue that could not be read at start is asked for again after an hour, then at growing
  intervals up to a day. Before, the classic addresses stayed until AppDaemon restarted, which matters on Rubin firmware.
  Addresses already found are kept.
- `diagnose_kermi.py` — knows all datapoints of the bridge again (4 were missing, 4 names were outdated), marks catalogue
  entries the bridge finds by name or by an alternative address, and a test keeps its tables equal to the client's.

### Known limitations
- x-change dynamic pro: writable controls (energy mode, curve shift, WEZ mode), WEZ operating hours and per-module heater power are not supported yet.
- x-change dynamic pro: `kermi_modulation_pct` may show a power in kW instead of a percentage; the unit is not confirmed.
- The behaviour during an outage and after a rejected login is covered by tests but has not occurred on a real device yet.

### Tests
- Full suite: 634 passed.

## [0.14.0] — 2026-10-02

### Added
- `kermi_client.py` — `set_dhw_oneshot_setpoint(temp)` (float °C, 0–85) writes the one-shot DHW target (WKN `HP_TWESollEinmal`, live-confirmed on classic firmware; Rubin `BufferSystem_OneTimeTweSetpoint` from Kermi's WKN master file, not live-verified); read-back `dhw_oneshot_setpoint` is published each poll. Writing it does not start a cycle; per the controller's documentation (not live-tested) it heats to the target once "TWE Einmalladung" is activated, then deactivates the function. No clamp at 54 °C — the heat-pump-only ceiling is a caller concern.
- `kermi_bridge.py` — `number.heizungskeller_em_kermi_bridge_kermi_dhw_one_shot_setpoint` (uid `kermi_dhw_oneshot_setpoint`, °C, 0–85, step 0.5) via MQTT Discovery, and AppDaemon service `kermi_bridge/set_dhw_oneshot_setpoint` (`temperature`), registered only in legacy mode (`mqtt_discovery: false`); in MQTT mode the number entity is the write path.

## [0.13.0] — 2026-07-02

### Added
- `kermi_client.py` — two new live-probed datapoints: `global_alarm` (bool, "Alarm active") and `fan_power` (float, %). `alarm_number` ("Alarm number", fault code) is also read but not exposed as its own entity.
- `kermi_bridge.py` — `binary_sensor.kermi_global_alarm` (`device_class: problem`, `alarm_number` fault-code attribute) and `sensor.kermi_fan_power` (%, `mdi:fan`) published via both the MQTT Discovery path and the legacy `set_state` path.
- `scripts/deploy.py` — standalone Samba-based deploy script; uploads `apps/kermi_bridge/` source files, patches remote `apps.yaml`, and restarts the AppDaemon add-on. Requires `EM_SMB_USER`, `EM_SMB_PASSWORD`, `EM_HA_TOKEN`, `KERMI_HOST`, `KERMI_PASSWORD` env vars.

## [0.12.0] — 2026-06-09

### Added
- `kermi_client.py` — WKN-based GUID resolution at connect time (`_resolve_guids()`): queries `Datapoint/GetConfigsByDeviceType` for every discovered device type, builds a WKN→GUID map, and patches `self._dp` with live GUIDs before the first poll. Falls back silently to hardcoded GUIDs on any failure. Fixes all sensor reads on Rubin firmware where classic `HP_*` GUIDs are rejected.
- `kermi_client.py` — `_DP_TO_WKN` table mapping each `dp_key` to an ordered WKN candidate list (classic first, Rubin/BufferSystem fallback); resolution picks the first WKN present in the live catalogue.
- `kermi_client.py` — 6 new Rubin-only sensors added (not present on classic firmware; populated only after successful WKN resolution): `is_defrosting` (bool), `compressor_hours` (h), `modulation_pct` (kW heating output), `temp_spread`, `pv_available_power`, `heater_power` (W from external electric heater).
- `kermi_bridge.py` — 6 new Rubin sensors included in MQTT Discovery, `_publish_sensors`, and `set_state` paths; appear as `unavailable` on classic firmware.
- `diagnose_kermi.py` — Section 5: full `Datapoint/GetConfigsByDeviceType` catalogue dump per device type with WKN, DisplayName, Unit, and bridge match annotation; helps identify GUID mismatches and available datapoints on unknown firmware variants.

### Fixed
- `kermi_client.py` — five wrong Rubin WKN names corrected (caused silent resolution failures):
  - `is_defrosting`: `Rubin_IsDefrosting` → `Rubin_IsDefrostingState`
  - `heater_power`: `BufferSystem_HeaterElectricalPower` → `BufferSystem_HeaterRequestedElectricalPower`
  - `heating_output_kw`: `Rubin_CalculatedPowerHeating` → `Rubin_CurrentOutputCapacity`
  - `wp_return_temp`: `Rubin_SecondaryInletTemp` → `Rubin_Link_B17_Ruecklauftemperatur_WP`
  - `wp_flow_temp_lc`: `Rubin_SecondaryOutletTemp` → `Rubin_Link_B16_Vorlauftemperatur_WP`
- `kermi_client.py` — split DT95 device routing: Rubin systems with separate Heating and DHW buffer system devices (DeviceType=95) now route `BufferSystem_Twe*` reads to the correct DHW device. DHW device is identified via `PowermoduleFunctionType==2` in `CustomProperties.WizardAnswer`; falls back to first DT95 device on classic firmware.
- `kermi_bridge.py` — `is_defrosting` published as string `"true"`/`"false"` (not `float(True)=1.0`) to satisfy the MQTT Discovery `binary_sensor` payload format.

## [0.11.0] — 2026-06-03

### Fixed
- `apps/kermi_bridge/kermi_bridge.py` — event loop captured via `asyncio.get_running_loop()` in `initialize()` and stored as `self._loop`; all 7 `_on_cmd_*` MQTT handlers now use `self._loop` instead of `asyncio.get_event_loop()`, which raises `RuntimeError` on Python 3.10+ when called from AppDaemon worker threads
- `tests/test_kermi_bridge.py` — added `TestMqttCommandPath` class (6 tests) covering the full sync→async scheduling path through `run_coroutine_threadsafe`; fixed `TestCommandRateLimiting::test_rapid_energy_mode_cmd_rate_limited` to remove dead `get_event_loop` monkeypatch

## [0.10.3] — 2026-05-14

### Fixed
- `apps/kermi_bridge/config_loader.py` — replaced `voluptuous` with pure-Python validation; `voluptuous` is not bundled with AppDaemon and was never listed as a `python_packages` requirement in the HACS install guide, causing `ModuleNotFoundError` on fresh installs. The public interface (`load_config`, `ConfigError`) and all error messages are unchanged.
- `requirements.txt` — removed `voluptuous>=0.14.0`; the addon now has zero pip dependencies beyond what AppDaemon ships with (`aiohttp`, `pyyaml`)

## [0.10.2] — 2026-05-11

### Fixed
- `apps/kermi_bridge/kermi_bridge.py` — event loop captured via `asyncio.get_running_loop()` in `initialize()` and stored as `self._loop`; all 7 `_on_cmd_*` MQTT handlers now use `self._loop` instead of `asyncio.get_event_loop()`, which raises `RuntimeError` on Python 3.10+ when called from AppDaemon worker threads
- `tests/test_kermi_bridge.py` — added `TestMqttCommandPath` class (6 tests) covering the full sync→async scheduling path through `run_coroutine_threadsafe`; fixed `TestCommandRateLimiting::test_rapid_energy_mode_cmd_rate_limited` to remove dead `get_event_loop` monkeypatch

## [0.10.1] — 2026-05-09

### Documentation
- `README.md` — manual installation instructions now explain that the target path depends on AppDaemon's configured `app_dir`; added warning that only `apps/kermi_bridge/` (underscored) should be copied, not the repository root; troubleshooting table gains a `No module named 'kermi_bridge'` entry directing users to check the `Import paths:` line in the AppDaemon log

## [0.10.0] — 2026-04-27

### Fixed
- `apps/kermi_bridge/kermi_bridge.py` — asyncio event loop now resolved at command-handler call time instead of during `initialize()`; prevents stale-loop errors after AppDaemon hot-reload
- `apps/kermi_bridge/kermi_bridge.py` — MQTT command rate limiting added: 5 s cooldown per `(handler, payload)` pair, 10 s for refresh; duplicate commands within the window are dropped with a DEBUG log

### Added
- `tests/test_kermi_bridge.py` — 6 new rate-limiting tests covering `_cmd_allowed()` helper and end-to-end handler deduplication

## [0.9.6] — 2026-04-11

### Documentation
- `README.md`, `info.md` — clarified HACS installation: explicit prerequisite that AppDaemon 4.x must be installed, and clear warning to select "AppDaemon" (not "Integration") as the category when adding the custom repository (fixes m-zenker/kermi-ha-bridge#3)

## [0.9.5] — 2026-04-09

### Fixed
- `kermi_bridge.py` — centralized MQTT discovery cleanup in `_mqtt_cleanup_all_variants()` method; removes duplicate sensors (e.g. `sensor.name_2`) by publishing empty payloads to all historical discovery topic paths (original short-name, unscoped device-prefixed, scoped device-prefixed). Previously each app implemented cleanup independently with inconsistent coverage, causing orphaned duplicate entities after discovery topic path changes in v0.9.4.
- `tests/test_kermi_bridge.py` — updated to verify cleanup publishes empty payloads to all discovery topic variants

## [0.9.4] — 2026-04-04

### Fixed
- `mqtt_mixin.py` — `_mqtt_cleanup_legacy()` no-op during MQTT operation; previously called `set_state(state="unavailable")` which paradoxically **created/resurrected** deleted entities in HA's state machine — now a no-op to prevent non-MQTT sensors from reappearing after user deletion. Root cause: AppDaemon's `set_state()` calls the HA `homeassistant/set` service, which creates missing entities as a side effect.
- `mqtt_mixin.py` — MQTT discovery unique_id now scoped with device identifier, fixing entity ID generation for all MQTT-discovered entities; previously unscoped unique_ids caused HA to generate incorrect entity IDs without device prefix (e.g. `sensor.kermi_wp_return_temp` instead of `sensor.em_kermi_bridge_kermi_wp_return_temp`), which prevented the 4 new WEZ sensors from v0.9.3 from appearing correctly

### Added
- `kermi_bridge.py` — automatic cleanup of legacy unscoped MQTT entities on startup; publishes empty payloads to MQTT discovery topics, triggering complete removal from HA entity registry instead of leaving orphaned unavailable entities

## [0.8.1] — 2026-03-26

### Fixed
- `kermi_bridge.py` — MQTT command callbacks crashed with `RuntimeError: There is no current event loop in thread 'thread-2'` because `asyncio.ensure_future()` was called from AppDaemon worker threads. Replaced with `asyncio.run_coroutine_threadsafe(..., self._loop)`, capturing the loop in `initialize()`.

## [0.8.0] — 2026-03-25

### Added
- `LICENSE` — MIT licence file
- `README.md` — tagline, shields.io badges (version, licence, tests, AppDaemon), table of contents, polished intro paragraph, Licence section

---

## [0.4.0] — 2026-03-25

### Added
- `mqtt_mixin.py` — new `MQTTMixin` shared base class providing MQTT Discovery helpers (sensor/binary_sensor/button/number/select/switch discovery, state/attribute/availability publishing, command subscriptions, legacy cleanup); opt-in via `mqtt_discovery: true` in `apps.yaml`
- `kermi_bridge.py` — 6 MQTT control entities when MQTT Discovery is enabled: per-circuit energy mode selects (mk1/mk2/hk), DHW setpoint number (0–85°C), heating curve shift numbers per configured circuit, quiet mode switch, DHW oneshot button, refresh button; replaces AppDaemon services for HA-native entity control
- `kermi_client.py` / `kermi_bridge.py` — added `sensor.kermi_electricity_heating_kwh` and `sensor.kermi_electricity_dhw_kwh`; split electricity counters (heating-only / DHW-only) are now polled and published with `device_class: energy`, `state_class: total_increasing` so both can be added as individual device consumption entries in the HA Energy Dashboard

### Fixed
- `kermi_bridge.py` — `kermi_bridge_status` was published twice during MQTT Discovery init (once from `_SENSOR_DISCOVERY` list without attrs_topic, then again manually with attrs_topic); removed the duplicate entry from the list
- `kermi_bridge.py` — `import asyncio` moved from 6 inline handler sites to module level
- `kermi_bridge.py` — added `unit_of_measurement` to all `_ENTITY_ATTRS` entries that carry a `device_class`; HA 2026.3 rejects `set_state` calls for `power`, `temperature`, and `energy` device-class sensors that omit the unit, resulting in 400 errors on every poll
- `kermi_bridge.py` — added `state_class: measurement` to `sensor.kermi_compressor_power_kw` and `sensor.kermi_heating_output_kw`; HA 2026.3 also requires `state_class` for `device_class: power` sensors or the set_state call returns 400
- `kermi_bridge.py` — state values in `_publish_sensors` are now cast to `str` before calling `set_state`; HA 2026.3 rejects a JSON numeric `0` (but not the string `"0.0"`) for `device_class: power` + `state_class: measurement` sensors, causing persistent 400 errors whenever compressor or heating output power is zero
- `kermi_client.py` — `aiohttp.ClientSession` now created with `CookieJar(unsafe=True)`; aiohttp's default jar silently drops cookies from IP-address hosts (RFC compliance), so the `.AspNetCore.Cookie` set by the Kermi login response was never stored, causing every subsequent request to return 401 and halting polling

## [0.3.0] — 2026-03-17

### Added
- `kermi_client.py`: 6 new GUIDs in `_DP` and `_CIRCUIT_TO_CURVE_DP` for DHW and heating curve control
- `kermi_client.py`: `set_dhw_setpoint(temp)` — writes float °C to DHW setpoint datapoint
- `kermi_client.py`: `trigger_dhw_oneshot()` — writes bool True to DHW oneshot trigger
- `kermi_client.py`: `set_quiet_mode(enabled)` — enables/disables compressor quiet mode
- `kermi_client.py`: `set_heating_curve_shift(shift, circuits)` — parallel-shifts heating curve for MK1/MK2/HK
- `kermi_bridge.py`: all 4 previously stubbed service handlers now call the real client methods
- New tests: 14 `test_kermi_client.py` tests for the 4 new methods; 15 `test_kermi_bridge.py` tests replacing WARNING stubs

### Fixed
- `kermi_client.py`: `ExceptionData: null` in WriteValues error responses no longer causes `AttributeError` (all 5 error-format sites patched)

## [0.2.0] — 2026-03-17

### Fixed
- `kermi_bridge.py`: `terminate()` no longer crashes if `initialize()` failed before `_client` was set
- `kermi_client.py`: `_connected` flag now restored to `True` after inline 401 re-auth
- `kermi_bridge.py`: `sensor.kermi_setpoint_mk1` (polled but unpublished) is now included in `_ALL_SENSOR_ENTITIES` and published by `_publish_sensors()`
- `kermi_bridge.py`: `_mark_all_unavailable()` now passes static entity attributes so `device_class`/`state_class` are preserved on "unavailable" state
- `kermi_client.py`: `evu_status` parsing replaced double `_get()` call with new `_bool()` helper
- `kermi_bridge.py`: `run_every()` return value stored in `self._poll_handle`
- `kermi_bridge.py`: `_svc_set_energy_mode` now explicitly rejects an empty `circuits=[]` with an ERROR log
- `config_loader.py`: `_circuit_list` now rejects an empty circuit list
- `config_loader.py`: `circuits` default changed from mutable `["MK1","MK2"]` to tuple; `_circuit_list` always returns a `list`
- `test_kermi_client.py`: `_FakeSession` now has separate GET/POST response queues

### Added
- `_ENTITY_ATTRS` module-level dict in `kermi_bridge.py` — single source of truth for static HA entity attributes
- New tests: `test_terminate_without_client_does_not_raise`, `test_empty_circuits_logs_error`, `test_empty_circuit_list_rejected`, `test_connected_flag_true_after_401_reauth`

## [0.1.0] — 2026-03-17

### Added
- `apps/kermi_bridge/` — standalone AppDaemon app that bridges the Kermi x-center to HA
  - `config_loader.py` — voluptuous schema for `kermi_bridge:` config; validates host, password, poll_interval_s (≥10), circuits (MK1/MK2/HK), max_failures, timeout_s
  - `kermi_bridge.py` — `KermiBridge(hass.Hass)`: async poll loop, publishes 20 HA entities (`sensor.kermi_*`, `binary_sensor.kermi_evu_lock`, `sensor.kermi_bridge_status`), registers 6 services (`set_energy_mode`, `set_dhw_setpoint`, `trigger_dhw_oneshot`, `set_quiet_mode`, `set_heating_curve_shift`, `refresh`)
  - `kermi_client.py` — async HTTP client for the Kermi x-center local API: login/session management, `read_sensors()` returning a typed `KermiSensors` dataclass, `set_energy_mode()` for per-circuit control, automatic 401 re-auth
- `tests/test_kermi_bridge.py` — 40+ tests covering init, poll success/partial/errors, failure counting, recovery, all service handlers
- `tests/test_kermi_bridge_config.py` — schema tests: missing fields, defaults, range validation, invalid circuits, file errors
- `tests/test_kermi_client.py` — 15 tests covering connect/auth, sensor parsing, write payload, re-auth on 401, error cases
