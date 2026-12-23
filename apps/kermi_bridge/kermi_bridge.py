"""AppDaemon app: Kermi x-center bridge.

Polls the Kermi heat pump via HTTP and publishes HA sensors + services.
All other subsystems (including energy_manager) interact with the heat pump
exclusively via these HA entities and services — never via KermiClient directly.
"""

from __future__ import annotations

import asyncio
import logging
import math
import operator
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import appdaemon.plugins.hass.hassapi as hass

from kermi_bridge.kermi_client import (
    EnergyMode,
    KermiAuthError,
    KermiClient,
    KermiConnectionError,
    KermiError,
    KermiSensors,
    WezMode,
)
from kermi_bridge.mqtt_mixin import MQTTMixin
from kermi_bridge.write_verifier import AsyncWriteVerifier, VerifyItem, matches_float

from .config_loader import ConfigError, load_config

_LOGGER = logging.getLogger(__name__)

_ENERGY_MODE_NAMES = {e.name: e for e in EnergyMode}
_ENERGY_MODE_OPTIONS = [e.name for e in EnergyMode]
_WEZ_MODE_OPTIONS = [e.name for e in WezMode]
_WEZ_MODE_NAMES = {e.name: e for e in WezMode}

# Write readback (spec §4.3). Firmware/user-confirmed DHW maximum: the only ok_clamped bound.
_DHW_MAX_C = 60.0


# Pause after a rejected login: short once (the x-center may just be starting), then long.
_AUTH_RETRY_FIRST_S = 300.0
_AUTH_RETRY_S = 1800.0

_BOOL_WORDS = {"on": True, "true": True, "yes": True, "off": False, "false": False, "no": False}


def _parse_bool(value: Any) -> bool | None:
    """True/False for a bool, 0/1 or an on/off, true/false or yes/no text; None for anything else."""
    word = str(value).strip().lower()
    if word in _BOOL_WORDS:
        return _BOOL_WORDS[word]
    try:
        return {1.0: True, 0.0: False}.get(float(word))
    except ValueError:
        return None


def _finite(raw: Any) -> float:
    """float(raw); ValueError for NaN and infinity, which are no reading."""
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {raw!r}")
    return value


def _norm_energy_mode(raw: Any) -> str:
    return EnergyMode(int(raw)).name


def _norm_wez_mode(raw: Any) -> str:
    return WezMode(int(raw)).name


# canonical verify key -> (KermiClient dp key to read back, normaliser to the canonical value type)
_VERIFY_READ: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "energy_mode_mk1": ("energy_mode_mk1", _norm_energy_mode),
    "energy_mode_mk2": ("energy_mode_mk2", _norm_energy_mode),
    "energy_mode_hk": ("energy_mode_hk", _norm_energy_mode),
    "wez_mode_1": ("wez1_betriebsart", _norm_wez_mode),
    "wez_mode_2": ("wez2_betriebsart", _norm_wez_mode),
    "heating_curve_shift_mk1": ("heating_curve_shift_mk1", lambda v: int(v)),
    "heating_curve_shift_mk2": ("heating_curve_shift_mk2", lambda v: int(v)),
    "heating_curve_shift_hk": ("heating_curve_shift_hk", lambda v: int(v)),
    "dhw_setpoint": ("dhw_setpoint", _finite),
    "quiet_mode": ("quiet_mode", lambda v: bool(v)),
}
# Keys whose device truth comes from the separate control read (the other keys come from the main read).
_CONTROL_KEYS = (
    "heating_curve_shift_mk1",
    "heating_curve_shift_mk2",
    "heating_curve_shift_hk",
    "dhw_setpoint",
    "quiet_mode",
)
_MATCHERS: dict[str, Callable[[Any, Any], bool]] = {"dhw_setpoint": matches_float}

# Device block for MQTT Discovery
_KERMI_DEVICE = {
    "identifiers": ["em_kermi_bridge"],
    "name": "EM Kermi Bridge",
    "model": "AppDaemon App",
}

# All sensor entity IDs published by this app (legacy set_state path).
_ALL_SENSOR_ENTITIES = [
    "sensor.kermi_outside_temp",
    "sensor.kermi_outside_temp_avg",
    "sensor.kermi_flow_temp_mk1",
    "sensor.kermi_flow_temp_mk2",
    "sensor.kermi_hot_water_temp",
    "sensor.kermi_buffer_temp",
    "sensor.kermi_heating_setpoint",
    "sensor.kermi_setpoint_mk1",
    "sensor.kermi_compressor_power_kw",
    "sensor.kermi_heating_output_kw",
    "sensor.kermi_cop",
    "sensor.kermi_cop_heating_avg",
    "sensor.kermi_scop",
    "sensor.kermi_lifetime_electricity_kwh",
    "sensor.kermi_lifetime_heat_kwh",
    "sensor.kermi_hp_state",
    "sensor.kermi_smart_grid_status",
    "binary_sensor.kermi_evu_lock",
    "sensor.kermi_energy_mode_mk1",
    "sensor.kermi_energy_mode_mk2",
    "sensor.kermi_energy_mode_hk",
    "sensor.kermi_electricity_heating_kwh",
    "sensor.kermi_electricity_dhw_kwh",
    "sensor.kermi_wez1_status",
    "sensor.kermi_wez1_operating_hours",
    "sensor.kermi_wez1_betriebsart",
    "sensor.kermi_wez2_status",
    "sensor.kermi_wez2_operating_hours",
    "sensor.kermi_wez2_betriebsart",
    "sensor.kermi_wp_return_temp",
    "sensor.kermi_wp_flow_temp_lc",
    "sensor.kermi_cop_heating_live",
    "sensor.kermi_cop_dhw_live",
    "sensor.kermi_is_defrosting",
    "sensor.kermi_compressor_hours",
    "sensor.kermi_modulation_pct",
    "sensor.kermi_temp_spread",
    "sensor.kermi_pv_available_power",
    "sensor.kermi_heater_power",
    "sensor.kermi_fan_power",
    "binary_sensor.kermi_global_alarm",
]

# Static HA attributes for each published entity (device_class, state_class, etc.).
# Used by both _publish_sensors() and _clear_sensor_values() so attributes are
# preserved even when state transitions to "unavailable".
_ENTITY_ATTRS: dict[str, dict] = {
    "sensor.kermi_outside_temp": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_outside_temp_avg": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_flow_temp_mk1": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_flow_temp_mk2": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_hot_water_temp": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_buffer_temp": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_heating_setpoint": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_setpoint_mk1": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_compressor_power_kw": {
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "kW",
    },
    "sensor.kermi_heating_output_kw": {
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "kW",
    },
    "sensor.kermi_cop": {"state_class": "measurement"},
    "sensor.kermi_cop_heating_avg": {"state_class": "measurement"},
    "sensor.kermi_scop": {"state_class": "measurement"},
    "sensor.kermi_lifetime_electricity_kwh": {
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
    },
    "sensor.kermi_lifetime_heat_kwh": {
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
    },
    "sensor.kermi_hp_state": {},
    "sensor.kermi_smart_grid_status": {},
    "binary_sensor.kermi_evu_lock": {},
    "sensor.kermi_electricity_heating_kwh": {
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
    },
    "sensor.kermi_electricity_dhw_kwh": {
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "kWh",
    },
    # Energy-mode entities: {} static attrs; mode_int is added dynamically on success only.
    "sensor.kermi_energy_mode_mk1": {},
    "sensor.kermi_energy_mode_mk2": {},
    "sensor.kermi_energy_mode_hk": {},
    # WEZ entities
    "sensor.kermi_wez1_status": {},
    "sensor.kermi_wez1_operating_hours": {"state_class": "total_increasing", "unit_of_measurement": "h"},
    "sensor.kermi_wez1_betriebsart": {},
    "sensor.kermi_wez2_status": {},
    "sensor.kermi_wez2_operating_hours": {"state_class": "total_increasing", "unit_of_measurement": "h"},
    "sensor.kermi_wez2_betriebsart": {},
    # WEZ additional monitoring sensors
    "sensor.kermi_wp_return_temp": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_wp_flow_temp_lc": {"device_class": "temperature", "unit_of_measurement": "°C"},
    "sensor.kermi_cop_heating_live": {"state_class": "measurement"},
    "sensor.kermi_cop_dhw_live": {"state_class": "measurement"},
    # Rubin-only sensors
    "sensor.kermi_is_defrosting": {},
    "sensor.kermi_compressor_hours": {"state_class": "total_increasing", "unit_of_measurement": "h"},
    "sensor.kermi_modulation_pct": {"state_class": "measurement", "unit_of_measurement": "%"},
    "sensor.kermi_temp_spread": {"state_class": "measurement", "unit_of_measurement": "K"},
    "sensor.kermi_pv_available_power": {
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "kW",
    },
    "sensor.kermi_heater_power": {"device_class": "power", "state_class": "measurement", "unit_of_measurement": "kW"},
    "sensor.kermi_fan_power": {"state_class": "measurement", "unit_of_measurement": "%"},
    "binary_sensor.kermi_global_alarm": {"device_class": "problem"},
}

# MQTT sensor discovery config: (uid, name, unit, icon, device_class, state_class)
_SENSOR_DISCOVERY = [
    ("kermi_outside_temp", "Kermi Outside Temperature", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_outside_temp_avg", "Kermi Outside Temperature Avg", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_flow_temp_mk1", "Kermi Flow Temperature MK1", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_flow_temp_mk2", "Kermi Flow Temperature MK2", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_hot_water_temp", "Kermi Hot Water Temperature", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_buffer_temp", "Kermi Buffer Temperature", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_heating_setpoint", "Kermi Heating Setpoint", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_setpoint_mk1", "Kermi Setpoint MK1", "°C", "mdi:thermometer", "temperature", None),
    ("kermi_compressor_power_kw", "Kermi Compressor Power", "kW", "mdi:lightning-bolt", "power", "measurement"),
    ("kermi_heating_output_kw", "Kermi Heating Output", "kW", "mdi:heat-wave", "power", "measurement"),
    ("kermi_cop", "Kermi COP", "", "mdi:gauge", None, "measurement"),
    ("kermi_cop_heating_avg", "Kermi COP Heating Avg", "", "mdi:gauge", None, "measurement"),
    ("kermi_scop", "Kermi SCOP", "", "mdi:gauge", None, "measurement"),
    (
        "kermi_lifetime_electricity_kwh",
        "Kermi Lifetime Electricity",
        "kWh",
        "mdi:lightning-bolt",
        "energy",
        "total_increasing",
    ),
    ("kermi_lifetime_heat_kwh", "Kermi Lifetime Heat", "kWh", "mdi:heat-wave", "energy", "total_increasing"),
    (
        "kermi_electricity_heating_kwh",
        "Kermi Electricity Heating",
        "kWh",
        "mdi:lightning-bolt",
        "energy",
        "total_increasing",
    ),
    ("kermi_electricity_dhw_kwh", "Kermi Electricity DHW", "kWh", "mdi:lightning-bolt", "energy", "total_increasing"),
    ("kermi_hp_state", "Kermi HP State", "", "mdi:heat-pump", None, None),
    ("kermi_smart_grid_status", "Kermi Smart Grid Status", "", "mdi:transmission-tower", None, None),
    ("kermi_wez1_status", "Kermi WEZ 1 Status", "", "mdi:heat-pump-outline", None, None),
    ("kermi_wez1_operating_hours", "Kermi WEZ 1 Operating Hours", "h", "mdi:clock-outline", None, "total_increasing"),
    ("kermi_wez2_status", "Kermi WEZ 2 Status", "", "mdi:heat-pump-outline", None, None),
    ("kermi_wez2_operating_hours", "Kermi WEZ 2 Operating Hours", "h", "mdi:clock-outline", None, "total_increasing"),
    ("kermi_wp_return_temp", "Kermi WP Return Temp", "°C", "mdi:thermometer", "temperature", "measurement"),
    ("kermi_wp_flow_temp_lc", "Kermi WP Flow Temp LC", "°C", "mdi:thermometer", "temperature", "measurement"),
    ("kermi_cop_heating_live", "Kermi COP Heating (live)", "", "mdi:heat-pump", None, "measurement"),
    ("kermi_cop_dhw_live", "Kermi COP DHW (live)", "", "mdi:water-boiler", None, "measurement"),
    ("kermi_is_defrosting", "Kermi Is Defrosting", "", "mdi:snowflake-melt", None, None),
    ("kermi_compressor_hours", "Kermi Compressor Hours", "h", "mdi:clock-outline", None, "total_increasing"),
    ("kermi_modulation_pct", "Kermi Modulation", "%", "mdi:gauge", None, "measurement"),
    ("kermi_temp_spread", "Kermi Temperature Spread", "K", "mdi:thermometer-lines", None, "measurement"),
    ("kermi_pv_available_power", "Kermi PV Available Power", "kW", "mdi:solar-power", "power", "measurement"),
    ("kermi_heater_power", "Kermi Heater Power", "kW", "mdi:heat-wave", "power", "measurement"),
    ("kermi_fan_power", "Kermi Fan Power", "%", "mdi:fan", None, "measurement"),
    # Note: kermi_bridge_status is published separately in _publish_mqtt_discovery()
    # because it requires a json_attrs_topic — do not add it here.
]


class KermiBridge(MQTTMixin, hass.Hass):
    """AppDaemon app: polls Kermi x-center and publishes HA sensors + services."""

    async def initialize(self) -> None:
        config_path = self.args.get("em_config_path", "/config/apps/kermi_bridge/config.yaml")
        try:
            cfg = load_config(config_path)
        except ConfigError as exc:
            self.log(f"KermiBridge config error: {exc}", level="ERROR")
            return

        kb = cfg["kermi_bridge"]
        self._poll_interval_s: int = kb["poll_interval_s"]
        self._max_failures: int = kb["max_failures"]
        self._circuits: list[str] = kb["circuits"]
        self._consecutive_failures: int = 0
        self._last_cmd: dict[str, tuple[Any, float]] = {}  # setting -> last accepted (value, time)
        self._oneshot_lock = asyncio.Lock()  # one-shot setpoints are written in the order they came
        self._auth_failures: int = 0  # rejected logins since the last good poll
        self._auth_retry_at: float | None = None  # monotonic; timer polls pause until then
        self._poll_lock = asyncio.Lock()
        self._stopping: bool = False

        self._loop = asyncio.get_running_loop()
        self._client = KermiClient(
            host=kb["host"],
            password=kb["password"],
            device_id=kb.get("device_id"),
            timeout=kb["timeout_s"],
        )
        self._readback_delay_s: float = kb["readback_delay_s"]
        self._control_read_failed: bool = False
        self._verify_failures: int = 0  # last published kermi_write_verify state
        self._verifier = AsyncWriteVerifier(
            publish=self._publish_verify,
            log=lambda message, level="INFO": self.log(message, level=level),
            delay_s=self._readback_delay_s,
        )
        self._mqtt_setup(self.args, "kermi_bridge", _KERMI_DEVICE)
        if self._mqtt_enabled:
            self._cleanup_old_mqtt_discovery()
            self._publish_mqtt_discovery()
            self._subscribe_mqtt_commands()
            self._mqtt_publish_availability("online")
            self._publish_verify(self._verifier.snapshot())  # clears retained pre-restart data
        else:
            self._register_services()

        self._poll_handle = self.run_every(self._poll, "now", self._poll_interval_s)
        self.log(
            f"KermiBridge initialized (poll every {self._poll_interval_s}s)",
            level="INFO",
        )

    def _cleanup_old_mqtt_discovery(self) -> None:
        """Clear all retained MQTT discovery messages from all historical topic formats."""
        specs = []
        # Sensors (only old unscoped format — scoped format is current and must not be cleared)
        for uid in [uid for uid, *_ in _SENSOR_DISCOVERY] + ["kermi_bridge_status"]:
            specs += [("sensor", uid)]
        # Binary sensor
        specs += [("binary_sensor", "kermi_evu_lock")]
        # Select: energy modes per circuit
        for circuit in ["mk1", "mk2", "hk"]:
            uid = f"kermi_energy_mode_{circuit}"
            specs += [("select", uid)]
        # Select: WEZ Betriebsart
        for wez_n in [1, 2]:
            uid = f"kermi_wez{wez_n}_betriebsart"
            specs += [("select", uid)]
        # Number: DHW setpoint
        specs += [("number", "kermi_dhw_setpoint")]
        # Number: per-circuit heating curve shifts
        for circuit in self._circuits:
            for name in (circuit, circuit.lower()):  # both spellings were published
                specs += [("number", f"kermi_heating_curve_shift_{name}")]
        # Switch: quiet mode
        specs += [("switch", "kermi_quiet_mode")]
        # Buttons
        for uid in ["kermi_dhw_oneshot", "kermi_refresh"]:
            specs += [("button", uid)]
        self._mqtt_clear_discovery_topics(specs)
        self.log("Removed old unscoped MQTT entities from HA registry", level="INFO")

    def _publish_mqtt_discovery(self) -> None:
        # Scalar sensors
        for uid, name, unit, icon, dc, sc in _SENSOR_DISCOVERY:
            self._mqtt_publish_sensor_discovery(uid, name, unit, icon, dc, sc)

        # Bridge status with attributes
        self._mqtt_publish_sensor_discovery(
            "kermi_bridge_status",
            "Kermi Bridge Status",
            "",
            "mdi:bridge",
            None,
            None,
            json_attrs_topic=self._attrs_topic("kermi_bridge_status"),
        )

        # Write-verify sensor (spec §3): state = failures in the last 24 h, records in attributes.
        self._mqtt_publish_sensor_discovery(
            "kermi_write_verify",
            "Kermi Write Verify",
            "",
            "mdi:check-decagram",
            None,
            None,
            json_attrs_topic=self._attrs_topic("kermi_write_verify"),
        )

        # Binary sensor
        self._mqtt_publish_binary_sensor_discovery("kermi_evu_lock", "Kermi EVU Lock", "mdi:lock", None)
        self._mqtt_publish_binary_sensor_discovery(
            "kermi_global_alarm",
            "Kermi Global Alarm",
            "mdi:alert-circle",
            "problem",
            json_attrs_topic=self._attrs_topic("kermi_global_alarm"),
        )

        # Energy mode selects: all 3 circuits are always published because every
        # Kermi circuit has an energy mode regardless of self._circuits config.
        # (Contrast with heating curve shift below, which is per configured circuit.)
        for circuit in ["mk1", "mk2", "hk"]:
            uid = f"kermi_energy_mode_{circuit}"
            self._mqtt_publish_select_discovery(
                uid,
                f"Kermi Energy Mode {circuit.upper()}",
                _ENERGY_MODE_OPTIONS,
                "mdi:tune",
            )

        # WEZ Betriebsart selects: both WEZ 1 and WEZ 2 always published.
        for wez_n in [1, 2]:
            self._mqtt_publish_select_discovery(
                f"kermi_wez{wez_n}_betriebsart",
                f"Kermi WEZ {wez_n} Betriebsart",
                _WEZ_MODE_OPTIONS,
                "mdi:tune-variant",
            )

        # DHW setpoint number
        self._mqtt_publish_number_discovery(
            "kermi_dhw_setpoint",
            "Kermi DHW Setpoint",
            "°C",
            0,
            85,
            0.5,
            "mdi:water-thermometer",
        )

        # DHW one-shot setpoint number (target for the single boost; trigger is separate)
        self._mqtt_publish_number_discovery(
            "kermi_dhw_oneshot_setpoint",
            "Kermi DHW One-shot Setpoint",
            "°C",
            0,
            85,
            0.5,
            "mdi:water-thermometer-outline",
        )

        # Heating curve shift numbers: only for circuits in self._circuits config.
        # States are published optimistically after each successful set command.
        # HA shows "unknown" until the first command — the API does not return these
        # values in the regular poll (KermiSensors read-only snapshot).
        for circuit in self._circuits:
            uid = f"kermi_heating_curve_shift_{circuit.lower()}"
            self._mqtt_publish_number_discovery(
                uid,
                f"Kermi Heating Curve Shift {circuit.upper()}",
                "",
                -5,
                5,
                1,
                "mdi:chart-line",
            )

        # Quiet mode switch
        self._mqtt_publish_switch_discovery("kermi_quiet_mode", "Kermi Quiet Mode", "mdi:volume-off")

        # Buttons
        self._mqtt_publish_button_discovery("kermi_dhw_oneshot", "Kermi DHW Oneshot", "mdi:water-boiler")
        self._mqtt_publish_button_discovery("kermi_refresh", "Kermi Refresh", "mdi:refresh")

    def _subscribe_mqtt_commands(self) -> None:
        # Energy mode selects
        for circuit in ["mk1", "mk2", "hk"]:
            uid = f"kermi_energy_mode_{circuit}"
            self._mqtt_subscribe_command(
                "select",
                uid,
                lambda event, data, kwargs, c=circuit: self._on_cmd_energy_mode(c, data),
            )

        # WEZ Betriebsart selects
        for wez_n in [1, 2]:
            self._mqtt_subscribe_command(
                "select",
                f"kermi_wez{wez_n}_betriebsart",
                lambda event, data, kwargs, n=wez_n: self._on_cmd_wez_mode(n, data),
            )

        # DHW setpoint
        self._mqtt_subscribe_command(
            "number",
            "kermi_dhw_setpoint",
            lambda event, data, kwargs: self._on_cmd_dhw_setpoint(data),
        )

        # DHW one-shot setpoint
        self._mqtt_subscribe_command(
            "number",
            "kermi_dhw_oneshot_setpoint",
            lambda event, data, kwargs: self._on_cmd_dhw_oneshot_setpoint(data),
        )

        # Heating curve shift per configured circuit
        for circuit in self._circuits:
            uid = f"kermi_heating_curve_shift_{circuit.lower()}"
            self._mqtt_subscribe_command(
                "number",
                uid,
                lambda event, data, kwargs, c=circuit: self._on_cmd_heating_curve_shift(c, data),
            )

        # Quiet mode switch
        self._mqtt_subscribe_command(
            "switch",
            "kermi_quiet_mode",
            lambda event, data, kwargs: self._on_cmd_quiet_mode(data),
        )

        # Buttons
        self._mqtt_subscribe_command(
            "button",
            "kermi_dhw_oneshot",
            lambda event, data, kwargs: self._on_cmd_dhw_oneshot(data),
        )
        self._mqtt_subscribe_command(
            "button",
            "kermi_refresh",
            lambda event, data, kwargs: self._on_cmd_refresh(data),
        )

    def _register_services(self) -> None:
        self.register_service("kermi_bridge/set_energy_mode", self._svc_set_energy_mode)
        self.register_service("kermi_bridge/set_dhw_setpoint", self._svc_set_dhw_setpoint)
        self.register_service("kermi_bridge/set_dhw_oneshot_setpoint", self._svc_set_dhw_oneshot_setpoint)
        self.register_service("kermi_bridge/trigger_dhw_oneshot", self._svc_trigger_dhw_oneshot)
        self.register_service("kermi_bridge/set_quiet_mode", self._svc_set_quiet_mode)
        self.register_service("kermi_bridge/set_heating_curve_shift", self._svc_set_heating_curve_shift)
        self.register_service("kermi_bridge/set_wez_mode", self._svc_set_wez_mode)
        self.register_service("kermi_bridge/refresh", self._svc_refresh)

    async def _poll(self, kwargs: dict) -> None:
        """Timer entry: skipped while a poll runs and during the pause after a rejected login."""
        if self._poll_lock.locked():
            return
        if self._auth_retry_at is not None and time.monotonic() < self._auth_retry_at:
            return
        await self._poll_once()

    async def _poll_once(self) -> None:
        async with self._poll_lock:
            if not self._stopping:
                await self._read_and_publish()

    async def _read_and_publish(self) -> None:
        t0 = self._verifier.now()  # values read from here on are stale for any key written after this instant
        try:
            sensors = await self._client.read_sensors()
        except KermiAuthError as exc:
            if self._stopping:
                return
            self._auth_failures += 1
            pause_s = _AUTH_RETRY_FIRST_S if self._auth_failures == 1 else _AUTH_RETRY_S
            self._auth_retry_at = time.monotonic() + pause_s
            self.log(f"KermiBridge auth error — next try in {pause_s / 60:.0f} min: {exc}", level="ERROR")
            self._clear_sensor_values()
            self._set_bridge_status("auth_error")
            if self._auth_failures == 1:
                self.fire_event("kermi_bridge_auth_error", message=str(exc))
            return
        except (KermiConnectionError, TimeoutError) as exc:
            if self._stopping:
                return
            self._auth_retry_at = None
            self._consecutive_failures += 1
            self.log(
                f"KermiBridge connection error #{self._consecutive_failures}: {exc}",
                level="WARNING",
            )
            self._set_bridge_status("unavailable")
            if self._consecutive_failures >= self._max_failures:
                self._clear_sensor_values()
            if self._consecutive_failures == self._max_failures:
                self.fire_event(
                    "kermi_bridge_connection_error",
                    message=str(exc),
                    consecutive_failures=self._consecutive_failures,
                )
            return

        control = await self._read_control()
        if self._stopping:
            return  # "online" after terminate()'s "offline" would hide that the app is gone
        self._consecutive_failures = 0
        self._auth_failures = 0
        self._auth_retry_at = None
        self._publish_sensors(sensors, t0)
        self._publish_control(control, t0)
        self._check_drift(sensors, control, t0)
        snapshot = self._verifier.snapshot()
        if snapshot["failures_24h"] != self._verify_failures:  # a failure left the 24 h window
            self._publish_verify(snapshot)
        self._set_bridge_status("ok")

    def _set_bridge_status(self, state: str) -> None:
        if self._mqtt_enabled:
            self._mqtt_set_sensor_raw("kermi_bridge_status", state)
            self._mqtt_publish_sensor_attributes("kermi_bridge_status", self._status_attrs())
        else:
            self.set_state(
                "sensor.kermi_bridge_status",
                state=state,
                attributes=self._status_attrs(),
            )

    def _status_attrs(self) -> dict:
        return {
            "last_poll": datetime.now(UTC).isoformat(),
            "consecutive_failures": self._consecutive_failures,
            "poll_interval_s": self._poll_interval_s,
        }

    def _publish_sensors(self, sensors: KermiSensors, t0: float | None = None) -> None:
        if self._mqtt_enabled:
            self._mqtt_publish_sensors(sensors, t0)
        else:
            self._set_state_publish_sensors(sensors, t0)

    async def _read_control(self) -> dict[str, Any]:
        """Separate control ReadValues (spec §4.3 item 1): a failure here never affects the main feed."""
        try:
            raw = await self._client.read_control()
        except (KermiError, TimeoutError) as exc:
            if not self._control_read_failed:
                self.log(f"KermiBridge control read failed: {exc} — control entities not refreshed", level="WARNING")
            self._control_read_failed = True
            return {}
        if self._control_read_failed:
            self.log("KermiBridge control read recovered", level="INFO")
            self._control_read_failed = False
        control: dict[str, Any] = {}
        for key in _CONTROL_KEYS:
            dp_key, norm = _VERIFY_READ[key]
            if raw.get(dp_key) is None:
                continue
            try:
                control[key] = norm(raw[dp_key])
            except (TypeError, ValueError, OverflowError):
                continue
        return control

    def _publish_control(self, control: dict[str, Any], t0: float) -> None:
        """Publish device truth for the control entities; keys with a verify in flight are left alone."""
        if not self._mqtt_enabled:
            return
        for circuit in self._circuits:
            key = f"heating_curve_shift_{circuit.lower()}"
            if key in control and not self._verifier.written_since(key, t0):
                self._mqtt_set_sensor(f"kermi_{key}", control[key])
        if "dhw_setpoint" in control and not self._verifier.written_since("dhw_setpoint", t0):
            self._mqtt_set_sensor("kermi_dhw_setpoint", control["dhw_setpoint"])
        if "quiet_mode" in control and not self._verifier.written_since("quiet_mode", t0):
            self._mqtt_set_sensor_raw("kermi_quiet_mode", "ON" if control["quiet_mode"] else "OFF")

    def _check_drift(self, sensors: KermiSensors, control: dict[str, Any], t0: float) -> None:
        """Spec §1 'drift after ok': a settled record whose device value changed becomes `overridden`."""
        observed: dict[str, Any] = dict(control)
        for circuit, mode in (
            ("mk1", sensors.energy_mode_mk1),
            ("mk2", sensors.energy_mode_mk2),
            ("hk", sensors.energy_mode_hk),
        ):
            if mode is not None:
                observed[f"energy_mode_{circuit}"] = mode.name
        for wez_n, mode in ((1, sensors.wez1_betriebsart), (2, sensors.wez2_betriebsart)):
            if mode is not None:
                observed[f"wez_mode_{wez_n}"] = mode.name
        for key, value in observed.items():
            self._verifier.check_drift(key, value, _MATCHERS.get(key, operator.eq), since=t0)

    def _mqtt_publish_sensors(self, sensors: KermiSensors, t0: float | None = None) -> None:
        self._mqtt_publish_availability("online")

        simple = [
            ("kermi_outside_temp", sensors.outside_temp),
            ("kermi_outside_temp_avg", sensors.outside_temp_avg),
            ("kermi_flow_temp_mk1", sensors.flow_temp_mk1),
            ("kermi_flow_temp_mk2", sensors.flow_temp_mk2),
            ("kermi_hot_water_temp", sensors.hot_water_temp),
            ("kermi_buffer_temp", sensors.buffer_temp),
            ("kermi_heating_setpoint", sensors.heating_setpoint),
            ("kermi_setpoint_mk1", sensors.setpoint_mk1),
            ("kermi_compressor_power_kw", sensors.compressor_power_kw),
            ("kermi_heating_output_kw", sensors.heating_output_kw),
            ("kermi_cop", sensors.cop),
            ("kermi_cop_heating_avg", sensors.cop_heating_avg),
            ("kermi_scop", sensors.scop),
            ("kermi_lifetime_electricity_kwh", sensors.lifetime_electricity_kwh),
            ("kermi_lifetime_heat_kwh", sensors.lifetime_heat_kwh),
            ("kermi_electricity_heating_kwh", sensors.electricity_heating_kwh),
            ("kermi_electricity_dhw_kwh", sensors.electricity_dhw_kwh),
            ("kermi_hp_state", sensors.hp_state),
            ("kermi_smart_grid_status", sensors.smart_grid_status),
            ("kermi_wez1_status", sensors.wez1_status),
            ("kermi_wez1_operating_hours", sensors.wez1_operating_hours),
            ("kermi_wez2_status", sensors.wez2_status),
            ("kermi_wez2_operating_hours", sensors.wez2_operating_hours),
            ("kermi_wp_return_temp", sensors.wp_return_temp),
            ("kermi_wp_flow_temp_lc", sensors.wp_flow_temp_lc),
            ("kermi_cop_heating_live", sensors.cop_heating_live),
            ("kermi_cop_dhw_live", sensors.cop_dhw_live),
            ("kermi_fan_power", sensors.fan_power),
            ("kermi_compressor_hours", sensors.compressor_hours),
            ("kermi_modulation_pct", sensors.modulation_pct),
            ("kermi_temp_spread", sensors.temp_spread),
            ("kermi_pv_available_power", sensors.pv_available_power),
            ("kermi_heater_power", sensors.heater_power),
        ]
        for uid, value in simple:
            if value is None:
                self._mqtt_set_sensor_raw(uid, "unavailable")
            else:
                self._mqtt_set_sensor(uid, value)

        # One-shot setpoint number: publish read-back only when known (an "unavailable"
        # payload cannot be parsed by an HA MQTT number entity)
        if sensors.dhw_oneshot_setpoint is not None:
            self._mqtt_set_sensor("kermi_dhw_oneshot_setpoint", sensors.dhw_oneshot_setpoint)

        # Boolean sensor: true/false string (not float via _mqtt_set_sensor)
        defrost = sensors.is_defrosting
        self._mqtt_set_sensor_raw(
            "kermi_is_defrosting",
            "unavailable" if defrost is None else ("true" if defrost else "false"),
        )

        # Binary sensor: ON/OFF for MQTT binary sensor
        evu = sensors.evu_status
        self._mqtt_set_sensor_raw(
            "kermi_evu_lock",
            "unavailable" if evu is None else ("ON" if evu else "OFF"),
        )

        # Global alarm binary sensor with alarm_number attribute (published only when known)
        alarm = sensors.global_alarm
        if alarm is None:
            self._mqtt_set_sensor_raw("kermi_global_alarm", "unavailable")
        else:
            self._mqtt_set_sensor_raw("kermi_global_alarm", "ON" if alarm else "OFF")
            self._mqtt_publish_sensor_attributes("kermi_global_alarm", {"alarm_number": sensors.alarm_number})

        # Energy mode selects
        for circuit, mode in [
            ("mk1", sensors.energy_mode_mk1),
            ("mk2", sensors.energy_mode_mk2),
            ("hk", sensors.energy_mode_hk),
        ]:
            uid = f"kermi_energy_mode_{circuit}"
            if self._verifier.written_since(f"energy_mode_{circuit}", t0):
                continue  # a verify is in flight / just written: do not echo the old value
            if mode is None:
                self._mqtt_set_sensor_raw(uid, "unavailable")
            else:
                self._mqtt_set_sensor_raw(uid, mode.name)
                self._mqtt_publish_sensor_attributes(uid, {"mode_int": int(mode)})

        # WEZ Betriebsart selects
        for wez_n, mode in [(1, sensors.wez1_betriebsart), (2, sensors.wez2_betriebsart)]:
            uid = f"kermi_wez{wez_n}_betriebsart"
            if self._verifier.written_since(f"wez_mode_{wez_n}", t0):
                continue
            if mode is None:
                self._mqtt_set_sensor_raw(uid, "unavailable")
            else:
                self._mqtt_set_sensor_raw(uid, mode.name)
                self._mqtt_publish_sensor_attributes(uid, {"mode_int": int(mode)})

    def _set_state_publish_sensors(self, sensors: KermiSensors, t0: float | None = None) -> None:
        simple = [
            ("sensor.kermi_outside_temp", sensors.outside_temp),
            ("sensor.kermi_outside_temp_avg", sensors.outside_temp_avg),
            ("sensor.kermi_flow_temp_mk1", sensors.flow_temp_mk1),
            ("sensor.kermi_flow_temp_mk2", sensors.flow_temp_mk2),
            ("sensor.kermi_hot_water_temp", sensors.hot_water_temp),
            ("sensor.kermi_buffer_temp", sensors.buffer_temp),
            ("sensor.kermi_heating_setpoint", sensors.heating_setpoint),
            ("sensor.kermi_setpoint_mk1", sensors.setpoint_mk1),
            ("sensor.kermi_compressor_power_kw", sensors.compressor_power_kw),
            ("sensor.kermi_heating_output_kw", sensors.heating_output_kw),
            ("sensor.kermi_cop", sensors.cop),
            ("sensor.kermi_cop_heating_avg", sensors.cop_heating_avg),
            ("sensor.kermi_scop", sensors.scop),
            ("sensor.kermi_lifetime_electricity_kwh", sensors.lifetime_electricity_kwh),
            ("sensor.kermi_lifetime_heat_kwh", sensors.lifetime_heat_kwh),
            ("sensor.kermi_electricity_heating_kwh", sensors.electricity_heating_kwh),
            ("sensor.kermi_electricity_dhw_kwh", sensors.electricity_dhw_kwh),
            ("sensor.kermi_hp_state", sensors.hp_state),
            ("sensor.kermi_smart_grid_status", sensors.smart_grid_status),
            ("sensor.kermi_wez1_status", sensors.wez1_status),
            ("sensor.kermi_wez1_operating_hours", sensors.wez1_operating_hours),
            ("sensor.kermi_wez2_status", sensors.wez2_status),
            ("sensor.kermi_wez2_operating_hours", sensors.wez2_operating_hours),
            ("sensor.kermi_wp_return_temp", sensors.wp_return_temp),
            ("sensor.kermi_wp_flow_temp_lc", sensors.wp_flow_temp_lc),
            ("sensor.kermi_cop_heating_live", sensors.cop_heating_live),
            ("sensor.kermi_cop_dhw_live", sensors.cop_dhw_live),
            ("sensor.kermi_fan_power", sensors.fan_power),
            ("sensor.kermi_compressor_hours", sensors.compressor_hours),
            ("sensor.kermi_modulation_pct", sensors.modulation_pct),
            ("sensor.kermi_temp_spread", sensors.temp_spread),
            ("sensor.kermi_pv_available_power", sensors.pv_available_power),
            ("sensor.kermi_heater_power", sensors.heater_power),
        ]
        for entity_id, value in simple:
            self.set_state(
                entity_id,
                state="unavailable" if value is None else str(value),
                attributes=_ENTITY_ATTRS.get(entity_id, {}),
            )

        # Boolean sensor (string state, not float)
        defrost = sensors.is_defrosting
        self.set_state(
            "sensor.kermi_is_defrosting",
            state="unavailable" if defrost is None else ("true" if defrost else "false"),
            attributes=_ENTITY_ATTRS.get("sensor.kermi_is_defrosting", {}),
        )

        # Binary sensor
        evu = sensors.evu_status
        self.set_state(
            "binary_sensor.kermi_evu_lock",
            state="unavailable" if evu is None else ("on" if evu else "off"),
            attributes=_ENTITY_ATTRS["binary_sensor.kermi_evu_lock"],
        )

        # Global alarm binary sensor with alarm_number attribute (published only when known)
        alarm = sensors.global_alarm
        alarm_attrs = dict(_ENTITY_ATTRS["binary_sensor.kermi_global_alarm"])
        if alarm is not None:
            alarm_attrs["alarm_number"] = sensors.alarm_number
        self.set_state(
            "binary_sensor.kermi_global_alarm",
            state="unavailable" if alarm is None else ("on" if alarm else "off"),
            attributes=alarm_attrs,
        )

        # Energy mode sensors
        for key, entity_id, mode in [
            ("energy_mode_mk1", "sensor.kermi_energy_mode_mk1", sensors.energy_mode_mk1),
            ("energy_mode_mk2", "sensor.kermi_energy_mode_mk2", sensors.energy_mode_mk2),
            ("energy_mode_hk", "sensor.kermi_energy_mode_hk", sensors.energy_mode_hk),
        ]:
            if self._verifier.written_since(key, t0):
                continue
            if mode is None:
                self.set_state(
                    entity_id,
                    state="unavailable",
                    attributes=_ENTITY_ATTRS.get(entity_id, {}),
                )
            else:
                self.set_state(entity_id, state=mode.name, attributes={"mode_int": int(mode)})

        # WEZ Betriebsart sensors
        for key, entity_id, mode in [
            ("wez_mode_1", "sensor.kermi_wez1_betriebsart", sensors.wez1_betriebsart),
            ("wez_mode_2", "sensor.kermi_wez2_betriebsart", sensors.wez2_betriebsart),
        ]:
            if self._verifier.written_since(key, t0):
                continue
            if mode is None:
                self.set_state(
                    entity_id,
                    state="unavailable",
                    attributes=_ENTITY_ATTRS.get(entity_id, {}),
                )
            else:
                self.set_state(entity_id, state=mode.name, attributes={"mode_int": int(mode)})

    def _clear_sensor_values(self) -> None:
        """The heat pump cannot be read: sensors show no value instead of the last one.

        MQTT mode leaves the controls and the shared availability topic alone: commands must still arrive (and be
        recorded as failed), and "offline" would also hide kermi_bridge_status."""
        if self._mqtt_enabled:
            for uid in [uid for uid, *_ in _SENSOR_DISCOVERY] + ["kermi_evu_lock", "kermi_global_alarm"]:
                self._mqtt_set_sensor_raw(uid, "unavailable")
        else:
            for entity_id in _ALL_SENSOR_ENTITIES:
                self.set_state(
                    entity_id,
                    state="unavailable",
                    attributes=_ENTITY_ATTRS.get(entity_id, {}),
                )

    # ── Write readback helpers ─────────────────────────────────────────────────

    async def _read_canonical(self, key: str) -> Any:
        """Read one verify key from the device and normalise it; None when unavailable/unparseable."""
        dp_key, norm = _VERIFY_READ[key]
        raw = (await self._client.read_values([dp_key])).get(dp_key)
        if raw is None:
            return None
        try:
            return norm(raw)
        except (TypeError, ValueError, OverflowError):
            return None

    def _verify_item(self, key: str, requested: Any, expected: Any, **kwargs: Any) -> VerifyItem:
        return VerifyItem(
            key=key,
            requested=requested,
            expected=expected,
            read_fn=lambda: self._read_canonical(key),
            matches=_MATCHERS.get(key, operator.eq),
            **kwargs,
        )

    def _publish_verify(self, snapshot: dict) -> None:
        self._verify_failures = int(snapshot["failures_24h"])
        if not self._mqtt_enabled:
            return
        self._mqtt_set_sensor_raw("kermi_write_verify", str(int(snapshot["failures_24h"])))
        self._mqtt_publish_sensor_attributes(
            "kermi_write_verify",
            {"schema": snapshot["schema"], "records": snapshot["records"], "last_failure": snapshot["last_failure"]},
        )

    def _logged(self, label: str, fn: Callable[[], Any]) -> Callable[[], Any]:
        """Wrap a client write so a failure still logs the familiar per-attempt ERROR line, then re-raises."""

        async def _write() -> None:
            try:
                await fn()
            except Exception as exc:
                self.log(f"{label} failed: {exc}", level="ERROR")
                raise

        return _write

    def _echo_number(self, uid: str, value: Any) -> None:
        if self._mqtt_enabled:
            self._mqtt_set_sensor(uid, value)

    def _echo_raw(self, uid: str, value_str: str) -> None:
        if self._mqtt_enabled:
            self._mqtt_set_sensor_raw(uid, value_str)

    def _valid_circuits(self, label: str, circuits: list[str]) -> bool:
        bad = [c for c in circuits if c.upper() not in ("MK1", "MK2", "HK")]
        if bad:
            self.log(f"{label}: unknown circuits {bad}", level="ERROR")
        return not bad

    # ── MQTT command handlers ──────────────────────────────────────────────────

    def _cmd_allowed(self, key: str, value: Any = None, cooldown_s: float = 5.0) -> bool:
        """False only for a repeat: same value as the last accepted command for `key`, within the cooldown."""
        now = time.monotonic()
        last = self._last_cmd.get(key)
        if last is not None and last[0] == value and now - last[1] < cooldown_s:
            self.log(f"Command rate-limited (cooldown {cooldown_s}s): {key}={value}", level="DEBUG")
            return False
        self._last_cmd[key] = (value, now)
        return True

    def _on_cmd_energy_mode(self, circuit: str, data: dict) -> None:
        payload = str(data.get("payload", "")).upper()
        mode = _ENERGY_MODE_NAMES.get(payload)
        if mode is None:
            self.log(f"set_energy_mode via MQTT: unknown mode '{payload}'", level="ERROR")
            return
        if not self._cmd_allowed(f"energy_mode_{circuit}", mode):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_energy_mode(mode, [circuit.upper()]), self._loop)

    async def _do_set_energy_mode(self, mode: EnergyMode, circuits: list[str]) -> None:
        if not self._valid_circuits("set_energy_mode", circuits):
            return
        circuits = list(dict.fromkeys(c.upper() for c in circuits))  # the client is case-sensitive; dedupe keys
        items = [
            self._verify_item(
                f"energy_mode_{c.lower()}",
                mode.name,
                mode.name,
                retry_write_fn=self._logged("set_energy_mode", lambda c=c: self._client.set_energy_mode(mode, [c])),
            )
            for c in circuits
        ]
        await self._verifier.write_and_verify(
            items, self._logged("set_energy_mode", lambda: self._client.set_energy_mode(mode, circuits))
        )

    def _on_cmd_wez_mode(self, wez: int, data: dict) -> None:
        payload = str(data.get("payload", "")).upper()
        mode = _WEZ_MODE_NAMES.get(payload)
        if mode is None:
            self.log(f"set_wez_mode via MQTT: unknown mode '{payload}'", level="ERROR")
            return
        if not self._cmd_allowed(f"wez_mode_{wez}", mode):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_wez_mode(wez, mode), self._loop)

    async def _do_set_wez_mode(self, wez: int, mode: WezMode) -> None:
        item = self._verify_item(f"wez_mode_{wez}", mode.name, mode.name)
        await self._verifier.write_and_verify(
            [item], self._logged(f"set_wez_mode WEZ{wez}", lambda: self._client.set_wez_mode(wez, mode))
        )

    def _on_cmd_dhw_setpoint(self, data: dict) -> None:
        payload = data.get("payload", "")
        try:
            temp = float(payload)
        except (TypeError, ValueError):
            self.log(f"set_dhw_setpoint: invalid payload '{payload}'", level="ERROR")
            return
        if not (0 <= temp <= 85):
            self.log(f"set_dhw_setpoint: {temp} out of range [0–85]", level="ERROR")
            return
        if not self._cmd_allowed("dhw_setpoint", temp):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_dhw_setpoint(temp), self._loop)

    async def _do_set_dhw_setpoint(self, temp: float) -> None:
        item = self._verify_item(
            "dhw_setpoint",
            temp,
            temp,
            clamp_bound=_DHW_MAX_C,
            on_written=lambda: self._echo_number("kermi_dhw_setpoint", temp),
            on_readback=lambda value: self._echo_number("kermi_dhw_setpoint", value),
        )
        await self._verifier.write_and_verify(
            [item], self._logged("set_dhw_setpoint", lambda: self._client.set_dhw_setpoint(temp))
        )

    def _on_cmd_dhw_oneshot_setpoint(self, data: dict) -> None:
        payload = data.get("payload", "")
        try:
            temp = float(payload)
        except (TypeError, ValueError):
            self.log(f"set_dhw_oneshot_setpoint: invalid payload '{payload}'", level="ERROR")
            return
        if not (0 <= temp <= 85):
            self.log(f"set_dhw_oneshot_setpoint: {temp} out of range [0–85]", level="ERROR")
            return
        if not self._cmd_allowed("dhw_oneshot_setpoint", temp):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_dhw_oneshot_setpoint(temp), self._loop)

    async def _do_set_dhw_oneshot_setpoint(self, temp: float) -> None:
        async with self._oneshot_lock:
            try:
                await self._client.set_dhw_oneshot_setpoint(temp)
                # Optimistic state update; the poll read-back overwrites it
                self._mqtt_set_sensor("kermi_dhw_oneshot_setpoint", temp)
            except KermiError as exc:
                self.log(f"set_dhw_oneshot_setpoint failed: {exc}", level="ERROR")

    def _on_cmd_dhw_oneshot(self, data: dict) -> None:
        if not self._cmd_allowed("dhw_oneshot"):
            return
        asyncio.run_coroutine_threadsafe(self._do_trigger_dhw_oneshot(), self._loop)

    async def _do_trigger_dhw_oneshot(self) -> None:
        try:
            await self._client.trigger_dhw_oneshot()
        except KermiError as exc:
            self.log(f"trigger_dhw_oneshot failed: {exc}", level="ERROR")

    def _on_cmd_quiet_mode(self, data: dict) -> None:
        payload = str(data.get("payload", "")).upper()
        enabled = _parse_bool(payload)
        if enabled is None:
            self.log(f"set_quiet_mode via MQTT: invalid payload '{payload}'", level="ERROR")
            return
        if not self._cmd_allowed("quiet_mode", enabled):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_quiet_mode(enabled), self._loop)

    async def _do_set_quiet_mode(self, enabled: bool) -> None:
        item = self._verify_item(
            "quiet_mode",
            enabled,
            enabled,
            on_written=lambda: self._echo_raw("kermi_quiet_mode", "ON" if enabled else "OFF"),
            on_readback=lambda value: self._echo_raw("kermi_quiet_mode", "ON" if value else "OFF"),
        )
        await self._verifier.write_and_verify(
            [item], self._logged("set_quiet_mode", lambda: self._client.set_quiet_mode(enabled))
        )

    def _on_cmd_heating_curve_shift(self, circuit: str, data: dict) -> None:
        payload = data.get("payload", "")
        try:
            shift = int(payload)
        except (TypeError, ValueError):
            self.log(f"set_heating_curve_shift: invalid payload '{payload}'", level="ERROR")
            return
        if not (-5 <= shift <= 5):
            self.log(f"set_heating_curve_shift: {shift} out of range [-5, 5]", level="ERROR")
            return
        if not self._cmd_allowed(f"heating_curve_shift_{circuit}", shift):
            return
        asyncio.run_coroutine_threadsafe(self._do_set_heating_curve_shift(shift, [circuit]), self._loop)

    async def _do_set_heating_curve_shift(self, shift: int, circuits: list[str]) -> None:
        if not self._valid_circuits("set_heating_curve_shift", circuits):
            return
        circuits = list(dict.fromkeys(c.upper() for c in circuits))  # the client is case-sensitive; dedupe keys
        items = [
            self._verify_item(
                f"heating_curve_shift_{c.lower()}",
                shift,
                shift,
                retry_write_fn=self._logged(
                    "set_heating_curve_shift", lambda c=c: self._client.set_heating_curve_shift(shift, [c.upper()])
                ),
                on_written=lambda c=c: self._echo_number(f"kermi_heating_curve_shift_{c.lower()}", shift),
                on_readback=lambda value, c=c: self._echo_number(f"kermi_heating_curve_shift_{c.lower()}", value),
            )
            for c in circuits
        ]
        await self._verifier.write_and_verify(
            items,
            self._logged("set_heating_curve_shift", lambda: self._client.set_heating_curve_shift(shift, circuits)),
        )

    def _on_cmd_refresh(self, data: dict) -> None:
        if not self._cmd_allowed("refresh", cooldown_s=10.0):
            return
        asyncio.run_coroutine_threadsafe(self._poll_once(), self._loop)

    # ── Legacy service handlers ────────────────────────────────────────────────

    def _service_circuits(self, label: str, circuits: Any) -> list[str] | None:
        """Circuits of a service call: one name or a list, default the configured ones; None = refused."""
        if circuits is None:
            return self._circuits
        if isinstance(circuits, str):
            circuits = [circuits] if circuits else []
        if not isinstance(circuits, list | tuple) or not all(isinstance(c, str) for c in circuits):
            self.log(f"{label}: circuits must be a name or a list of names, got {circuits!r}", level="ERROR")
            return None
        if not circuits:
            self.log(f"{label}: circuits list is empty", level="ERROR")
            return None
        return list(circuits)

    async def _svc_set_energy_mode(self, namespace, domain, service, kwargs) -> None:
        mode_str = str(kwargs.get("mode", "NORMAL")).upper()
        mode = _ENERGY_MODE_NAMES.get(mode_str)
        if mode is None:
            self.log(f"Unknown energy mode: '{mode_str}'", level="ERROR")
            return
        circuits = self._service_circuits("set_energy_mode", kwargs.get("circuits"))
        if circuits is None:
            return
        await self._do_set_energy_mode(mode, circuits)

    async def _svc_set_dhw_setpoint(self, namespace, domain, service, kwargs) -> None:
        temp = kwargs.get("temperature")
        if temp is None:
            self.log("set_dhw_setpoint: temperature is required", level="ERROR")
            return
        try:
            temp = float(temp)
        except (TypeError, ValueError):
            self.log(f"set_dhw_setpoint: invalid temperature: {temp!r}", level="ERROR")
            return
        if not (0 <= temp <= 85):
            self.log(f"set_dhw_setpoint: {temp} out of range [0–85]", level="ERROR")
            return
        await self._do_set_dhw_setpoint(temp)

    async def _svc_set_dhw_oneshot_setpoint(self, namespace, domain, service, kwargs) -> None:
        temp = kwargs.get("temperature")
        if temp is None:
            self.log("set_dhw_oneshot_setpoint: temperature is required", level="ERROR")
            return
        try:
            temp = float(temp)
        except (TypeError, ValueError):
            self.log(f"set_dhw_oneshot_setpoint: invalid temperature: {temp!r}", level="ERROR")
            return
        if not (0 <= temp <= 85):
            self.log(f"set_dhw_oneshot_setpoint: {temp} out of range [0–85]", level="ERROR")
            return
        try:
            await self._client.set_dhw_oneshot_setpoint(temp)
        except KermiError as exc:
            self.log(f"set_dhw_oneshot_setpoint failed: {exc}", level="ERROR")

    async def _svc_trigger_dhw_oneshot(self, namespace, domain, service, kwargs) -> None:
        try:
            await self._client.trigger_dhw_oneshot()
        except KermiError as exc:
            self.log(f"trigger_dhw_oneshot failed: {exc}", level="ERROR")

    async def _svc_set_quiet_mode(self, namespace, domain, service, kwargs) -> None:
        enabled = _parse_bool(kwargs.get("enabled", True))
        if enabled is None:
            self.log(f"set_quiet_mode: invalid enabled: {kwargs['enabled']!r}", level="ERROR")
            return
        await self._do_set_quiet_mode(enabled)

    async def _svc_set_heating_curve_shift(self, namespace, domain, service, kwargs) -> None:
        if "shift" not in kwargs:
            self.log("set_heating_curve_shift: shift is required", level="ERROR")
            return
        try:
            shift = int(kwargs["shift"])
        except (TypeError, ValueError):
            self.log(
                f"set_heating_curve_shift: invalid shift: {kwargs['shift']!r}",
                level="ERROR",
            )
            return
        if not (-5 <= shift <= 5):
            self.log(f"set_heating_curve_shift: {shift} out of range [-5, 5]", level="ERROR")
            return
        circuits = self._service_circuits("set_heating_curve_shift", kwargs.get("circuits"))
        if circuits is None:
            return
        await self._do_set_heating_curve_shift(shift, circuits)

    async def _svc_set_wez_mode(self, namespace, domain, service, kwargs) -> None:
        wez = kwargs.get("wez")
        if wez not in (1, 2):
            self.log(f"set_wez_mode: wez must be 1 or 2, got {wez!r}", level="ERROR")
            return
        mode_str = str(kwargs.get("mode", "")).upper()
        mode = _WEZ_MODE_NAMES.get(mode_str)
        if mode is None:
            self.log(f"set_wez_mode: unknown mode '{mode_str}'", level="ERROR")
            return
        await self._do_set_wez_mode(int(wez), mode)

    async def _svc_refresh(self, namespace, domain, service, kwargs) -> None:
        await self._poll_once()

    async def terminate(self) -> None:
        self._stopping = True
        if getattr(self, "_mqtt_enabled", False):
            self._mqtt_publish_availability("offline")
        if hasattr(self, "_verifier"):
            await self._verifier.aclose()
        if hasattr(self, "_client"):
            await self._client.close()
