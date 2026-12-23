"""Tests for MQTTMixin: "no value" placeholders on numeric / binary sensors go out as "None"."""

from __future__ import annotations

import pytest
from kermi_bridge.mqtt_mixin import MQTTMixin


class _App(MQTTMixin):
    def __init__(self, fail: bool = False):
        self.calls: list[dict] = []
        self.log_calls: list[str] = []
        self.fail = fail
        self._mqtt_setup(
            {"mqtt_discovery": True, "mqtt_namespace": "mqtt"},
            "kermi_bridge",
            {"identifiers": ["em_kermi_bridge"], "name": "Kermi"},
        )

    def call_service(self, service: str, **kwargs) -> None:
        if self.fail:
            raise RuntimeError("broker down")
        self.calls.append({"service": service, **kwargs})

    def log(self, msg: str, level: str = "INFO") -> None:
        self.log_calls.append(f"[{level}] {msg}")

    def payloads(self, uid: str) -> list[str]:
        return [c["payload"] for c in self.calls if c.get("topic") == self._state_topic(uid)]


@pytest.fixture
def app():
    return _App()


class TestUnknownPlaceholder:
    """HA rejects a non-numeric state on a numeric sensor (unit, state_class or a device_class other than
    enum) and keeps the old value; "None" is the MQTT literal for unknown there and on binary sensors."""

    @pytest.mark.parametrize("placeholder", ["unavailable", "unknown", ""])
    def test_numeric_sensor_raw(self, app, placeholder):
        app._mqtt_publish_sensor_discovery("kermi_cop", "COP", "", "mdi:gauge", None, "measurement")
        app._mqtt_set_sensor_raw("kermi_cop", placeholder)
        assert app.payloads("kermi_cop") == ["None"]

    def test_numeric_sensor_set_sensor(self, app):
        app._mqtt_publish_sensor_discovery("kermi_outside_temp", "T", "°C", "mdi:x", "temperature", None)
        app._mqtt_set_sensor("kermi_outside_temp", "unavailable")
        assert app.payloads("kermi_outside_temp") == ["None"]

    @pytest.mark.parametrize(
        ("unit", "dc", "sc"),
        [("h", None, None), ("", None, "measurement"), ("", "power", None), ("", "timestamp", None)],
    )
    def test_any_numeric_or_datetime_marker(self, app, unit, dc, sc):
        app._mqtt_publish_sensor_discovery("n", "N", unit, "mdi:x", dc, sc)
        app._mqtt_set_sensor_raw("n", "unavailable")
        assert app.payloads("n") == ["None"]

    @pytest.mark.parametrize("dc", [None, "enum"])
    def test_text_sensor_unchanged(self, app, dc):
        app._mqtt_publish_sensor_discovery("kermi_hp_state", "State", "", "mdi:x", dc, None)
        app._mqtt_set_sensor_raw("kermi_hp_state", "unavailable")
        assert app.payloads("kermi_hp_state") == ["unavailable"]

    def test_binary_sensor(self, app):
        app._mqtt_publish_binary_sensor_discovery("kermi_evu_lock", "EVU", "mdi:lock", "lock")
        app._mqtt_set_sensor_raw("kermi_evu_lock", "unavailable")
        app._mqtt_set_sensor_raw("kermi_evu_lock", "ON")
        assert app.payloads("kermi_evu_lock") == ["None", "ON"]

    def test_undiscovered_uid_unchanged(self, app):
        app._mqtt_set_sensor_raw("never", "unavailable")
        assert app.payloads("never") == ["unavailable"]

    def test_numbers_unchanged(self, app):
        app._mqtt_publish_sensor_discovery("kermi_cop", "COP", "", "mdi:gauge", None, "measurement")
        app._mqtt_set_sensor("kermi_cop", 3.25)
        app._mqtt_set_sensor_raw("kermi_cop", "2.5")
        assert app.payloads("kermi_cop") == ["3.25", "2.5"]

    def test_recorded_even_when_discovery_publish_fails(self):
        a = _App(fail=True)
        a._mqtt_publish_sensor_discovery("kermi_cop", "COP", "", "mdi:gauge", None, "measurement")
        a._mqtt_publish_binary_sensor_discovery("kermi_evu_lock", "EVU", "mdi:lock", "lock")
        a.fail = False
        a._mqtt_set_sensor_raw("kermi_cop", "unavailable")
        a._mqtt_set_sensor_raw("kermi_evu_lock", "unavailable")
        assert a.payloads("kermi_cop") == ["None"]
        assert a.payloads("kermi_evu_lock") == ["None"]

    def test_works_without_mqtt_setup(self):
        bare = _App.__new__(_App)
        assert bare._mqtt_nullable_sensor_set() == set()

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_number_is_unknown(self, app, value):
        app._mqtt_publish_sensor_discovery("kermi_energy", "E", "kWh", "mdi:x", "energy", "total_increasing")
        app._mqtt_set_sensor("kermi_energy", value)
        assert app.payloads("kermi_energy") == ["None"]
