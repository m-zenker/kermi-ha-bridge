"""Tests for the kermi_bridge AppDaemon app.

All HTTP calls are mocked; no live device needed.
appdaemon is installed but KermiBridge is instantiated via __new__ to avoid
AppDaemon's infrastructure __init__. Hass methods are monkey-patched per instance.
"""

from __future__ import annotations

import asyncio
import json as _json
import sys
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import yaml


# Stub appdaemon before importing kermi_bridge (not installed in test env).
# Use types.ModuleType (not MagicMock) so attribute access is plain and
# our _FakeHass class survives without being shadowed by auto-mock creation.
class _FakeHass:
    """Minimal stand-in for appdaemon.plugins.hass.hassapi.Hass in tests."""


_hassapi_mod = types.ModuleType("appdaemon.plugins.hass.hassapi")
_hassapi_mod.Hass = _FakeHass
sys.modules["appdaemon"] = types.ModuleType("appdaemon")
sys.modules["appdaemon.plugins"] = types.ModuleType("appdaemon.plugins")
sys.modules["appdaemon.plugins.hass"] = types.ModuleType("appdaemon.plugins.hass")
sys.modules["appdaemon.plugins.hass.hassapi"] = _hassapi_mod

from kermi_bridge.kermi_bridge import _ALL_SENSOR_ENTITIES, KermiBridge  # noqa: E402
from kermi_bridge.kermi_client import (  # noqa: E402
    EnergyMode,
    KermiAuthError,
    KermiConnectionError,
    KermiError,
    KermiReadError,
    KermiSensors,
    KermiWriteError,
    WezMode,
)

# ── Helpers ───────────────────────────────────────────────────────────────────

MINIMAL_KB_CONFIG = {
    "kermi_bridge": {
        "host": "192.168.1.100",
        "password": "test1234",
        "poll_interval_s": 30,
        "max_failures": 3,
        "timeout_s": 10,
        "circuits": ["MK1", "MK2"],
    }
}


def _make_sensors(**overrides) -> KermiSensors:
    defaults = dict(
        outside_temp=5.0,
        outside_temp_avg=4.5,
        flow_temp_mk1=35.0,
        flow_temp_mk2=33.0,
        hot_water_temp=55.0,
        buffer_temp=40.0,
        heating_setpoint=20.0,
        compressor_power_kw=1.5,
        heating_output_kw=4.5,
        cop=3.0,
        cop_heating_avg=3.1,
        scop=3.5,
        lifetime_electricity_kwh=1000.0,
        lifetime_heat_kwh=3500.0,
        electricity_heating_kwh=800.0,
        electricity_dhw_kwh=200.0,
        hp_state=1,
        smart_grid_status=0,
        evu_status=False,
        energy_mode_mk1=EnergyMode.NORMAL,
        energy_mode_mk2=EnergyMode.NORMAL,
        energy_mode_hk=EnergyMode.ECO,
        wez1_status=1,
        wez1_operating_hours=786.0,
        wez1_betriebsart=WezMode.AUTO,
        wez2_status=0,
        wez2_operating_hours=0.0,
        wez2_betriebsart=WezMode.AUTO,
        wp_return_temp=38.5,
        wp_flow_temp_lc=42.1,
        cop_heating_live=3.8,
        cop_dhw_live=None,  # intentionally None to test unavailable path
        global_alarm=False,
        alarm_number=0,
        fan_power=12.0,
    )
    defaults.update(overrides)
    return KermiSensors(**defaults)


def _make_bridge_instance(config_path: str, extra_args: dict | None = None) -> KermiBridge:
    """Create a KermiBridge without calling Hass.__init__."""
    b = KermiBridge.__new__(KermiBridge)
    b.args = {"em_config_path": config_path, **(extra_args or {})}

    # Tracking collections
    b.set_state_calls: list = []
    b.call_service_calls: list = []
    b.listen_event_calls: list = []
    b.registered_services: dict = {}
    b.run_every_calls: list = []
    b.fire_event_calls: list = []
    b._log_output: list = []

    # Monkey-patch Hass methods
    def _set_state(entity_id, **kwargs):
        b.set_state_calls.append({"entity_id": entity_id, **kwargs})

    def _call_service(service, **kwargs):
        b.call_service_calls.append({"service": service, **kwargs})

    def _listen_event(callback, event, **kwargs):
        b.listen_event_calls.append({"callback": callback, "event": event, **kwargs})

    def _register_service(name, callback):
        b.registered_services[name] = callback

    def _run_every(callback, start, interval, **kwargs):
        b.run_every_calls.append({"callback": callback, "start": start, "interval": interval})
        return "mock-handle"

    def _fire_event(event, **kwargs):
        b.fire_event_calls.append({"event": event, **kwargs})

    def _log(msg, level="INFO"):
        b._log_output.append(f"[{level}] {msg}")

    b.set_state = _set_state
    b.call_service = _call_service
    b.listen_event = _listen_event
    b.register_service = _register_service
    b.run_every = _run_every
    b.fire_event = _fire_event
    b.log = _log

    return b


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.read_sensors = AsyncMock(return_value=_make_sensors())
    client.read_values = AsyncMock(return_value={})
    client.read_control = AsyncMock(return_value={})
    client.set_energy_mode = AsyncMock()
    client.set_dhw_setpoint = AsyncMock()
    client.set_dhw_oneshot_setpoint = AsyncMock()
    client.trigger_dhw_oneshot = AsyncMock()
    client.set_quiet_mode = AsyncMock()
    client.set_heating_curve_shift = AsyncMock()
    client.set_wez_mode = AsyncMock()
    client.close = AsyncMock()
    return client


@pytest.fixture
def bridge(tmp_path, mock_client):
    """Initialized KermiBridge with mocked KermiClient and all Hass methods."""
    cfg_path = tmp_path / "kermi_bridge.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_KB_CONFIG), encoding="utf-8")

    b = _make_bridge_instance(str(cfg_path))

    with patch("kermi_bridge.kermi_bridge.KermiClient", return_value=mock_client):
        asyncio.run(b.initialize())

    return b


# ── TestInitialize ────────────────────────────────────────────────────────────


class TestInitialize:
    def test_run_every_scheduled(self, bridge):
        assert len(bridge.run_every_calls) == 1
        call = bridge.run_every_calls[0]
        assert call["interval"] == 30
        assert call["start"] == "now"

    def test_all_services_registered(self, bridge):
        expected = [
            "kermi_bridge/set_energy_mode",
            "kermi_bridge/set_dhw_setpoint",
            "kermi_bridge/set_dhw_oneshot_setpoint",
            "kermi_bridge/trigger_dhw_oneshot",
            "kermi_bridge/set_quiet_mode",
            "kermi_bridge/set_heating_curve_shift",
            "kermi_bridge/set_wez_mode",
            "kermi_bridge/refresh",
        ]
        for svc in expected:
            assert svc in bridge.registered_services, f"Missing service: {svc}"

    def test_config_error_aborts_init(self, tmp_path):
        b = _make_bridge_instance(str(tmp_path / "nonexistent.yaml"))
        asyncio.run(b.initialize())
        assert any("config error" in msg.lower() for msg in b._log_output)
        assert b.run_every_calls == []

    def test_info_log_on_success(self, bridge):
        assert any("[INFO]" in msg for msg in bridge._log_output)


# ── TestPollSuccess ───────────────────────────────────────────────────────────


class TestPollSuccess:
    def test_status_ok(self, bridge, mock_client):
        asyncio.run(bridge._poll({}))
        status = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_bridge_status"]
        assert status[-1]["state"] == "ok"

    def test_all_entities_published(self, bridge, mock_client):
        asyncio.run(bridge._poll({}))
        published = {c["entity_id"] for c in bridge.set_state_calls}
        for eid in _ALL_SENSOR_ENTITIES:
            assert eid in published, f"Missing entity: {eid}"

    def test_temperature_value(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(outside_temp=7.5)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_outside_temp"]
        assert calls[-1]["state"] == "7.5"

    def test_consecutive_failures_reset(self, bridge, mock_client):
        bridge._consecutive_failures = 2
        asyncio.run(bridge._poll({}))
        assert bridge._consecutive_failures == 0

    def test_evu_binary_sensor_off(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(evu_status=False)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_evu_lock"]
        assert calls[-1]["state"] == "off"

    def test_evu_binary_sensor_on(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(evu_status=True)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_evu_lock"]
        assert calls[-1]["state"] == "on"

    def test_energy_mode_name_and_int(self, bridge, mock_client):
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_energy_mode_mk1"]
        assert calls[-1]["state"] == "NORMAL"
        assert calls[-1]["attributes"]["mode_int"] == int(EnergyMode.NORMAL)

    def test_split_electricity_sensors_published_with_energy_attrs(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(
            electricity_heating_kwh=8886.0, electricity_dhw_kwh=1282.0
        )
        asyncio.run(bridge._poll({}))
        for entity_id, expected_value in [
            ("sensor.kermi_electricity_heating_kwh", "8886.0"),
            ("sensor.kermi_electricity_dhw_kwh", "1282.0"),
        ]:
            calls = [c for c in bridge.set_state_calls if c["entity_id"] == entity_id]
            assert calls, f"{entity_id} not published"
            last = calls[-1]
            assert last["state"] == expected_value
            attrs = last["attributes"]
            assert attrs["device_class"] == "energy"
            assert attrs["state_class"] == "total_increasing"
            assert attrs["unit_of_measurement"] == "kWh"

    def test_wez1_status_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wez1_status=1)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wez1_status"]
        assert calls[-1]["state"] == "1"

    def test_wez1_operating_hours_published_with_attrs(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wez1_operating_hours=786.5)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wez1_operating_hours"]
        assert calls[-1]["state"] == "786.5"
        assert calls[-1]["attributes"]["state_class"] == "total_increasing"
        assert calls[-1]["attributes"]["unit_of_measurement"] == "h"

    def test_wez1_betriebsart_state_and_mode_int(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wez1_betriebsart=WezMode.BOTH)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wez1_betriebsart"]
        assert calls[-1]["state"] == "BOTH"
        assert calls[-1]["attributes"]["mode_int"] == int(WezMode.BOTH)

    def test_wez2_none_betriebsart_becomes_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wez2_betriebsart=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wez2_betriebsart"]
        assert calls[-1]["state"] == "unavailable"

    def test_wez2_status_zero_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wez2_status=0)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wez2_status"]
        assert calls[-1]["state"] == "0"

    def test_status_attributes_present(self, bridge, mock_client):
        asyncio.run(bridge._poll({}))
        status = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_bridge_status"]
        attrs = status[-1]["attributes"]
        assert "last_poll" in attrs
        assert "consecutive_failures" in attrs
        assert attrs["poll_interval_s"] == 30

    def test_wp_return_temp_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wp_return_temp=38.5)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wp_return_temp"]
        assert calls[-1]["state"] == "38.5"

    def test_wp_flow_temp_lc_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(wp_flow_temp_lc=42.1)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_wp_flow_temp_lc"]
        assert calls[-1]["state"] == "42.1"

    def test_cop_heating_live_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(cop_heating_live=3.8)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_cop_heating_live"]
        assert calls[-1]["state"] == "3.8"

    def test_cop_dhw_live_none_becomes_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(cop_dhw_live=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_cop_dhw_live"]
        assert calls[-1]["state"] == "unavailable"


# ── TestPollPartial ───────────────────────────────────────────────────────────


class TestPollPartial:
    def test_none_float_becomes_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(outside_temp=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_outside_temp"]
        assert calls[-1]["state"] == "unavailable"

    def test_none_evu_becomes_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(evu_status=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_evu_lock"]
        assert calls[-1]["state"] == "unavailable"

    def test_none_energy_mode_becomes_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(energy_mode_mk1=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_energy_mode_mk1"]
        assert calls[-1]["state"] == "unavailable"

    def test_non_none_sensors_still_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(outside_temp=None, cop=5.0)
        asyncio.run(bridge._poll({}))
        cop_calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_cop"]
        assert cop_calls[-1]["state"] == "5.0"


# ── TestPollConnError ─────────────────────────────────────────────────────────


class TestPollConnError:
    def test_status_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_bridge_status"]
        assert calls[-1]["state"] == "unavailable"

    def test_failure_counter_increments(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        assert bridge._consecutive_failures == 1

    def test_no_event_before_max_failures(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        assert bridge.fire_event_calls == []

    def test_polling_remains_active(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        assert bridge._auth_retry_at is None


# ── TestPollAuthError ─────────────────────────────────────────────────────────


class TestPollAuthError:
    def test_status_auth_error(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("bad password")
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_bridge_status"]
        assert calls[-1]["state"] == "auth_error"

    def test_all_sensors_unavailable(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("bad password")
        asyncio.run(bridge._poll({}))
        for eid in _ALL_SENSOR_ENTITIES:
            entity_calls = [c for c in bridge.set_state_calls if c["entity_id"] == eid]
            assert entity_calls and entity_calls[-1]["state"] == "unavailable", f"{eid} not marked unavailable"

    def test_auth_error_event_fired(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("bad password")
        asyncio.run(bridge._poll({}))
        events = [e for e in bridge.fire_event_calls if e["event"] == "kermi_bridge_auth_error"]
        assert len(events) == 1

    def test_polling_pauses(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("bad password")
        asyncio.run(bridge._poll({}))
        assert bridge._auth_retry_at is not None

    def test_subsequent_poll_is_noop(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("bad password")
        asyncio.run(bridge._poll({}))
        bridge.set_state_calls.clear()
        asyncio.run(bridge._poll({}))
        assert bridge.set_state_calls == []


# ── TestRecovery ──────────────────────────────────────────────────────────────


class TestRecovery:
    def test_failures_reset_after_success(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        assert bridge._consecutive_failures == 1

        mock_client.read_sensors.side_effect = None
        mock_client.read_sensors.return_value = _make_sensors()
        asyncio.run(bridge._poll({}))
        assert bridge._consecutive_failures == 0

    def test_status_ok_after_recovery(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        asyncio.run(bridge._poll({}))
        mock_client.read_sensors.side_effect = None
        mock_client.read_sensors.return_value = _make_sensors()
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_bridge_status"]
        assert calls[-1]["state"] == "ok"


# ── TestMaxFailures ───────────────────────────────────────────────────────────


class TestMaxFailures:
    def test_event_fired_exactly_at_max_failures(self, bridge, mock_client):
        # max_failures = 3 in MINIMAL_KB_CONFIG
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        for _ in range(3):
            asyncio.run(bridge._poll({}))
        events = [e for e in bridge.fire_event_calls if e["event"] == "kermi_bridge_connection_error"]
        assert len(events) == 1

    def test_event_not_fired_again_beyond_max(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        for _ in range(6):
            asyncio.run(bridge._poll({}))
        events = [e for e in bridge.fire_event_calls if e["event"] == "kermi_bridge_connection_error"]
        # Event fires once at failure #3, never again
        assert len(events) == 1

    def test_event_not_fired_before_max_failures(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        for _ in range(2):
            asyncio.run(bridge._poll({}))
        assert bridge.fire_event_calls == []


# ── TestSetEnergyMode ─────────────────────────────────────────────────────────


class TestSetEnergyMode:
    def test_calls_client_with_mode(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "COMFORT"}))
        mock_client.set_energy_mode.assert_called_once_with(EnergyMode.COMFORT, ["MK1", "MK2"])

    def test_custom_circuits(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "ECO", "circuits": ["HK"]}))
        mock_client.set_energy_mode.assert_called_once_with(EnergyMode.ECO, ["HK"])

    def test_unknown_mode_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "TURBO"}))
        mock_client.set_energy_mode.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_client_exception_logs_error(self, bridge, mock_client):
        mock_client.set_energy_mode.side_effect = Exception("device busy")
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "NORMAL"}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_case_insensitive_mode(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "eco"}))
        mock_client.set_energy_mode.assert_called_once_with(EnergyMode.ECO, ["MK1", "MK2"])

    def test_empty_circuits_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "NORMAL", "circuits": []}))
        mock_client.set_energy_mode.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── TestSetDhwSetpoint ────────────────────────────────────────────────────────


class TestSetDhwSetpoint:
    def test_calls_client_with_correct_temp(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 55.0}))
        mock_client.set_dhw_setpoint.assert_called_once_with(55.0)

    def test_out_of_range_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 100.0}))
        mock_client.set_dhw_setpoint.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_missing_temperature_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {}))
        mock_client.set_dhw_setpoint.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_boundary_zero_calls_client(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 0.0}))
        mock_client.set_dhw_setpoint.assert_called_once_with(0.0)

    def test_boundary_85_calls_client(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 85.0}))
        mock_client.set_dhw_setpoint.assert_called_once_with(85.0)

    def test_client_error_logged(self, bridge, mock_client):
        mock_client.set_dhw_setpoint.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 55.0}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── TestTriggerDhwOneshot ─────────────────────────────────────────────────────


class TestSetDhwOneshotSetpoint:
    def test_svc_oneshot_setpoint_valid(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {"temperature": 52.0}))
        mock_client.set_dhw_oneshot_setpoint.assert_called_once_with(52.0)

    def test_svc_oneshot_setpoint_out_of_range(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {"temperature": 100.0}))
        mock_client.set_dhw_oneshot_setpoint.assert_not_called()

    def test_svc_oneshot_setpoint_missing_argument(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {}))
        mock_client.set_dhw_oneshot_setpoint.assert_not_called()

    def test_svc_oneshot_setpoint_write_error_swallowed(self, bridge, mock_client):
        mock_client.set_dhw_oneshot_setpoint.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {"temperature": 52.0}))
        assert any("[ERROR]" in m for m in bridge._log_output)

    def test_svc_oneshot_setpoint_nan_rejected(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {"temperature": "nan"}))
        mock_client.set_dhw_oneshot_setpoint.assert_not_called()


class TestTriggerDhwOneshot:
    def test_calls_client(self, bridge, mock_client):
        asyncio.run(bridge._svc_trigger_dhw_oneshot(None, None, None, {}))
        mock_client.trigger_dhw_oneshot.assert_called_once()

    def test_client_error_logged(self, bridge, mock_client):
        mock_client.trigger_dhw_oneshot.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._svc_trigger_dhw_oneshot(None, None, None, {}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── TestSetQuietMode ──────────────────────────────────────────────────────────


class TestSetQuietMode:
    def test_calls_client_true(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": True}))
        mock_client.set_quiet_mode.assert_called_once_with(True)

    def test_calls_client_false(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": False}))
        mock_client.set_quiet_mode.assert_called_once_with(False)

    @pytest.mark.parametrize("value, expected", [(1.0, True), (0.0, False), (1, True), (0, False), ("1.0", True)])
    def test_set_quiet_mode_accepts_numbers(self, bridge, mock_client, value, expected):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": value}))
        mock_client.set_quiet_mode.assert_called_once_with(expected)

    @pytest.mark.parametrize("value, expected", [("yes", True), ("No", False)])
    def test_set_quiet_mode_accepts_yes_and_no(self, bridge, mock_client, value, expected):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": value}))
        mock_client.set_quiet_mode.assert_called_once_with(expected)

    def test_defaults_enabled_true(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {}))
        mock_client.set_quiet_mode.assert_called_once_with(True)

    def test_client_error_logged(self, bridge, mock_client):
        mock_client.set_quiet_mode.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": True}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── TestSetHeatingCurveShift ──────────────────────────────────────────────────


class TestSetHeatingCurveShift:
    def test_calls_client_default_circuits(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 2}))
        mock_client.set_heating_curve_shift.assert_called_once_with(2, ["MK1", "MK2"])

    def test_calls_client_with_circuits(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": -1, "circuits": ["HK"]}))
        mock_client.set_heating_curve_shift.assert_called_once_with(-1, ["HK"])

    def test_missing_shift_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {}))
        mock_client.set_heating_curve_shift.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_out_of_range_shift_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 10}))
        mock_client.set_heating_curve_shift.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_client_error_logged(self, bridge, mock_client):
        mock_client.set_heating_curve_shift.side_effect = KermiError("write failed")
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 1}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── TestRefreshService ────────────────────────────────────────────────────────


class TestRefreshService:
    def test_triggers_poll(self, bridge, mock_client):
        before = mock_client.read_sensors.call_count
        asyncio.run(bridge._svc_refresh(None, None, None, {}))
        assert mock_client.read_sensors.call_count == before + 1


# ── TestTerminate ─────────────────────────────────────────────────────────────


class TestTerminate:
    def test_closes_client(self, bridge, mock_client):
        asyncio.run(bridge.terminate())
        mock_client.close.assert_called_once()

    def test_terminate_without_client_does_not_raise(self, tmp_path):
        """terminate() must not raise if initialize() never ran (e.g. config error)."""
        b = _make_bridge_instance(str(tmp_path / "nonexistent.yaml"))
        asyncio.run(b.initialize())  # config error → _client never set
        asyncio.run(b.terminate())  # must not raise AttributeError


# ── TestSetWezMode ────────────────────────────────────────────────────────────


class TestSetWezMode:
    def test_svc_calls_client_wez1(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_wez_mode(None, None, None, {"wez": 1, "mode": "BOTH"}))
        mock_client.set_wez_mode.assert_called_once_with(1, WezMode.BOTH)

    def test_svc_calls_client_wez2(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_wez_mode(None, None, None, {"wez": 2, "mode": "SECONDARY"}))
        mock_client.set_wez_mode.assert_called_once_with(2, WezMode.SECONDARY)

    def test_svc_invalid_wez_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_wez_mode(None, None, None, {"wez": 3, "mode": "AUTO"}))
        mock_client.set_wez_mode.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_svc_unknown_mode_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_wez_mode(None, None, None, {"wez": 1, "mode": "TURBO"}))
        mock_client.set_wez_mode.assert_not_called()
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_svc_client_error_logged(self, bridge, mock_client):
        mock_client.set_wez_mode.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._svc_set_wez_mode(None, None, None, {"wez": 1, "mode": "AUTO"}))
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_mqtt_cmd_calls_client(self, bridge, mock_client):
        asyncio.run(bridge._do_set_wez_mode(1, WezMode.BOTH))
        mock_client.set_wez_mode.assert_called_once_with(1, WezMode.BOTH)

    def test_mqtt_cmd_unknown_mode_logs_error(self, bridge, mock_client):
        bridge._on_cmd_wez_mode(1, {"payload": "UNKNOWN"})
        assert any("[ERROR]" in msg for msg in bridge._log_output)

    def test_mqtt_cmd_client_error_logs(self, bridge, mock_client):
        mock_client.set_wez_mode.side_effect = KermiWriteError("write failed")
        asyncio.run(bridge._do_set_wez_mode(1, WezMode.AUTO))
        assert any("[ERROR]" in msg for msg in bridge._log_output)


# ── MQTT test helpers ─────────────────────────────────────────────────────────


MINIMAL_KB_CONFIG_MQTT = {**MINIMAL_KB_CONFIG}


@pytest.fixture
def mqtt_bridge(tmp_path, mock_client):
    """Initialized KermiBridge with MQTT Discovery enabled."""
    cfg_path = tmp_path / "kermi_bridge.yaml"
    cfg_path.write_text(yaml.dump(MINIMAL_KB_CONFIG_MQTT), encoding="utf-8")

    b = _make_bridge_instance(
        str(cfg_path),
        extra_args={"mqtt_discovery": True, "mqtt_namespace": "mqtt"},
    )
    with patch("kermi_bridge.kermi_bridge.KermiClient", return_value=mock_client):
        asyncio.run(b.initialize())
    return b


# ── TestMqttInitialize ────────────────────────────────────────────────────────


class TestMqttInitialize:
    def test_no_services_registered_in_mqtt_mode(self, mqtt_bridge):
        assert mqtt_bridge.registered_services == {}

    def test_services_registered_in_legacy_mode(self, bridge):
        assert len(bridge.registered_services) == 8

    def test_discovery_published_for_sensors(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        sensor_cfgs = [
            t for t in topics if t.startswith("homeassistant/sensor/em_kermi_bridge_kermi_") and "/config" in t
        ]
        assert len(sensor_cfgs) >= 20, f"Expected ≥20 sensor discovery topics, got {len(sensor_cfgs)}"

    def test_discovery_published_for_binary_sensor(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/binary_sensor/em_kermi_bridge_kermi_evu_lock/config" in topics

    def test_discovery_published_for_energy_mode_selects(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        for circuit in ("mk1", "mk2", "hk"):
            assert f"homeassistant/select/em_kermi_bridge_kermi_energy_mode_{circuit}/config" in topics

    def test_energy_mode_select_has_all_options(self, mqtt_bridge):
        calls = [
            c
            for c in mqtt_bridge.call_service_calls
            if c.get("topic") == "homeassistant/select/em_kermi_bridge_kermi_energy_mode_mk1/config"
            and c.get("payload")  # Filter out empty cleanup payloads
        ]
        assert calls
        payload = _json.loads(calls[0]["payload"])
        assert set(payload["options"]) == {"OFF", "ECO", "NORMAL", "COMFORT", "CUSTOM"}

    def test_dhw_setpoint_number_discovery(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/number/em_kermi_bridge_kermi_dhw_setpoint/config" in topics
        calls = [
            c
            for c in mqtt_bridge.call_service_calls
            if c.get("topic") == "homeassistant/number/em_kermi_bridge_kermi_dhw_setpoint/config" and c.get("payload")
        ]  # Filter out empty cleanup payloads
        payload = _json.loads(calls[0]["payload"])
        assert payload["min"] == 0
        assert payload["max"] == 85

    def test_dhw_oneshot_setpoint_number_discovery(self, mqtt_bridge):
        topic = "homeassistant/number/em_kermi_bridge_kermi_dhw_oneshot_setpoint/config"
        calls = [c for c in mqtt_bridge.call_service_calls if c.get("topic") == topic and c.get("payload")]
        assert calls
        payload = _json.loads(calls[0]["payload"])
        assert payload["min"] == 0
        assert payload["max"] == 85
        assert payload["step"] == 0.5
        assert payload["unit_of_measurement"] == "°C"

    def test_heating_curve_shift_per_circuit(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        # config has circuits: [MK1, MK2]
        assert "homeassistant/number/em_kermi_bridge_kermi_heating_curve_shift_mk1/config" in topics
        assert "homeassistant/number/em_kermi_bridge_kermi_heating_curve_shift_mk2/config" in topics
        assert "homeassistant/number/em_kermi_bridge_kermi_heating_curve_shift_hk/config" not in topics

    def test_button_entities_published(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/button/kermi_dhw_oneshot/config" in topics
        assert "homeassistant/button/kermi_refresh/config" in topics

    def test_switch_entity_published(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/switch/kermi_quiet_mode/config" in topics

    def test_availability_online_at_init(self, mqtt_bridge):
        online_calls = [c for c in mqtt_bridge.call_service_calls if c.get("payload") == "online"]
        assert online_calls

    def test_command_subscriptions_registered(self, mqtt_bridge):
        events = {e.get("event") for e in mqtt_bridge.listen_event_calls}
        assert "MQTT_MESSAGE" in events
        # Should have subscriptions for selects, numbers, switch, buttons
        topics = {e.get("topic") for e in mqtt_bridge.listen_event_calls}
        assert any("kermi_energy_mode_mk1" in t for t in topics)
        assert any("kermi_dhw_setpoint" in t for t in topics)
        assert any("kermi_dhw_oneshot_setpoint" in t for t in topics)
        assert any("kermi_quiet_mode" in t for t in topics)


# ── TestMqttPoll ──────────────────────────────────────────────────────────────


class TestMqttPoll:
    def test_poll_publishes_via_mqtt_not_set_state(self, mqtt_bridge, mock_client):
        mqtt_bridge.set_state_calls.clear()
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))

        # No data sensors via set_state
        data_set_state = [
            c for c in mqtt_bridge.set_state_calls if c.get("entity_id", "").startswith("sensor.kermi_outside")
        ]
        assert data_set_state == []

        # State topics published
        state_publishes = [c for c in mqtt_bridge.call_service_calls if c.get("topic", "").endswith("/state")]
        assert len(state_publishes) >= 20

    def test_poll_publishes_energy_mode_to_select_state_topic(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(energy_mode_mk1=EnergyMode.COMFORT)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))

        state_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_energy_mode_mk1/state" in c.get("topic", "")]
        assert state_calls and state_calls[-1]["payload"] == "COMFORT"

    def test_poll_publishes_evu_as_ON_OFF(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(evu_status=True)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))

        evu_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_evu_lock/state" in c.get("topic", "")]
        assert evu_calls and evu_calls[-1]["payload"] == "ON"

    def test_poll_bridge_status_published(self, mqtt_bridge, mock_client):
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        status_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_bridge_status/state" in c.get("topic", "")]
        assert status_calls and status_calls[-1]["payload"] == "ok"

    def test_auth_error_stays_visible(self, mqtt_bridge, mock_client):
        """The status sensor shares the availability topic: "offline" would hide the auth_error."""
        mock_client.read_sensors.side_effect = KermiAuthError("bad pwd")
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert not [c for c in mqtt_bridge.call_service_calls if c.get("payload") == "offline"]
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["auth_error"]
        assert _state_payloads(mqtt_bridge, "kermi_outside_temp") == ["None"]

    def test_poll_publishes_oneshot_setpoint_state(self, mqtt_bridge):
        mqtt_bridge._mqtt_publish_sensors(_make_sensors(dhw_oneshot_setpoint=52.0))
        assert any(
            c.get("topic", "").endswith("kermi_dhw_oneshot_setpoint/state") and c.get("payload") == "52.0"
            for c in mqtt_bridge.call_service_calls
        )

    def test_poll_skips_oneshot_setpoint_when_none(self, mqtt_bridge):
        before = len(mqtt_bridge.call_service_calls)
        mqtt_bridge._mqtt_publish_sensors(_make_sensors(dhw_oneshot_setpoint=None))
        new = mqtt_bridge.call_service_calls[before:]
        assert not any("kermi_dhw_oneshot_setpoint" in c.get("topic", "") for c in new)


# ── TestMqttCommandHandlers ───────────────────────────────────────────────────


class TestMqttCommandHandlers:
    def test_energy_mode_cmd_calls_client(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_energy_mode(EnergyMode.ECO, ["MK1"]))
        mock_client.set_energy_mode.assert_called_once_with(EnergyMode.ECO, ["MK1"])

    def test_energy_mode_cmd_unknown_logs_error(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_energy_mode("mk1", {"payload": "TURBO"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)
        mock_client.set_energy_mode.assert_not_called()

    def test_dhw_setpoint_cmd_calls_client(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_dhw_setpoint(55.0))
        mock_client.set_dhw_setpoint.assert_called_once_with(55.0)

    def test_dhw_setpoint_cmd_out_of_range_logs_error(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_setpoint({"payload": "100"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)
        mock_client.set_dhw_setpoint.assert_not_called()

    def test_dhw_setpoint_cmd_invalid_payload_logs_error(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_setpoint({"payload": "not-a-number"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)

    def test_oneshot_setpoint_cmd_calls_client(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_dhw_oneshot_setpoint(52.0))
        mock_client.set_dhw_oneshot_setpoint.assert_called_once_with(52.0)

    def test_oneshot_setpoint_cmd_out_of_range_logs_error(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_oneshot_setpoint({"payload": "100"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)
        mock_client.set_dhw_oneshot_setpoint.assert_not_called()

    @pytest.mark.parametrize("bad", ["not-a-number", "", "nan"])
    def test_oneshot_setpoint_cmd_invalid_payload_logs_error(self, mqtt_bridge, mock_client, bad):
        mqtt_bridge._on_cmd_dhw_oneshot_setpoint({"payload": bad})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)
        mock_client.set_dhw_oneshot_setpoint.assert_not_called()

    def test_quiet_mode_on(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_quiet_mode(True))
        mock_client.set_quiet_mode.assert_called_once_with(True)

    def test_quiet_mode_off(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_quiet_mode(False))
        mock_client.set_quiet_mode.assert_called_once_with(False)

    def test_dhw_oneshot_calls_client(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_trigger_dhw_oneshot())
        mock_client.trigger_dhw_oneshot.assert_called_once()

    def test_heating_curve_shift_cmd(self, mqtt_bridge, mock_client):
        asyncio.run(mqtt_bridge._do_set_heating_curve_shift(2, ["mk1"]))
        mock_client.set_heating_curve_shift.assert_called_once_with(2, ["MK1"])

    def test_heating_curve_shift_out_of_range(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_heating_curve_shift("mk1", {"payload": "10"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)

    def test_heating_curve_shift_invalid_payload(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_heating_curve_shift("mk1", {"payload": "x"})
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)


# ── TestCommandRateLimiting ───────────────────────────────────────────────────


class TestCommandRateLimiting:
    def test_first_cmd_allowed(self, mqtt_bridge):
        assert mqtt_bridge._cmd_allowed("test_key") is True

    def test_second_cmd_within_cooldown_blocked(self, mqtt_bridge):
        mqtt_bridge._cmd_allowed("test_key")
        assert mqtt_bridge._cmd_allowed("test_key") is False

    def test_second_cmd_after_cooldown_allowed(self, mqtt_bridge, monkeypatch):
        import time

        t0 = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: t0)
        mqtt_bridge._cmd_allowed("test_key")
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 10.0)
        assert mqtt_bridge._cmd_allowed("test_key") is True

    def test_different_keys_not_rate_limited_together(self, mqtt_bridge):
        mqtt_bridge._cmd_allowed("key_a")
        assert mqtt_bridge._cmd_allowed("key_b") is True

    def test_blocked_cmd_logs_debug(self, mqtt_bridge):
        mqtt_bridge._cmd_allowed("test_key")
        mqtt_bridge._cmd_allowed("test_key")
        assert any("[DEBUG]" in m and "rate-limited" in m for m in mqtt_bridge._log_output)

    def test_rapid_energy_mode_cmd_rate_limited(self, mqtt_bridge, monkeypatch):
        scheduled = []
        monkeypatch.setattr(
            "kermi_bridge.kermi_bridge.asyncio.run_coroutine_threadsafe",
            lambda coro, loop: scheduled.append(coro) or type("F", (), {"result": lambda s: None})(),
        )
        mqtt_bridge._on_cmd_energy_mode("mk1", {"payload": "NORMAL"})
        mqtt_bridge._on_cmd_energy_mode("mk1", {"payload": "NORMAL"})
        assert len(scheduled) == 1, "Second identical cmd should be rate-limited"
        for coro in scheduled:
            coro.close()


# ── TestMqttCommandPath ───────────────────────────────────────────────────────


class TestMqttCommandPath:
    """_on_cmd_* handlers must schedule via run_coroutine_threadsafe (not get_event_loop)."""

    @pytest.fixture(autouse=True)
    def capture_scheduled(self, monkeypatch):
        self.scheduled = []
        monkeypatch.setattr(
            "kermi_bridge.kermi_bridge.asyncio.run_coroutine_threadsafe",
            lambda coro, loop: self.scheduled.append(coro) or type("F", (), {"result": lambda s: None})(),
        )

    def test_dhw_oneshot_schedules_and_calls_client(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_oneshot({"payload": ""})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.trigger_dhw_oneshot.assert_called_once()

    def test_heating_curve_shift_valid_schedules_and_calls_client(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_heating_curve_shift("mk1", {"payload": "2"})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.set_heating_curve_shift.assert_called_once_with(2, ["MK1"])

    def test_heating_curve_shift_out_of_range_does_not_schedule(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_heating_curve_shift("mk1", {"payload": "10"})
        assert len(self.scheduled) == 0
        assert any("[ERROR]" in m for m in mqtt_bridge._log_output)

    def test_energy_mode_valid_schedules_coroutine(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_energy_mode("mk1", {"payload": "NORMAL"})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.set_energy_mode.assert_called_once()

    def test_quiet_mode_on_schedules_and_calls_client(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_quiet_mode({"payload": "ON"})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.set_quiet_mode.assert_called_once_with(True)

    def test_dhw_setpoint_valid_schedules_and_calls_client(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_setpoint({"payload": "55.0"})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.set_dhw_setpoint.assert_called_once_with(55.0)

    def test_dhw_oneshot_setpoint_valid_schedules_and_calls_client(self, mqtt_bridge, mock_client):
        mqtt_bridge._on_cmd_dhw_oneshot_setpoint({"payload": "52.5"})
        assert len(self.scheduled) == 1
        asyncio.run(self.scheduled[0])
        mock_client.set_dhw_oneshot_setpoint.assert_called_once_with(52.5)

    def test_dhw_oneshot_setpoint_cooldown(self, mqtt_bridge):
        mqtt_bridge._on_cmd_dhw_oneshot_setpoint({"payload": "52"})
        mqtt_bridge._on_cmd_dhw_oneshot_setpoint({"payload": "52"})
        assert len(self.scheduled) == 1
        for coro in self.scheduled:
            coro.close()


# ── TestGlobalAlarmAndFanPowerLegacy (legacy set_state path) ───────────────────────────────────


class TestGlobalAlarmAndFanPowerLegacy:
    def test_fan_power_published(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(fan_power=37.5)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_fan_power"]
        assert calls and calls[-1]["state"] == "37.5"

    def test_fan_power_unavailable_when_none(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(fan_power=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "sensor.kermi_fan_power"]
        assert calls and calls[-1]["state"] == "unavailable"

    def test_global_alarm_off(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(global_alarm=False, alarm_number=0)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_global_alarm"]
        assert calls and calls[-1]["state"] == "off"
        assert calls[-1]["attributes"]["alarm_number"] == 0
        assert calls[-1]["attributes"]["device_class"] == "problem"

    def test_global_alarm_on_with_fault_code(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(global_alarm=True, alarm_number=42)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_global_alarm"]
        assert calls and calls[-1]["state"] == "on"
        assert calls[-1]["attributes"]["alarm_number"] == 42

    def test_global_alarm_unavailable_when_none(self, bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(global_alarm=None)
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_global_alarm"]
        assert calls and calls[-1]["state"] == "unavailable"
        assert "alarm_number" not in calls[-1]["attributes"]


# ── TestGlobalAlarmAndFanPowerMqtt ────────────────────────────────────────────────────────


class TestGlobalAlarmAndFanPowerMqtt:
    def test_discovery_published_for_fan_power_sensor(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/sensor/em_kermi_bridge_kermi_fan_power/config" in topics

    def test_discovery_published_for_global_alarm_binary_sensor(self, mqtt_bridge):
        topics = [c.get("topic", "") for c in mqtt_bridge.call_service_calls]
        assert "homeassistant/binary_sensor/em_kermi_bridge_kermi_global_alarm/config" in topics

    def test_global_alarm_discovery_has_json_attributes_topic(self, mqtt_bridge):
        calls = [
            c
            for c in mqtt_bridge.call_service_calls
            if c.get("topic") == "homeassistant/binary_sensor/em_kermi_bridge_kermi_global_alarm/config"
            and c.get("payload")
        ]
        assert calls
        payload = _json.loads(calls[0]["payload"])
        assert payload["json_attributes_topic"].endswith("kermi_global_alarm/attributes")
        assert payload["device_class"] == "problem"

    def test_poll_publishes_fan_power_value(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(fan_power=63.0)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        state_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_fan_power/state" in c.get("topic", "")]
        assert state_calls and state_calls[-1]["payload"] == "63.0"

    def test_poll_publishes_global_alarm_on_with_attribute(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(global_alarm=True, alarm_number=7)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        state_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_global_alarm/state" in c.get("topic", "")]
        assert state_calls and state_calls[-1]["payload"] == "ON"
        attr_calls = [
            c for c in mqtt_bridge.call_service_calls if "kermi_global_alarm/attributes" in c.get("topic", "")
        ]
        assert attr_calls
        assert _json.loads(attr_calls[-1]["payload"])["alarm_number"] == 7

    def test_poll_publishes_global_alarm_unknown_when_none(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(global_alarm=None)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        state_calls = [c for c in mqtt_bridge.call_service_calls if "kermi_global_alarm/state" in c.get("topic", "")]
        # binary sensor: "None" is HA's MQTT literal for unknown; "unavailable" matches neither ON nor OFF
        assert state_calls and state_calls[-1]["payload"] == "None"


# ── Write readback wiring (Plan 3 Task 3) ─────────────────────────────────────


class TestVerifySensor:
    def _pubs(self, b):
        return [c for c in b.call_service_calls if c.get("service") == "mqtt/publish"]

    def test_discovery_published_with_json_attributes(self, mqtt_bridge):
        disc = [
            c for c in self._pubs(mqtt_bridge)
            if c["topic"] == "homeassistant/sensor/em_kermi_bridge_kermi_write_verify/config"
        ]  # fmt: skip
        assert len(disc) == 1
        payload = _json.loads(disc[0]["payload"])
        assert payload["json_attributes_topic"] == (
            "homeassistant/energy_manager/kermi_bridge/sensor/kermi_write_verify/attributes"
        )

    def test_empty_snapshot_published_on_initialize(self, mqtt_bridge):
        state = [
            c for c in self._pubs(mqtt_bridge)
            if c["topic"] == "homeassistant/energy_manager/kermi_bridge/sensor/kermi_write_verify/state"
        ]  # fmt: skip
        attrs = [
            c for c in self._pubs(mqtt_bridge)
            if c["topic"] == "homeassistant/energy_manager/kermi_bridge/sensor/kermi_write_verify/attributes"
        ]  # fmt: skip
        assert state[-1]["payload"] == "0"
        assert _json.loads(attrs[-1]["payload"]) == {"schema": 1, "records": {}, "last_failure": None}

    def test_legacy_mode_publishes_nothing_for_the_verify_sensor(self, bridge):
        bridge._publish_verify(bridge._verifier.snapshot())
        assert not [c for c in bridge.call_service_calls if "write_verify" in c.get("topic", "")]

    def test_verifier_uses_configured_delay(self, bridge):
        assert bridge._verifier._delay_s == 2.0

    def test_terminate_cancels_verify_tasks(self, bridge):
        async def _scenario():
            gate = asyncio.Event()

            async def _gated(_s):
                await gate.wait()

            bridge._verifier._sleep = _gated
            item = bridge._verify_item("quiet_mode", True, True)
            await bridge._verifier.write_and_verify([item], AsyncMock())
            assert bridge._verifier._tasks
            await bridge.terminate()
            assert not bridge._verifier._tasks

        asyncio.run(_scenario())


class TestReadCanonical:
    @pytest.mark.parametrize(
        "key,dp,raw,expected",
        [
            ("energy_mode_mk1", "energy_mode_mk1", 3, "COMFORT"),
            ("wez_mode_1", "wez1_betriebsart", 2, "BOTH"),
            ("heating_curve_shift_mk2", "heating_curve_shift_mk2", 1.0, 1),
            ("dhw_setpoint", "dhw_setpoint", 45, 45.0),
            ("quiet_mode", "quiet_mode", 1, True),
        ],
    )
    def test_normalises_device_values(self, bridge, mock_client, key, dp, raw, expected):
        mock_client.read_values.return_value = {dp: raw}
        got = asyncio.run(bridge._read_canonical(key))
        assert got == expected and type(got) is type(expected)
        mock_client.read_values.assert_awaited_with([dp])

    def test_missing_or_unparseable_value_is_none(self, bridge, mock_client):
        mock_client.read_values.return_value = {}
        assert asyncio.run(bridge._read_canonical("dhw_setpoint")) is None
        mock_client.read_values.return_value = {"energy_mode_mk1": 99}
        assert asyncio.run(bridge._read_canonical("energy_mode_mk1")) is None


# ── Write paths with readback (Plan 3 Task 4) ─────────────────────────────────


async def _instant_sleep(_s):
    await asyncio.sleep(0)


class _DeviceState:
    """Scripted control state behind mock_client: writes update it, read_values reads it."""

    def __init__(self, mock_client, **initial):
        self.values = {"dhw_setpoint": 25.0, "quiet_mode": False, "heating_curve_shift_mk1": 0,
                       "heating_curve_shift_mk2": 0, "energy_mode_mk1": 2, "energy_mode_mk2": 2,
                       "wez1_betriebsart": 0, **initial}  # fmt: skip
        self.ignore: dict[str, int] = {}
        mock_client.read_values.side_effect = self._read

        # AsyncMock only awaits an *async* side_effect, so these must be coroutine functions.
        async def _dhw(temp):
            await self._write("dhw_setpoint", float(temp))

        async def _quiet(enabled):
            await self._write("quiet_mode", bool(enabled))

        async def _wez(wez, mode):
            await self._write(f"wez{wez}_betriebsart", int(mode))

        mock_client.set_dhw_setpoint.side_effect = _dhw
        mock_client.set_quiet_mode.side_effect = _quiet
        mock_client.set_wez_mode.side_effect = _wez

        async def _curve(shift, circuits=None):
            for c in circuits or ["MK1", "MK2"]:
                await self._write(f"heating_curve_shift_{c.lower()}", int(shift))

        async def _mode(mode, circuits=None):
            for c in circuits or ["MK1", "MK2"]:
                await self._write(f"energy_mode_{c.lower()}", int(mode))

        mock_client.set_heating_curve_shift.side_effect = _curve
        mock_client.set_energy_mode.side_effect = _mode

    async def _read(self, keys):
        return {k: self.values[k] for k in keys if k in self.values}

    async def _write(self, dp, value):
        if self.ignore.get(dp, 0) > 0:
            self.ignore[dp] -= 1
            return
        self.values[dp] = value


def _records(b):
    return b._verifier.snapshot()["records"]


class TestWritePathsVerified:
    def _go(self, b, coro_fn):
        async def _scenario():
            b._verifier._sleep = _instant_sleep
            await coro_fn()
            await b._verifier.wait_idle()

        asyncio.run(_scenario())

    def test_dhw_setpoint_ok(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, lambda: bridge._do_set_dhw_setpoint(45.0))
        rec = _records(bridge)["dhw_setpoint"]
        assert rec["state"] == "ok" and rec["expected"] == 45.0 and rec["prior"] == 25.0

    def test_dhw_setpoint_clamped_at_60(self, bridge, mock_client):
        dev = _DeviceState(mock_client)
        orig = mock_client.set_dhw_setpoint.side_effect

        async def _clamped(t):
            await orig(min(t, 60.0))

        mock_client.set_dhw_setpoint.side_effect = _clamped
        self._go(bridge, lambda: bridge._do_set_dhw_setpoint(65.0))
        assert _records(bridge)["dhw_setpoint"]["state"] == "ok_clamped"
        assert dev.values["dhw_setpoint"] == 60.0

    def test_quiet_mode_no_effect_retried_once_then_ok(self, bridge, mock_client):
        dev = _DeviceState(mock_client)
        dev.ignore["quiet_mode"] = 1
        self._go(bridge, lambda: bridge._do_set_quiet_mode(True))
        rec = _records(bridge)["quiet_mode"]
        assert rec["state"] == "ok" and rec["attempts"] == 2
        assert mock_client.set_quiet_mode.await_count == 2

    def test_wez_mode_failed_after_retry(self, bridge, mock_client):
        dev = _DeviceState(mock_client)
        dev.ignore["wez1_betriebsart"] = 9
        self._go(bridge, lambda: bridge._do_set_wez_mode(1, WezMode.BOTH))
        rec = _records(bridge)["wez_mode_1"]
        assert rec["state"] == "failed" and rec["attempts"] == 2 and rec["expected"] == "BOTH"
        assert mock_client.set_wez_mode.await_count == 2
        assert bridge._verifier.snapshot()["failures_24h"] == 1

    def test_energy_mode_multi_circuit_single_write_one_key_per_circuit(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, lambda: bridge._do_set_energy_mode(EnergyMode.COMFORT, ["MK1", "MK2"]))
        recs = _records(bridge)
        assert recs["energy_mode_mk1"]["state"] == "ok" and recs["energy_mode_mk2"]["state"] == "ok"
        mock_client.set_energy_mode.assert_awaited_once_with(EnergyMode.COMFORT, ["MK1", "MK2"])

    def test_energy_mode_retry_writes_only_the_circuit_that_failed(self, bridge, mock_client):
        dev = _DeviceState(mock_client)
        dev.ignore["energy_mode_mk2"] = 1
        self._go(bridge, lambda: bridge._do_set_energy_mode(EnergyMode.ECO, ["MK1", "MK2"]))
        assert _records(bridge)["energy_mode_mk2"]["attempts"] == 2
        assert _records(bridge)["energy_mode_mk1"]["attempts"] == 1
        calls = [c.args for c in mock_client.set_energy_mode.await_args_list]
        assert calls == [(EnergyMode.ECO, ["MK1", "MK2"]), (EnergyMode.ECO, ["MK2"])]

    def test_curve_shift_writes_one_circuit(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, lambda: bridge._do_set_heating_curve_shift(2, ["mk1"]))
        mock_client.set_heating_curve_shift.assert_awaited_once_with(2, ["MK1"])
        assert _records(bridge)["heating_curve_shift_mk1"]["state"] == "ok"

    def test_curve_shift_default_circuits_are_the_configured_ones(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, lambda: bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 2}))
        mock_client.set_heating_curve_shift.assert_awaited_once_with(2, ["MK1", "MK2"])
        assert set(_records(bridge)) == {"heating_curve_shift_mk1", "heating_curve_shift_mk2"}

    def test_write_error_logs_the_old_message_and_records_failed(self, bridge, mock_client):
        _DeviceState(mock_client)
        mock_client.set_dhw_setpoint.side_effect = KermiError("nope")
        self._go(bridge, lambda: bridge._do_set_dhw_setpoint(45.0))
        assert any("[ERROR]" in line and "set_dhw_setpoint failed" in line for line in bridge._log_output)
        assert _records(bridge)["dhw_setpoint"]["state"] == "failed"

    def test_unknown_circuit_is_rejected_before_any_write(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, lambda: bridge._do_set_energy_mode(EnergyMode.ECO, ["XX"]))
        mock_client.set_energy_mode.assert_not_awaited()
        assert any("[ERROR]" in line and "XX" in line for line in bridge._log_output)
        assert _records(bridge) == {}


class TestEchoAndReadback:
    def test_optimistic_echo_then_readback_overwrite_in_mqtt_mode(self, mqtt_bridge, mock_client):
        dev = _DeviceState(mock_client)
        dev.ignore["dhw_setpoint"] = 5  # device never applies it: readback shows the old value 25.0

        async def _scenario():
            mqtt_bridge._verifier._sleep = _instant_sleep
            await mqtt_bridge._do_set_dhw_setpoint(45.0)
            await mqtt_bridge._verifier.wait_idle()

        mqtt_bridge.call_service_calls.clear()
        asyncio.run(_scenario())
        topic = "homeassistant/energy_manager/kermi_bridge/sensor/kermi_dhw_setpoint/state"
        payloads = [c["payload"] for c in mqtt_bridge.call_service_calls if c.get("topic") == topic]
        assert payloads[0] == "45.0" and payloads[-1] == "25.0"  # echo first, device truth last

    def test_no_mqtt_echo_in_legacy_mode(self, bridge, mock_client):
        _DeviceState(mock_client)

        async def _scenario():
            bridge._verifier._sleep = _instant_sleep
            await bridge._do_set_quiet_mode(True)
            await bridge._verifier.wait_idle()

        asyncio.run(_scenario())
        assert not [c for c in bridge.call_service_calls if c.get("service") == "mqtt/publish"]


class TestLegacyServicesRouteThroughVerifier:
    def _go(self, b, coro):
        async def _scenario():
            b._verifier._sleep = _instant_sleep
            await coro
            await b._verifier.wait_idle()

        asyncio.run(_scenario())

    def test_svc_set_dhw_setpoint_is_verified(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, bridge._svc_set_dhw_setpoint(None, None, None, {"temperature": 50.0}))
        assert _records(bridge)["dhw_setpoint"]["state"] == "ok"

    def test_svc_set_energy_mode_is_verified(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, bridge._svc_set_energy_mode(None, None, None, {"mode": "COMFORT"}))
        assert _records(bridge)["energy_mode_mk1"]["state"] == "ok"

    def test_svc_set_quiet_mode_wez_and_curve_are_verified(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._go(bridge, bridge._svc_set_quiet_mode(None, None, None, {"enabled": True}))
        self._go(bridge, bridge._svc_set_wez_mode(None, None, None, {"wez": 1, "mode": "HP_ONLY"}))
        self._go(bridge, bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 1}))
        recs = _records(bridge)
        assert recs["quiet_mode"]["state"] == "ok" and recs["wez_mode_1"]["state"] == "ok"
        assert recs["heating_curve_shift_mk1"]["state"] == "ok"

    def test_oneshot_services_are_not_verified(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_dhw_oneshot_setpoint(None, None, None, {"temperature": 50.0}))
        asyncio.run(bridge._svc_trigger_dhw_oneshot(None, None, None, {}))
        assert _records(bridge) == {}


# ── Poll: control read, device truth, drift (Plan 3 Task 5) ───────────────────

_CTRL = {"heating_curve_shift_mk1": 1, "heating_curve_shift_mk2": 0, "heating_curve_shift_hk": 0,
         "dhw_setpoint": 47.0, "quiet_mode": True}  # fmt: skip


def _state_payloads(b, uid):
    topic = f"homeassistant/energy_manager/kermi_bridge/sensor/{uid}/state"
    return [c["payload"] for c in b.call_service_calls if c.get("topic") == topic]


class TestPollUnknownPayloads:
    """End to end: discovery, then a poll with missing values — HA only accepts "None" (unknown) there."""

    def test_missing_cop_publishes_none(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(cop=None, cop_heating_live=None, cop_dhw_live=None)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        for uid in ("kermi_cop", "kermi_cop_heating_live", "kermi_cop_dhw_live"):
            assert _state_payloads(mqtt_bridge, uid) == ["None"], uid

    def test_missing_binary_sensors_publish_none(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(evu_status=None, global_alarm=None)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_evu_lock") == ["None"]
        assert _state_payloads(mqtt_bridge, "kermi_global_alarm") == ["None"]

    def test_text_sensor_keeps_unavailable(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.return_value = _make_sensors(is_defrosting=None)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_is_defrosting") == ["unavailable"]


class TestPollControlTruth:
    def test_device_truth_is_published_for_the_control_entities(self, mqtt_bridge, mock_client):
        mock_client.read_control.return_value = dict(_CTRL)
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_heating_curve_shift_mk1") == ["1.0"]
        assert _state_payloads(mqtt_bridge, "kermi_heating_curve_shift_mk2") == ["0.0"]
        assert _state_payloads(mqtt_bridge, "kermi_dhw_setpoint") == ["47.0"]
        assert _state_payloads(mqtt_bridge, "kermi_quiet_mode") == ["ON"]
        # HK is not a configured circuit: no number entity, nothing published
        assert _state_payloads(mqtt_bridge, "kermi_heating_curve_shift_hk") == []

    def test_poll_skips_publishing_busy_keys(self, mqtt_bridge, mock_client):
        mock_client.read_control.return_value = dict(_CTRL)

        async def _scenario():
            gate = asyncio.Event()

            async def _gated(_s):
                await gate.wait()

            mqtt_bridge._verifier._sleep = _gated
            # a verify in flight for dhw_setpoint and quiet_mode
            await mqtt_bridge._do_set_dhw_setpoint(50.0)
            await mqtt_bridge._do_set_quiet_mode(False)
            mqtt_bridge.call_service_calls.clear()
            await mqtt_bridge._poll({})
            skipped = (
                _state_payloads(mqtt_bridge, "kermi_dhw_setpoint"),
                _state_payloads(mqtt_bridge, "kermi_quiet_mode"),
            )
            gate.set()
            await mqtt_bridge._verifier.wait_idle()
            return skipped

        dhw, quiet = asyncio.run(_scenario())
        assert dhw == [] and quiet == []
        assert _state_payloads(mqtt_bridge, "kermi_heating_curve_shift_mk1") == ["1.0"]  # not busy: published

    def test_energy_mode_select_is_not_republished_while_busy(self, mqtt_bridge, mock_client):
        async def _scenario():
            gate = asyncio.Event()

            async def _gated(_s):
                await gate.wait()

            mqtt_bridge._verifier._sleep = _gated
            await mqtt_bridge._do_set_energy_mode(EnergyMode.COMFORT, ["MK1"])
            mqtt_bridge.call_service_calls.clear()
            await mqtt_bridge._poll({})
            seen = (
                _state_payloads(mqtt_bridge, "kermi_energy_mode_mk1"),
                _state_payloads(mqtt_bridge, "kermi_energy_mode_mk2"),
            )
            gate.set()
            await mqtt_bridge._verifier.wait_idle()
            return seen

        mk1, mk2 = asyncio.run(_scenario())
        assert mk1 == [] and mk2 == ["NORMAL"]

    def test_control_read_failure_does_not_affect_main_feed(self, mqtt_bridge, mock_client):
        mock_client.read_control.side_effect = KermiReadError("control batch rejected")
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert mqtt_bridge._consecutive_failures == 0
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["ok"]
        assert _state_payloads(mqtt_bridge, "kermi_dhw_setpoint") == []
        assert _state_payloads(mqtt_bridge, "kermi_outside_temp")  # main sensors still published
        warns = [line for line in mqtt_bridge._log_output if "[WARNING]" in line and "control read" in line]
        assert len(warns) == 1
        asyncio.run(mqtt_bridge._poll({}))  # still failing: no second WARNING
        assert len([line for line in mqtt_bridge._log_output if "control read" in line and "[WARNING]" in line]) == 1
        mock_client.read_control.side_effect = None
        mock_client.read_control.return_value = dict(_CTRL)
        asyncio.run(mqtt_bridge._poll({}))
        assert any("[INFO]" in line and "control read recovered" in line for line in mqtt_bridge._log_output)

    def test_unparseable_control_items_are_skipped(self, mqtt_bridge, mock_client):
        mock_client.read_control.return_value = {"dhw_setpoint": "n/a", "quiet_mode": False}
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_dhw_setpoint") == []
        assert _state_payloads(mqtt_bridge, "kermi_quiet_mode") == ["OFF"]

    def test_main_read_error_counts_as_connection_failure(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiReadError("StatusCode 5")
        asyncio.run(mqtt_bridge._poll({}))
        assert mqtt_bridge._consecutive_failures == 1
        mock_client.read_control.assert_not_awaited()


class TestPollDrift:
    def _settle_ok(self, b, mock_client, coro_fn):
        async def _scenario():
            b._verifier._sleep = _instant_sleep
            await coro_fn()
            await b._verifier.wait_idle()

        asyncio.run(_scenario())
        b._verifier._last_write.clear()  # outside the busy window

    def test_display_change_after_ok_becomes_overridden(self, mqtt_bridge, mock_client):
        dev = _DeviceState(mock_client)
        self._settle_ok(mqtt_bridge, mock_client, lambda: mqtt_bridge._do_set_dhw_setpoint(45.0))
        assert _records(mqtt_bridge)["dhw_setpoint"]["state"] == "ok"
        mock_client.read_control.return_value = {**_CTRL, "dhw_setpoint": 38.0}  # changed on the panel
        asyncio.run(mqtt_bridge._poll({}))
        rec = _records(mqtt_bridge)["dhw_setpoint"]
        assert rec["state"] == "overridden" and rec["reason"] == "changed after verify" and rec["applied"] == 38.0
        assert dev is not None

    def test_unchanged_value_is_not_drift_and_float_tolerance_applies(self, mqtt_bridge, mock_client):
        _DeviceState(mock_client)
        self._settle_ok(mqtt_bridge, mock_client, lambda: mqtt_bridge._do_set_dhw_setpoint(45.0))
        mock_client.read_control.return_value = {**_CTRL, "dhw_setpoint": 45.02}
        asyncio.run(mqtt_bridge._poll({}))
        assert _records(mqtt_bridge)["dhw_setpoint"]["state"] == "ok"

    def test_energy_mode_drift_uses_the_main_read(self, mqtt_bridge, mock_client):
        _DeviceState(mock_client)
        self._settle_ok(mqtt_bridge, mock_client, lambda: mqtt_bridge._do_set_energy_mode(EnergyMode.COMFORT, ["MK1"]))
        mock_client.read_sensors.return_value = _make_sensors(energy_mode_mk1=EnergyMode.ECO)  # season automation
        asyncio.run(mqtt_bridge._poll({}))
        assert _records(mqtt_bridge)["energy_mode_mk1"]["state"] == "overridden"

    def test_wez_drift_uses_the_main_read(self, mqtt_bridge, mock_client):
        _DeviceState(mock_client)
        self._settle_ok(mqtt_bridge, mock_client, lambda: mqtt_bridge._do_set_wez_mode(1, WezMode.BOTH))
        mock_client.read_sensors.return_value = _make_sensors(wez1_betriebsart=WezMode.AUTO)
        asyncio.run(mqtt_bridge._poll({}))
        assert _records(mqtt_bridge)["wez_mode_1"]["state"] == "overridden"

    def test_no_drift_check_when_the_control_read_failed(self, mqtt_bridge, mock_client):
        _DeviceState(mock_client)
        self._settle_ok(mqtt_bridge, mock_client, lambda: mqtt_bridge._do_set_dhw_setpoint(45.0))
        mock_client.read_control.side_effect = KermiReadError("rejected")
        asyncio.run(mqtt_bridge._poll({}))
        assert _records(mqtt_bridge)["dhw_setpoint"]["state"] == "ok"


class TestStalePollRace:
    """A value read before a write must never be treated as fresh after that write (final review I1)."""

    def test_slow_control_read_does_not_mark_own_write_overridden(self, mqtt_bridge, mock_client):
        _DeviceState(mock_client)  # device: energy_mode_mk1 = NORMAL
        clock = [1000.0]
        mqtt_bridge._verifier._mono = lambda: clock[0]
        mock_client.read_sensors.return_value = _make_sensors(energy_mode_mk1=EnergyMode.NORMAL)  # stale snapshot

        async def _scenario():
            mqtt_bridge._verifier._sleep = _instant_sleep
            gate = asyncio.Event()

            async def _slow_control():
                await gate.wait()
                return {}

            mock_client.read_control.side_effect = _slow_control
            poll = asyncio.create_task(mqtt_bridge._poll({}))
            await asyncio.sleep(0.01)  # main read done (NORMAL), control read in flight
            await mqtt_bridge._do_set_energy_mode(EnergyMode.COMFORT, ["MK1"])
            await mqtt_bridge._verifier.wait_idle()
            assert _records(mqtt_bridge)["energy_mode_mk1"]["state"] == "ok"
            clock[0] += 4.5  # the control read took ~4.5 s: past the 2 x delay busy window
            mqtt_bridge.call_service_calls.clear()
            gate.set()
            await poll

        asyncio.run(_scenario())
        assert _records(mqtt_bridge)["energy_mode_mk1"]["state"] == "ok"
        assert _state_payloads(mqtt_bridge, "kermi_energy_mode_mk1") == []


class TestReadTimeouts:
    """aiohttp total timeouts surface as TimeoutError, not ClientError (final review I2)."""

    def test_control_read_timeout_keeps_main_feed(self, mqtt_bridge, mock_client):
        mock_client.read_control.side_effect = TimeoutError()
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["ok"]
        assert mqtt_bridge._consecutive_failures == 0

    def test_main_read_timeout_counts_as_connection_failure(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.side_effect = TimeoutError()
        asyncio.run(mqtt_bridge._poll({}))
        assert mqtt_bridge._consecutive_failures == 1
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["unavailable"]


class TestCircuitNormalisation:
    def _run(self, b, coro):
        async def _scenario():
            b._verifier._sleep = _instant_sleep
            await asyncio.wait_for(coro, 1.0)
            await asyncio.wait_for(b._verifier.wait_idle(), 1.0)

        asyncio.run(_scenario())

    def test_duplicate_mixed_case_circuits_do_one_group_write(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._run(bridge, bridge._do_set_energy_mode(EnergyMode.COMFORT, ["MK1", "mk1"]))
        mock_client.set_energy_mode.assert_awaited_once_with(EnergyMode.COMFORT, ["MK1"])
        assert _records(bridge)["energy_mode_mk1"]["state"] == "ok"
        assert not bridge._verifier._locks["energy_mode_mk1"].locked()

    def test_curve_shift_duplicates_and_lowercase(self, bridge, mock_client):
        _DeviceState(mock_client)
        self._run(bridge, bridge._do_set_heating_curve_shift(2, ["mk1", "MK1", "mk2"]))
        mock_client.set_heating_curve_shift.assert_awaited_once_with(2, ["MK1", "MK2"])
        assert _records(bridge)["heating_curve_shift_mk2"]["state"] == "ok"

    def test_legacy_curve_shift_empty_circuits_logs_error(self, bridge, mock_client):
        asyncio.run(bridge._svc_set_heating_curve_shift("default", "kermi_bridge", "x", {"shift": 1, "circuits": []}))
        mock_client.set_heating_curve_shift.assert_not_awaited()
        assert any("[ERROR]" in msg and "empty" in msg for msg in bridge._log_output)


# ── Local review 2026-12-23 ───────────────────────────────────────────────────


class TestWriteVerifyWindow:
    """README: `kermi_write_verify` state is the number of failures in the last 24 h."""

    @staticmethod
    def _states(bridge) -> list[str]:
        return [
            c["payload"]
            for c in bridge.call_service_calls
            if c["service"] == "mqtt/publish" and c["topic"].endswith("/kermi_write_verify/state")
        ]

    def test_poll_republishes_when_a_failure_leaves_the_window(self, mqtt_bridge):
        now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
        mqtt_bridge._verifier._now = lambda: now
        mqtt_bridge._verifier._account("quiet_mode", "failed", "no effect")
        mqtt_bridge._verifier._emit()
        assert self._states(mqtt_bridge)[-1] == "1"

        now += timedelta(hours=25)
        asyncio.run(mqtt_bridge._poll({}))
        assert self._states(mqtt_bridge)[-1] == "0"

    def test_poll_does_not_republish_an_unchanged_count(self, mqtt_bridge):
        before = len(self._states(mqtt_bridge))
        asyncio.run(mqtt_bridge._poll({}))
        assert len(self._states(mqtt_bridge)) == before


class TestQuietModeInput:
    @pytest.mark.parametrize(
        "value,expected",
        [("off", False), ("false", False), ("0", False), (0, False), ("on", True), ("True", True), (1, True)],
    )
    def test_service_reads_text_values(self, bridge, mock_client, value, expected):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": value}))
        mock_client.set_quiet_mode.assert_called_once_with(expected)

    @pytest.mark.parametrize("value", ["maybe", "", None, "unavailable"])
    def test_service_rejects_other_values(self, bridge, mock_client, value):
        asyncio.run(bridge._svc_set_quiet_mode(None, None, None, {"enabled": value}))
        mock_client.set_quiet_mode.assert_not_called()
        assert any("[ERROR]" in m and "set_quiet_mode" in m for m in bridge._log_output)

    def test_mqtt_rejects_an_unknown_payload(self, mqtt_bridge, monkeypatch):
        scheduled = []
        monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, loop: (scheduled.append(1), coro.close()))
        mqtt_bridge._on_cmd_quiet_mode({"payload": "garbage"})
        assert scheduled == []
        assert any("[ERROR]" in m and "set_quiet_mode" in m for m in mqtt_bridge._log_output)


# ── Non-finite control values, EVU lock display ───────────────────────────────


class TestNonFiniteControlValues:
    @pytest.mark.parametrize("value", [float("nan"), float("inf")])
    def test_they_are_not_published_and_do_not_cost_the_poll(self, mqtt_bridge, mock_client, value):
        mock_client.read_control = AsyncMock(return_value={"dhw_setpoint": value, "heating_curve_shift_mk1": value})
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        for uid in ("kermi_dhw_setpoint", "kermi_heating_curve_shift_mk1"):
            assert _state_payloads(mqtt_bridge, uid) == []
        assert _state_payloads(mqtt_bridge, "kermi_hot_water_temp") == ["55.0"]
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["ok"]

    @pytest.mark.parametrize("key", ["dhw_setpoint", "heating_curve_shift_mk1"])
    def test_the_readback_treats_them_as_unreadable(self, mqtt_bridge, mock_client, key):
        mock_client.read_values = AsyncMock(return_value={key: float("inf")})
        assert asyncio.run(mqtt_bridge._read_canonical(key)) is None


class TestEvuLockDisplay:
    def test_evu_lock_has_no_device_class(self, mqtt_bridge, bridge, mock_client):
        """Device class "lock" showed "Unlocked" while the utility lock was active."""
        configs = [c for c in mqtt_bridge.call_service_calls if c["topic"].endswith("kermi_evu_lock/config")]
        payload = _json.loads([c["payload"] for c in configs if c["payload"]][-1])
        assert "device_class" not in payload
        asyncio.run(bridge._poll({}))
        calls = [c for c in bridge.set_state_calls if c["entity_id"] == "binary_sensor.kermi_evu_lock"]
        assert calls[-1]["attributes"] == {}


# ── Repeated commands, circuits of service calls ──────────────────────────────


class TestBackAndForth:
    """A, B, A within the cooldown must end on A; only a true repeat is dropped."""

    @pytest.fixture(autouse=True)
    def capture_scheduled(self, monkeypatch):
        self.scheduled = 0

        def _schedule(coro, _loop):
            self.scheduled += 1
            coro.close()

        monkeypatch.setattr("kermi_bridge.kermi_bridge.asyncio.run_coroutine_threadsafe", _schedule)

    @pytest.mark.parametrize(
        ("handler", "args", "a", "b"),
        [
            ("_on_cmd_energy_mode", ("mk1",), "COMFORT", "ECO"),
            ("_on_cmd_wez_mode", (1,), "BOTH", "AUTO"),
            ("_on_cmd_dhw_setpoint", (), "50", "45"),
            ("_on_cmd_dhw_oneshot_setpoint", (), "52", "48"),
            ("_on_cmd_quiet_mode", (), "ON", "OFF"),
            ("_on_cmd_heating_curve_shift", ("MK1",), "2", "0"),
        ],
    )
    def test_back_and_forth_ends_on_the_last_value(self, mqtt_bridge, handler, args, a, b):
        for payload in (a, b, a, a):  # the fourth is a true repeat
            getattr(mqtt_bridge, handler)(*args, {"payload": payload})
        assert self.scheduled == 3

    def test_same_number_written_differently_is_a_repeat(self, mqtt_bridge):
        mqtt_bridge._on_cmd_dhw_setpoint({"payload": "52"})
        mqtt_bridge._on_cmd_dhw_setpoint({"payload": "52.0"})
        assert self.scheduled == 1

    def test_circuits_do_not_share_the_limit(self, mqtt_bridge):
        mqtt_bridge._on_cmd_heating_curve_shift("MK1", {"payload": "2"})
        mqtt_bridge._on_cmd_heating_curve_shift("MK2", {"payload": "2"})
        assert self.scheduled == 2


class TestCommandOrder:
    def test_back_and_forth_is_written_in_order(self, mqtt_bridge, mock_client):
        """The first write hangs while the next two commands arrive: worst case for their order."""
        written = []

        async def _run():
            loop = mqtt_bridge._loop = asyncio.get_running_loop()
            release = asyncio.Event()

            async def _write(mode, _circuits):
                if not written:
                    written.append(mode.name)
                    await release.wait()
                else:
                    written.append(mode.name)

            async def _read(_keys):
                return {"energy_mode_mk1": int(EnergyMode[written[-1]]) if written else int(EnergyMode.NORMAL)}

            mock_client.set_energy_mode.side_effect = _write
            mock_client.read_values.side_effect = _read
            mqtt_bridge._verifier._sleep = _instant_sleep
            for payload in ("COMFORT", "ECO", "COMFORT"):
                await loop.run_in_executor(None, mqtt_bridge._on_cmd_energy_mode, "mk1", {"payload": payload})
            await asyncio.sleep(0.02)
            assert written == ["COMFORT"]
            release.set()
            await asyncio.sleep(0.02)
            await mqtt_bridge._verifier.wait_idle()

        asyncio.run(_run())
        assert written == ["COMFORT", "ECO", "COMFORT"]
        record = _records(mqtt_bridge)["energy_mode_mk1"]
        assert (record["expected"], record["state"]) == ("COMFORT", "ok")

    def test_oneshot_setpoints_do_not_overlap(self, mqtt_bridge, mock_client):
        finished = []

        async def _write(temp):
            await asyncio.sleep(0.02 if temp == 52.0 else 0)  # the first one is the slowest
            finished.append(temp)

        async def _run():
            mock_client.set_dhw_oneshot_setpoint.side_effect = _write
            await asyncio.gather(*(mqtt_bridge._do_set_dhw_oneshot_setpoint(t) for t in (52.0, 48.0, 50.0)))

        asyncio.run(_run())
        assert finished == [52.0, 48.0, 50.0]


class TestServiceCircuits:
    @staticmethod
    def _mode(bridge, circuits):
        asyncio.run(bridge._svc_set_energy_mode(None, None, None, {"mode": "ECO", "circuits": circuits}))

    @staticmethod
    def _shift(bridge, circuits):
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 1, "circuits": circuits}))

    def test_curve_shift_defaults_to_the_configured_circuits(self, bridge, mock_client):
        bridge._circuits = ["MK1"]
        asyncio.run(bridge._svc_set_heating_curve_shift(None, None, None, {"shift": 1}))
        mock_client.set_heating_curve_shift.assert_called_once_with(1, ["MK1"])

    @pytest.mark.parametrize("name", ["MK2", "mk2"])
    def test_single_circuit_name(self, bridge, mock_client, name):
        self._mode(bridge, name)
        self._shift(bridge, name)
        mock_client.set_energy_mode.assert_called_once_with(EnergyMode.ECO, ["MK2"])
        mock_client.set_heating_curve_shift.assert_called_once_with(1, ["MK2"])

    @pytest.mark.parametrize("circuits", ["", [], [1, "MK1"], 5, "MK9"])
    def test_bad_circuits_are_refused(self, bridge, mock_client, circuits):
        self._mode(bridge, circuits)
        self._shift(bridge, circuits)
        mock_client.set_energy_mode.assert_not_called()
        mock_client.set_heating_curve_shift.assert_not_called()
        assert sum("[ERROR]" in m for m in bridge._log_output) == 2


# ── Outage, login retry, overlapping polls ────────────────────────────────────


class TestOutage:
    def test_sensors_lose_their_value_at_max_failures(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        mqtt_bridge.call_service_calls.clear()
        for _ in range(2):
            asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_outside_temp") == []
        asyncio.run(mqtt_bridge._poll({}))
        expected = {"kermi_outside_temp": "None", "kermi_evu_lock": "None", "kermi_global_alarm": "None"}
        expected |= {"kermi_hp_state": "unavailable", "kermi_is_defrosting": "unavailable"}
        for uid, payload in expected.items():
            assert _state_payloads(mqtt_bridge, uid) == [payload], uid

    def test_controls_keep_their_value_in_an_outage(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        mqtt_bridge.call_service_calls.clear()
        for _ in range(4):
            asyncio.run(mqtt_bridge._poll({}))
        for uid in ("kermi_energy_mode_mk1", "kermi_wez1_betriebsart", "kermi_dhw_setpoint", "kermi_quiet_mode"):
            assert _state_payloads(mqtt_bridge, uid) == []
        assert not [c for c in mqtt_bridge.call_service_calls if c.get("payload") == "offline"]

    def test_legacy_sensors_lose_their_value_at_max_failures(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        for _ in range(2):
            asyncio.run(bridge._poll({}))
        assert {c["entity_id"] for c in bridge.set_state_calls} == {"sensor.kermi_bridge_status"}
        asyncio.run(bridge._poll({}))
        gone = {c["entity_id"] for c in bridge.set_state_calls if c["state"] == "unavailable"}
        assert set(_ALL_SENSOR_ENTITIES) <= gone

    def test_values_return_after_recovery(self, mqtt_bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiConnectionError("timeout")
        for _ in range(3):
            asyncio.run(mqtt_bridge._poll({}))
        mock_client.read_sensors.side_effect = None
        mqtt_bridge.call_service_calls.clear()
        asyncio.run(mqtt_bridge._poll({}))
        assert _state_payloads(mqtt_bridge, "kermi_outside_temp") == ["5.0"]
        assert _state_payloads(mqtt_bridge, "kermi_evu_lock") == ["OFF"]
        assert _state_payloads(mqtt_bridge, "kermi_bridge_status") == ["ok"]


class TestLoginRetry:
    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch):
        self.now = 10_000.0
        monkeypatch.setattr("kermi_bridge.kermi_bridge.time.monotonic", lambda: self.now)

    def _poll_at(self, bridge, t):
        self.now = 10_000.0 + t
        asyncio.run(bridge._poll({}))

    def test_login_is_retried_after_5_min_then_every_30(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("rejected")
        tried = []
        for t in range(0, 6001, 30):
            before = mock_client.read_sensors.await_count
            self._poll_at(bridge, t)
            if mock_client.read_sensors.await_count > before:
                tried.append(t)
        assert tried == [0, 300, 2100, 3900, 5700]

    def test_auth_event_fires_once_per_streak(self, bridge, mock_client):
        def events():
            return sum(e["event"] == "kermi_bridge_auth_error" for e in bridge.fire_event_calls)

        mock_client.read_sensors.side_effect = KermiAuthError("rejected")
        self._poll_at(bridge, 0)
        self._poll_at(bridge, 300)
        assert events() == 1
        mock_client.read_sensors.side_effect = None
        self._poll_at(bridge, 2100)
        mock_client.read_sensors.side_effect = KermiAuthError("rejected")
        self._poll_at(bridge, 2130)
        assert events() == 2
        self._poll_at(bridge, 2430)  # a new streak starts with the short interval again
        assert mock_client.read_sensors.await_count == 5

    def test_refused_then_unreachable_then_good(self, bridge, mock_client):
        states = []
        for t, effect in ((0, KermiAuthError("no")), (300, KermiConnectionError("gone")), (330, None)):
            mock_client.read_sensors.side_effect = effect
            self._poll_at(bridge, t)
            states.append([c for c in bridge.set_state_calls if c["entity_id"].endswith("bridge_status")][-1]["state"])
        assert states == ["auth_error", "unavailable", "ok"]

    def test_refresh_retries_a_rejected_login_at_once(self, bridge, mock_client):
        mock_client.read_sensors.side_effect = KermiAuthError("rejected")
        self._poll_at(bridge, 0)
        asyncio.run(bridge._svc_refresh(None, None, None, {}))
        assert mock_client.read_sensors.await_count == 2


class TestOverlappingPolls:
    @staticmethod
    def _slow_read(mock_client):
        gate = asyncio.Event()

        async def _read():
            await gate.wait()
            return _make_sensors()

        mock_client.read_sensors = AsyncMock(side_effect=_read)
        return gate

    def test_timer_poll_is_skipped_while_one_runs(self, bridge, mock_client):
        async def _run():
            gate = self._slow_read(mock_client)
            first = asyncio.create_task(bridge._poll({}))
            await asyncio.sleep(0)
            await asyncio.wait_for(bridge._poll({}), 1)
            gate.set()
            await first

        asyncio.run(_run())
        assert mock_client.read_sensors.await_count == 1

    def test_refresh_waits_for_the_running_poll(self, bridge, mock_client):
        async def _run():
            gate = self._slow_read(mock_client)
            tasks = [asyncio.create_task(bridge._poll({}))]
            await asyncio.sleep(0)
            tasks.append(asyncio.create_task(bridge._svc_refresh(None, None, None, {})))
            await asyncio.sleep(0.01)
            assert mock_client.read_sensors.await_count == 1
            gate.set()
            await asyncio.gather(*tasks)

        asyncio.run(_run())
        assert mock_client.read_sensors.await_count == 2

    @pytest.mark.parametrize("stop_during", ["read_sensors", "failing read_sensors", "read_control"])
    def test_nothing_is_published_after_terminate(self, mqtt_bridge, mock_client, stop_during):
        async def _run():
            gate = asyncio.Event()

            async def _wait(*_a):
                await gate.wait()
                if stop_during.startswith("failing"):
                    raise KermiConnectionError("client is closed")
                return {} if stop_during == "read_control" else _make_sensors()

            setattr(mock_client, stop_during.split()[-1], AsyncMock(side_effect=_wait))
            poll = asyncio.create_task(mqtt_bridge._poll({}))
            await asyncio.sleep(0.01)
            await mqtt_bridge.terminate()
            mqtt_bridge.call_service_calls.clear()
            gate.set()
            await poll

        asyncio.run(_run())
        assert mqtt_bridge.call_service_calls == []


def test_cleanup_covers_lower_case_curve_shift_topics(mqtt_bridge):
    cleared = {c["topic"] for c in mqtt_bridge.call_service_calls if c.get("payload") == ""}
    for name in ("mk1", "MK1", "mk2", "MK2"):
        assert f"homeassistant/number/kermi_heating_curve_shift_{name}/config" in cleared
