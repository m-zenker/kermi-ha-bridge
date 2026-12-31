"""Tests for KermiClient — all HTTP calls are mocked; no live device needed."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from kermi_bridge.kermi_client import (
    _CONTROL_DATAPOINTS,
    _DP,
    _DP_TO_WKN,
    _MAX_BISECT_REQUESTS,
    _READ_DATAPOINTS,
    _SESSION_OK_WINDOW_S,
    _TYPE_BOOL,
    _TYPE_FLOAT,
    _TYPE_INT,
    _UNCONFIRMED_BACKOFF_S,
    EnergyMode,
    KermiAuthError,
    KermiClient,
    KermiConnectionError,
    KermiReadError,
    KermiSensors,
    KermiWriteError,
    WezMode,
)

# ── Fixtures & helpers ────────────────────────────────────────────────────────

LOGIN_OK = {"isValid": True, "changePassword": False, "redirectUrl": None}
LOGIN_FAIL = {"isValid": False, "changePassword": False, "redirectUrl": None}

DEVICES_RESPONSE = {
    "ResponseData": [
        {
            "DeviceId": "67b4e4ca-df6e-4fb4-8107-f5a35df73981",
            "DeviceType": 2,
            "Name": "x-change dynamic",
        },
        {
            "DeviceId": "00000000-0000-0000-0000-000000000000",
            "DeviceType": 0,
            "Name": "x-center Interfacemodul",
        },
    ],
    "StatusCode": 0,
}

DEVICE_ID = "67b4e4ca-df6e-4fb4-8107-f5a35df73981"

DEVICES_RUBIN = {
    "ResponseData": [
        {
            "DeviceId": "aaaa0001-0000-0000-0000-000000000000",
            "DeviceType": 97,
            "Name": "x-change dynamic pro",
        },
        {
            "DeviceId": "bbbb0001-0000-0000-0000-000000000000",
            "DeviceType": 95,
            "Name": "Heizen",
        },
    ],
    "StatusCode": 0,
}
DEVICE_ID_RUBIN = "aaaa0001-0000-0000-0000-000000000000"
DEVICE_ID_BUFFER = "bbbb0001-0000-0000-0000-000000000000"
DEVICE_ID_BUFFER_DHW = "cccc0001-0000-0000-0000-000000000000"

# Rubin firmware with split DT95 devices (separate Heating and DHW buffer systems).
DEVICES_RUBIN_SPLIT = {
    "ResponseData": [
        {
            "DeviceId": DEVICE_ID_RUBIN,
            "DeviceType": 97,
            "Name": "x-change dynamic pro",
        },
        {
            "DeviceId": DEVICE_ID_BUFFER,
            "DeviceType": 95,
            "Name": "Heizen",
            "CustomProperties": {"WizardAnswer": '{"BufferSystemType":2,"PowermoduleFunctionType":1}'},
        },
        {
            "DeviceId": DEVICE_ID_BUFFER_DHW,
            "DeviceType": 95,
            "Name": "Trinkwassererwärmung",
            "CustomProperties": {"WizardAnswer": '{"BufferSystemType":2,"PowermoduleFunctionType":2}'},
        },
    ],
    "StatusCode": 0,
}

# Minimal GetConfigsByDeviceType responses — include only the entries needed for tests.
CONFIGS_CLASSIC_DT2 = {
    "ResponseData": [
        {"WellKnownName": "HP_HeatpumpState", "DatapointConfigId": "41258683-9b38-4065-80d2-34c9a7e6ec2c"},
        {"WellKnownName": "HP_TotalCOP", "DatapointConfigId": "34760a09-8f79-424f-a1b0-5f1a9339d864"},
    ],
    "StatusCode": 0,
}
CONFIGS_RUBIN_DT97 = {
    "ResponseData": [
        {"WellKnownName": "Rubin_CombinedHeatpumpState", "DatapointConfigId": "f3966fa2-a25e-4cfe-a360-4749a0c5c1e0"},
        {"WellKnownName": "Rubin_CurrentCOP", "DatapointConfigId": "76b2a146-4cd6-477c-bf22-e420eeb51253"},
        {"WellKnownName": "Rubin_IsDefrostingState", "DatapointConfigId": "beff28be-32db-410d-b7ab-4304481e4b4a"},
    ],
    "StatusCode": 0,
}
CONFIGS_RUBIN_DT95 = {
    "ResponseData": [
        {
            "WellKnownName": "BufferSystem_TweTemperatureActual",
            "DatapointConfigId": "06e61673-abc2-4671-9e5a-960809d1f326",
        },
        {
            "WellKnownName": "BufferSystem_HeatingTemperatureActual",
            "DatapointConfigId": "63b1281e-d5b2-406d-b6cd-6564e7168d18",
        },
        {"WellKnownName": "BufferSystem_TweSetpoint", "DatapointConfigId": "8f7dd1c6-8e9c-4699-8d6e-3f561d947df4"},
    ],
    "StatusCode": 0,
}
# x-change dynamic pro (issue #5 reporter): DT97 + two DT95 power modules, the DHW module listed FIRST, so
# "first DT95" is the wrong module for heating-side datapoints. DeviceIds are made up.
DEVICE_ID_PRO = "dddd0001-0000-0000-0000-000000000000"
DEVICE_ID_PRO_DHW = "eeee0001-0000-0000-0000-000000000000"
DEVICE_ID_PRO_HEATING = "ffff0001-0000-0000-0000-000000000000"
DEVICES_RUBIN_PRO = {
    "ResponseData": [
        {"DeviceId": "00000000-0000-0000-0000-000000000000", "DeviceType": 0, "Name": "x-center"},
        {"DeviceId": DEVICE_ID_PRO, "DeviceType": 97, "Name": "x-change dynamic pro"},
        {
            "DeviceId": DEVICE_ID_PRO_DHW,
            "DeviceType": 95,
            "Name": "Trinkwassererwärmung",
            "CustomProperties": {"WizardAnswer": '{"BufferSystemType":2,"PowermoduleFunctionType":2}'},
        },
        {
            "DeviceId": DEVICE_ID_PRO_HEATING,
            "DeviceType": 95,
            "Name": "Heizen",
            "CustomProperties": {"WizardAnswer": '{"BufferSystemType":2,"PowermoduleFunctionType":1}'},
        },
    ],
    "StatusCode": 0,
}


def _cfg(rows: list[tuple[str | None, str]]) -> dict:
    return {"StatusCode": 0, "ResponseData": [{"WellKnownName": w, "DatapointConfigId": g} for w, g in rows]}


# Rows copied verbatim (WKN, GUID) from the reporter's GetConfigsByDeviceType dump.
CONFIGS_RUBIN_PRO_DT95 = _cfg(
    [
        ("BufferSystem_TweTemperatureActual", "06e61673-abc2-4671-9e5a-960809d1f326"),
        ("BufferSystem_TweSetpoint", "8f7dd1c6-8e9c-4699-8d6e-3f561d947df4"),
        ("BufferSystem_OneTimeTwe", "dc9d3f5e-c85d-4795-9825-ba83db747b30"),
        ("BufferSystem_OneTimeTweSetpoint", "3bce582f-eba8-4cf5-8e1a-5674d95173bc"),
        ("BufferSystem_HeatingTemperatureActual", "63b1281e-d5b2-406d-b6cd-6564e7168d18"),
        ("BufferSystem_HeatingSetpoint", "6cce4a0e-df21-4113-8959-206a0f3be480"),
        ("HeatingCircuit_TemperatureActualValue", "9794d5c9-413c-45ec-a04c-f465d5ff63a0"),
        ("HeatingCircuit_TemperatureSetpoint", "3cffd21e-a1af-4d46-ac24-1c10f97c1b94"),
        ("HeatingCircuit_EnergyMode", "29106ba2-3c72-40fd-8b04-e42f1615f9a7"),
        ("HeatingCircuit_TemperatureAdjust", "6dafe512-c2ee-4c10-a85b-8da2fee077ca"),
        ("BufferSystem_BivalenceStateDetailTwe", "664d6732-6c83-4717-acc4-af1e1aa7964b"),
        ("BufferSystem_BivalenceControlTwe", "9acd1de3-2890-43cb-bec0-6a8a1dd077d8"),
        ("BufferSystem_BivalenceStateDetailHeating", "ec8f599b-0141-49f2-83b6-31e4583c690c"),
        ("BufferSystem_BivalenceControlHeating", "c2a2d496-1319-4a03-9c17-e53d0876c604"),
        ("BufferSystem_HeaterRequestedElectricalPower", "e897d682-5459-4bc4-8fd3-8c6488b8546b"),
        ("LuftTemperatur", "777c1a8e-ec1c-4a15-9bcc-4ec5b8e0e4f4"),
        ("Aussentemperatur_gemittelt", "7b712484-4c0e-4b8d-9425-25f9f7072777"),
        ("HP_Aussentemperatur_Saison", "e0ed80e9-ec5a-4c5e-941e-f4430448cb27"),
        (None, "c1a53ede-f451-4cf5-941b-8111bd47034f"),  # Ext. WEZ Laufzeit (no WKN)
    ]
)
CONFIGS_RUBIN_PRO_DT97 = _cfg(
    [
        ("Rubin_PvIsActive", "6bf1c28a-5f12-460d-9377-a0e7ac039cfd"),
        ("Rubin_CombinedHeatpumpState", "f3966fa2-a25e-4cfe-a360-4749a0c5c1e0"),
        ("Rubin_IsDefrostingState", "bfdf2dd1-66ac-4911-b8a6-5879bf97f35a"),
        ("Rubin_CurrentOutputCapacity", "51a1db3b-59cc-4ff8-85b9-2cb596c89f82"),
        ("Rubin_CurrentPowerInverter", "45111410-984c-4dcf-beab-acc8a81b376e"),
        ("Rubin_CurrentCOP", "76b2a146-4cd6-477c-bf22-e420eeb51253"),
        ("Rubin_CurrentCOPTwe", "7a367794-f294-4084-a2a0-41fe7463b382"),
        ("Rubin_CurrentOutputCapacityHeating", "122849bf-342c-495c-a430-b422ff7ecf1b"),
        ("Rubin_CurrentCOPHeating", "ccdbed24-11a1-4a35-a150-3a2a580d69ee"),
        ("LuftTemperatur", "777c1a8e-ec1c-4a15-9bcc-4ec5b8e0e4f4"),
        ("Rubin_Link_B16_Vorlauftemperatur_WP", "40e9f73c-7ebf-460c-9c95-e6ead91bbfb3"),
        ("Rubin_Link_B17_Ruecklauftemperatur_WP", "9e627a13-e241-44ae-9c49-2e801c3d87a7"),
        (None, "ea96c7b8-0040-44f0-a332-a9815e7d4061"),  # Aktuelle Temperaturspreizung Pufferladekreis (no WKN)
        (None, "87d40d2b-e363-42bf-b25c-7deeeb2082c2"),  # Globaler Alarm (no WKN)
        ("Rubin_OperationHoursCompressor", "7d291fb2-8756-4d80-b3d6-d71c9575ae88"),
    ]
)

CONFIGS_EMPTY = {"ResponseData": [], "StatusCode": 0}
# A classic catalogue listing every hardcoded GUID: nothing is "unconfirmed", so reads stay a single request.
CONFIGS_CLASSIC_FULL = {
    "ResponseData": [{"DatapointConfigId": g, "WellKnownName": None} for g in _DP.values()],
    "StatusCode": 0,
}


def _make_read_response(values: dict[str, Any]) -> dict:
    """Build a ReadValues ResponseData payload from {dp_name: value} dict."""
    return {
        "ResponseData": [{"DatapointConfigId": _DP[name], "Value": value} for name, value in values.items()],
        "StatusCode": 0,
    }


def _make_write_response(status: int = 0, display: str = "") -> dict:
    return {"StatusCode": status, "ExceptionData": None, "DisplayText": display, "DetailedText": ""}


def _mock_response(body: dict, status: int = 200) -> MagicMock:
    """Return an async context-manager mock that yields a response-like object."""
    resp = MagicMock()
    resp.status = status
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(return_value=body)

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


class _FakeSession:
    """Minimal aiohttp.ClientSession mock with separate GET/POST response queues."""

    def __init__(
        self,
        get: list[MagicMock] | None = None,
        post: list[MagicMock] | None = None,
    ) -> None:
        self._get_responses = iter(get or [])
        self._post_responses = iter(post or [])
        self.closed = False

    def get(self, *_a, **_kw) -> MagicMock:
        return next(self._get_responses)

    def post(self, *_a, **_kw) -> MagicMock:
        return next(self._post_responses)

    async def close(self) -> None:
        self.closed = True


def _client_with_session(session: _FakeSession, device_id: str | None = None) -> KermiClient:
    client = KermiClient("192.168.1.121", "testpass", device_id=device_id)
    client._session = session
    if device_id:
        client._device_id = device_id
    return client


# ── Login / connect ───────────────────────────────────────────────────────────


class TestConnect:
    @pytest.mark.asyncio
    async def test_connect_creates_session_with_unsafe_cookie_jar(self):
        """Session must use CookieJar(unsafe=True) so IP-address cookies are stored."""
        created_sessions = []

        original_init = aiohttp.ClientSession.__init__

        def _capture_init(self_session, *args, **kwargs):
            created_sessions.append(kwargs.get("cookie_jar"))
            original_init(self_session, *args, **kwargs)

        session = _FakeSession(
            post=[_mock_response(LOGIN_OK)],
            get=[_mock_response(DEVICES_RESPONSE)],
        )

        with patch("aiohttp.ClientSession") as mock_cls:
            instance = MagicMock()
            instance.closed = False
            instance.post = MagicMock(side_effect=session.post)
            instance.get = MagicMock(side_effect=session.get)
            mock_cls.return_value = instance

            client = KermiClient("192.168.1.121", "testpass")
            await client.connect()

        _, kwargs = mock_cls.call_args
        jar = kwargs.get("cookie_jar")
        assert jar is not None, "cookie_jar must be passed to ClientSession"
        assert isinstance(jar, aiohttp.CookieJar)
        assert jar._unsafe is True, "CookieJar must be unsafe=True for IP-address auth cookies"

    @pytest.mark.asyncio
    async def test_connect_login_and_discover_device(self):
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(CONFIGS_CLASSIC_DT2)],  # Login, GetConfigsByDeviceType
            get=[_mock_response(DEVICES_RESPONSE)],  # GET Device/GetAllDevices
        )
        client = _client_with_session(session)
        await client.connect()

        assert client._connected is True
        assert client._device_id == DEVICE_ID

    @pytest.mark.asyncio
    async def test_connect_uses_provided_device_id(self):
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(CONFIGS_CLASSIC_DT2)],
            get=[_mock_response(DEVICES_RESPONSE)],
        )
        client = _client_with_session(session, device_id=DEVICE_ID)
        await client.connect()

        assert client._device_id == DEVICE_ID

    @pytest.mark.asyncio
    async def test_connect_raises_on_bad_password(self):
        session = _FakeSession(post=[_mock_response(LOGIN_FAIL)])
        client = _client_with_session(session)

        with pytest.raises(KermiAuthError):
            await client.connect()

    @pytest.mark.asyncio
    async def test_connect_raises_on_network_error(self):
        import aiohttp

        resp_cm = MagicMock()
        resp_cm.__aenter__ = AsyncMock(side_effect=aiohttp.ClientConnectionError("refused"))
        resp_cm.__aexit__ = AsyncMock(return_value=False)

        session = _FakeSession(post=[resp_cm])
        client = _client_with_session(session)

        with pytest.raises(KermiConnectionError):
            await client.connect()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["post", "get"])
    async def test_total_timeout_is_a_connection_error(self, method):
        """aiohttp ClientTimeout(total=...) raises a plain TimeoutError, not ClientError."""
        resp_cm = MagicMock()
        resp_cm.__aenter__ = AsyncMock(side_effect=TimeoutError())
        resp_cm.__aexit__ = AsyncMock(return_value=False)
        client = _client_with_session(_FakeSession(post=[resp_cm], get=[resp_cm]))

        with pytest.raises(KermiConnectionError):
            if method == "post":
                await client._post("Endpoint", {})
            else:
                await client._get("Endpoint")

    @pytest.mark.asyncio
    async def test_login_timeout_is_a_connection_error(self):
        resp_cm = MagicMock()
        resp_cm.__aenter__ = AsyncMock(side_effect=TimeoutError())
        resp_cm.__aexit__ = AsyncMock(return_value=False)
        client = _client_with_session(_FakeSession(post=[resp_cm]))

        with pytest.raises(KermiConnectionError):
            await client.connect()


# ── read_sensors ─────────────────────────────────────────────────────────────


class TestReadSensors:
    @pytest.mark.asyncio
    async def test_returns_correct_sensor_values(self):
        read_body = _make_read_response(
            {
                "outside_temp": 8.1,
                "outside_temp_avg": 8.1,
                "flow_temp_mk1": 37.5,
                "flow_temp_mk2": 36.0,
                "hot_water_temp": 50.3,
                "buffer_temp": 39.6,
                "heating_setpoint": 35.0,
                "setpoint_mk1": 35.0,
                "compressor_power_kw": 0.0,
                "heating_output_kw": 0.0,
                "cop": 4.32,
                "cop_heating_avg": 4.36,
                "scop": 4.31,
                "lifetime_electricity_kwh": 10160.0,
                "lifetime_heat_kwh": 43854.0,
                "electricity_heating_kwh": 8886.0,
                "electricity_dhw_kwh": 1282.0,
                "hp_state": 1,
                "smart_grid_status": 2,
                "evu_status": False,
                "energy_mode_mk1": 1,
                "energy_mode_mk2": 1,
                "energy_mode_hk": 1,
                "global_alarm": False,
                "alarm_number": 0,
                "fan_power": 0.0,
            }
        )
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert isinstance(sensors, KermiSensors)
        assert sensors.outside_temp == pytest.approx(8.1)
        assert sensors.flow_temp_mk1 == pytest.approx(37.5)
        assert sensors.hot_water_temp == pytest.approx(50.3)
        assert sensors.compressor_power_kw == pytest.approx(0.0)
        assert sensors.cop == pytest.approx(4.32)
        assert sensors.hp_state == 1
        assert sensors.smart_grid_status == 2
        assert sensors.evu_status is False
        assert sensors.energy_mode_mk1 == EnergyMode.ECO
        assert sensors.electricity_heating_kwh == pytest.approx(8886.0)
        assert sensors.electricity_dhw_kwh == pytest.approx(1282.0)
        assert sensors.timestamp is not None
        assert sensors.is_defrosting is None
        assert sensors.compressor_hours is None
        assert sensors.modulation_pct is None
        assert sensors.temp_spread is None
        assert sensors.pv_available_power is None
        assert sensors.heater_power is None
        assert sensors.global_alarm is False
        assert sensors.alarm_number == 0
        assert sensors.fan_power == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_handles_missing_datapoints_gracefully(self):
        """Partial response (some GUIDs absent) should not raise."""
        read_body = _make_read_response({"outside_temp": 5.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.outside_temp == pytest.approx(5.0)
        assert sensors.flow_temp_mk1 is None
        assert sensors.cop is None

    @pytest.mark.asyncio
    async def test_auto_connects_if_not_connected(self):
        """read_sensors should call connect() when _connected is False."""
        read_body = _make_read_response({"outside_temp": 7.0})
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(CONFIGS_CLASSIC_FULL), _mock_response(read_body)],
            get=[_mock_response(DEVICES_RESPONSE)],
        )
        client = _client_with_session(session)

        sensors = await client.read_sensors()
        assert sensors.outside_temp == pytest.approx(7.0)


# ── set_energy_mode ───────────────────────────────────────────────────────────


class TestSetEnergyMode:
    @pytest.mark.asyncio
    async def test_writes_correct_payload_for_two_circuits(self):
        write_body = _make_write_response(0)
        posted_payloads = []

        async def _capture_post(url, json=None, **_kw):
            posted_payloads.append(json)
            return _mock_response(write_body).__aenter__.return_value

        session = MagicMock()
        session.closed = False

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session.post = MagicMock(return_value=cm)

        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        await client.set_energy_mode(EnergyMode.COMFORT, circuits=["MK1", "MK2"])

        call_args = session.post.call_args
        payload = call_args.kwargs.get("json") or call_args.args[1]
        dp_values = payload["DatapointValues"]

        assert len(dp_values) == 2
        assert dp_values[0]["Value"] == int(EnergyMode.COMFORT)
        assert dp_values[0]["$type"] == _TYPE_INT
        assert dp_values[0]["DatapointConfigId"] == _DP["energy_mode_mk1"]
        assert dp_values[1]["DatapointConfigId"] == _DP["energy_mode_mk2"]

    @pytest.mark.asyncio
    async def test_raises_on_server_error(self):
        write_body = {
            "StatusCode": 1,
            "DisplayText": "Schreiben nicht erlaubt.",
            "ExceptionData": {"ErrorCode": "EX_LO_DATAPOINT_009"},
        }
        session = _FakeSession(post=[_mock_response(write_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        with pytest.raises(KermiWriteError, match="WriteValues failed"):
            await client.set_energy_mode(EnergyMode.COMFORT)

    @pytest.mark.asyncio
    async def test_raises_on_unknown_circuit(self):
        client = KermiClient("192.168.1.121", "pass", device_id=DEVICE_ID)
        client._connected = True

        with pytest.raises(ValueError, match="Unknown circuits"):
            await client.set_energy_mode(EnergyMode.COMFORT, circuits=["MK9"])

    @pytest.mark.asyncio
    async def test_single_circuit_hk(self):
        write_body = _make_write_response(0)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)

        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        await client.set_energy_mode(EnergyMode.ECO, circuits=["HK"])

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert len(payload["DatapointValues"]) == 1
        assert payload["DatapointValues"][0]["DatapointConfigId"] == _DP["energy_mode_hk"]
        assert payload["DatapointValues"][0]["Value"] == int(EnergyMode.ECO)


# ── 401 re-auth ───────────────────────────────────────────────────────────────


class TestReAuth:
    @pytest.mark.asyncio
    async def test_reconnects_on_401_and_retries(self):
        """POST returning 401 should trigger re-login then retry the same request."""
        read_body = _make_read_response({"outside_temp": 12.0})

        resp_401 = MagicMock()
        resp_401.status = 401
        resp_401.raise_for_status = MagicMock()
        resp_401.json = AsyncMock(return_value={})

        cm_401 = MagicMock()
        cm_401.__aenter__ = AsyncMock(return_value=resp_401)
        cm_401.__aexit__ = AsyncMock(return_value=False)

        # After 401: re-login succeeds, then retry succeeds.
        cm_login = _mock_response(LOGIN_OK)
        cm_retry = _mock_response(read_body)

        call_count = 0

        def _post_side_effect(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return cm_401  # First call: 401
            elif call_count == 2:
                return cm_login  # Re-login
            else:
                return cm_retry  # Retry of original request

        session = MagicMock()
        session.closed = False
        session.post = MagicMock(side_effect=_post_side_effect)

        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()
        assert sensors.outside_temp == pytest.approx(12.0)

    @pytest.mark.asyncio
    async def test_connected_flag_true_after_401_reauth(self):
        """After inline 401 re-auth, _connected must be True (not False)."""
        read_body = _make_read_response({"outside_temp": 12.0})

        resp_401 = MagicMock()
        resp_401.status = 401
        resp_401.raise_for_status = MagicMock()
        resp_401.json = AsyncMock(return_value={})

        cm_401 = MagicMock()
        cm_401.__aenter__ = AsyncMock(return_value=resp_401)
        cm_401.__aexit__ = AsyncMock(return_value=False)

        cm_login = _mock_response(LOGIN_OK)
        cm_retry = _mock_response(read_body)

        call_count = 0

        def _post_side_effect(url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return cm_401
            elif call_count == 2:
                return cm_login
            else:
                return cm_retry

        session = MagicMock()
        session.closed = False
        session.post = MagicMock(side_effect=_post_side_effect)

        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        await client.read_sensors()

        assert client._connected is True


# ── EnergyMode enum ───────────────────────────────────────────────────────────


class TestEnergyModeEnum:
    def test_values(self):
        assert EnergyMode.OFF == 0
        assert EnergyMode.ECO == 1
        assert EnergyMode.NORMAL == 2
        assert EnergyMode.COMFORT == 3
        assert EnergyMode.CUSTOM == 4

    def test_roundtrip_from_int(self):
        assert EnergyMode(3) == EnergyMode.COMFORT

    def test_invalid_value_raises(self):
        with pytest.raises(ValueError):
            EnergyMode(99)


# ── set_dhw_setpoint ──────────────────────────────────────────────────────────


class TestSetDhwSetpoint:
    def _make_client(self, write_body: dict) -> tuple[KermiClient, MagicMock]:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        return client, session

    @pytest.mark.asyncio
    async def test_set_dhw_setpoint_success(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_dhw_setpoint(55.0)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 1
        assert dp_values[0]["$type"] == _TYPE_FLOAT
        assert dp_values[0]["DatapointConfigId"] == _DP["dhw_setpoint"]
        assert dp_values[0]["Value"] == pytest.approx(55.0)

    @pytest.mark.asyncio
    async def test_set_dhw_setpoint_raises_on_write_failure(self):
        client, _ = self._make_client(_make_write_response(1, "Schreiben nicht erlaubt."))
        with pytest.raises(KermiWriteError, match="WriteValues failed"):
            await client.set_dhw_setpoint(55.0)

    @pytest.mark.asyncio
    async def test_set_dhw_setpoint_raises_on_out_of_range(self):
        client = KermiClient("192.168.1.121", "pass", device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(ValueError, match="out of range"):
            await client.set_dhw_setpoint(90.0)

    @pytest.mark.asyncio
    async def test_set_dhw_setpoint_boundary_zero(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_dhw_setpoint(0.0)
        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert payload["DatapointValues"][0]["Value"] == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_set_dhw_setpoint_boundary_85(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_dhw_setpoint(85.0)
        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert payload["DatapointValues"][0]["Value"] == pytest.approx(85.0)


class TestSetDhwOneshotSetpoint:
    _make_client = TestSetDhwSetpoint._make_client

    @pytest.mark.asyncio
    async def test_success_sends_float_payload(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_dhw_oneshot_setpoint(52.0)
        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp = payload["DatapointValues"][0]
        assert dp["$type"] == _TYPE_FLOAT
        assert dp["DatapointConfigId"] == _DP["dhw_oneshot_setpoint"]
        assert dp["DeviceId"] == DEVICE_ID
        assert dp["Value"] == pytest.approx(52.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [-0.1, 85.1])
    async def test_out_of_range_raises_without_http(self, bad):
        client, session = self._make_client(_make_write_response(0))
        with pytest.raises(ValueError, match="out of range"):
            await client.set_dhw_oneshot_setpoint(bad)
        session.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ok", [0.0, 85.0])
    async def test_boundaries_accepted(self, ok):
        client, session = self._make_client(_make_write_response(0))
        await client.set_dhw_oneshot_setpoint(ok)
        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert payload["DatapointValues"][0]["Value"] == pytest.approx(ok)

    @pytest.mark.asyncio
    async def test_failed_write_raises(self):
        client, _ = self._make_client(_make_write_response(1, "Schreiben nicht erlaubt."))
        with pytest.raises(KermiWriteError, match="WriteValues failed"):
            await client.set_dhw_oneshot_setpoint(52.0)

    def test_wkn_list_registered(self):
        assert "BufferSystem_OneTimeTweSetpoint" in _DP_TO_WKN["dhw_oneshot_setpoint"]
        assert "HP_TWESollEinmal" in _DP_TO_WKN["dhw_oneshot_setpoint"]

    @pytest.mark.asyncio
    async def test_oneshot_setpoint_wkn_overrides_fallback_guid(self):
        guid = "3bce582f-eba8-4cf5-8e1a-5674d95173bc"
        configs_dt95 = {
            "ResponseData": CONFIGS_RUBIN_DT95["ResponseData"]
            + [{"WellKnownName": "BufferSystem_OneTimeTweSetpoint", "DatapointConfigId": guid}],
            "StatusCode": 0,
        }
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(configs_dt95), _mock_response(CONFIGS_RUBIN_DT97)],
            get=[_mock_response(DEVICES_RUBIN_SPLIT)],
        )
        client = _client_with_session(session)
        await client.connect()
        assert client._dp["dhw_oneshot_setpoint"] == guid
        assert client._device_for("dhw_oneshot_setpoint") == DEVICE_ID_BUFFER_DHW

    @pytest.mark.asyncio
    async def test_rubin_without_oneshot_wkn_reads_none(self):
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_DT95),
                _mock_response(CONFIGS_RUBIN_DT97),
                _mock_response(_make_read_response({"outside_temp": 5.0})),
                _mock_response(_make_read_response({})),  # second request: datapoints the catalogue does not confirm
            ],
            get=[_mock_response(DEVICES_RUBIN_SPLIT)],
        )
        client = _client_with_session(session)
        await client.connect()
        sensors = await client.read_sensors()
        assert sensors.dhw_oneshot_setpoint is None

    @pytest.mark.asyncio
    async def test_read_back_populated(self):
        read_body = _make_read_response({"dhw_oneshot_setpoint": 50.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        sensors = await client.read_sensors()
        assert sensors.dhw_oneshot_setpoint == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_read_back_none_when_absent(self):
        read_body = _make_read_response({"outside_temp": 5.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        sensors = await client.read_sensors()
        assert sensors.dhw_oneshot_setpoint is None


# ── trigger_dhw_oneshot ───────────────────────────────────────────────────────


class TestTriggerDhwOneshot:
    def _make_client(self, write_body: dict) -> tuple[KermiClient, MagicMock]:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        return client, session

    @pytest.mark.asyncio
    async def test_trigger_dhw_oneshot_success(self):
        client, session = self._make_client(_make_write_response(0))
        await client.trigger_dhw_oneshot()

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 1
        assert dp_values[0]["$type"] == _TYPE_BOOL
        assert dp_values[0]["DatapointConfigId"] == _DP["dhw_oneshot_trigger"]
        assert dp_values[0]["Value"] is True

    @pytest.mark.asyncio
    async def test_trigger_dhw_oneshot_raises_on_write_failure(self):
        client, _ = self._make_client(_make_write_response(1, "error"))
        with pytest.raises(KermiWriteError, match="WriteValues failed"):
            await client.trigger_dhw_oneshot()


# ── set_quiet_mode ────────────────────────────────────────────────────────────


class TestSetQuietMode:
    def _make_client(self, write_body: dict) -> tuple[KermiClient, MagicMock]:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        return client, session

    @pytest.mark.asyncio
    async def test_set_quiet_mode_true(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_quiet_mode(True)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 1
        assert dp_values[0]["$type"] == _TYPE_BOOL
        assert dp_values[0]["DatapointConfigId"] == _DP["quiet_mode"]
        assert dp_values[0]["Value"] is True

    @pytest.mark.asyncio
    async def test_set_quiet_mode_false(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_quiet_mode(False)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert payload["DatapointValues"][0]["Value"] is False

    @pytest.mark.asyncio
    async def test_set_quiet_mode_raises_on_write_failure(self):
        client, _ = self._make_client(_make_write_response(1, "error"))
        with pytest.raises(KermiWriteError):
            await client.set_quiet_mode(True)


# ── set_heating_curve_shift ───────────────────────────────────────────────────


class TestSetHeatingCurveShift:
    def _make_client(self, write_body: dict) -> tuple[KermiClient, MagicMock]:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        return client, session

    @pytest.mark.asyncio
    async def test_set_heating_curve_shift_success(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_heating_curve_shift(2)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 2  # MK1 + MK2 by default
        assert dp_values[0]["$type"] == _TYPE_INT
        assert dp_values[0]["DatapointConfigId"] == _DP["heating_curve_shift_mk1"]
        assert dp_values[0]["Value"] == 2
        assert dp_values[1]["DatapointConfigId"] == _DP["heating_curve_shift_mk2"]

    @pytest.mark.asyncio
    async def test_set_heating_curve_shift_single_circuit(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_heating_curve_shift(-3, circuits=["HK"])

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 1
        assert dp_values[0]["DatapointConfigId"] == _DP["heating_curve_shift_hk"]
        assert dp_values[0]["Value"] == -3

    @pytest.mark.asyncio
    async def test_set_heating_curve_shift_unknown_circuit(self):
        client = KermiClient("192.168.1.121", "pass", device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(ValueError, match="Unknown circuits"):
            await client.set_heating_curve_shift(1, circuits=["MK9"])

    @pytest.mark.asyncio
    async def test_set_heating_curve_shift_out_of_range(self):
        client = KermiClient("192.168.1.121", "pass", device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(ValueError, match="out of range"):
            await client.set_heating_curve_shift(10)

    @pytest.mark.asyncio
    async def test_set_heating_curve_shift_raises_on_write_failure(self):
        client, _ = self._make_client(_make_write_response(1, "error"))
        with pytest.raises(KermiWriteError):
            await client.set_heating_curve_shift(1)


# ── WezMode enum ──────────────────────────────────────────────────────────────


class TestWezModeEnum:
    def test_values(self):
        assert WezMode.AUTO == 0
        assert WezMode.HP_ONLY == 1
        assert WezMode.BOTH == 2
        assert WezMode.SECONDARY == 3

    def test_roundtrip_from_int(self):
        assert WezMode(2) == WezMode.BOTH

    def test_invalid_value_raises(self):
        with pytest.raises(ValueError):
            WezMode(99)


# ── WEZ field parsing ─────────────────────────────────────────────────────────


class TestReadSensorsWez:
    @pytest.mark.asyncio
    async def test_returns_wez_sensor_values(self):
        read_body = _make_read_response(
            {
                "outside_temp": 5.0,
                "wez1_status": 1,
                "wez1_operating_hours": 786.5,
                "wez1_betriebsart": 0,
                "wez2_status": 0,
                "wez2_operating_hours": 0.0,
                "wez2_betriebsart": 2,
            }
        )
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.wez1_status == 1
        assert sensors.wez1_operating_hours == pytest.approx(786.5)
        assert sensors.wez1_betriebsart == WezMode.AUTO
        assert sensors.wez2_status == 0
        assert sensors.wez2_operating_hours == pytest.approx(0.0)
        assert sensors.wez2_betriebsart == WezMode.BOTH

    @pytest.mark.asyncio
    async def test_wez_fields_none_when_absent(self):
        read_body = _make_read_response({"outside_temp": 5.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.wez1_status is None
        assert sensors.wez1_operating_hours is None
        assert sensors.wez1_betriebsart is None
        assert sensors.wez2_status is None
        assert sensors.wez2_betriebsart is None

    @pytest.mark.asyncio
    async def test_wez_betriebsart_unknown_value_yields_none(self):
        """An out-of-range Betriebsart int must not raise — returns None."""
        read_body = _make_read_response({"wez1_betriebsart": 99})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.wez1_betriebsart is None


# ── New monitoring sensors (WP return temp, flow LC, COP live) ────────────────


class TestReadSensorsNewFields:
    @pytest.mark.asyncio
    async def test_returns_new_sensor_values(self):
        """New sensors: wp_return_temp, wp_flow_temp_lc, cop_heating_live, cop_dhw_live."""
        read_body = _make_read_response(
            {
                "wp_return_temp": 38.5,
                "wp_flow_temp_lc": 42.1,
                "cop_heating_live": 3.8,
                "cop_dhw_live": 2.9,
            }
        )
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.wp_return_temp == pytest.approx(38.5)
        assert sensors.wp_flow_temp_lc == pytest.approx(42.1)
        assert sensors.cop_heating_live == pytest.approx(3.8)
        assert sensors.cop_dhw_live == pytest.approx(2.9)

    @pytest.mark.asyncio
    async def test_new_fields_none_when_absent(self):
        """New fields are None when not in response."""
        read_body = _make_read_response({"outside_temp": 5.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.wp_return_temp is None
        assert sensors.wp_flow_temp_lc is None
        assert sensors.cop_heating_live is None
        assert sensors.cop_dhw_live is None

    @pytest.mark.asyncio
    async def test_cop_zero_is_valid_not_none(self):
        """COP value of 0.0 is valid (not suppressed to None)."""
        read_body = _make_read_response(
            {
                "cop_heating_live": 0.0,
                "cop_dhw_live": 0.0,
            }
        )
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.cop_heating_live == 0.0
        assert sensors.cop_dhw_live == 0.0


# ── set_wez_mode ──────────────────────────────────────────────────────────────


class TestSetWezMode:
    def _make_client(self, write_body: dict) -> tuple[KermiClient, MagicMock]:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=_mock_response(write_body).__aenter__.return_value)
        cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=cm)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        return client, session

    @pytest.mark.asyncio
    async def test_set_wez1_mode_correct_payload(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_wez_mode(1, WezMode.BOTH)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        dp_values = payload["DatapointValues"]
        assert len(dp_values) == 1
        assert dp_values[0]["$type"] == _TYPE_INT
        assert dp_values[0]["DatapointConfigId"] == _DP["wez1_betriebsart"]
        assert dp_values[0]["Value"] == int(WezMode.BOTH)

    @pytest.mark.asyncio
    async def test_set_wez2_mode_correct_guid(self):
        client, session = self._make_client(_make_write_response(0))
        await client.set_wez_mode(2, WezMode.SECONDARY)

        payload = session.post.call_args.kwargs.get("json") or session.post.call_args.args[1]
        assert payload["DatapointValues"][0]["DatapointConfigId"] == _DP["wez2_betriebsart"]
        assert payload["DatapointValues"][0]["Value"] == int(WezMode.SECONDARY)

    @pytest.mark.asyncio
    async def test_invalid_wez_unit_raises_value_error(self):
        client = KermiClient("192.168.1.121", "pass", device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(ValueError, match="Unknown WEZ unit"):
            await client.set_wez_mode(3, WezMode.AUTO)

    @pytest.mark.asyncio
    async def test_raises_on_write_failure(self):
        client, _ = self._make_client(_make_write_response(1, "Schreiben nicht erlaubt."))
        with pytest.raises(KermiWriteError, match="WriteValues failed"):
            await client.set_wez_mode(1, WezMode.AUTO)


# ── WKN GUID resolution ───────────────────────────────────────────────────────


class TestResolveGuids:
    """Tests for WKN-based GUID resolution at connect time."""

    @pytest.mark.asyncio
    async def test_classic_firmware_guids_unchanged(self):
        """Classic firmware: WKN matches existing GUID → self._dp unchanged."""
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_CLASSIC_DT2),  # DeviceType=2
            ],
            get=[_mock_response(DEVICES_RESPONSE)],
        )
        client = _client_with_session(session)
        await client.connect()

        assert client._dp["hp_state"] == _DP["hp_state"]
        assert client._dp["cop"] == _DP["cop"]

    @pytest.mark.asyncio
    async def test_rubin_firmware_guids_overridden(self):
        """Rubin firmware: Rubin_* WKNs override hp_state and cop GUIDs."""
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_DT95),  # DeviceType=95 (sorted first)
                _mock_response(CONFIGS_RUBIN_DT97),  # DeviceType=97
            ],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)
        await client.connect()

        assert client._dp["hp_state"] == "f3966fa2-a25e-4cfe-a360-4749a0c5c1e0"
        assert client._dp["cop"] == "76b2a146-4cd6-477c-bf22-e420eeb51253"
        assert client._dp["hot_water_temp"] == "06e61673-abc2-4671-9e5a-960809d1f326"

    @pytest.mark.asyncio
    async def test_rubin_new_sensors_added_to_dp(self):
        """Rubin-only sensors absent from _DP are added to self._dp after resolution."""
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_DT95),
                _mock_response(CONFIGS_RUBIN_DT97),
            ],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)

        assert "is_defrosting" not in _DP  # confirm it's absent from the module-level table

        await client.connect()

        assert client._dp["is_defrosting"] == "beff28be-32db-410d-b7ab-4304481e4b4a"

    @pytest.mark.asyncio
    async def test_resolution_failure_falls_back_to_hardcoded_guids(self):
        """If GetConfigsByDeviceType raises, self._dp keeps the original _DP values."""
        # Only provide Login and GetAllDevices — no GetConfigsByDeviceType response.
        # StopIteration from exhausted _FakeSession becomes RuntimeError inside the coroutine
        # (PEP 479); caught by the outer except Exception in _resolve_guids.
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK)],
            get=[_mock_response(DEVICES_RESPONSE)],
        )
        client = _client_with_session(session)
        await client.connect()  # must not raise

        assert client._connected is True
        assert client._dp["hp_state"] == _DP["hp_state"]

    @pytest.mark.asyncio
    async def test_read_payload_skips_unresolved_rubin_keys(self):
        """On classic firmware, Rubin-only keys absent from self._dp are not in the ReadValues payload."""
        session = _FakeSession(post=[], get=[])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        # Manually set up a classic _dp (no is_defrosting key)
        client._dp = dict(_DP)
        client._device_id = DEVICE_ID

        # Capture what payload is sent
        sent_payloads = []
        original_post = client._post

        async def _capturing_post(endpoint, payload):
            if "ReadValues" in endpoint:
                sent_payloads.append(payload)
                return {"ResponseData": [], "StatusCode": 0}
            return await original_post(endpoint, payload)

        client._post = _capturing_post
        await client.read_sensors_raw()

        guids_sent = {v["DatapointConfigId"] for v in sent_payloads[0]["DatapointValues"]}
        assert "beff28be-32db-410d-b7ab-4304481e4b4a" not in guids_sent  # Rubin_IsDefrosting not sent

    @pytest.mark.asyncio
    async def test_device_routing_uses_correct_device_id(self):
        """Rubin firmware: BufferSystem datapoints use the DeviceType=95 DeviceId."""
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_DT95),
                _mock_response(CONFIGS_RUBIN_DT97),
            ],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)
        await client.connect()

        # hot_water_temp resolved from BufferSystem (DeviceType=95)
        assert client._device_for("hot_water_temp") == DEVICE_ID_BUFFER
        # hp_state resolved from Rubin (DeviceType=97)
        assert client._device_for("hp_state") == DEVICE_ID_RUBIN

    @pytest.mark.asyncio
    async def test_split_dt95_routes_twe_to_dhw_device(self):
        """Two DT95 devices: TWE datapoints route to the DHW device (PowermoduleFunctionType=2)."""
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_DT95),
                _mock_response(CONFIGS_RUBIN_DT97),
            ],
            get=[_mock_response(DEVICES_RUBIN_SPLIT)],
        )
        client = _client_with_session(session)
        await client.connect()

        # TWE datapoints routed to the dedicated DHW device
        assert client._device_for("hot_water_temp") == DEVICE_ID_BUFFER_DHW
        assert client._device_for("dhw_setpoint") == DEVICE_ID_BUFFER_DHW
        # Heating datapoints routed to the first DT95 (Heizen) via dtype_device fallback
        assert client._device_for("buffer_temp") == DEVICE_ID_BUFFER
        # HP datapoints routed to the DT97 device
        assert client._device_for("hp_state") == DEVICE_ID_RUBIN


# ── Rubin sensor parsing ──────────────────────────────────────────────────────


class _ReadFake:
    """Recording stand-in for KermiClient._post: rejects (StatusCode 5) any ReadValues containing a `bad` GUID."""

    def __init__(self, values: dict[str, Any] | None = None, bad: set[str] | None = None) -> None:
        self.values = values or {}
        self.bad = bad or set()
        self.sent: list[list[str]] = []  # GUIDs per request
        self.items: list[list[dict]] = []  # full DatapointValues per request
        self.raises: Exception | None = None

    async def __call__(self, endpoint: str, payload: dict) -> dict:
        guids = [v["DatapointConfigId"] for v in payload["DatapointValues"]]
        self.sent.append(guids)
        self.items.append(payload["DatapointValues"])
        if self.raises is not None and any(g in self.bad for g in guids):
            raise self.raises
        if any(g in self.bad for g in guids):
            return {
                "StatusCode": 5,
                "DisplayText": "Config nicht gefunden",
                "ExceptionData": {"ErrorCode": "EX_LO_DATAPOINT_005"},
                "ResponseData": None,
            }
        return {
            "StatusCode": 0,
            "ResponseData": [{"DatapointConfigId": g, "Value": self.values.get(g, 1.0)} for g in guids],
        }


class TestUnconfirmedSplit:
    """Datapoints the device catalogue does not confirm are read in a separate batch (issue #5)."""

    MISSING_KEY = "scop"  # non-empty WKN list; not in any Rubin fixture catalogue
    EMPTY_WKN_KEY = "evu_status"
    DUMMY_GUID = "00000000-aaaa-bbbb-cccc-000000000001"

    @staticmethod
    def _catalogue(guids: list[str]) -> dict:
        """A healthy catalogue with no WellKnownName, so nothing is WKN-resolved and keys keep hardcoded GUIDs."""
        return {"StatusCode": 0, "ResponseData": [{"DatapointConfigId": g, "WellKnownName": None} for g in guids]}

    @staticmethod
    def _all_guids_except(*keys: str) -> list[str]:
        skip = {_DP[k] for k in keys}
        return [g for g in _DP.values() if g not in skip]

    def _client(self, devices: dict, *catalogues: dict) -> KermiClient:
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), *[_mock_response(c) for c in catalogues]],
            get=[_mock_response(devices)],
        )
        return _client_with_session(session)

    def _rubin_client(self, *missing: str) -> KermiClient:
        # DeviceTypes are fetched sorted: 95 first (dummy entry keeps it healthy), then 97 (carries every GUID).
        return self._client(
            DEVICES_RUBIN,
            self._catalogue([self.DUMMY_GUID]),
            self._catalogue(self._all_guids_except(*missing)),
        )

    def _classic_client(self, *missing: str) -> KermiClient:
        return self._client(DEVICES_RESPONSE, self._catalogue(self._all_guids_except(*missing)))

    async def _connected(self, *missing: str, bad: set[str] | None = None, classic: bool = False):
        """Connected client with a recording fake and a controllable clock: returns (client, fake, clock)."""
        client = self._classic_client(*missing) if classic else self._rubin_client(*missing)
        await client.connect()
        fake = _ReadFake(bad=bad)
        clock = [1000.0]
        client._post = fake
        client._clock = lambda: clock[0]
        return client, fake, clock

    # ── classification ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    @pytest.mark.parametrize("classic", [False, True])
    async def test_missing_guid_is_unconfirmed_on_both_firmwares(self, classic):
        client = self._classic_client(self.MISSING_KEY) if classic else self._rubin_client(self.MISSING_KEY)
        await client.connect()

        assert client._unconfirmed == {self.MISSING_KEY}
        assert client._dp[self.MISSING_KEY] == _DP[self.MISSING_KEY]  # _dp untouched

    @pytest.mark.asyncio
    async def test_empty_wkn_key_is_unconfirmed_too(self):
        client = self._classic_client(self.EMPTY_WKN_KEY)
        await client.connect()

        assert _DP_TO_WKN[self.EMPTY_WKN_KEY] == []
        assert client._unconfirmed == {self.EMPTY_WKN_KEY}

    @pytest.mark.asyncio
    async def test_wkn_resolved_key_is_never_unconfirmed(self):
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(CONFIGS_RUBIN_DT95), _mock_response(CONFIGS_RUBIN_DT97)],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)
        await client.connect()

        assert client._dp["hp_state"] == "f3966fa2-a25e-4cfe-a360-4749a0c5c1e0"
        assert "hp_state" not in client._unconfirmed
        assert self.MISSING_KEY in client._unconfirmed

    @pytest.mark.asyncio
    async def test_uppercase_hardcoded_guid_matches_case_insensitively(self, monkeypatch):
        monkeypatch.setitem(_DP, "buffer_temp", _DP["buffer_temp"].upper())
        client = self._client(
            DEVICES_RUBIN,
            self._catalogue([self.DUMMY_GUID]),
            self._catalogue([g.lower() for g in _DP.values()]),
        )
        await client.connect()

        assert client._unconfirmed == set()

    @pytest.mark.asyncio
    async def test_non_string_catalogue_guid_is_ignored_not_fatal(self):
        bad_entry = {"DatapointConfigId": 123, "WellKnownName": "Rubin_CurrentCOP"}
        dt97 = {**CONFIGS_RUBIN_DT97, "ResponseData": [bad_entry, *CONFIGS_RUBIN_DT97["ResponseData"]]}
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(CONFIGS_RUBIN_DT95), _mock_response(dt97)],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)
        await client.connect()

        assert client._dp["hp_state"] == "f3966fa2-a25e-4cfe-a360-4749a0c5c1e0"  # WKN resolution not aborted
        assert client._unconfirmed  # catalogue still counted as healthy

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["raises", "status", "non_list", "empty"])
    async def test_unhealthy_catalogue_classifies_nothing(self, bad, caplog):
        caplog.set_level(logging.INFO)
        healthy = self._catalogue(self._all_guids_except(self.MISSING_KEY))  # would classify MISSING_KEY if trusted
        broken = {
            "status": {"StatusCode": 5, "ResponseData": [{"DatapointConfigId": self.DUMMY_GUID}]},
            "non_list": {"StatusCode": 0, "ResponseData": "x"},
            "empty": {"StatusCode": 0, "ResponseData": []},
        }

        async def _post(endpoint, payload):
            if payload["DeviceType"] == 95:
                return healthy
            if bad == "raises":
                raise KermiConnectionError("catalogue unreachable")
            return broken[bad]

        client = _client_with_session(_FakeSession())
        client._post = _post
        client._dp = dict(_DP)
        await client._resolve_guids(DEVICES_RUBIN["ResponseData"])

        assert client._unconfirmed == set()
        assert "catalogue unhealthy" in caplog.text

    @pytest.mark.asyncio
    async def test_info_lists_unconfirmed_keys_and_is_absent_when_none(self, caplog):
        caplog.set_level(logging.INFO)
        client = self._rubin_client(self.MISSING_KEY)
        await client.connect()
        lines = [r.getMessage() for r in caplog.records if "not confirmed by the device catalogue" in r.getMessage()]
        assert len(lines) == 1
        assert self.MISSING_KEY in lines[0] and "DeviceType 0 is not consulted" in lines[0]

        caplog.clear()
        client = self._rubin_client()
        await client.connect()
        assert not [r for r in caplog.records if "not confirmed by the device catalogue" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_reconnect_rebuilds_state(self):
        # connect() twice WITHOUT close(): a closed _FakeSession would make connect() open a real aiohttp session.
        dummy = self._catalogue([self.DUMMY_GUID])
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(dummy),
                _mock_response(self._catalogue(self._all_guids_except(self.MISSING_KEY))),
                _mock_response(LOGIN_OK),
                _mock_response(dummy),
                _mock_response(self._catalogue(self._all_guids_except())),
            ],
            get=[_mock_response(DEVICES_RUBIN), _mock_response(DEVICES_RUBIN)],
        )
        client = _client_with_session(session)

        await client.connect()
        assert self.MISSING_KEY in client._unconfirmed
        client._bad_until = {self.MISSING_KEY: 9e9}
        client._main_ok_at = 5.0
        await client.connect()

        assert client._unconfirmed == set()
        assert client._bad_until == {}
        assert client._main_ok_at is None

    # ── split reads ────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_unconfirmed_key_goes_in_a_second_request_with_device_ids(self):
        client, fake, _ = await self._connected(self.MISSING_KEY)
        fake.values[_DP[self.MISSING_KEY]] = 1.8

        sensors = await client.read_sensors()

        assert len(fake.sent) == 2
        scop = _DP[self.MISSING_KEY]
        assert scop not in fake.sent[0]
        assert fake.sent[1] == [scop]  # present in exactly one payload
        by_guid = {client._dp[k]: k for k in _READ_DATAPOINTS if k in client._dp}
        for items in fake.items:
            assert all(i["DeviceId"] == client._device_for(by_guid[i["DatapointConfigId"]]) for i in items)
        assert sensors.scop == 1.8

    @pytest.mark.asyncio
    async def test_no_unconfirmed_keys_means_one_request(self):
        client, fake, _ = await self._connected()
        await client.read_sensors()
        assert len(fake.sent) == 1

    @pytest.mark.asyncio
    async def test_rejected_extra_keeps_main_sensors_and_backs_off(self, caplog):
        caplog.set_level(logging.INFO)
        client, fake, clock = await self._connected(self.MISSING_KEY, bad={_DP[self.MISSING_KEY]})

        sensors = await client.read_sensors()

        assert sensors.outside_temp == 1.0 and sensors.scop is None
        assert set(client._bad_until) == {self.MISSING_KEY}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and self.MISSING_KEY in warnings[0].getMessage()

        n = len(fake.sent)
        await client.read_sensors()  # inside the backoff window: only the confirmed request
        assert len(fake.sent) == n + 1

        clock[0] += 3601.0  # window over: extra retried; still rejected, repeat marking stays at DEBUG
        caplog.clear()
        await client.read_sensors()
        assert len(fake.sent) == n + 3
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    @pytest.mark.asyncio
    async def test_successful_extra_clears_the_backoff(self):
        client, fake, clock = await self._connected(self.MISSING_KEY, bad={_DP[self.MISSING_KEY]})
        await client.read_sensors()
        assert self.MISSING_KEY in client._bad_until

        fake.bad = set()
        clock[0] += 3601.0
        await client.read_sensors()
        assert client._bad_until == {}

    @pytest.mark.asyncio
    async def test_sensor_rejection_does_not_block_control_read_and_vice_versa(self):
        client, fake, _ = await self._connected(self.MISSING_KEY, "quiet_mode", bad={_DP[self.MISSING_KEY]})
        await client.read_sensors()  # scop rejected -> bad
        assert set(client._bad_until) == {self.MISSING_KEY}

        control = await client.read_control()  # quiet_mode is a different key: still requested
        assert _DP["quiet_mode"] in fake.sent[-1]
        assert "quiet_mode" in control and "quiet_mode" not in client._bad_until

        client2, fake2, _ = await self._connected(self.MISSING_KEY, "quiet_mode", bad={_DP["quiet_mode"]})
        await client2.read_control()  # quiet_mode rejected -> bad
        assert set(client2._bad_until) == {"quiet_mode"}
        fake2.values[_DP[self.MISSING_KEY]] = 1.8
        sensors = await client2.read_sensors()  # scop still read
        assert sensors.scop == 1.8

    @pytest.mark.asyncio
    @pytest.mark.parametrize("age", [None, 601.0])
    async def test_extra_only_rejection_without_recent_confirmed_success_marks_nothing(self, age):
        client, fake, clock = await self._connected("quiet_mode", bad={_DP["quiet_mode"]})
        client._main_ok_at = None if age is None else clock[0] - age

        assert await client.read_values(["quiet_mode"]) == {}
        assert client._bad_until == {}

    @pytest.mark.asyncio
    async def test_confirmed_batch_rejection_raises_and_skips_the_extra_request(self):
        client, fake, _ = await self._connected(self.MISSING_KEY, bad={_DP["hp_state"]})

        with pytest.raises(KermiReadError):
            await client.read_sensors()
        assert len(fake.sent) == 1

    @pytest.mark.asyncio
    async def test_network_error_in_extra_is_swallowed_only_after_a_confirmed_success(self):
        client, fake, _ = await self._connected(self.MISSING_KEY, "quiet_mode", bad={_DP[self.MISSING_KEY]})
        fake.raises = KermiConnectionError("timeout")

        sensors = await client.read_sensors()  # main succeeded -> swallowed, nothing marked bad
        assert sensors.outside_temp == 1.0 and client._bad_until == {}

        fake.bad = {_DP["quiet_mode"]}
        with pytest.raises(KermiConnectionError):  # extra-only call: propagates as before
            await client.read_values(["quiet_mode"])

    @pytest.mark.asyncio
    async def test_auth_error_in_extra_always_propagates(self):
        client, fake, _ = await self._connected(self.MISSING_KEY, bad={_DP[self.MISSING_KEY]})
        fake.raises = KermiAuthError("session expired")
        with pytest.raises(KermiAuthError):
            await client.read_sensors()

    @pytest.mark.asyncio
    async def test_read_values_mixed_and_backoff(self):
        client, fake, _ = await self._connected("quiet_mode", bad={_DP["quiet_mode"]})

        result = await client.read_values(["quiet_mode", "dhw_setpoint"])

        assert "dhw_setpoint" in result and "quiet_mode" not in result  # confirmed value survives the rejection
        assert "quiet_mode" in client._bad_until
        n = len(fake.sent)
        assert await client.read_values(["quiet_mode"]) == {}  # bad key: no request at all
        assert len(fake.sent) == n

    @pytest.mark.asyncio
    async def test_write_to_an_unconfirmed_control_key_still_sends_its_guid(self):
        client, _, _ = await self._connected("quiet_mode")
        assert "quiet_mode" in client._unconfirmed

        sent: list[dict] = []

        async def _capture(endpoint, payload):
            sent.append(payload)
            return _make_write_response(0)

        client._post = _capture
        await client.set_quiet_mode(True)

        assert sent[0]["DatapointValues"][0]["DatapointConfigId"] == _DP["quiet_mode"]

    @pytest.mark.asyncio
    async def test_classic_split_protects_the_main_batch_too(self):
        client, fake, _ = await self._connected(self.EMPTY_WKN_KEY, bad={_DP[self.EMPTY_WKN_KEY]}, classic=True)

        sensors = await client.read_sensors()

        assert sensors.outside_temp == 1.0
        assert _DP[self.EMPTY_WKN_KEY] not in fake.sent[0]
        assert self.EMPTY_WKN_KEY in client._bad_until

    @pytest.mark.asyncio
    async def test_network_error_streak_in_extra_logs_once_then_recovery(self, caplog):
        caplog.set_level(logging.INFO)
        client, fake, _ = await self._connected(self.MISSING_KEY, bad={_DP[self.MISSING_KEY]})
        fake.raises = KermiConnectionError("HTTP 500")

        for _ in range(3):
            await client.read_sensors()
        failures = [r for r in caplog.records if r.levelno == logging.WARNING and "failed" in r.getMessage()]
        assert len(failures) == 1

        fake.raises = None
        fake.bad = set()
        caplog.clear()
        await client.read_sensors()
        assert any("recovered" in r.getMessage() for r in caplog.records)


class TestBisectUnconfirmed:
    """A rejected extra batch is bisected so only the truly invalid GUIDs back off."""

    KEYS = [
        "scop",
        "outside_temp_avg",
        "flow_temp_mk1",
        "flow_temp_mk2",
        "lifetime_heat_kwh",
        "lifetime_electricity_kwh",
        "electricity_heating_kwh",
        "electricity_dhw_kwh",
    ]

    async def _setup(self, n: int, bad_keys: list[str]):
        helper = TestUnconfirmedSplit()
        keys = self.KEYS[:n]
        client, fake, clock = await helper._connected(*keys, bad={_DP[k] for k in bad_keys})
        for i, k in enumerate(keys):
            fake.values[_DP[k]] = 10.0 + i
        return client, fake, clock, keys

    @pytest.mark.asyncio
    async def test_one_invalid_among_six_keeps_the_other_five(self):
        client, fake, _, keys = await self._setup(6, ["flow_temp_mk2"])

        sensors = await client.read_sensors()

        assert set(client._bad_until) == {"flow_temp_mk2"}
        assert sensors.scop == 10.0 and sensors.outside_temp_avg == 11.0  # valid unconfirmed keys still read
        assert sensors.flow_temp_mk2 is None
        n = len(fake.sent)
        await client.read_sensors()  # next poll: confirmed + the five valid keys, never the bad one
        assert len(fake.sent) == n + 2
        assert _DP["flow_temp_mk2"] not in fake.sent[-1] and len(fake.sent[-1]) == 5

    @pytest.mark.asyncio
    async def test_two_invalid_among_eight(self):
        client, _, _, _ = await self._setup(8, ["scop", "electricity_dhw_kwh"])

        sensors = await client.read_sensors()

        assert set(client._bad_until) == {"scop", "electricity_dhw_kwh"}
        assert sensors.flow_temp_mk1 == 12.0 and sensors.lifetime_electricity_kwh == 15.0

    @pytest.mark.asyncio
    async def test_all_invalid_are_marked_bad_within_the_request_cap(self):
        client, fake, _, keys = await self._setup(6, self.KEYS[:6])

        await client.read_sensors()

        assert set(client._bad_until) == set(keys)
        assert len(fake.sent) <= 2 + _MAX_BISECT_REQUESTS

    @pytest.mark.asyncio
    async def test_single_unconfirmed_key_needs_no_extra_requests(self):
        client, fake, _, _ = await self._setup(1, ["scop"])

        await client.read_sensors()

        assert set(client._bad_until) == {"scop"}
        assert len(fake.sent) == 2  # confirmed + the single-key extra

    @pytest.mark.asyncio
    async def test_cap_exceeded_marks_the_rest_bad_and_warns(self, monkeypatch, caplog):
        monkeypatch.setattr("kermi_bridge.kermi_client._MAX_BISECT_REQUESTS", 3)
        client, fake, _, keys = await self._setup(6, self.KEYS[:6])

        await client.read_sensors()

        assert len(fake.sent) <= 2 + 3
        assert 0 < len(client._bad_until) < len(keys)  # proven-bad keys back off; the unchecked rest does not
        assert any("bisection limit" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)

    @pytest.mark.asyncio
    async def test_no_bisection_without_a_recent_confirmed_success(self):
        helper = TestUnconfirmedSplit()
        keys = self.KEYS[:4]
        client, fake, clock = await helper._connected(*keys, bad={_DP[keys[0]]})

        assert await client.read_values(keys) == {}  # extra-only: nothing confirmed, no session evidence
        assert len(fake.sent) == 1 and client._bad_until == {}

    @pytest.mark.asyncio
    async def test_network_error_mid_bisection_stops_it_and_keeps_the_main_data(self):
        client, fake, _, _ = await self._setup(6, ["flow_temp_mk2"])
        calls = {"n": 0}
        real = client._post

        async def flaky(endpoint, payload):
            calls["n"] += 1
            if calls["n"] == 3:  # 1 confirmed, 2 whole extra batch (rejected), 3 first half
                raise KermiConnectionError("timeout")
            return await real(endpoint, payload)

        client._post = flaky
        sensors = await client.read_sensors()  # must not raise

        assert sensors.outside_temp == 1.0
        assert client._bad_until == {}
        assert calls["n"] == 3  # bisection stopped at the failure

    @pytest.mark.asyncio
    async def test_capped_search_converges_over_polls_without_losing_valid_keys(self):
        helper = TestUnconfirmedSplit()
        ordered = [k for k in _READ_DATAPOINTS if k in _DP]
        missing = ordered[8:32]  # 24 unconfirmed sensor keys, default request cap
        bad_keys = [ordered[12], ordered[27]]
        client, fake, _ = await helper._connected(*missing, bad={_DP[k] for k in bad_keys})
        valid = {_DP[k] for k in missing if k not in bad_keys}

        seen: set[str] = set()
        polls = 0
        while not valid <= seen and polls < 6:
            raw = await client.read_sensors_raw()
            seen |= {i["DatapointConfigId"] for i in raw["ResponseData"]}
            polls += 1

        assert valid <= seen, f"{len(valid - seen)} valid keys still unread after {polls} polls"
        assert set(client._bad_until) == set(bad_keys)

    @pytest.mark.asyncio
    async def test_right_half_of_a_rejected_batch_is_not_sent_when_the_left_half_succeeded(self):
        client, fake, _, _ = await self._setup(4, ["flow_temp_mk2"])  # the last of the four extra keys

        await client.read_sensors()

        # confirmed, whole extra batch, left half (ok), [key3 ok], [key4 rejected]; the 2-key right half is inferred
        assert len(fake.sent) == 5
        assert set(client._bad_until) == {"flow_temp_mk2"}


REJECTED_UNKNOWN_GUID = {
    "ResponseData": None,
    "StatusCode": 1,
    "ExceptionData": {
        "ErrorCode": "EX_LO_DATAPOINT_005",
        "Data": {"ConfigId": "41258683-9b38-4065-80d2-34c9a7e6ec2c"},
        "ExeptionType": 4,
    },
    "DisplayText": "Config nicht gefunden.",
    "DetailedText": "EX_LO_DATAPOINT_005\r\nConfig nicht gefunden.\r\nConfigId: 41258683-9b38-4065-80d2-34c9a7e6ec2c\r\n",
}


class _NamingFake(_ReadFake):
    """Like _ReadFake, but a rejection names the first invalid GUID of the payload in ``Data.ConfigId``.

    ``name_limit``: only the first N rejections carry a ConfigId (None = all). ``named``: override the GUID named.
    ``transform``: applied to the named GUID. ``overrides``: rejection index -> full response to return instead.
    """

    def __init__(
        self,
        *args: Any,
        name_limit: int | None = None,
        named: str | None = None,
        transform=lambda g: g,
        overrides: dict[int, dict] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.name_limit = name_limit
        self.named = named
        self.transform = transform
        self.overrides = overrides or {}
        self.rejections = 0

    async def __call__(self, endpoint: str, payload: dict) -> dict:
        resp = await super().__call__(endpoint, payload)
        if resp["StatusCode"] == 0:
            return resp
        idx = self.rejections
        self.rejections += 1
        if idx in self.overrides:
            return self.overrides[idx]
        if self.name_limit is not None and idx >= self.name_limit:
            return resp
        first_bad = next(g for g in self.sent[-1] if g in self.bad)
        named = self.named if self.named is not None else first_bad
        resp["ExceptionData"] = {"ErrorCode": "EX_LO_DATAPOINT_005", "Data": {"ConfigId": self.transform(named)}}
        return resp


class TestRejectedConfigId:
    """The device names the first unknown GUID (ExceptionData.Data.ConfigId); drop it before bisecting."""

    ORDERED = [k for k in _READ_DATAPOINTS if k in _DP]
    FOURTEEN = ORDERED[8:22]

    async def _setup(self, keys: list[str], bad_keys: list[str], **fake_kwargs: Any):
        helper = TestUnconfirmedSplit()
        client, _, clock = await helper._connected(*keys)
        fake = _NamingFake(bad={client._dp[k] for k in bad_keys}, **fake_kwargs)
        for i, k in enumerate(keys):
            fake.values[_DP[k]] = 10.0 + i
        client._post = fake
        return client, fake, clock

    # ── parsing ───────────────────────────────────────────────────────────

    def test_read_error_parses_reporter_payload(self):
        with pytest.raises(KermiReadError) as ei:
            KermiClient._check_read_status(REJECTED_UNKNOWN_GUID)
        assert ei.value.config_id == "41258683-9b38-4065-80d2-34c9a7e6ec2c"
        assert ei.value.error_code == "EX_LO_DATAPOINT_005"

    def test_config_id_ignored_for_other_error_code(self):
        data = {**REJECTED_UNKNOWN_GUID, "ExceptionData": {**REJECTED_UNKNOWN_GUID["ExceptionData"]}}
        data["ExceptionData"]["ErrorCode"] = "EX_OTHER"
        with pytest.raises(KermiReadError) as ei:
            KermiClient._check_read_status(data)
        assert ei.value.config_id is None
        assert ei.value.error_code == "EX_OTHER"

    def test_config_id_ignored_when_non_string(self):
        data = {**REJECTED_UNKNOWN_GUID, "ExceptionData": {"ErrorCode": "EX_LO_DATAPOINT_005", "Data": {"ConfigId": 5}}}
        with pytest.raises(KermiReadError) as ei:
            KermiClient._check_read_status(data)
        assert ei.value.config_id is None

    @pytest.mark.parametrize(
        "exc_data", [None, {"ErrorCode": "EX_LO_DATAPOINT_005"}, {"ErrorCode": "EX_LO_DATAPOINT_005", "Data": None}]
    )
    def test_config_id_ignored_when_data_missing(self, exc_data):
        with pytest.raises(KermiReadError) as ei:
            KermiClient._check_read_status({**REJECTED_UNKNOWN_GUID, "ExceptionData": exc_data})
        assert ei.value.config_id is None

    # ── isolation ─────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_config_id_uppercase_matches(self):
        keys = self.FOURTEEN[:6]
        client, fake, _ = await self._setup(keys, [keys[3]], transform=str.upper)

        await client.read_sensors()

        assert len(fake.sent) == 3  # confirmed, whole extra batch, the batch minus the named key
        assert _DP[keys[3]] not in fake.sent[-1] and len(fake.sent[-1]) == 5
        assert set(client._bad_until) == {keys[3]}

    @pytest.mark.asyncio
    async def test_two_invalid_of_six_uses_three_extra_requests(self, caplog):
        keys = self.FOURTEEN[:6]
        bad = [keys[1], keys[4]]
        client, fake, _ = await self._setup(keys, bad)

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            raw = await client.read_sensors_raw()

        assert len(fake.sent) - 1 == 3
        got = {i["DatapointConfigId"] for i in raw["ResponseData"]}
        assert {_DP[k] for k in keys if k not in bad} <= got
        assert not {_DP[k] for k in bad} & got
        assert set(client._bad_until) == set(bad)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and all(k in warnings[0] for k in bad)

    @pytest.mark.asyncio
    async def test_config_id_not_in_batch_falls_back_to_bisect(self):
        keys = self.FOURTEEN[:6]
        plain_client, plain_fake, _ = await self._setup(keys, [keys[3]], name_limit=0)
        await plain_client.read_sensors()

        foreign = _DP["outside_temp"]  # a confirmed key, not in the extra batch
        client, fake, _ = await self._setup(keys, [keys[3]], named=foreign)
        await client.read_sensors()

        assert fake.sent == plain_fake.sent
        assert set(client._bad_until) == {keys[3]}
        assert "outside_temp" not in client._bad_until

    @pytest.mark.asyncio
    async def test_config_id_shared_by_two_keys_falls_back_to_bisect(self):
        keys = self.FOURTEEN[:6]
        client, fake, _ = await self._setup(keys, [keys[0]])
        client._dp[keys[4]] = client._dp[keys[0]]  # same GUID, so ConfigId matches two keys

        await client.read_sensors()

        # first re-send is the left bisection half, not the batch minus the matched key(s)
        assert fake.sent[2] == [client._dp[k] for k in keys[:3]]
        assert set(client._bad_until) == {keys[0], keys[4]}

    @pytest.mark.asyncio
    async def test_all_fourteen_invalid_respects_cap(self, caplog):
        keys = self.FOURTEEN
        client, fake, _ = await self._setup(keys, keys)

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            await client.read_sensors()

        assert len(fake.sent) - 1 == 1 + _MAX_BISECT_REQUESTS
        assert set(client._bad_until) == set(keys[:13])
        assert keys[13] not in client._bad_until
        assert any("limit reached" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)

        n = len(fake.sent)
        await client.read_sensors()  # next poll: only the unchecked key is sent, and it is named and marked
        assert fake.sent[n + 1 :] == [[_DP[keys[13]]]]
        assert set(client._bad_until) == set(keys)

    @pytest.mark.asyncio
    async def test_cap_warning_once_across_polls_without_config_id(self, caplog):
        keys = self.FOURTEEN
        client, fake, _ = await self._setup(keys, keys, name_limit=0)

        def cap_records():
            return [r for r in caplog.records if "limit reached" in r.getMessage()]

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            await client.read_sensors()
            first = cap_records()
            caplog.clear()
            await client.read_sensors()
            second = cap_records()

        assert [r.levelno for r in first] == [logging.WARNING]
        assert [r.levelno for r in second] == [logging.DEBUG]

    @pytest.mark.asyncio
    async def test_isolation_then_bisection_shares_budget(self):
        keys = self.FOURTEEN
        client, fake, _ = await self._setup(keys, keys, name_limit=3)

        await client.read_sensors()

        assert set(keys[:3]) <= set(client._bad_until)
        assert len(fake.sent) - 1 <= 1 + _MAX_BISECT_REQUESTS

    @pytest.mark.asyncio
    async def test_other_error_code_on_resend_stops_without_marking(self):
        keys = self.FOURTEEN[:6]
        other = {"StatusCode": 1, "ExceptionData": {"ErrorCode": "EX_OTHER"}, "ResponseData": None}
        client, fake, _ = await self._setup(keys, [keys[0], keys[3]], overrides={1: other})

        sensors = await client.read_sensors()

        assert set(client._bad_until) == {keys[0]}
        assert len(fake.sent) == 3  # confirmed, whole extra batch, one re-send; no bisection
        assert sensors.outside_temp == 1.0

    @pytest.mark.asyncio
    async def test_other_error_code_on_first_rejection_marks_nothing(self):
        keys = self.FOURTEEN[:6]
        other = {"StatusCode": 1, "ExceptionData": {"ErrorCode": "EX_OTHER"}, "ResponseData": None}
        client, fake, _ = await self._setup(keys, [keys[0]], overrides={0: other})

        await client.read_sensors()

        assert client._bad_until == {}
        assert len(fake.sent) == 2

    @pytest.mark.asyncio
    async def test_other_error_code_during_bisection_stops_without_marking(self):
        keys = self.FOURTEEN[:6]
        other = {"StatusCode": 1, "ExceptionData": {"ErrorCode": "EX_OTHER"}, "ResponseData": None}
        # no ConfigId -> bisection; the first bisection request (left half, holds the bad key) answers EX_OTHER
        client, fake, _ = await self._setup(keys, [keys[0]], name_limit=0, overrides={1: other})

        await client.read_sensors()

        assert client._bad_until == {}
        assert len(fake.sent) == 3  # confirmed, whole extra batch, left half; nothing after the EX_OTHER answer

    @pytest.mark.asyncio
    async def test_non_string_error_code_counts_as_other_error(self):
        non_str = {"StatusCode": 1, "ExceptionData": {"ErrorCode": 5, "Data": {"ConfigId": _DP["scop"]}}}
        with pytest.raises(KermiReadError) as ei:
            KermiClient._check_read_status(non_str)
        assert ei.value.error_code == "5" and ei.value.config_id is None

        keys = self.FOURTEEN[:6]
        client, fake, _ = await self._setup(keys, [keys[0]], overrides={0: non_str})

        await client.read_sensors()

        assert client._bad_until == {}
        assert len(fake.sent) == 2  # no isolation, no bisection

    @pytest.mark.asyncio
    async def test_network_error_mid_isolation_keeps_found_bad(self):
        keys = self.FOURTEEN[:6]
        client, fake, _ = await self._setup(keys, [keys[0], keys[3]])
        calls = {"n": 0}

        async def flaky(endpoint, payload):
            calls["n"] += 1
            if calls["n"] == 3:  # 1 confirmed, 2 whole extra batch (rejected, names keys[0]), 3 re-send
                raise KermiConnectionError("timeout")
            return await fake(endpoint, payload)

        client._post = flaky
        sensors = await client.read_sensors()  # must not raise

        assert sensors.outside_temp == 1.0
        assert set(client._bad_until) == {keys[0]}
        assert calls["n"] == 3

    # ── demotion of a listed-but-rejected confirmed key ───────────────────

    DEMOTE_WARNING = "Kermi: datapoint listed in the device catalogue but rejected, reading it separately: "

    async def _setup_listed(self, bad_keys: list[str], **fake_kwargs: Any):
        """Every key is listed in the catalogue (nothing unconfirmed); the device still rejects ``bad_keys``."""
        client, _, clock = await TestUnconfirmedSplit()._connected()
        assert client._unconfirmed == set()
        fake = _NamingFake(bad={client._dp[k] for k in bad_keys}, **fake_kwargs)
        client._post = fake
        return client, fake, clock

    def _demote_warnings(self, caplog) -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and r.getMessage().startswith(self.DEMOTE_WARNING)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "key", "batch"),
        [("read_control", "dhw_setpoint", _CONTROL_DATAPOINTS), ("read_sensors", "outside_temp", None)],
    )
    async def test_confirmed_rejection_with_listed_guid_demotes_and_retries(self, method, key, batch, caplog):
        client, fake, _ = await self._setup_listed([key])
        batch = [k for k in (batch or _READ_DATAPOINTS) if client._dp.get(k) is not None]
        rest = [client._dp[k] for k in batch if k != key]

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            result = await getattr(client, method)()

        assert key in client._unconfirmed
        assert fake.sent[0] == [client._dp[k] for k in batch]  # original confirmed batch, rejected
        assert fake.sent[1] == rest  # confirmed batch re-sent without the demoted key
        assert fake.sent[2] == [client._dp[key]]  # extra request with it (rejected -> backoff)
        assert len(fake.sent) == 3
        assert key in client._bad_until
        assert self._demote_warnings(caplog) == [self.DEMOTE_WARNING + key]
        if method == "read_control":
            assert key not in result and set(result) == set(batch) - {key}  # other control values survive
        else:
            assert result.outside_temp is None and result.cop == 1.0

        n = len(fake.sent)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            await getattr(client, method)()
        assert fake.sent[n:] == [rest]  # next poll: confirmed batch once, without it; it is backing off
        assert self._demote_warnings(caplog) == []

    @pytest.mark.asyncio
    async def test_confirmed_rejection_config_id_unknown_propagates(self):
        client, fake, _ = await self._setup_listed(["dhw_setpoint"], named="99999999-0000-0000-0000-000000000000")

        with pytest.raises(KermiReadError):
            await client.read_control()

        assert len(fake.sent) == 1
        assert client._unconfirmed == set()

    @pytest.mark.asyncio
    async def test_confirmed_rejection_without_config_id_propagates(self):
        client, fake, _ = await self._setup_listed(["dhw_setpoint"], name_limit=0)

        with pytest.raises(KermiReadError):
            await client.read_control()

        assert len(fake.sent) == 1
        assert client._unconfirmed == set()

    @pytest.mark.asyncio
    async def test_several_listed_rejections_demoted_in_one_poll(self, caplog):
        bad = self.ORDERED[8:12]
        client, fake, _ = await self._setup_listed(bad)

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            sensors = await client.read_sensors()

        assert sensors.outside_temp == 1.0
        assert client._unconfirmed == set(bad)
        bad_guids = {client._dp[k] for k in bad}
        confirmed_sends = [s for s in fake.sent if not set(s) <= bad_guids]
        assert len(confirmed_sends) == 5  # four rejections, one success
        assert [len(s) for s in confirmed_sends] == [len(confirmed_sends[0]) - i for i in range(5)]
        assert fake.sent[:5] == confirmed_sends  # all confirmed requests come before the extra one
        assert set(fake.sent[5]) == bad_guids
        assert sorted(self._demote_warnings(caplog)) == sorted(self.DEMOTE_WARNING + k for k in bad)

        n = len(fake.sent)
        await client.read_sensors()
        assert len(fake.sent) - n == 1  # next poll: one confirmed request, the demoted keys are backing off
        assert not set(fake.sent[n]) & bad_guids

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["response", "raised"])
    async def test_confirmed_rejection_other_error_code_propagates(self, via):
        guid = _DP["dhw_setpoint"]
        if via == "response":
            other = {"StatusCode": 1, "ExceptionData": {"ErrorCode": "EX_OTHER", "Data": {"ConfigId": guid}}}
            client, fake, _ = await self._setup_listed(["dhw_setpoint"], overrides={0: other})
        else:  # defence in depth: a KermiReadError carrying a ConfigId with another code is still not a GUID problem
            client, fake, _ = await self._setup_listed(["dhw_setpoint"])
            fake.raises = KermiReadError("rejected", config_id=guid, error_code="EX_OTHER")

        with pytest.raises(KermiReadError) as ei:
            await client.read_control()

        assert ei.value.error_code == "EX_OTHER"
        assert len(fake.sent) == 1
        assert client._unconfirmed == set()

    @pytest.mark.asyncio
    async def test_single_key_read_values_demoted_key(self):
        client, fake, _ = await self._setup_listed(["dhw_setpoint"])

        assert await client.read_values(["dhw_setpoint"]) == {}

        guid = client._dp["dhw_setpoint"]
        assert fake.sent == [[guid], [guid]]  # rejected confirmed request, then the extra one; no empty request
        assert "dhw_setpoint" in client._unconfirmed

        # same situation on a fresh connection, but the extra request fails on the network: it propagates
        client, fake, _ = await self._setup_listed(["dhw_setpoint"])
        calls = {"n": 0}

        async def flaky(endpoint, payload):
            calls["n"] += 1
            if calls["n"] == 2:
                raise KermiConnectionError("timeout")
            return await fake(endpoint, payload)

        client._post = flaky
        with pytest.raises(KermiConnectionError) as ei:
            await client.read_values(["dhw_setpoint"])
        assert not isinstance(ei.value, KermiReadError)
        assert calls["n"] == 2
        assert all(fake.sent)

    @pytest.mark.asyncio
    async def test_reconnect_clears_demotion(self):
        client, _, _ = await self._setup_listed(["dhw_setpoint"])
        await client.read_control()
        assert "dhw_setpoint" in client._unconfirmed

        del client._post  # back to the real _post for the catalogue requests
        client._session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(TestUnconfirmedSplit._catalogue([TestUnconfirmedSplit.DUMMY_GUID])),
                _mock_response(TestUnconfirmedSplit._catalogue(TestUnconfirmedSplit._all_guids_except())),
            ],
            get=[_mock_response(DEVICES_RUBIN)],
        )
        await client.connect()

        assert client._unconfirmed == set()
        assert "dhw_setpoint" not in client._bad_until

    @pytest.mark.asyncio
    async def test_write_to_demoted_control_key_sends_guid(self):
        client, fake, _ = await self._setup_listed(["dhw_setpoint"])
        await client.read_control()
        assert "dhw_setpoint" in client._unconfirmed
        fake.bad = set()  # the write itself is accepted

        await client.set_dhw_setpoint(55.0)

        assert fake.items[-1][0]["DatapointConfigId"] == client._dp["dhw_setpoint"]


class TestDemotionLimit:
    """A transient "device rejects everything" answer must not demote the whole main batch (final review)."""

    TOO_MANY = "Kermi: device rejected too many catalogue-listed datapoints in one read"

    async def _setup(self, bad_keys: list[str], **fake_kwargs: Any):
        return await TestRejectedConfigId()._setup_listed(bad_keys, **fake_kwargs)

    @staticmethod
    def _present(client: KermiClient, keys: list[str]) -> list[str]:
        return [k for k in keys if client._dp.get(k) is not None]

    # ── demotion limit per read ───────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_transient_reject_everything_poll_fails_without_demoting(self, caplog):
        client, fake, clock = await self._setup([])
        await client.read_sensors()  # healthy poll
        await client.read_control()
        unconfirmed, bad_until = set(client._unconfirmed), dict(client._bad_until)

        sensor_keys = self._present(client, _READ_DATAPOINTS)
        limit = min(_MAX_BISECT_REQUESTS, len(sensor_keys) // 2)
        fake.bad = set(client._dp.values())  # the device rejects every GUID, naming the first one each time
        n = len(fake.sent)
        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            with pytest.raises(KermiReadError):
                await client.read_sensors()
            sensor_requests = len(fake.sent) - n
            n = len(fake.sent)
            with pytest.raises(KermiReadError):
                await client.read_control()

        assert sensor_requests <= 1 + limit + 1
        assert len(fake.sent) - n == 3  # control batch of 5: two demotions allowed, the third rejection raises
        assert client._unconfirmed == unconfirmed
        assert client._bad_until == bad_until
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2 and all(w.startswith(self.TOO_MANY) for w in warnings)

        fake.bad = set()
        clock[0] += 60.0
        n = len(fake.sent)
        sensors = await client.read_sensors()
        assert fake.sent[n:] == [[client._dp[k] for k in sensor_keys]]  # one confirmed request, nothing demoted
        assert sensors.outside_temp == 1.0 and sensors.fan_power == 1.0

    @pytest.mark.asyncio
    async def test_control_batch_allows_two_demotions(self):
        client, fake, _ = await self._setup(["dhw_setpoint", "quiet_mode"])
        keys = self._present(client, _CONTROL_DATAPOINTS)
        assert len(keys) == 5

        result = await client.read_control()

        assert client._unconfirmed == {"dhw_setpoint", "quiet_mode"}
        assert set(result) == set(keys) - {"dhw_setpoint", "quiet_mode"}
        assert len(fake.sent) == 5  # 3 confirmed (2 rejected); extra batch rejected, re-send of the other rejected

    @pytest.mark.asyncio
    async def test_control_batch_third_demotion_reverts_and_raises(self, caplog):
        client, fake, _ = await self._setup([])
        keys = self._present(client, _CONTROL_DATAPOINTS)
        fake.bad = {client._dp[k] for k in keys[:3]}

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            with pytest.raises(KermiReadError) as ei:
                await client.read_control()

        assert ei.value.config_id == client._dp[keys[2]].lower()
        assert client._unconfirmed == set()
        assert client._bad_until == {}
        assert len(fake.sent) == 3  # no extra request after the limit is exceeded
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == [f"{self.TOO_MANY} (3) — treating as a read failure"]

    @pytest.mark.asyncio
    async def test_limit_reverts_only_this_calls_demotions(self):
        client, fake, _ = await self._setup(["quiet_mode"])
        assert await client.read_values(["quiet_mode"]) == {}  # single key: limit 1, demotion still works
        assert client._unconfirmed == {"quiet_mode"}

        others = [k for k in self._present(client, _CONTROL_DATAPOINTS) if k != "quiet_mode"]
        fake.bad |= {client._dp[k] for k in others[:3]}
        n = len(fake.sent)
        with pytest.raises(KermiReadError):
            await client.read_values(others)  # 4 keys: limit 2

        assert len(fake.sent) - n == 3
        assert client._unconfirmed == {"quiet_mode"}

    # ── session health refreshed by any successful ReadValues ─────────────

    @pytest.mark.asyncio
    async def test_extra_only_success_refreshes_session_health(self):
        client, fake, clock = await TestUnconfirmedSplit()._connected("quiet_mode")
        client._main_ok_at = None
        clock[0] = 5000.0

        assert "quiet_mode" in await client.read_values(["quiet_mode"])
        assert client._main_ok_at == 5000.0

    @pytest.mark.asyncio
    async def test_all_demoted_batch_keeps_isolating_after_session_window(self):
        client, fake, clock = await self._setup([])
        await client.read_sensors()
        sensor_keys = self._present(client, _READ_DATAPOINTS)
        client._unconfirmed = set(sensor_keys)  # every sensor key already demoted earlier

        polls = int(_SESSION_OK_WINDOW_S // 60) + 2
        for _ in range(polls):  # extra-only polls, every minute, for longer than the session window
            clock[0] += 60.0
            assert (await client.read_sensors()).outside_temp == 1.0

        fake.bad = {client._dp["fan_power"]}
        clock[0] += 60.0
        sensors = await client.read_sensors()

        assert sensors.outside_temp == 1.0 and sensors.fan_power is None
        assert set(client._bad_until) == {"fan_power"}

    # ── non-unknown-GUID rejection of the extra request ───────────────────

    @pytest.mark.asyncio
    async def test_other_rejection_of_extra_request_warns_once_per_streak(self, caplog):
        key = TestUnconfirmedSplit.MISSING_KEY
        client, fake, _ = await TestUnconfirmedSplit()._connected(key)
        other = {"StatusCode": 1, "ExceptionData": {"ErrorCode": "EX_OTHER"}, "ResponseData": None}
        failing = {"on": True}

        async def post(endpoint, payload):
            resp = await fake(endpoint, payload)
            if failing["on"] and _DP[key] in fake.sent[-1]:
                return other
            return resp

        client._post = post

        def other_records():
            return [r.levelno for r in caplog.records if "EX_OTHER" in r.getMessage()]

        with caplog.at_level(logging.DEBUG, logger="kermi_bridge.kermi_client"):
            for _ in range(3):
                assert (await client.read_sensors()).outside_temp == 1.0
            assert other_records() == [logging.WARNING, logging.DEBUG, logging.DEBUG]
            assert client._bad_until == {}

            failing["on"] = False
            caplog.clear()
            await client.read_sensors()
            assert [r.levelno for r in caplog.records if "recovered" in r.getMessage()] == [logging.INFO]

            failing["on"] = True
            caplog.clear()
            await client.read_sensors()
            assert other_records() == [logging.WARNING]  # a new streak warns again


class TestReadSensorsRubin:
    @pytest.mark.asyncio
    async def test_read_sensors_parses_rubin_fields(self):
        """Rubin-specific fields are parsed when their GUIDs are in self._dp."""
        client = _client_with_session(_FakeSession(), device_id=DEVICE_ID)
        client._connected = True
        client._dp = dict(_DP)
        client._dp["is_defrosting"] = "beff28be-32db-410d-b7ab-4304481e4b4a"
        client._dp["compressor_hours"] = "7d291fb2-8756-4d80-b3d6-d71c9575ae88"
        client._dp_dtype = {}
        client._dtype_device = {}

        response = {
            "ResponseData": [
                {"DatapointConfigId": "beff28be-32db-410d-b7ab-4304481e4b4a", "Value": True},
                {"DatapointConfigId": "7d291fb2-8756-4d80-b3d6-d71c9575ae88", "Value": 1234.5},
            ],
            "StatusCode": 0,
        }
        sensors = client._parse_sensors(response)

        assert sensors.is_defrosting is True
        assert sensors.compressor_hours == pytest.approx(1234.5)


# ── Global alarm & fan power ─────────────────────────────────────────────────


class TestReadSensorsAlarmAndFan:
    @pytest.mark.asyncio
    async def test_alarm_active_with_fault_code(self):
        read_body = _make_read_response({"global_alarm": True, "alarm_number": 42, "fan_power": 55.5})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.global_alarm is True
        assert sensors.alarm_number == 42
        assert sensors.fan_power == pytest.approx(55.5)

    @pytest.mark.asyncio
    async def test_alarm_and_fan_none_when_datapoints_absent(self):
        read_body = _make_read_response({"outside_temp": 5.0})
        session = _FakeSession(post=[_mock_response(read_body)])
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        sensors = await client.read_sensors()

        assert sensors.global_alarm is None
        assert sensors.alarm_number is None
        assert sensors.fan_power is None

    def test_new_datapoint_guids_match_spec(self):
        assert _DP["global_alarm"] == "df73b450-8665-446e-9119-82327b842b87"
        assert _DP["alarm_number"] == "87a7fe74-493d-42ec-9661-51a5b3622414"
        assert _DP["fan_power"] == "5f8144fc-bec7-46c3-b5f5-0fb6b1179c4e"

    def test_new_sensors_have_no_wkn_alias(self):
        from kermi_bridge.kermi_client import _DP_TO_WKN

        assert _DP_TO_WKN["global_alarm"] == []
        assert _DP_TO_WKN["alarm_number"] == []
        assert _DP_TO_WKN["fan_power"] == []


# ── Read status / read_values / control read (write readback, Plan 3 Task 1) ─


class TestReadStatus:
    @pytest.mark.asyncio
    async def test_read_sensors_raises_read_error_on_bad_status(self):
        body = {"StatusCode": 5, "DisplayText": "no", "ExceptionData": {"ErrorCode": 9}, "ResponseData": []}
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(KermiReadError, match="ReadValues failed"):
            await client.read_sensors()

    def test_read_error_is_a_connection_error(self):
        assert issubclass(KermiReadError, KermiConnectionError)

    @pytest.mark.asyncio
    async def test_missing_status_code_is_tolerated_on_reads(self):
        body = {"ResponseData": [{"DatapointConfigId": _DP["outside_temp"], "Value": 3.0}]}
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        assert (await client.read_sensors()).outside_temp == pytest.approx(3.0)


class TestReadValues:
    @pytest.mark.asyncio
    async def test_returns_requested_values_keyed_by_dp_key(self):
        body = _make_read_response({"dhw_setpoint": 45.0, "quiet_mode": False, "heating_curve_shift_mk1": 0})
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        got = await client.read_values(["dhw_setpoint", "quiet_mode", "heating_curve_shift_mk1"])
        assert got == {"dhw_setpoint": 45.0, "quiet_mode": False, "heating_curve_shift_mk1": 0}

    @pytest.mark.asyncio
    async def test_falsy_values_are_kept_and_missing_items_are_absent(self):
        body = _make_read_response({"quiet_mode": False})  # dhw_setpoint not returned by the device
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        got = await client.read_values(["quiet_mode", "dhw_setpoint"])
        assert got == {"quiet_mode": False}

    @pytest.mark.asyncio
    async def test_payload_contains_only_requested_datapoints(self):
        session = MagicMock()
        session.closed = False
        session.post = MagicMock(return_value=_mock_response(_make_read_response({"dhw_setpoint": 45.0})))
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        await client.read_values(["dhw_setpoint"])
        sent = session.post.call_args.kwargs["json"]["DatapointValues"]
        assert [d["DatapointConfigId"] for d in sent] == [_DP["dhw_setpoint"]]

    @pytest.mark.asyncio
    async def test_bad_status_raises_read_error(self):
        body = {"StatusCode": 1, "DisplayText": "boom", "ExceptionData": None, "ResponseData": []}
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        with pytest.raises(KermiReadError):
            await client.read_values(["dhw_setpoint"])

    @pytest.mark.asyncio
    async def test_unknown_dp_keys_are_skipped_and_empty_request_makes_no_call(self):
        session = MagicMock()
        session.closed = False
        session.post = MagicMock()
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True
        assert await client.read_values(["no_such_dp"]) == {}
        session.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_read_control_reads_the_five_control_datapoints(self):
        assert _CONTROL_DATAPOINTS == [
            "heating_curve_shift_mk1", "heating_curve_shift_mk2", "heating_curve_shift_hk", "dhw_setpoint", "quiet_mode",
        ]  # fmt: skip
        body = _make_read_response({k: 0 for k in _CONTROL_DATAPOINTS})
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        assert set(await client.read_control()) == set(_CONTROL_DATAPOINTS)

    def test_control_datapoints_are_not_in_the_main_read(self):
        from kermi_bridge.kermi_client import _READ_DATAPOINTS

        assert not set(_CONTROL_DATAPOINTS) & set(_READ_DATAPOINTS)


class TestSingleFlightRelogin:
    @pytest.mark.asyncio
    async def test_concurrent_401_single_login(self):
        """Two requests that both get 401 must trigger exactly one re-login."""
        state = {"logins": 0, "requests": 0}

        def _slow_login_cm():
            resp = MagicMock()
            resp.status = 200
            resp.raise_for_status = MagicMock()
            resp.json = AsyncMock(return_value=LOGIN_OK)

            async def _enter():
                await asyncio.sleep(0)  # yield so the second request can hit the lock
                return resp

            cm = MagicMock()
            cm.__aenter__ = AsyncMock(side_effect=_enter)
            cm.__aexit__ = AsyncMock(return_value=False)
            return cm

        def _post(url, **_kw):
            if "/Security/Login/" in url:
                state["logins"] += 1
                return _slow_login_cm()
            state["requests"] += 1
            # the first two data requests (one per concurrent caller) are rejected, later ones succeed
            status = 401 if state["requests"] <= 2 else 200
            return _mock_response({"StatusCode": 0, "ResponseData": []}, status=status)

        session = MagicMock()
        session.closed = False
        session.post = MagicMock(side_effect=_post)
        client = _client_with_session(session, device_id=DEVICE_ID)
        client._connected = True

        await asyncio.gather(client._post("Datapoint/ReadValues", {}), client._post("Datapoint/ReadValues", {}))

        assert state["logins"] == 1
        assert client._connected is True


# ── x-change dynamic pro: DeviceType 95 module routing + probation ─────────────

# Captured on the base commit (41645f2) by running each fixture through connect() before the routing change.
GOLDEN_RUBIN = {
    "hp_state": DEVICE_ID_RUBIN,
    "outside_temp": DEVICE_ID_RUBIN,
    "outside_temp_avg": DEVICE_ID_RUBIN,
    "compressor_power_kw": DEVICE_ID_RUBIN,
    "heating_output_kw": DEVICE_ID_RUBIN,
    "cop": DEVICE_ID_RUBIN,
    "cop_heating_avg": DEVICE_ID_RUBIN,
    "scop": DEVICE_ID_RUBIN,
    "flow_temp_mk1": DEVICE_ID_RUBIN,
    "flow_temp_mk2": DEVICE_ID_RUBIN,
    "hot_water_temp": DEVICE_ID_BUFFER,
    "buffer_temp": DEVICE_ID_BUFFER,
    "heating_setpoint": DEVICE_ID_RUBIN,
    "setpoint_mk1": DEVICE_ID_RUBIN,
    "smart_grid_status": DEVICE_ID_RUBIN,
    "evu_status": DEVICE_ID_RUBIN,
    "lifetime_electricity_kwh": DEVICE_ID_RUBIN,
    "lifetime_heat_kwh": DEVICE_ID_RUBIN,
    "electricity_heating_kwh": DEVICE_ID_RUBIN,
    "electricity_dhw_kwh": DEVICE_ID_RUBIN,
    "wez1_status": DEVICE_ID_RUBIN,
    "wez1_operating_hours": DEVICE_ID_RUBIN,
    "wez2_status": DEVICE_ID_RUBIN,
    "wez2_operating_hours": DEVICE_ID_RUBIN,
    "wez1_betriebsart": DEVICE_ID_RUBIN,
    "wez2_betriebsart": DEVICE_ID_RUBIN,
    "wp_return_temp": DEVICE_ID_RUBIN,
    "wp_flow_temp_lc": DEVICE_ID_RUBIN,
    "cop_heating_live": DEVICE_ID_RUBIN,
    "cop_dhw_live": DEVICE_ID_RUBIN,
    "global_alarm": DEVICE_ID_RUBIN,
    "alarm_number": DEVICE_ID_RUBIN,
    "fan_power": DEVICE_ID_RUBIN,
    "dhw_oneshot_setpoint": DEVICE_ID_RUBIN,
    "energy_mode_mk1": DEVICE_ID_RUBIN,
    "energy_mode_mk2": DEVICE_ID_RUBIN,
    "energy_mode_hk": DEVICE_ID_RUBIN,
    "dhw_setpoint": DEVICE_ID_BUFFER,
    "dhw_oneshot_trigger": DEVICE_ID_RUBIN,
    "quiet_mode": DEVICE_ID_RUBIN,
    "heating_curve_shift_mk1": DEVICE_ID_RUBIN,
    "heating_curve_shift_mk2": DEVICE_ID_RUBIN,
    "heating_curve_shift_hk": DEVICE_ID_RUBIN,
    "is_defrosting": DEVICE_ID_RUBIN,
}
GOLDEN_RUBIN_SPLIT = {
    **GOLDEN_RUBIN,
    "hot_water_temp": DEVICE_ID_BUFFER_DHW,
    "dhw_setpoint": DEVICE_ID_BUFFER_DHW,
}
# Keys this plan deliberately re-routes on each fixture. None: in DEVICES_RUBIN there is one DT95; in
# DEVICES_RUBIN_SPLIT the heating module (PowermoduleFunctionType 1) already is the first DT95.
REROUTED_RUBIN: dict[str, str] = {}
REROUTED_RUBIN_SPLIT: dict[str, str] = {}

HEATING_CIRCUIT_ALIAS = "HeatingCircuit_TemperatureActualValue"
PROBATION_INFO = "datapoint(s) on probation (new mapping)"
AMBIGUOUS_INFO = "cannot identify a single heating power module"


def _dt95(device_id: str, function_type: int | None) -> dict:
    dev: dict = {"DeviceId": device_id, "DeviceType": 95, "Name": f"PM {device_id[:4]}"}
    if function_type is not None:
        dev["CustomProperties"] = {
            "WizardAnswer": f'{{"BufferSystemType":2,"PowermoduleFunctionType":{function_type}}}'
        }
    return dev


class TestRubinProMappings:
    """DT95 heating-side WKNs go to the heating power module; every re-mapped key is read on probation."""

    @staticmethod
    def _client(devices: dict, dt95: dict = CONFIGS_RUBIN_PRO_DT95, dt97: dict = CONFIGS_RUBIN_PRO_DT97) -> KermiClient:
        session = _FakeSession(
            post=[_mock_response(LOGIN_OK), _mock_response(dt95), _mock_response(dt97)],
            get=[_mock_response(devices)],
        )
        return _client_with_session(session)

    @staticmethod
    def _alias_flow_temp(monkeypatch) -> None:
        # Task 2 adds this alias for real; here it exercises the HeatingCircuit_* routing/skip path.
        monkeypatch.setitem(_DP_TO_WKN, "flow_temp_mk1", [*_DP_TO_WKN["flow_temp_mk1"], HEATING_CIRCUIT_ALIAS])

    @pytest.mark.asyncio
    async def test_heating_wkn_routes_to_heating_module(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        self._alias_flow_temp(monkeypatch)
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()

        assert client._dtype_device[95] == DEVICE_ID_PRO_DHW  # the trap: first DT95 is the DHW module
        assert client._device_for("buffer_temp") == DEVICE_ID_PRO_HEATING
        assert client._device_for("heating_setpoint") == DEVICE_ID_PRO_HEATING
        assert client._device_for("flow_temp_mk1") == DEVICE_ID_PRO_HEATING
        assert client._dp["flow_temp_mk1"] == "9794d5c9-413c-45ec-a04c-f465d5ff63a0"
        assert client._device_for("hot_water_temp") == DEVICE_ID_PRO_DHW
        assert client._device_for("dhw_setpoint") == DEVICE_ID_PRO_DHW
        assert client._device_for("hp_state") == DEVICE_ID_PRO
        # Neither Twe nor Heating: stays on the first DT95 (heater_power is deferred, see plan non-goals).
        assert client._device_for("outside_temp_avg") == DEVICE_ID_PRO_DHW
        assert client._device_for("heater_power") == DEVICE_ID_PRO_DHW
        assert {"buffer_temp", "heating_setpoint", "flow_temp_mk1"} <= client._probation <= client._unconfirmed
        assert not client._probation & {"hot_water_temp", "dhw_setpoint", "outside_temp_avg", "heater_power"}
        assert [r for r in caplog.records if PROBATION_INFO in r.getMessage()]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["unhealthy_catalogue", "classification_raises"])
    async def test_probation_applied_without_classification(self, case, monkeypatch):
        if case == "classification_raises":
            import kermi_bridge.kermi_client as kc

            monkeypatch.setattr(kc, "_CONTROL_DATAPOINTS", None)  # (*_READ, *None) raises inside classification
            client = self._client(DEVICES_RUBIN_PRO)
        else:
            client = self._client(DEVICES_RUBIN_PRO, dt97=CONFIGS_EMPTY)
        await client.connect()

        rerouted = {"buffer_temp", "heating_setpoint"}
        assert client._device_for("buffer_temp") == DEVICE_ID_PRO_HEATING
        assert rerouted <= client._probation
        assert client._unconfirmed == client._probation  # nothing else is classified without a healthy catalogue

        fake = _ReadFake()
        client._post = fake
        await client.read_sensors()
        moved = {client._dp[k] for k in rerouted}
        assert len(fake.sent) == 2
        assert not moved & set(fake.sent[0])  # confirmed batch never carries a re-routed key
        assert moved <= set(fake.sent[1])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["005_named", "005_unnamed", "other_named", "other_unnamed"])
    async def test_probation_key_rejected_only_costs_itself(self, mode):
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()
        assert "buffer_temp" in client._probation
        bad = client._dp["buffer_temp"]
        code = "EX_LO_DATAPOINT_005" if mode.startswith("005") else "EX_LO_SOMETHING_ELSE"
        named = mode.endswith("_named")

        async def fake(endpoint: str, payload: dict) -> dict:
            resp = await inner(endpoint, payload)
            if resp["StatusCode"] != 0:
                resp["ExceptionData"] = {"ErrorCode": code, **({"Data": {"ConfigId": bad}} if named else {})}
            return resp

        inner = _ReadFake(bad={bad})
        clock = [1000.0]
        client._post = fake
        client._clock = lambda: clock[0]
        present = [k for k in _READ_DATAPOINTS if k in client._dp]
        confirmed_guids = {client._dp[k] for k in present if k not in client._unconfirmed}
        assert bad not in confirmed_guids

        for _poll in range(2):
            start = len(inner.sent)
            sensors = await client.read_sensors()
            sent = inner.sent[start:]
            assert sum(1 for req in sent if set(req) & confirmed_guids) == 1  # confirmed batch sent once, untouched
            assert sensors.buffer_temp is None
            lost = {"buffer_temp"} if code == "EX_LO_DATAPOINT_005" else client._unconfirmed
            for key in present:
                if key not in lost:
                    assert getattr(sensors, key) is not None, key
            clock[0] += 60.0

    @pytest.mark.asyncio
    async def test_unknown_unconfirmed_keys_never_blank_probation_keys(self):
        # Realistic: the catalogue does not list the plain unconfirmed keys, so the device rejects all of them and
        # names only the first per rejection — more than the isolation budget can drop.
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()
        bad_keys = [k for k in _READ_DATAPOINTS if k in client._unconfirmed - client._probation and k in client._dp]
        assert len(bad_keys) > _MAX_BISECT_REQUESTS
        clock = [1000.0]
        client._post = _NamingFake(bad={client._dp[k] for k in bad_keys})
        client._clock = lambda: clock[0]
        probation_reads = [k for k in _READ_DATAPOINTS if k in client._probation]
        assert probation_reads

        for label, advance in [("poll 1", 0.0), ("poll 2", 60.0), ("re-probe", _UNCONFIRMED_BACKOFF_S + 1.0)]:
            clock[0] += advance
            sensors = await client.read_sensors()
            missing = [k for k in probation_reads if getattr(sensors, k) is None]
            assert missing == [], f"{label}: {missing}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rejected", ["probation", "plain"])
    async def test_probation_and_plain_unconfirmed_batches_fail_independently(self, rejected):
        # A rejection that names nothing and carries another error code stops that batch only.
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()
        probation = [k for k in _READ_DATAPOINTS if k in client._probation]
        plain = [k for k in _READ_DATAPOINTS if k in client._unconfirmed - client._probation and k in client._dp]
        lost, kept = (probation, plain) if rejected == "probation" else (plain, probation)
        inner = _ReadFake(bad={client._dp[lost[0]]})

        async def fake(endpoint: str, payload: dict) -> dict:
            resp = await inner(endpoint, payload)
            if resp["StatusCode"] != 0:
                resp["ExceptionData"] = {"ErrorCode": "EX_LO_SOMETHING_ELSE"}
            return resp

        client._post = fake
        client._clock = lambda: 1000.0
        sensors = await client.read_sensors()

        assert [k for k in kept if getattr(sensors, k) is None] == []
        assert all(getattr(sensors, k) is None for k in lost)

    async def _streak_client(self, failing: set[str], mode: str):
        """Client whose listed batches ('probation'/'unconfirmed') fail on every poll while ``state['on']``."""
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()
        probation = [k for k in _READ_DATAPOINTS if k in client._probation]
        plain = [k for k in _READ_DATAPOINTS if k in client._unconfirmed - client._probation and k in client._dp]
        lost = {client._dp[probation[0]] if b == "probation" else client._dp[plain[0]] for b in failing}
        inner = _ReadFake(bad=lost)
        state = {"on": True}

        async def fake(endpoint: str, payload: dict) -> dict:
            guids = [v["DatapointConfigId"] for v in payload["DatapointValues"]]
            if state["on"] and mode == "conn" and any(g in lost for g in guids):
                raise KermiConnectionError("HTTP 500")
            resp = await inner(endpoint, payload) if state["on"] else await _ReadFake()(endpoint, payload)
            if resp["StatusCode"] != 0:
                resp["ExceptionData"] = {"ErrorCode": "EX_LO_SOMETHING_ELSE"}
            return resp

        client._post = fake
        now = [1000.0]
        client._clock = lambda: now[0]

        async def poll() -> None:
            await client.read_sensors()
            now[0] += 60.0

        return client, state, poll

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["errorcode", "conn"])
    @pytest.mark.parametrize("failing", ["probation", "unconfirmed"])
    async def test_failure_streak_is_per_batch(self, failing, mode, caplog):
        caplog.set_level(logging.DEBUG)
        _client, _state, poll = await self._streak_client({failing}, mode)
        caplog.clear()
        for _ in range(4):
            await poll()
        extra = [r for r in caplog.records if "unconfirmed datapoints" in r.getMessage()]
        warnings = [r for r in extra if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert f"({failing})" in warnings[0].getMessage()
        assert not [r for r in extra if r.levelno == logging.INFO]
        assert len([r for r in extra if r.levelno == logging.DEBUG]) >= 3

    @pytest.mark.asyncio
    async def test_both_batches_failing_warn_once_each(self, caplog):
        caplog.set_level(logging.DEBUG)
        _client, _state, poll = await self._streak_client({"probation", "unconfirmed"}, "errorcode")
        caplog.clear()
        for _ in range(4):
            await poll()
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert sum("(probation)" in m for m in warnings) == 1
        assert sum("(unconfirmed)" in m for m in warnings) == 1

    @pytest.mark.asyncio
    async def test_batch_recovery_info_once(self, caplog):
        caplog.set_level(logging.DEBUG)
        client, state, poll = await self._streak_client({"probation"}, "errorcode")
        caplog.clear()
        await poll()
        await poll()
        state["on"] = False
        await poll()
        await poll()
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and "recovered" in r.getMessage()]
        assert len(infos) == 1
        assert "(probation)" in infos[0]
        assert client._extra_failing == set()
        caplog.clear()
        state["on"] = True
        await poll()
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "(probation)" in warnings[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "dt95s",
        [
            [_dt95(DEVICE_ID_PRO_DHW, 2), _dt95(DEVICE_ID_PRO_HEATING, 1), _dt95(DEVICE_ID_BUFFER, 1)],
            [_dt95(DEVICE_ID_PRO_DHW, None), _dt95(DEVICE_ID_PRO_HEATING, None)],
        ],
        ids=["two_heating_modules", "no_wizard_answer"],
    )
    async def test_cannot_identify_heating_module(self, dt95s, monkeypatch, caplog):
        dhw_identified = '"PowermoduleFunctionType":2' in str(dt95s[0].get("CustomProperties"))
        caplog.set_level(logging.INFO)
        self._alias_flow_temp(monkeypatch)
        devices = {"StatusCode": 0, "ResponseData": [DEVICES_RUBIN_PRO["ResponseData"][1], *dt95s]}
        client = self._client(devices)
        await client.connect()

        first = client._dtype_device[95]
        assert first == DEVICE_ID_PRO_DHW
        assert client._device_for("buffer_temp") == first
        assert client._device_for("heating_setpoint") == first
        assert client._dp["flow_temp_mk1"] == _DP["flow_temp_mk1"]  # HeatingCircuit_* not mapped
        assert client._device_for("flow_temp_mk1") == DEVICE_ID_PRO  # hardcoded GUID: primary device, as before
        # WEZ 2 status lives on the unidentified heating module: not mapped, keeps the hardcoded GUID. WEZ 1 status is
        # mapped only if the DHW module is identified. The GUID fallbacks are mapped; all mapped keys on probation.
        assert client._dp["wez2_status"] == _DP["wez2_status"]
        assert client._device_for("wez2_status") == DEVICE_ID_PRO
        if dhw_identified:
            assert client._device_for("wez1_status") == DEVICE_ID_PRO_DHW
            assert client._probation == {"wez1_status", "global_alarm", "temp_spread"}
        else:
            assert client._dp["wez1_status"] == _DP["wez1_status"]
            assert client._probation == {"global_alarm", "temp_spread"}
        heating_count = sum(1 for d in dt95s if '"PowermoduleFunctionType":1' in str(d.get("CustomProperties")))
        msgs = [r.getMessage() for r in caplog.records if AMBIGUOUS_INFO in r.getMessage()]
        assert msgs == [
            f"Kermi: {AMBIGUOUS_INFO} ({heating_count} found among {len(dt95s)}) — not mapping HeatingCircuit_* datapoints"
        ]
        assert all(r.levelno == logging.INFO for r in caplog.records if AMBIGUOUS_INFO in r.getMessage())

    @pytest.mark.asyncio
    async def test_cannot_identify_dhw_module(self):
        # Heating module identified, DHW module has no WizardAnswer: WEZ 1 status (a "Twe" WKN) is not mapped, as a
        # value read from the heating module would be wrong; WEZ 2 status still goes to the heating module.
        devices = {
            "StatusCode": 0,
            "ResponseData": [
                DEVICES_RUBIN_PRO["ResponseData"][1],
                _dt95(DEVICE_ID_PRO_DHW, None),
                _dt95(DEVICE_ID_PRO_HEATING, 1),
            ],
        }
        client = self._client(devices)
        await client.connect()

        assert client._dp["wez1_status"] == _DP["wez1_status"]
        assert client._device_for("wez1_status") == DEVICE_ID_PRO
        assert "wez1_status" not in client._probation
        assert client._device_for("wez2_status") == DEVICE_ID_PRO_HEATING
        assert "wez2_status" in client._probation

    @pytest.mark.asyncio
    async def test_single_dt95_unchanged(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        self._alias_flow_temp(monkeypatch)
        client = self._client(DEVICES_RUBIN, CONFIGS_RUBIN_DT95, CONFIGS_RUBIN_DT97)
        await client.connect()

        routing = {k: client._device_for(k) for k in client._dp}
        assert routing == {**GOLDEN_RUBIN, **REROUTED_RUBIN}
        assert client._probation == set()
        assert not [r for r in caplog.records if AMBIGUOUS_INFO in r.getMessage()]

    @pytest.mark.asyncio
    async def test_split_dt95_golden(self, caplog):
        caplog.set_level(logging.INFO)
        client = self._client(DEVICES_RUBIN_SPLIT, CONFIGS_RUBIN_DT95, CONFIGS_RUBIN_DT97)
        await client.connect()

        routing = {k: client._device_for(k) for k in client._dp}
        assert routing == {**GOLDEN_RUBIN_SPLIT, **REROUTED_RUBIN_SPLIT}
        assert client._probation == set()
        assert not [r for r in caplog.records if AMBIGUOUS_INFO in r.getMessage()]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "guid", "device", "probation"),
        [
            ("outside_temp", "777c1a8e-ec1c-4a15-9bcc-4ec5b8e0e4f4", DEVICE_ID_PRO, False),
            ("flow_temp_mk1", "9794d5c9-413c-45ec-a04c-f465d5ff63a0", DEVICE_ID_PRO_HEATING, True),
            ("setpoint_mk1", "3cffd21e-a1af-4d46-ac24-1c10f97c1b94", DEVICE_ID_PRO_HEATING, True),
            ("wez1_status", "664d6732-6c83-4717-acc4-af1e1aa7964b", DEVICE_ID_PRO_DHW, True),
            ("wez2_status", "ec8f599b-0141-49f2-83b6-31e4583c690c", DEVICE_ID_PRO_HEATING, True),
        ],
    )
    async def test_rubin_pro_aliases_resolve(self, key, guid, device, probation):
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()

        assert client._dp[key] == guid
        assert client._device_for(key) == device
        assert (key in client._probation) is probation
        assert (key in client._unconfirmed) is probation

    @pytest.mark.asyncio
    async def test_outside_temp_routes_to_dt97(self):
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()

        assert client._dp_dtype["outside_temp"] == 97  # GUID is in both catalogues; DT97 is processed last
        assert client._device_for("outside_temp") == client._dtype_device[97]

    @pytest.mark.asyncio
    async def test_classic_wkn_wins_over_alias(self):
        dt95 = _cfg(
            [
                ("HP_MK1IstTemp", "11111111-1111-1111-1111-111111111111"),
                ("HeatingCircuit_TemperatureActualValue", "9794d5c9-413c-45ec-a04c-f465d5ff63a0"),
            ]
        )
        client = self._client(DEVICES_RUBIN_PRO, dt95=dt95)
        await client.connect()

        assert client._dp["flow_temp_mk1"] == "11111111-1111-1111-1111-111111111111"
        assert "flow_temp_mk1" not in client._probation

    def test_no_alias_for_writable_controls(self):
        banned = {
            "HeatingCircuit_EnergyMode",
            "HeatingCircuit_TemperatureAdjust",
            "BufferSystem_BivalenceControlTwe",
            "BufferSystem_BivalenceControlHeating",
        }
        assert not banned & {w for wkns in _DP_TO_WKN.values() for w in wkns}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["energy_mode_mk1", "heating_curve_shift_mk1", "wez1_betriebsart", "dhw_setpoint"])
    async def test_writable_keys_never_rerouted_to_heating_module(self, key, monkeypatch):
        baseline = self._client(DEVICES_RUBIN_PRO)
        await baseline.connect()
        before = baseline._device_for(key)

        monkeypatch.setitem(_DP_TO_WKN, key, [*_DP_TO_WKN[key], HEATING_CIRCUIT_ALIAS])
        client = self._client(DEVICES_RUBIN_PRO)
        await client.connect()

        assert client._device_for(key) == before
        assert client._dp[key] == baseline._dp[key]

    @pytest.mark.asyncio
    async def test_probation_reset_on_reconnect(self):
        # Second connect: GetAllDevices answers, but the catalogue fetch fails — nothing may survive from the first.
        session = _FakeSession(
            post=[
                _mock_response(LOGIN_OK),
                _mock_response(CONFIGS_RUBIN_PRO_DT95),
                _mock_response(CONFIGS_RUBIN_PRO_DT97),
                _mock_response(LOGIN_OK),
            ],
            get=[_mock_response(DEVICES_RUBIN_PRO), _mock_response(DEVICES_RUBIN_PRO)],
        )
        client = _client_with_session(session)
        await client.connect()
        assert client._probation

        await client.connect()

        assert client._probation == set()
        assert client._unconfirmed == set()
        assert client._device_for("buffer_temp") == DEVICE_ID_PRO


ALT_GLOBAL_ALARM = "87d40d2b-e363-42bf-b25c-7deeeb2082c2"
ALT_TEMP_SPREAD = "ea96c7b8-0040-44f0-a332-a9815e7d4061"


class TestAltGuidFallback:
    """Datapoints without a WKN fall back to a known GUID the catalogue lists (reporter's DT97)."""

    @staticmethod
    def _client(dt97: dict = CONFIGS_RUBIN_PRO_DT97) -> KermiClient:
        return TestRubinProMappings._client(DEVICES_RUBIN_PRO, dt97=dt97)

    @pytest.mark.asyncio
    async def test_alt_guid_applied_when_hardcoded_missing(self):
        assert "temp_spread" not in _DP
        client = self._client()
        await client.connect()

        assert client._dp["global_alarm"] == ALT_GLOBAL_ALARM
        assert client._dp["temp_spread"] == ALT_TEMP_SPREAD
        for key in ("global_alarm", "temp_spread"):
            assert client._dp_dtype[key] == 97
            assert client._device_for(key) == DEVICE_ID_PRO
            assert key in client._probation
            assert key in client._unconfirmed

    @pytest.mark.asyncio
    async def test_alt_guid_not_applied_when_hardcoded_listed(self):
        listed = _cfg([(None, _DP["global_alarm"]), (None, ALT_GLOBAL_ALARM)])
        client = self._client(dt97=listed)
        await client.connect()

        assert client._dp["global_alarm"] == _DP["global_alarm"]
        assert "global_alarm" not in client._probation

    @pytest.mark.asyncio
    async def test_alt_guid_not_applied_on_collision(self, monkeypatch):
        monkeypatch.setitem(_DP, "scop", ALT_GLOBAL_ALARM)  # another key already holds the alt GUID
        client = self._client()
        await client.connect()

        assert client._dp["global_alarm"] == _DP["global_alarm"]
        assert "global_alarm" not in client._probation
        assert client._dp["temp_spread"] == ALT_TEMP_SPREAD  # the other key is unaffected

    @pytest.mark.asyncio
    async def test_alt_guid_ignored_when_catalogue_unhealthy(self):
        client = self._client(dt97=CONFIGS_EMPTY)
        await client.connect()

        assert client._dp["global_alarm"] == _DP["global_alarm"]
        assert "temp_spread" not in client._dp
        assert not client._probation & {"global_alarm", "temp_spread"}

    @pytest.mark.asyncio
    async def test_fallback_values_reach_sensors(self, caplog):
        caplog.set_level(logging.INFO)
        client = self._client()
        await client.connect()
        fake = _ReadFake(values={ALT_TEMP_SPREAD: 4.5, ALT_GLOBAL_ALARM: False})
        client._post = fake

        sensors = await client.read_sensors()

        assert sensors.temp_spread == 4.5
        assert sensors.global_alarm is False
        assert ALT_TEMP_SPREAD in fake.sent[1]  # probation: read in the separate batch
        assert ALT_TEMP_SPREAD not in fake.sent[0]
        assert [r for r in caplog.records if "2 by GUID fallback" in r.getMessage()]


# ── Robustness: malformed replies and concurrent (re)connects ──────────────────


def _bad_json_response(exc: Exception) -> MagicMock:
    cm = _mock_response({})
    cm.__aenter__.return_value.json = AsyncMock(side_effect=exc)
    return cm


class TestMalformedReplies:
    """A reply that cannot be used is a KermiConnectionError, so the poll reports it instead of dying silently."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["post", "get", "login"])
    @pytest.mark.parametrize(
        "reply",
        [
            lambda: _bad_json_response(json.JSONDecodeError("Expecting value", "", 0)),
            lambda: _mock_response(None),
            lambda: _mock_response(["not", "an", "object"]),
        ],
        ids=["bad-json", "empty", "list"],
    )
    async def test_unusable_body_is_a_connection_error(self, method, reply):
        client = _client_with_session(_FakeSession(post=[reply()], get=[reply()]))
        with pytest.raises(KermiConnectionError):
            if method == "post":
                await client._post("Endpoint", {})
            elif method == "get":
                await client._get("Endpoint")
            else:
                await client._login()

    @pytest.mark.asyncio
    async def test_unusable_body_after_relogin_is_a_connection_error(self):
        replies = [_mock_response({}, status=401), _mock_response(LOGIN_OK), _mock_response(None)]
        client = _client_with_session(_FakeSession(post=replies))
        with pytest.raises(KermiConnectionError):
            await client._post("Endpoint", {})

    @pytest.mark.asyncio
    async def test_missing_device_list_is_a_connection_error(self):
        session = _FakeSession(post=[_mock_response(LOGIN_OK)], get=[_mock_response({"ResponseData": None})])
        client = _client_with_session(session)
        with pytest.raises(KermiConnectionError):
            await client.connect()

    @pytest.mark.asyncio
    async def test_close_closes_the_session_when_logout_returns_garbage(self):
        session = _FakeSession(post=[_bad_json_response(json.JSONDecodeError("Expecting value", "", 0))])
        client = _client_with_session(session)
        await client.close()
        assert session.closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["---", {}, float("inf")], ids=["text", "object", "inf"])
    async def test_unparseable_value_costs_only_its_own_sensor(self, bad):
        body = _make_read_response({"hp_state": bad, "hot_water_temp": 50.3, "energy_mode_mk1": 1})
        client = _client_with_session(_FakeSession(post=[_mock_response(body)]), device_id=DEVICE_ID)
        client._connected = True
        sensors = await client.read_sensors()
        assert sensors.hp_state is None
        assert sensors.hot_water_temp == pytest.approx(50.3)
        assert sensors.energy_mode_mk1 is EnergyMode.ECO


class TestConcurrentConnect:
    @pytest.mark.asyncio
    async def test_concurrent_callers_connect_once(self):
        client = _client_with_session(MagicMock(closed=False), device_id=DEVICE_ID)
        calls = 0

        async def _connect():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            client._connected = True

        client.connect = _connect
        await asyncio.gather(client._ensure_connected(), client._ensure_connected())
        assert calls == 1

    @pytest.mark.asyncio
    async def test_call_during_a_relogin_waits_instead_of_reconnecting(self):
        """A full connect() resets the resolved GUIDs, so it must not run beside a session refresh."""
        client = _client_with_session(MagicMock(closed=False), device_id=DEVICE_ID)
        client._connected = True
        client.connect = AsyncMock()

        async def _slow_login():
            await asyncio.sleep(0.01)

        client._login = _slow_login
        relogin = asyncio.create_task(client._relogin(0))
        await asyncio.sleep(0)
        assert client._connected is False
        await asyncio.wait_for(client._ensure_connected(), timeout=1)
        await relogin
        client.connect.assert_not_awaited()
        assert client._connected is True

    @pytest.mark.asyncio
    async def test_connect_runs_after_a_failed_relogin(self):
        client = _client_with_session(MagicMock(closed=False), device_id=DEVICE_ID)
        client._connected = True
        client.connect = AsyncMock()

        async def _failing_login():
            await asyncio.sleep(0.01)
            raise KermiConnectionError("down")

        client._login = _failing_login
        relogin = asyncio.create_task(client._relogin(0))
        await asyncio.sleep(0)
        await asyncio.wait_for(client._ensure_connected(), timeout=1)
        with pytest.raises(KermiConnectionError):
            await relogin
        client.connect.assert_awaited_once()


class TestGetRelogin:
    """Module docstring: all I/O methods re-authenticate automatically if the session has expired."""

    @pytest.mark.asyncio
    async def test_get_retries_once_after_a_401(self):
        session = _FakeSession(
            get=[_mock_response({}, status=401), _mock_response(DEVICES_RESPONSE)], post=[_mock_response(LOGIN_OK)]
        )
        client = _client_with_session(session)
        assert await client._get("Device/GetAllDevices") == DEVICES_RESPONSE["ResponseData"]

    @pytest.mark.asyncio
    async def test_get_raises_auth_error_when_the_relogin_is_rejected(self):
        session = _FakeSession(get=[_mock_response({}, status=401)], post=[_mock_response(LOGIN_FAIL)])
        with pytest.raises(KermiAuthError):
            await _client_with_session(session)._get("Device/GetAllDevices")

    @pytest.mark.asyncio
    async def test_relogin_during_connect_does_not_mark_it_finished(self):
        """Other callers must keep waiting until connect() has resolved the GUIDs."""
        client = _client_with_session(_FakeSession(post=[_mock_response(LOGIN_OK), _mock_response(LOGIN_OK)]))
        seen = []

        async def _get(endpoint):
            await client._relogin(client._login_epoch)
            seen.append(client._connected)
            return DEVICES_RESPONSE["ResponseData"]

        client._get = _get
        client._resolve_guids = AsyncMock()
        await client.connect()
        assert seen == [False]
        assert client._connected is True


class TestConnectFailures:
    @pytest.mark.asyncio
    async def test_queued_relogin_restores_the_connection_after_a_failed_one(self):
        client = _client_with_session(MagicMock(closed=False), device_id=DEVICE_ID)
        client._connected = True
        results = [KermiConnectionError("timeout"), None]

        async def _login():
            await asyncio.sleep(0)
            if (exc := results.pop(0)) is not None:
                raise exc

        client._login = _login
        first, second = await asyncio.gather(client._relogin(0), client._relogin(0), return_exceptions=True)
        assert isinstance(first, KermiConnectionError)
        assert second is None
        assert client._connected is True

    @pytest.mark.asyncio
    async def test_waiting_callers_share_a_failed_connect(self):
        """Otherwise each caller in the queue waits for its own timeout while the x-center is down."""
        client = _client_with_session(MagicMock(closed=False), device_id=DEVICE_ID)
        calls = 0

        async def _connect():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            raise KermiConnectionError("down")

        client.connect = _connect
        results = await asyncio.gather(*(client._ensure_connected() for _ in range(5)), return_exceptions=True)
        assert [type(r) for r in results] == [KermiConnectionError] * 5
        assert calls == 1
        with pytest.raises(KermiConnectionError):
            await client._ensure_connected()  # a later call tries again
        assert calls == 2

    @pytest.mark.asyncio
    async def test_waiting_caller_does_not_reconnect_after_close(self):
        client = _client_with_session(MagicMock(closed=True), device_id=DEVICE_ID)
        client.connect = AsyncMock()
        await client._connect_lock.acquire()
        waiting = asyncio.create_task(client._ensure_connected())
        await asyncio.sleep(0)
        await client.close()
        client._connect_lock.release()
        with pytest.raises(KermiConnectionError):
            await waiting
        client.connect.assert_not_awaited()


class TestNonFiniteValues:
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_value_is_none(self, value):
        """A 0.0 or "nan" on an energy counter would distort the energy statistics."""
        client = KermiClient("192.168.1.121", "pw")
        keys = ("lifetime_electricity_kwh", "hp_state", "evu_status", "hot_water_temp")
        items = [{"DatapointConfigId": _DP[k], "Value": value} for k in keys[:3]]
        items.append({"DatapointConfigId": _DP["hot_water_temp"], "Value": 48.5})
        sensors = client._parse_sensors({"ResponseData": items})
        assert [getattr(sensors, k) for k in keys] == [None, None, None, 48.5]


class TestCatalogueRetry:
    """A device type whose catalogue could not be read is asked again, without a reconnect."""

    FAIL = "fail"
    ERROR = {"StatusCode": 1, "ResponseData": None}
    EMPTY = {"StatusCode": 0, "ResponseData": []}

    async def _client(self, **answers):
        """Rubin client; answers = {"dt97": ..., "dt95": ...}, changeable during the test."""
        client = KermiClient("192.168.1.121", "pw")
        self.now = 1000.0
        self.calls = []
        self.answers = {"dt97": CONFIGS_RUBIN_DT97, "dt95": CONFIGS_RUBIN_DT95, **answers}
        client._clock = lambda: self.now
        client._session = MagicMock(closed=False)
        client._login = AsyncMock()

        async def _get(endpoint):
            self.calls.append(endpoint)
            return DEVICES_RUBIN["ResponseData"]

        async def _post(endpoint, payload):
            if endpoint != "Datapoint/GetConfigsByDeviceType":
                return {"StatusCode": 0, "ResponseData": []}
            name = f"dt{payload['DeviceType']}"
            self.calls.append(name)
            if self.answers[name] == self.FAIL:
                raise KermiConnectionError("timeout")
            return self.answers[name]

        client._get, client._post = _get, _post
        await client.connect()
        self.calls.clear()
        return client

    async def _poll_at(self, client, seconds):
        self.now = 1000.0 + seconds
        self.calls.clear()
        await client.read_sensors_raw()
        return self.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [FAIL, ERROR])
    async def test_failed_catalogue_is_read_again_after_an_hour(self, answer):
        client = await self._client(dt97=answer)
        assert client._dp["cop"] == _DP["cop"]
        self.answers["dt97"] = CONFIGS_RUBIN_DT97
        assert await self._poll_at(client, 3599) == []
        assert await self._poll_at(client, 3600) == ["dt97"]  # no login, no device list, no other type
        assert client._dp["cop"] == "76b2a146-4cd6-477c-bf22-e420eeb51253"
        assert client._device_for("cop") == DEVICE_ID_RUBIN
        assert client._login.await_count == 1
        assert await self._poll_at(client, 90000) == []

    @pytest.mark.asyncio
    async def test_a_failed_retry_changes_nothing_and_waits_longer(self):
        client = await self._client(dt97=self.FAIL)
        dp = client._dp
        due = []
        for hour in range(1, 60):
            if await self._poll_at(client, hour * 3600):
                due.append(hour)
        assert due == [1, 3, 7, 15, 31, 55]  # doubling, at most a day apart
        assert client._dp is dp and client._connected

    @pytest.mark.asyncio
    async def test_the_working_type_keeps_its_addresses(self):
        client = await self._client(dt97=self.FAIL)
        self.answers |= {"dt97": CONFIGS_RUBIN_DT97, "dt95": self.FAIL}
        await self._poll_at(client, 3600)
        assert client._dp["dhw_setpoint"] == "8f7dd1c6-8e9c-4699-8d6e-3f561d947df4"
        assert client._device_for("dhw_setpoint") == DEVICE_ID_BUFFER

    @pytest.mark.asyncio
    async def test_empty_catalogue_is_not_retried(self):
        client = await self._client(dt97=self.EMPTY)
        assert await self._poll_at(client, 90000) == []

    @pytest.mark.asyncio
    async def test_a_rejected_login_during_the_retry_is_no_error(self):
        client = await self._client(dt97=self.FAIL)

        async def _post(endpoint, _payload):
            if endpoint == "Datapoint/GetConfigsByDeviceType":
                raise KermiAuthError("rejected")
            return {"StatusCode": 0, "ResponseData": []}

        client._post = _post
        await self._poll_at(client, 3600)
        assert client._dp["cop"] == _DP["cop"]

    @pytest.mark.asyncio
    async def test_a_late_answer_is_dropped_after_a_reconnect_or_close(self):
        for change in ("reconnect", "close"):
            client = await self._client(dt97=self.FAIL)
            inner = client._post

            async def _post(endpoint, payload, client=client, inner=inner, change=change):
                if endpoint == "Datapoint/GetConfigsByDeviceType":
                    if change == "close":
                        client._closed = True
                    else:
                        client._devices = list(client._devices)
                return await inner(endpoint, payload)

            client._post = _post
            self.answers["dt97"] = CONFIGS_RUBIN_DT97
            await self._poll_at(client, 3600)
            assert client._dp["cop"] == _DP["cop"], change
