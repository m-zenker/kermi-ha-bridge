"""Kermi x-center HTTP API client.

Talks directly to the heat pump's local web interface — no Modbus, no cloud.
The x-center exposes a cookie-authenticated REST API on port 80.

Typical usage::

    async with KermiClient("192.168.1.121", "password") as client:
        sensors = await client.read_sensors()
        await client.set_energy_mode(EnergyMode.COMFORT)

All I/O methods re-authenticate automatically if the session has expired.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Fixed for local (non-portal) access — identifies the local home server.
_DESTINATION_ID = "00000000-0000-0000-0000-000000000000"

# $type strings required by WriteValues for each Python type.
_TYPE_BOOL = "BMS.Shared.DatapointCore.DatapointValue`1[[System.Boolean, mscorlib]], BMS.Shared"
_TYPE_INT = "BMS.Shared.DatapointCore.DatapointValue`1[[System.Int32, mscorlib]], BMS.Shared"
_TYPE_FLOAT = "BMS.Shared.DatapointCore.DatapointValue`1[[System.Single, mscorlib]], BMS.Shared"

# Datapoint GUIDs — discovered by live inspection of the x-center JS source and API.
_DP = {
    # Monitoring
    "hp_state": "41258683-9b38-4065-80d2-34c9a7e6ec2c",
    "outside_temp": "777c1a8e-ec1c-4a15-9bcc-4ec5b8e0e4f4",
    "outside_temp_avg": "7b712484-4c0e-4b8d-9425-25f9f7072777",
    "compressor_power_kw": "3576624b-1af4-4406-8e8b-12500acd4840",
    "heating_output_kw": "1d86a071-53bc-4ab1-b705-1e9c7c104d02",
    "cop": "34760a09-8f79-424f-a1b0-5f1a9339d864",
    "cop_heating_avg": "c95e6f93-eeb0-400a-a061-808c796a6739",
    "scop": "6728fd40-0370-40ca-aea6-d87670224b13",
    "flow_temp_mk1": "4e53d1c7-f461-4e00-ad71-2e0375be8e0c",
    "flow_temp_mk2": "cf6fda09-6e9d-4477-b643-4839c4cc646f",
    "hot_water_temp": "83a34595-924a-421e-b9c1-44c2a49f97ad",
    "buffer_temp": "fc1c59db-33d8-41f4-afb9-0513d18e8095",
    "heating_setpoint": "985cce22-e260-461f-bc25-44b72a13b8f3",
    "setpoint_mk1": "c068737a-aca4-4084-88d9-44cfe9b72a4c",
    "smart_grid_status": "01abb662-cc1a-4225-a886-a9c2fa245b8d",
    "evu_status": "c2d20aa6-8dd4-4513-a3fa-a45ba942b3ee",
    "lifetime_electricity_kwh": "ac0a8989-e55d-4c8d-9550-071cfc57c01c",
    "lifetime_heat_kwh": "ce268bd3-8262-4926-ae2c-e73075c89167",
    "electricity_heating_kwh": "dbf925c9-f24e-456c-ac49-f7702adeb9d1",
    "electricity_dhw_kwh": "b94586b8-1a4c-4c4f-b56c-07895cb71a89",
    # WEZ monitoring (read, level 10)
    "wez1_status": "7b61bd2f-3f0c-4cda-85ac-790dd3f521e8",
    "wez1_operating_hours": "90437f26-465c-456d-acee-fb5a911794c9",
    "wez2_status": "3b981e54-70b3-47be-a611-3efe66b036a3",
    "wez2_operating_hours": "23903818-d50d-47f2-b5ae-a0763fec44ca",
    # WEZ control (read/write, level 10)
    "wez1_betriebsart": "baf5cfb8-940c-48cf-8a4f-506a5f78d336",
    "wez2_betriebsart": "dfb042d3-8f06-41a2-9ba3-2df0660f5ed2",
    # WEZ monitoring (read, level 10) — additional sensors
    "wp_return_temp": "6ca1372b-894d-4f27-add3-257fff9905c1",
    "wp_flow_temp_lc": "6576ccc5-048a-482e-ac0d-ef4dc0de16c4",
    "cop_heating_live": "cd908274-744c-45db-8ad2-564a4f81b210",
    "cop_dhw_live": "5d8bd3ad-7bf4-41ff-8883-82f0d5bc3548",
    # Additional monitoring (read, level 10) — global alarm & fan
    "global_alarm": "df73b450-8665-446e-9119-82327b842b87",
    "alarm_number": "87a7fe74-493d-42ec-9661-51a5b3622414",
    "fan_power": "5f8144fc-bec7-46c3-b5f5-0fb6b1179c4e",
    "dhw_oneshot_setpoint": "83049eb3-7f02-4032-98e4-7b39dfc9252d",  # float °C [0–85]
    # Control (writable at user level 10)
    "energy_mode_mk1": "6879e0cf-d7d2-4809-8a72-f82dec836f19",
    "energy_mode_mk2": "adeda139-96e1-47f6-b3bd-025bb0f40e28",
    "energy_mode_hk": "836b65fd-0cc7-4232-9b49-d87fdbf425ad",
    "dhw_setpoint": "ca4dd370-2cd7-4a6b-b091-f9df74150265",  # float °C [0–85]
    "dhw_oneshot_trigger": "2c2d38d5-ce4c-4195-9338-3081eb6987a4",  # bool (write True)
    "quiet_mode": "8b94090b-4115-44b0-98f1-4cceab305488",  # bool
    "heating_curve_shift_mk1": "ed643ada-7265-43b3-b6aa-13bcc08ed53e",  # int [-5, +5]
    "heating_curve_shift_mk2": "3ea5f70b-d320-4592-8b19-06a8e3d26b53",
    "heating_curve_shift_hk": "04ba9dab-2dd7-4bc3-9b42-d0a5a8d7c5f9",
}

# WellKnownName aliases per dp_key, priority order (first match in live catalogue wins).
# Classic firmware uses HP_* names; Rubin/BufferSystem firmware uses Rubin_*/BufferSystem_* names.
# Empty list = no WKN known; hardcoded GUID is kept as-is.
_DP_TO_WKN: dict[str, list[str]] = {
    "hp_state": ["HP_HeatpumpState", "Rubin_CombinedHeatpumpState"],
    "outside_temp": ["VolWo_Temperature_Sensor_S1_Value", "Aussentemperatur", "LuftTemperatur"],
    "outside_temp_avg": ["Aussentemperatur_gemittelt"],
    "compressor_power_kw": ["HP_AktuelleMotorleistungKW", "Rubin_CurrentPowerInverter"],
    "heating_output_kw": ["HP_HeatOutput", "Rubin_CurrentOutputCapacity"],
    "cop": ["HP_TotalCOP", "Rubin_CurrentCOP"],
    "cop_heating_avg": ["HP_HeatingWaterAverageCOP"],
    "scop": ["HP_SCOPGesamt"],
    "flow_temp_mk1": ["HP_MK1IstTemp", "HeatingCircuit_TemperatureActualValue"],
    "flow_temp_mk2": ["HP_MK2IstTemp"],
    "hot_water_temp": ["HP_TWETempIst", "BufferSystem_TweTemperatureActual"],
    "buffer_temp": ["HP_IstTempHW", "BufferSystem_HeatingTemperatureActual"],
    "heating_setpoint": ["HP_HeizwasserSollwertPanel", "BufferSystem_HeatingSetpoint"],
    "setpoint_mk1": ["HP_MK1SollTempPanel", "HeatingCircuit_TemperatureSetpoint"],
    "smart_grid_status": ["HP_SmartGridStatus", "Rubin_PvIsActive"],
    "evu_status": [],
    "lifetime_electricity_kwh": ["HP_StrommengeGesamt"],
    "lifetime_heat_kwh": ["HP_WaermemengeGesamt"],
    "electricity_heating_kwh": ["HP_HeatingWaterElectricalEnergy"],
    "electricity_dhw_kwh": ["HP_HotWaterElectricalEnergy"],
    "wez1_status": ["BufferSystem_BivalenceStateDetailTwe"],
    "wez1_operating_hours": ["X_Hours_Complete_H01"],
    "wez2_status": ["BufferSystem_BivalenceStateDetailHeating"],
    "wez2_operating_hours": ["X_Hours_Complete_Heatersys"],
    "wez1_betriebsart": ["HP_BivBWBivalenceControl"],
    "wez2_betriebsart": ["HP_BivHZBivalenceControl"],
    "wp_return_temp": ["HP_EinlasstempLadekreis", "Rubin_Link_B17_Ruecklauftemperatur_WP"],
    "wp_flow_temp_lc": ["HP_AuslasstempLadekreis", "Rubin_Link_B16_Vorlauftemperatur_WP"],
    "cop_heating_live": ["HP_HeatingWaterCOP", "Rubin_CurrentCOPHeating"],
    "cop_dhw_live": ["HP_HotWaterCOP", "Rubin_CurrentCOPTwe"],
    "global_alarm": [],
    "alarm_number": [],
    "fan_power": [],
    "dhw_oneshot_setpoint": ["HP_TWESollEinmal", "BufferSystem_OneTimeTweSetpoint"],
    "energy_mode_mk1": ["HP_EnergyModeHk1"],
    "energy_mode_mk2": ["HP_EnergyModeHk2"],
    "energy_mode_hk": ["HP_EnergyModeHk3"],
    "dhw_setpoint": ["HP_TWESoll", "BufferSystem_TweSetpoint"],
    "dhw_oneshot_trigger": ["HP_EinmalTWEPanel", "BufferSystem_OneTimeTwe"],
    "quiet_mode": ["HP_LowNoise"],
    "heating_curve_shift_mk1": ["HPxyz_TemperatureAdjustMk1"],
    "heating_curve_shift_mk2": ["HPxyz_TemperatureAdjustMk2"],
    "heating_curve_shift_hk": ["HPxyz_TemperatureAdjustMk3"],
    # Rubin-only — no classic firmware equivalent; absent from _DP
    "is_defrosting": ["Rubin_IsDefrostingState"],
    "compressor_hours": ["Rubin_OperationHoursCompressor"],
    "modulation_pct": ["Rubin_CurrentOutputCapacityHeating"],
    "temp_spread": ["Rubin_TemperatureSpreadHeating"],
    "pv_available_power": ["Rubin_PvAvailablePower"],
    "heater_power": ["BufferSystem_HeaterRequestedElectricalPower"],
}

# Read-only aliases added for the x-change dynamic pro (reporter's catalogue). A key resolved through one of these is
# read on probation (separate request) until the reporter has confirmed the values. LuftTemperatur is only on
# probation if its DeviceId changes (its GUID equals the hardcoded one).
_PROBATION_WKNS = frozenset(
    {
        "LuftTemperatur",
        "HeatingCircuit_TemperatureActualValue",
        "HeatingCircuit_TemperatureSetpoint",
        "BufferSystem_BivalenceStateDetailTwe",
        "BufferSystem_BivalenceStateDetailHeating",
    }
)

# Datapoints with no WellKnownName on some firmware (x-change dynamic pro): known GUIDs, lowercase, used only when the
# hardcoded GUID is not in the healthy catalogue. Never for keys in _WRITABLE_DP_KEYS (read-only fallback).
_DP_ALT_GUIDS: dict[str, list[str]] = {
    "global_alarm": ["87d40d2b-e363-42bf-b25c-7deeeb2082c2"],  # "Globaler Alarm", DT97
    "temp_spread": ["ea96c7b8-0040-44f0-a332-a9815e7d4061"],  # "Aktuelle Temperaturspreizung Pufferladekreis", DT97
}

# Keys with a set_* method (their write DeviceId comes from _device_for). The heating-module rule never touches them.
_WRITABLE_DP_KEYS = frozenset(
    {
        "energy_mode_mk1",
        "energy_mode_mk2",
        "energy_mode_hk",
        "wez1_betriebsart",
        "wez2_betriebsart",
        "dhw_setpoint",
        "dhw_oneshot_setpoint",
        "dhw_oneshot_trigger",
        "quiet_mode",
        "heating_curve_shift_mk1",
        "heating_curve_shift_mk2",
        "heating_curve_shift_hk",
    }
)

_WEZ_TO_BETRIEBSART_DP = {1: "wez1_betriebsart", 2: "wez2_betriebsart"}

_CIRCUIT_TO_MODE_DP = {
    "MK1": "energy_mode_mk1",
    "MK2": "energy_mode_mk2",
    "HK": "energy_mode_hk",
}

_CIRCUIT_TO_CURVE_DP = {
    "MK1": "heating_curve_shift_mk1",
    "MK2": "heating_curve_shift_mk2",
    "HK": "heating_curve_shift_hk",
}

_READ_DATAPOINTS = [
    "hp_state",
    "outside_temp",
    "outside_temp_avg",
    "compressor_power_kw",
    "heating_output_kw",
    "cop",
    "cop_heating_avg",
    "scop",
    "flow_temp_mk1",
    "flow_temp_mk2",
    "hot_water_temp",
    "buffer_temp",
    "heating_setpoint",
    "setpoint_mk1",
    "smart_grid_status",
    "evu_status",
    "lifetime_electricity_kwh",
    "lifetime_heat_kwh",
    "electricity_heating_kwh",
    "electricity_dhw_kwh",
    "energy_mode_mk1",
    "energy_mode_mk2",
    "energy_mode_hk",
    "wez1_status",
    "wez1_operating_hours",
    "wez1_betriebsart",
    "wez2_status",
    "wez2_operating_hours",
    "wez2_betriebsart",
    "wp_return_temp",
    "wp_flow_temp_lc",
    "cop_heating_live",
    "cop_dhw_live",
    "global_alarm",
    "alarm_number",
    "fan_power",
    "dhw_oneshot_setpoint",
    # Rubin-only — present in self._dp only when resolved via WKN
    "is_defrosting",
    "compressor_hours",
    "modulation_pct",
    "temp_spread",
    "pv_available_power",
    "heater_power",
]

# Control values read back for write verification (spec §4.3 item 1). Deliberately NOT part of
# _READ_DATAPOINTS: a separate ReadValues keeps a rejected control batch from affecting the sensor feed.
_CONTROL_DATAPOINTS = [
    "heating_curve_shift_mk1",
    "heating_curve_shift_mk2",
    "heating_curve_shift_hk",
    "dhw_setpoint",
    "quiet_mode",
]


# Datapoints the device catalogue does not confirm are read in a separate ReadValues request (issue #5). Invalid ones
# back off per key; the backoff only starts when a ReadValues succeeded recently, so a session problem that
# surfaces as StatusCode != 0 cannot be mistaken for an unknown GUID.
_UNCONFIRMED_BACKOFF_S = 3600.0
_SESSION_OK_WINDOW_S = 600.0
# A device type whose catalogue could not be read is asked again after an hour, then at doubling intervals up to a day.
_RESOLVE_RETRY_S = 3600.0
_RESOLVE_RETRY_MAX_S = 86400.0
_MAX_BISECT_REQUESTS = 12  # cap on extra requests spent finding which rejected GUIDs are invalid
_ERR_UNKNOWN_DATAPOINT = "EX_LO_DATAPOINT_005"  # ReadValues ErrorCode for a GUID the device does not know


class EnergyMode(IntEnum):
    """Heat pump energy mode — controls setpoint offset per heating circuit."""

    OFF = 0  # Circuit disabled
    ECO = 1  # Default efficiency mode (0 K offset)
    NORMAL = 2  # Normal operation (0 K offset)
    COMFORT = 3  # Solar surplus mode (+2 K offset, absorbs more heat)
    CUSTOM = 4  # User-defined offset (configured on device)


class WezMode(IntEnum):
    """Betriebsart for an external heat generator (WEZ)."""

    AUTO = 0  # Heat pump decides automatically
    HP_ONLY = 1  # Heat pump only — WEZ blocked
    BOTH = 2  # HP + WEZ both permitted (parallel bivalent)
    SECONDARY = 3  # WEZ as backup when HP is insufficient


@dataclass
class KermiSensors:
    """Snapshot of heat pump sensor values from a single ReadValues call."""

    # Temperatures (°C)
    outside_temp: float | None = None
    outside_temp_avg: float | None = None
    flow_temp_mk1: float | None = None
    flow_temp_mk2: float | None = None
    hot_water_temp: float | None = None
    buffer_temp: float | None = None
    heating_setpoint: float | None = None
    setpoint_mk1: float | None = None
    # Power (kW)
    compressor_power_kw: float | None = None
    heating_output_kw: float | None = None
    # Efficiency
    cop: float | None = None
    cop_heating_avg: float | None = None
    scop: float | None = None
    # Lifetime energy (kWh)
    lifetime_electricity_kwh: float | None = None
    lifetime_heat_kwh: float | None = None
    electricity_heating_kwh: float | None = None
    electricity_dhw_kwh: float | None = None
    # State
    hp_state: int | None = None
    smart_grid_status: int | None = None
    evu_status: bool | None = None
    # Control readback
    energy_mode_mk1: EnergyMode | None = None
    energy_mode_mk2: EnergyMode | None = None
    energy_mode_hk: EnergyMode | None = None
    # WEZ (external heat generators)
    wez1_status: int | None = None
    wez1_operating_hours: float | None = None
    wez1_betriebsart: WezMode | None = None
    wez2_status: int | None = None
    wez2_operating_hours: float | None = None
    wez2_betriebsart: WezMode | None = None
    # WEZ additional monitoring (heat pump sensors)
    wp_return_temp: float | None = None
    wp_flow_temp_lc: float | None = None
    cop_heating_live: float | None = None
    cop_dhw_live: float | None = None
    # Alarm / fan diagnostics
    global_alarm: bool | None = None
    alarm_number: int | None = None
    fan_power: float | None = None
    dhw_oneshot_setpoint: float | None = None
    # Rubin-only sensors (None on classic firmware)
    is_defrosting: bool | None = None
    compressor_hours: float | None = None
    modulation_pct: float | None = None
    temp_spread: float | None = None
    pv_available_power: float | None = None
    heater_power: float | None = None
    # Metadata
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


class KermiError(Exception):
    """Base exception for all Kermi client errors."""


class KermiAuthError(KermiError):
    """Login failed — wrong password or session could not be established."""


class KermiConnectionError(KermiError):
    """Network error reaching the heat pump."""


class KermiReadError(KermiConnectionError):
    """A ReadValues call returned StatusCode != 0 (subclass of KermiConnectionError by design: a failed
    main read counts as a connection failure in the poll; the control read catches it locally).

    ``error_code`` is ``ExceptionData.ErrorCode`` (as str); ``config_id`` (lowercased) is the GUID the device named
    as unknown, set only for ``EX_LO_DATAPOINT_005``."""

    def __init__(self, message: str, config_id: str | None = None, error_code: str | None = None) -> None:
        super().__init__(message)
        self.config_id = config_id.lower() if config_id else None
        self.error_code = error_code


class KermiWriteError(KermiError):
    """The device rejected a WriteValues request."""


class KermiClient:
    """Async HTTP client for the Kermi x-center local API.

    Args:
        host: IP address or hostname of the x-center (e.g. "192.168.1.121").
        password: Web UI password (last 4 chars of serial number by default).
        device_id: Heat pump device UUID. If not supplied, it is discovered
                   automatically on first connect via GetAllDevices.
        timeout: Per-request timeout in seconds.
    """

    def __init__(
        self,
        host: str,
        password: str,
        device_id: str | None = None,
        timeout: int = 10,
    ) -> None:
        self._base = f"http://{host}/api"
        self._dest = _DESTINATION_ID
        self._password = password
        self._device_id = device_id
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None
        self._connected = False
        self._dp: dict[str, str] = dict(_DP)  # per-instance; patched by _resolve_guids()
        self._dp_dtype: dict[str, int] = {}  # dp_key → DeviceType (set at connect)
        self._dtype_device: dict[int, str] = {}  # DeviceType → first DeviceId (set at connect)
        self._dp_device: dict[str, str] = {}  # dp_key → specific DeviceId (overrides dtype routing)
        self._unconfirmed: set[str] = set()  # read/control dp_keys whose GUID a healthy catalogue does not list
        self._probation: set[str] = set()  # dp_keys whose GUID/DeviceId a new mapping changed; read separately
        self._bad_until: dict[str, float] = {}  # unconfirmed dp_key → clock deadline while the device rejects it
        self._main_ok_at: float | None = None  # clock time of the last successful ReadValues (any request)
        self._clock: Callable[[], float] = time.monotonic
        # Extra requests ('probation'/'unconfirmed') currently in a failure streak (network/HTTP/other rejection);
        # tracked per request so one request's success cannot end the other's streak and make the log flap.
        self._extra_failing: set[str] = set()
        self._devices: list[dict] = []  # device list of the last connect
        self._catalogues: dict[int, list] = {}  # DeviceType → datapoints; a type whose read failed is absent
        self._resolve_retry_at: float | None = None  # clock deadline for asking the absent types again
        self._resolve_retry_s = _RESOLVE_RETRY_S
        self._cap_warned = False  # the bisection-limit warning was already logged on this connection
        self._connect_lock = asyncio.Lock()  # single-flight connect
        self._connect_unfinished = False  # connect() started and has not resolved the GUIDs (yet)
        self._connect_failures = 0
        self._connect_error: KermiError | None = None  # of the last failed connect
        self._closed = False
        self._login_lock = asyncio.Lock()  # single-flight re-login (spec §4.3 item 6)
        self._login_epoch = 0  # bumped after every successful re-login

    # ── Context manager ───────────────────────────────────────────────────────

    async def __aenter__(self) -> KermiClient:
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        """Open an aiohttp session, authenticate, discover devices, and resolve GUIDs."""
        self._closed = False
        self._connect_unfinished = True
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
        await self._login()
        devices = await self._get("Device/GetAllDevices")
        if not isinstance(devices, list):
            raise KermiConnectionError(f"GetAllDevices returned no device list: {type(devices).__name__}")

        # Build DeviceType → first DeviceId map for all non-home-server devices.
        self._reset_mapping()
        self._dtype_device = {}
        self._main_ok_at = None
        self._extra_failing = set()
        self._cap_warned = False
        for device in devices:
            dtype = device.get("DeviceType", 0)
            if dtype != 0:
                self._dtype_device.setdefault(dtype, device["DeviceId"])

        # Discover primary device_id if not provided by caller.
        if self._device_id is None:
            for device in devices:
                if device.get("DeviceType", 0) != 0:
                    self._device_id = device["DeviceId"]
                    _LOGGER.debug(
                        "Kermi: discovered device_id=%s (%s)",
                        self._device_id,
                        device.get("Name"),
                    )
                    break
            if self._device_id is None:
                raise KermiConnectionError("No heat pump device found via GetAllDevices")

        await self._resolve_guids(devices)
        self._connect_unfinished = False
        self._connected = True
        _LOGGER.debug("Kermi: connected to %s, device_id=%s", self._base, self._device_id)

    async def close(self) -> None:
        """Logout and close the HTTP session."""
        self._closed = True
        if self._session and not self._session.closed:
            try:
                await self._post("Security/Logout", {})
            except KermiError:
                pass
            await self._session.close()
        self._connected = False

    def _reset_mapping(self) -> None:
        """Back to the hardcoded GUIDs and the primary device for every datapoint."""
        self._dp = dict(_DP)
        self._dp_dtype = {}
        self._dp_device = {}
        self._unconfirmed = set()
        self._probation = set()
        self._bad_until = {}

    async def _resolve_guids(self, devices: list[dict]) -> None:
        """Read the datapoint catalogue of every non-home-server DeviceType and map it. Failures are non-fatal."""
        self._devices = devices
        self._catalogues = {}
        self._resolve_retry_s = _RESOLVE_RETRY_S
        try:
            for dtype in self._device_types():
                await self._read_catalogue(dtype, self._catalogues, logging.WARNING)
        except Exception as exc:
            _LOGGER.warning("Kermi: WKN GUID resolution failed (%s) — using hardcoded GUIDs", exc)
        self._map_catalogues(devices)
        missing = set(self._device_types()) - set(self._catalogues)
        self._resolve_retry_at = self._clock() + self._resolve_retry_s if missing else None

    def _device_types(self) -> list[int]:
        return sorted({d.get("DeviceType", 0) for d in self._devices} - {0})

    async def _read_catalogue(self, dtype: int, into: dict[int, list], level: int) -> None:
        """Store the catalogue of one DeviceType in `into`; a failed read or error status stores nothing.

        No list in a good answer counts as an empty catalogue: the type has none, asking again is pointless."""
        try:
            data = await self._post("Datapoint/GetConfigsByDeviceType", {"DeviceType": dtype})
        except KermiError as exc:
            _LOGGER.log(level, "Kermi: GetConfigsByDeviceType(%s) failed: %s", dtype, exc)
            return
        if data.get("StatusCode", 0) != 0:
            _LOGGER.log(level, "Kermi: GetConfigsByDeviceType(%s) returned an error status", dtype)
            return
        configs = data.get("ResponseData")
        into[dtype] = configs if isinstance(configs, list) else []

    async def _retry_catalogues(self) -> None:
        """Ask the device types without a catalogue again when due, and remap only if one of them answered.

        No reconnect, and the types that answered before keep their catalogue: a retry never loses an address."""
        if self._resolve_retry_at is None or self._clock() < self._resolve_retry_at:
            return
        self._resolve_retry_s = min(2 * self._resolve_retry_s, _RESOLVE_RETRY_MAX_S)
        self._resolve_retry_at = self._clock() + self._resolve_retry_s  # before the await: no second retry beside it
        devices = self._devices
        found: dict[int, list] = {}
        for dtype in set(self._device_types()) - set(self._catalogues):
            await self._read_catalogue(dtype, found, logging.DEBUG)
        if not found or self._closed or not self._connected or self._devices is not devices:
            return  # nothing new, or the connection changed meanwhile
        self._catalogues.update(found)
        self._reset_mapping()  # no await until the new mapping is complete
        self._map_catalogues(devices)
        if not set(self._device_types()) - set(self._catalogues):
            self._resolve_retry_at = None

    def _map_catalogues(self, devices: list[dict]) -> None:
        """Patch self._dp with live GUIDs from the catalogues read so far.

        Builds a WKN→(GUID, DeviceType) map, then overwrites self._dp entries for any
        dp_key whose WKN candidate list has a match. Failures are non-fatal.
        """
        try:
            wkn_to_guid: dict[str, str] = {}
            wkn_to_dtype: dict[str, int] = {}
            known_guids: dict[str, int] = {}  # every catalogue GUID (WKN or not) -> DeviceType; last wins
            # False if any DeviceType's catalogue is missing, errored or empty
            catalogue_healthy = all(self._catalogues.get(dtype) for dtype in self._device_types())

            for dtype, configs in sorted(self._catalogues.items()):
                for cfg in configs:
                    if not isinstance(cfg, dict):
                        continue
                    wkn = cfg.get("WellKnownName")
                    guid = cfg.get("DatapointConfigId")
                    if not isinstance(guid, str):
                        guid = None
                    if guid:
                        known_guids[guid.lower()] = dtype
                    if wkn and guid:
                        wkn_to_guid[wkn] = guid.lower()
                        wkn_to_dtype[wkn] = dtype

            # On Rubin firmware, DeviceType 95 has separate Heating and DHW device instances (power modules).
            # PowermoduleFunctionType in WizardAnswer: 2 = DHW (TWE), 1 = heating.
            dhw_device_id: str | None = None
            dt95_devices: list[str] = []
            heating_device_ids: list[str] = []
            for device in devices:
                if device.get("DeviceType") == 95:
                    dt95_devices.append(device["DeviceId"])
                    wizard_str = (device.get("CustomProperties") or {}).get("WizardAnswer", "")
                    if wizard_str:
                        try:
                            function_type = json.loads(wizard_str).get("PowermoduleFunctionType")
                        except (ValueError, AttributeError):
                            continue
                        if function_type == 2:
                            dhw_device_id = device["DeviceId"]
                        elif function_type == 1:
                            heating_device_ids.append(device["DeviceId"])
            # Heating-side DT95 datapoints go to the heating module only if exactly one is identified.
            heating_device_id: str | None = None
            if len(dt95_devices) >= 2:
                if len(heating_device_ids) == 1:
                    heating_device_id = heating_device_ids[0]
                else:
                    _LOGGER.info(
                        "Kermi: cannot identify a single heating power module (%d found among %d)"
                        " — not mapping HeatingCircuit_* datapoints",
                        len(heating_device_ids),
                        len(dt95_devices),
                    )

            resolved = 0
            wkn_resolved: set[str] = set()
            for dp_key, wkns in _DP_TO_WKN.items():
                for wkn in wkns:
                    if wkn in wkn_to_guid:
                        on_dt95 = wkn_to_dtype[wkn] == 95
                        # With several DT95 modules, a module-specific WKN (HeatingCircuit_*, WEZ status) whose target
                        # module (DHW for "Twe", heating otherwise) is not identified keeps the hardcoded GUID: a
                        # value from the wrong module is worse than none. LuftTemperatur is not module-specific.
                        module_specific = wkn.startswith("HeatingCircuit_") or (
                            wkn in _PROBATION_WKNS and wkn != "LuftTemperatur"
                        )
                        if on_dt95 and module_specific and len(dt95_devices) >= 2:
                            if (dhw_device_id if "Twe" in wkn else heating_device_id) is None:
                                continue
                        heating_side = (
                            on_dt95 and "Twe" not in wkn and (wkn.startswith("HeatingCircuit_") or "Heating" in wkn)
                        )
                        if heating_side and dp_key in _WRITABLE_DP_KEYS:
                            continue  # writes keep today's routing; no heating-module remap for control keys
                        device_before = self._device_for(dp_key)
                        live_guid = wkn_to_guid[wkn]
                        old_guid = self._dp.get(dp_key)
                        if old_guid != live_guid:
                            _LOGGER.debug(
                                "Kermi: GUID resolved %s: %s -> %s (WKN: %s)",
                                dp_key,
                                old_guid or "(new)",
                                live_guid,
                                wkn,
                            )
                        self._dp[dp_key] = live_guid
                        self._dp_dtype[dp_key] = wkn_to_dtype[wkn]
                        if on_dt95 and "Twe" in wkn and dhw_device_id:
                            self._dp_device[dp_key] = dhw_device_id
                        elif heating_side and heating_device_id:
                            self._dp_device[dp_key] = heating_device_id
                            if heating_device_id != self._dtype_device.get(95):
                                self._probation.add(dp_key)
                        if wkn in _PROBATION_WKNS and (
                            wkn != "LuftTemperatur" or self._device_for(dp_key) != device_before
                        ):
                            self._probation.add(dp_key)
                        resolved += 1
                        wkn_resolved.add(dp_key)
                        break

            # Datapoints without a WKN on this firmware: use a known GUID if the healthy catalogue lists it and no
            # other key already holds it (parsing indexes by GUID alone, a collision would feed two sensors).
            fallback = 0
            if catalogue_healthy and known_guids:
                for dp_key, alts in _DP_ALT_GUIDS.items():
                    if dp_key in wkn_resolved or dp_key in _WRITABLE_DP_KEYS:
                        continue
                    if dp_key in self._dp and self._dp[dp_key].lower() in known_guids:
                        continue
                    alt = next((g for g in alts if g in known_guids), None)
                    if alt is None:
                        continue
                    if any(k != dp_key and v.lower() == alt for k, v in self._dp.items()):
                        _LOGGER.debug("Kermi: GUID fallback %s skipped, %s held by another key", dp_key, alt)
                        continue
                    _LOGGER.debug("Kermi: GUID fallback %s: %s -> %s", dp_key, self._dp.get(dp_key, "(new)"), alt)
                    self._dp[dp_key] = alt
                    self._dp_dtype[dp_key] = known_guids[alt]
                    self._probation.add(dp_key)
                    fallback += 1

            _LOGGER.info(
                "Kermi: WKN resolution complete — %d/%d datapoints resolved from live catalogue, %d by GUID fallback",
                resolved,
                len(_DP_TO_WKN),
                fallback,
            )

            # A device rejects a whole ReadValues batch if it does not know one GUID (issue #5). GUIDs a healthy
            # catalogue does not list are read in a separate batch, so a rejection cannot hit the confirmed sensors.
            if catalogue_healthy and known_guids:
                self._unconfirmed = {
                    k
                    for k in (*_READ_DATAPOINTS, *_CONTROL_DATAPOINTS)
                    if k in self._dp and self._dp[k].lower() not in known_guids
                }
                if self._unconfirmed:
                    _LOGGER.info(
                        "Kermi: %d datapoint(s) not confirmed by the device catalogue, read separately "
                        "(DeviceType 0 is not consulted): %s",
                        len(self._unconfirmed),
                        ", ".join(sorted(self._unconfirmed)),
                    )
            else:
                _LOGGER.info("Kermi: device catalogue unhealthy or empty — not classifying datapoints")
        except Exception as exc:
            _LOGGER.warning("Kermi: WKN GUID resolution failed (%s) — using hardcoded GUIDs", exc)

        # Keys a new mapping moved are read in the separate request even though the catalogue lists them (the
        # device's answer to a listed GUID sent with the wrong DeviceId is unverified). Applied whatever the catalogue
        # health or a failure above, so a re-routed key can never sit in the confirmed batch.
        if self._probation:
            _LOGGER.info(
                "Kermi: %d datapoint(s) on probation (new mapping), read separately: %s",
                len(self._probation),
                ", ".join(sorted(self._probation)),
            )
            self._unconfirmed |= self._probation

    def _device_for(self, dp_key: str) -> str:
        """Return the DeviceId that owns dp_key, falling back to the primary device."""
        if dp_key in self._dp_device:
            return self._dp_device[dp_key]
        dtype = self._dp_dtype.get(dp_key)
        return self._dtype_device.get(dtype, self._device_id) if dtype else self._device_id

    # ── Public API ────────────────────────────────────────────────────────────

    async def read_sensors(self) -> KermiSensors:
        """Read all monitored datapoints in a single API call.

        Returns:
            A :class:`KermiSensors` dataclass populated from the device response.
        """
        data = await self.read_sensors_raw()
        return self._parse_sensors(data)

    async def read_sensors_raw(self) -> dict:
        """Return the raw ReadValues response without parsing, with the items of every request merged.

        Useful for diagnostics. Datapoints the catalogue does not confirm are read in a separate request; if the
        device rejects it, its items are simply absent here (see the WARNING in the log).
        """
        await self._ensure_connected()
        await self._retry_catalogues()
        main, items = await self._read_items(_READ_DATAPOINTS)
        return {**main, "ResponseData": items}

    def _read_payload(self, keys: list[str]) -> dict:
        return {"DatapointValues": [{"DatapointConfigId": self._dp[k], "DeviceId": self._device_for(k)} for k in keys]}

    async def _read_items(self, keys: list[str]) -> tuple[dict, list[dict]]:
        """Read ``keys``: confirmed GUIDs in one request (errors propagate), unconfirmed ones in a second.

        Returns the confirmed response dict (``{"StatusCode": 0, "ResponseData": []}`` if none succeeded) and the
        merged ``ResponseData`` items. The second request only runs for keys that are not backing off.

        If the device rejects the confirmed batch naming exactly one of its GUIDs (``EX_LO_DATAPOINT_005``), that
        key is demoted to unconfirmed until the next ``connect()`` and the batch is re-sent without it. At most
        ``min(_MAX_BISECT_REQUESTS, max(1, len(batch) // 2))`` keys are demoted per call: a rejection beyond that
        looks like a device/session problem rather than bad GUIDs, so this call's demotions are reverted and the
        rejection propagates. Any other rejection propagates unchanged (demotions made so far stay).
        """
        now = self._clock()
        present = [k for k in keys if self._dp.get(k) is not None]
        confirmed = [k for k in present if k not in self._unconfirmed]
        limit = min(_MAX_BISECT_REQUESTS, max(1, len(confirmed) // 2))
        demoted: list[str] = []
        main: dict = {"StatusCode": 0, "ResponseData": []}
        items: list[dict] = []
        confirmed_ok = False
        try:
            while confirmed:
                try:
                    data = await self._send_read(confirmed)
                except KermiReadError as exc:
                    matches = [k for k in confirmed if exc.config_id and self._dp[k].lower() == exc.config_id]
                    if exc.error_code != _ERR_UNKNOWN_DATAPOINT or len(matches) != 1:
                        raise
                    if len(demoted) >= limit:
                        self._unconfirmed.difference_update(demoted)
                        _LOGGER.warning(
                            "Kermi: device rejected too many catalogue-listed datapoints in one read (%d)"
                            " — treating as a read failure",
                            len(demoted) + 1,
                        )
                        demoted = []
                        raise
                    self._unconfirmed.add(matches[0])
                    demoted.append(matches[0])
                    confirmed.remove(matches[0])
                    continue
                main = data
                items = list(data.get("ResponseData") or [])
                confirmed_ok = True
                break
        finally:
            # Logged once the demotions are final, so a reverted read does not leave misleading per-key warnings.
            for key in demoted:
                _LOGGER.warning(
                    "Kermi: datapoint listed in the device catalogue but rejected, reading it separately: %s", key
                )
        extra = [k for k in present if k in self._unconfirmed and self._bad_until.get(k, 0.0) <= now]
        # Probation keys get their own request, so the known-bad unconfirmed keys (and their isolation budget) can
        # never blank a probation key that the device accepts.
        batches = (
            ("probation", [k for k in extra if k in self._probation]),
            ("unconfirmed", [k for k in extra if k not in self._probation]),
        )
        for name, batch in batches:
            if batch:
                items += await self._read_extra(batch, confirmed_ok=confirmed_ok, batch=name)
        return main, items

    async def _read_extra(self, keys: list[str], *, confirmed_ok: bool, batch: str) -> list[dict]:
        """Read unconfirmed keys; a rejection costs only these keys (never raises KermiReadError)."""
        try:
            data = await self._send_read(keys)
        except KermiReadError as exc:
            if exc.error_code is not None and exc.error_code != _ERR_UNKNOWN_DATAPOINT:
                self._log_extra_failure(
                    "Kermi: read of unconfirmed datapoints (%s) rejected, not an unknown GUID: %s", exc, batch
                )
                return []
            if not self._session_known_good():
                _LOGGER.debug("Kermi: unconfirmed read rejected without a recent confirmed success: %s", exc)
                return []
            return await self._isolate_extra(keys, exc)
        except KermiConnectionError as exc:
            if not confirmed_ok:
                raise
            self._log_extra_failure("Kermi: read of unconfirmed datapoints (%s) failed: %s", exc, batch)
            return []
        if batch in self._extra_failing:
            _LOGGER.info("Kermi: reads of unconfirmed datapoints (%s) recovered", batch)
            self._extra_failing.discard(batch)
        for key in keys:
            self._bad_until.pop(key, None)
        return list(data.get("ResponseData") or [])

    def _log_extra_failure(self, msg: str, exc: Exception, batch: str) -> None:
        """WARNING on the first failure of a request's streak, DEBUG while it lasts (INFO on its recovery)."""
        _LOGGER.log(logging.DEBUG if batch in self._extra_failing else logging.WARNING, msg, batch, exc)
        self._extra_failing.add(batch)

    async def _send_read(self, keys: list[str]) -> dict:
        """One ReadValues for ``keys``; raises KermiReadError on StatusCode != 0, else records session health."""
        data = await self._post("Datapoint/ReadValues", self._read_payload(keys))
        self._check_read_status(data)
        self._main_ok_at = self._clock()
        return data

    def _session_known_good(self) -> bool:
        """True if any ReadValues succeeded recently, so a rejection is about the GUIDs and not the session."""
        return self._main_ok_at is not None and self._clock() - self._main_ok_at <= _SESSION_OK_WINDOW_S

    def _mark_bad(self, keys: list[str]) -> None:
        """Back off ``keys``; WARN only for keys that were not already backing off (re-probes log at DEBUG)."""
        deadline = self._clock() + _UNCONFIRMED_BACKOFF_S
        newly_bad = sorted(k for k in keys if k not in self._bad_until)
        for key in keys:
            self._bad_until[key] = deadline
        _LOGGER.log(
            logging.WARNING if newly_bad else logging.DEBUG,
            "Kermi: unconfirmed datapoint(s) rejected by the device, retrying in %d min: %s",
            int(_UNCONFIRMED_BACKOFF_S // 60),
            ", ".join(newly_bad or sorted(keys)),
        )

    async def _isolate_extra(self, keys: list[str], exc: KermiReadError) -> list[dict]:
        """Drop the GUID the device names in each rejection and re-send the rest; bisect when it names none.

        A ``ConfigId`` acts only if it matches exactly one key of the batch just sent; otherwise the remaining keys
        are bisected with what is left of the shared request budget. A rejection with another ``ErrorCode`` stops
        the search without marking anything further; so does a network error.
        """
        items: list[dict] = []
        bad: list[str] = []
        remaining = list(keys)
        budget = _MAX_BISECT_REQUESTS
        while True:
            if exc.error_code is not None and exc.error_code != _ERR_UNKNOWN_DATAPOINT:
                _LOGGER.debug("Kermi: unconfirmed read rejected for another reason, not isolating: %s", exc)
                break
            matches = [k for k in remaining if exc.config_id and self._dp[k].lower() == exc.config_id]
            if len(matches) != 1:
                items += await self._bisect_extra(remaining, budget=budget)
                break
            bad.append(matches[0])
            remaining.remove(matches[0])
            if not remaining:
                break
            if budget <= 0:
                self._warn_capped(len(remaining))
                break
            budget -= 1
            try:
                data = await self._send_read(remaining)
            except KermiReadError as new_exc:
                exc = new_exc
                continue
            except KermiConnectionError as net_exc:
                _LOGGER.warning("Kermi: isolating unconfirmed datapoints stopped: %s", net_exc)
                break
            items.extend(data.get("ResponseData") or [])
            for key in remaining:
                self._bad_until.pop(key, None)
            break
        if bad:
            self._mark_bad(bad)
        return items

    def _warn_capped(self, n: int) -> None:
        # Not proven bad, so no backoff: found-bad keys drop out of the next poll's batch and the search resumes.
        _LOGGER.log(
            logging.DEBUG if self._cap_warned else logging.WARNING,
            "Kermi: bisection limit reached, %d unconfirmed datapoint(s) unverified this poll (retried next poll)",
            n,
        )
        self._cap_warned = True

    async def _bisect_extra(self, keys: list[str], *, budget: int = _MAX_BISECT_REQUESTS) -> list[dict]:
        """Find which rejected ``keys`` the device really does not know by halving the batch.

        Returns the items of every valid key; individually rejected keys go into ``_bad_until``. Keys left unchecked
        by the request cap are not backed off (the next poll resumes the search); a network error stops the search
        without marking anything further.
        """
        items: list[dict] = []
        bad: list[str] = []
        capped: list[str] = []
        aborted = False

        async def probe(group: list[str]) -> None:
            nonlocal budget, aborted
            if aborted:
                return
            if len(group) == 1:  # a rejected singleton is the invalid key itself
                bad.extend(group)
                return
            mid = len(group) // 2
            left_ok = False
            for idx, half in enumerate((group[:mid], group[mid:])):
                if aborted:
                    return
                if idx == 1 and left_ok and len(half) > 1:
                    await probe(half)  # the group was rejected and its left half was fine: the bad key is in here
                    continue
                if budget <= 0:
                    capped.extend(half)
                    continue
                budget -= 1
                try:
                    data = await self._send_read(half)
                except KermiReadError as exc:
                    if exc.error_code is not None and exc.error_code != _ERR_UNKNOWN_DATAPOINT:
                        _LOGGER.debug("Kermi: bisection stopped, rejection is not an unknown-datapoint error: %s", exc)
                        aborted = True
                        return
                    await probe(half)
                except KermiConnectionError as exc:
                    _LOGGER.warning("Kermi: bisecting unconfirmed datapoints stopped: %s", exc)
                    aborted = True
                else:
                    left_ok = left_ok or idx == 0
                    items.extend(data.get("ResponseData") or [])
                    for key in half:
                        self._bad_until.pop(key, None)

        await probe(keys)
        if bad:
            self._mark_bad(bad)
        if capped:
            self._warn_capped(len(capped))
        return items

    @staticmethod
    def _check_read_status(data: dict) -> None:
        # A missing StatusCode is tolerated on reads (older fixtures/firmware); the write paths stay strict.
        if data.get("StatusCode", 0) != 0:
            exc_data = data.get("ExceptionData")
            exc_data = exc_data if isinstance(exc_data, dict) else {}
            raw_code = exc_data.get("ErrorCode")
            error_code = None if raw_code is None else str(raw_code)  # a non-str code is present, just not ours
            detail = exc_data.get("Data")
            config_id = detail.get("ConfigId") if isinstance(detail, dict) else None
            if error_code != _ERR_UNKNOWN_DATAPOINT or not isinstance(config_id, str):
                config_id = None
            raise KermiReadError(
                f"ReadValues failed: {data.get('DisplayText')} ({exc_data.get('ErrorCode')})",
                config_id=config_id,
                error_code=error_code,
            )

    async def read_values(self, dp_keys: list[str]) -> dict[str, Any]:
        """Read specific datapoints; returns ``{dp_key: raw Value}`` for the items the device returned.

        Unknown dp keys are skipped; items the device did not return are absent from the result, and so is a key
        that is demoted (read separately) and rejected or backing off. Raises :class:`KermiReadError` only when the
        device rejects the confirmed batch in a way demotion cannot resolve: no single matching ``ConfigId``,
        another ``ErrorCode``, or more rejected datapoints than the per-read demotion limit allows.
        """
        await self._ensure_connected()
        keys = [k for k in dp_keys if self._dp.get(k) is not None]
        if not keys:
            return {}
        _, items = await self._read_items(keys)
        by_id = {item.get("DatapointConfigId"): item.get("Value") for item in items}
        return {k: by_id[self._dp[k]] for k in keys if by_id.get(self._dp[k]) is not None}

    async def read_control(self) -> dict[str, Any]:
        """Read the five control datapoints (curve shifts, DHW setpoint, quiet mode) in a separate call."""
        return await self.read_values(_CONTROL_DATAPOINTS)

    async def set_energy_mode(
        self,
        mode: EnergyMode,
        circuits: list[str] | None = None,
    ) -> None:
        """Set the energy mode for one or more heating circuits.

        Args:
            mode: The desired :class:`EnergyMode` (e.g. ``EnergyMode.COMFORT``).
            circuits: List of circuit names to update. Defaults to ``["MK1", "MK2"]``.
                      Valid values: ``"MK1"``, ``"MK2"``, ``"HK"``.
        """
        await self._ensure_connected()
        if circuits is None:
            circuits = ["MK1", "MK2"]

        unknown = set(circuits) - set(_CIRCUIT_TO_MODE_DP)
        if unknown:
            raise ValueError(f"Unknown circuits: {unknown}. Valid: {set(_CIRCUIT_TO_MODE_DP)}")

        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_INT,
                    "DatapointConfigId": self._dp[_CIRCUIT_TO_MODE_DP[c]],
                    "DeviceId": self._device_for(_CIRCUIT_TO_MODE_DP[c]),
                    "Value": int(mode),
                }
                for c in circuits
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: EnergyMode set to %s for circuits %s", mode.name, circuits)

    async def set_wez_mode(self, wez: int, mode: WezMode) -> None:
        """Set the Betriebsart (operating mode) for WEZ 1 or WEZ 2.

        Args:
            wez: WEZ unit number; must be 1 or 2.
            mode: The desired :class:`WezMode`.
        """
        await self._ensure_connected()
        if wez not in _WEZ_TO_BETRIEBSART_DP:
            raise ValueError(f"Unknown WEZ unit: {wez}. Valid: 1, 2")
        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_INT,
                    "DatapointConfigId": self._dp[_WEZ_TO_BETRIEBSART_DP[wez]],
                    "DeviceId": self._device_for(_WEZ_TO_BETRIEBSART_DP[wez]),
                    "Value": int(mode),
                }
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: WEZ%d Betriebsart set to %s", wez, mode.name)

    async def set_dhw_setpoint(self, temp: float) -> None:
        """Set the domestic hot water setpoint temperature.

        Args:
            temp: Target temperature in °C. Must be in the range [0, 85].
        """
        await self._ensure_connected()
        if not (0 <= temp <= 85):
            raise ValueError(f"DHW setpoint {temp} out of range [0, 85]")
        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_FLOAT,
                    "DatapointConfigId": self._dp["dhw_setpoint"],
                    "DeviceId": self._device_for("dhw_setpoint"),
                    "Value": float(temp),
                }
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: DHW setpoint set to %s°C", temp)

    async def set_dhw_oneshot_setpoint(self, temp: float) -> None:
        """Set the target temperature for the single DHW boost (one-shot).

        Does not start a cycle; use trigger_dhw_oneshot for that.

        Args:
            temp: Target temperature in °C. Must be in the range [0, 85].
        """
        await self._ensure_connected()
        if not (0 <= temp <= 85):
            raise ValueError(f"DHW one-shot setpoint {temp} out of range [0, 85]")
        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_FLOAT,
                    "DatapointConfigId": self._dp["dhw_oneshot_setpoint"],
                    "DeviceId": self._device_for("dhw_oneshot_setpoint"),
                    "Value": float(temp),
                }
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: DHW one-shot setpoint set to %s°C", temp)

    async def trigger_dhw_oneshot(self) -> None:
        """Trigger a single domestic hot water boost cycle."""
        await self._ensure_connected()
        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_BOOL,
                    "DatapointConfigId": self._dp["dhw_oneshot_trigger"],
                    "DeviceId": self._device_for("dhw_oneshot_trigger"),
                    "Value": True,
                }
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: DHW oneshot triggered")

    async def set_quiet_mode(self, enabled: bool) -> None:
        """Enable or disable compressor quiet/night mode.

        Args:
            enabled: ``True`` to enable quiet mode, ``False`` to disable.
        """
        await self._ensure_connected()
        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_BOOL,
                    "DatapointConfigId": self._dp["quiet_mode"],
                    "DeviceId": self._device_for("quiet_mode"),
                    "Value": bool(enabled),
                }
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: quiet mode set to %s", enabled)

    async def set_heating_curve_shift(
        self,
        shift: int,
        circuits: list[str] | None = None,
    ) -> None:
        """Parallel-shift the heating curve for one or more circuits.

        Args:
            shift: Offset in Kelvin. Must be in the range [-5, 5].
            circuits: List of circuit names to update. Defaults to ``["MK1", "MK2"]``.
                      Valid values: ``"MK1"``, ``"MK2"``, ``"HK"``.
        """
        await self._ensure_connected()
        if not (-5 <= shift <= 5):
            raise ValueError(f"Heating curve shift {shift} out of range [-5, 5]")
        if circuits is None:
            circuits = ["MK1", "MK2"]

        unknown = set(circuits) - set(_CIRCUIT_TO_CURVE_DP)
        if unknown:
            raise ValueError(f"Unknown circuits: {unknown}. Valid: {set(_CIRCUIT_TO_CURVE_DP)}")

        payload = {
            "DatapointValues": [
                {
                    "$type": _TYPE_INT,
                    "DatapointConfigId": self._dp[_CIRCUIT_TO_CURVE_DP[c]],
                    "DeviceId": self._device_for(_CIRCUIT_TO_CURVE_DP[c]),
                    "Value": int(shift),
                }
                for c in circuits
            ]
        }
        data = await self._post("Datapoint/WriteValues", payload)
        if data.get("StatusCode", 1) != 0:
            raise KermiWriteError(
                f"WriteValues failed: {data.get('DisplayText')} ({(data.get('ExceptionData') or {}).get('ErrorCode')})"
            )
        _LOGGER.debug("Kermi: heating curve shift set to %s for circuits %s", shift, circuits)

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _ensure_connected(self) -> None:
        if self._connected:
            return
        # connect() resets the resolved GUIDs, so it must run once and never beside a session refresh.
        failures = self._connect_failures
        async with self._connect_lock:
            async with self._login_lock:
                pass  # a re-login in flight restores the connection by itself
            if self._connected:
                return
            if self._closed:
                raise KermiConnectionError("client is closed")
            if self._connect_error is not None and self._connect_failures != failures:
                raise type(self._connect_error)(str(self._connect_error))  # the attempt we waited for failed
            try:
                await self.connect()
            except KermiError as exc:
                self._connect_failures += 1
                self._connect_error = exc
                raise

    @staticmethod
    async def _json_object(resp: aiohttp.ClientResponse) -> dict:
        """Decoded reply body; ValueError (like malformed JSON) if it is not a JSON object."""
        body = await resp.json()
        if not isinstance(body, dict):
            raise ValueError(f"expected a JSON object, got {type(body).__name__}")
        return body

    async def _login(self) -> None:
        url = f"{self._base}/Security/Login/{self._dest}"
        try:
            async with self._session.post(url, json={"Password": self._password}) as resp:
                resp.raise_for_status()
                body = await self._json_object(resp)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:  # ClientTimeout(total): bare TimeoutError
            raise KermiConnectionError(f"Login request failed: {exc}") from exc

        if not body.get("isValid"):
            raise KermiAuthError("Kermi login rejected — check password")

    async def _get(self, endpoint: str) -> Any:
        url = f"{self._base}/{endpoint}/{self._dest}"
        epoch = self._login_epoch
        try:
            async with self._session.get(url) as resp:
                if resp.status == 401:
                    await self._relogin(epoch)
                    # Retry once after re-auth.
                    async with self._session.get(url) as retry:
                        retry.raise_for_status()
                        body = await self._json_object(retry)
                else:
                    resp.raise_for_status()
                    body = await self._json_object(resp)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise KermiConnectionError(f"GET {endpoint} failed: {exc}") from exc
        return body.get("ResponseData", body)

    async def _post(self, endpoint: str, payload: dict) -> dict:
        url = f"{self._base}/{endpoint}/{self._dest}"
        epoch = self._login_epoch
        try:
            async with self._session.post(url, json=payload) as resp:
                if resp.status == 401:
                    await self._relogin(epoch)
                    # Retry once after re-auth.
                    async with self._session.post(url, json=payload) as retry:
                        retry.raise_for_status()
                        return await self._json_object(retry)
                resp.raise_for_status()
                return await self._json_object(resp)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise KermiConnectionError(f"POST {endpoint} failed: {exc}") from exc

    async def _relogin(self, seen_epoch: int) -> None:
        """Re-authenticate once, however many requests hit a 401 concurrently."""
        async with self._login_lock:
            if self._login_epoch != seen_epoch:
                return  # another request already re-authenticated while we waited for the lock
            self._connected = False
            await self._login()
            self._connected = not self._connect_unfinished  # connect() sets the flag itself once the GUIDs are resolved
            self._login_epoch += 1

    def _parse_sensors(self, response: dict) -> KermiSensors:
        """Build a :class:`KermiSensors` from a ReadValues response dict."""
        items: list[dict] = response.get("ResponseData") or []
        by_config_id = {cid: item.get("Value") for item in items if (cid := item.get("DatapointConfigId")) is not None}

        def _get(name: str) -> Any:
            guid = self._dp.get(name)
            value = by_config_id.get(guid) if guid else None
            return None if isinstance(value, float) and not math.isfinite(value) else value  # NaN is no reading

        def _convert(name: str, typ: Callable[[Any], Any]) -> Any:
            v = _get(name)
            try:
                return typ(v) if v is not None else None
            except (TypeError, ValueError, OverflowError):  # one bad value must not cost the whole poll
                _LOGGER.debug("Kermi: unparseable value for %s: %r", name, v)
                return None

        def _float(name: str) -> float | None:
            v = _convert(name, float)
            return v if v is not None and math.isfinite(v) else None  # also the text "NaN"

        def _int(name: str) -> int | None:
            return _convert(name, int)

        def _bool(name: str) -> bool | None:
            v = _get(name)
            return bool(v) if v is not None else None

        def _mode(name: str) -> EnergyMode | None:
            v = _int(name)
            try:
                return EnergyMode(v) if v is not None else None
            except ValueError:
                return None

        def _wez_mode(name: str) -> WezMode | None:
            v = _int(name)
            try:
                return WezMode(v) if v is not None else None
            except ValueError:
                return None

        return KermiSensors(
            outside_temp=_float("outside_temp"),
            outside_temp_avg=_float("outside_temp_avg"),
            flow_temp_mk1=_float("flow_temp_mk1"),
            flow_temp_mk2=_float("flow_temp_mk2"),
            hot_water_temp=_float("hot_water_temp"),
            buffer_temp=_float("buffer_temp"),
            heating_setpoint=_float("heating_setpoint"),
            setpoint_mk1=_float("setpoint_mk1"),
            compressor_power_kw=_float("compressor_power_kw"),
            heating_output_kw=_float("heating_output_kw"),
            cop=_float("cop"),
            cop_heating_avg=_float("cop_heating_avg"),
            scop=_float("scop"),
            lifetime_electricity_kwh=_float("lifetime_electricity_kwh"),
            lifetime_heat_kwh=_float("lifetime_heat_kwh"),
            electricity_heating_kwh=_float("electricity_heating_kwh"),
            electricity_dhw_kwh=_float("electricity_dhw_kwh"),
            hp_state=_int("hp_state"),
            smart_grid_status=_int("smart_grid_status"),
            evu_status=_bool("evu_status"),
            energy_mode_mk1=_mode("energy_mode_mk1"),
            energy_mode_mk2=_mode("energy_mode_mk2"),
            energy_mode_hk=_mode("energy_mode_hk"),
            wez1_status=_int("wez1_status"),
            wez1_operating_hours=_float("wez1_operating_hours"),
            wez1_betriebsart=_wez_mode("wez1_betriebsart"),
            wez2_status=_int("wez2_status"),
            wez2_operating_hours=_float("wez2_operating_hours"),
            wez2_betriebsart=_wez_mode("wez2_betriebsart"),
            wp_return_temp=_float("wp_return_temp"),
            wp_flow_temp_lc=_float("wp_flow_temp_lc"),
            cop_heating_live=_float("cop_heating_live"),
            cop_dhw_live=_float("cop_dhw_live"),
            global_alarm=_bool("global_alarm"),
            alarm_number=_int("alarm_number"),
            fan_power=_float("fan_power"),
            dhw_oneshot_setpoint=_float("dhw_oneshot_setpoint"),
            is_defrosting=_bool("is_defrosting"),
            compressor_hours=_float("compressor_hours"),
            modulation_pct=_float("modulation_pct"),
            temp_spread=_float("temp_spread"),
            pv_available_power=_float("pv_available_power"),
            heater_power=_float("heater_power"),
        )
