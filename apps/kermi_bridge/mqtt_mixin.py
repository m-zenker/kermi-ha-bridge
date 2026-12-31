"""MQTT Discovery mixin for AppDaemon apps.

Provides helpers for publishing HA MQTT Discovery configs, state, attributes,
availability, and command subscriptions.  Mix into an AppDaemon app alongside
``hass.Hass``::

    class MyApp(MQTTMixin, hass.Hass): ...

Call ``_mqtt_setup(self.args, slug, device)`` at the top of ``initialize()``
before publishing anything.
"""

from __future__ import annotations

import json
import math
from typing import Any

# HA's MQTT sensor accepts only a number (numeric sensors: a unit, a state_class, or any device_class except
# enum) or a datetime (date/timestamp) on these, and its binary_sensor only its on/off payloads — plus the
# literal "None" for unknown on both. Plain text and enum sensors take any string ("None" would show as text).
_TEXT_DEVICE_CLASSES = frozenset({"enum"})
# Placeholders the bridge publishes for "no value"; on such an entity they go out as "None" (unknown).
_UNKNOWN_PLACEHOLDERS = frozenset({"unavailable", "unknown", ""})


class MQTTMixin:
    """Mixin that adds MQTT Discovery helpers to AppDaemon apps."""

    # ── Setup ──────────────────────────────────────────────────────────────────

    def _mqtt_setup(self, args: dict, app_slug: str, device: dict) -> None:
        """Parse MQTT config keys and store on the instance."""
        self._mqtt_enabled: bool = bool(args.get("mqtt_discovery", False))
        self._mqtt_ns: str = str(args.get("mqtt_namespace", "mqtt"))
        self._mqtt_prefix: str = str(args.get("mqtt_discovery_prefix", "homeassistant"))
        self._mqtt_slug: str = app_slug
        self._mqtt_device: dict = device

    def _mqtt_nullable_sensor_set(self) -> set[str]:
        """Uids whose discovery makes HA reject any non-numeric / non-on-off state ("None" = unknown).

        Lazy: tests construct apps via `__new__` and may skip `_mqtt_setup`.
        """
        uids = getattr(self, "_mqtt_nullable_sensors", None)
        if uids is None:
            uids = self._mqtt_nullable_sensors = set()
        return uids

    def _mqtt_state_payload(self, uid: str, payload: str) -> str:
        """Map a "no value" placeholder to "None" for numeric/datetime sensors and binary sensors.

        HA rejects any other value there, logs an error and keeps the old state, so "unavailable"
        would freeze the last reading instead of clearing it.
        """
        if payload in _UNKNOWN_PLACEHOLDERS and uid in self._mqtt_nullable_sensor_set():
            return "None"
        return payload

    # ── Topic helpers ──────────────────────────────────────────────────────────

    @property
    def _mqtt_avail_topic(self) -> str:
        return f"{self._mqtt_prefix}/energy_manager/{self._mqtt_slug}/availability"

    def _state_topic(self, uid: str) -> str:
        return f"{self._mqtt_prefix}/energy_manager/{self._mqtt_slug}/sensor/{uid}/state"

    def _attrs_topic(self, uid: str) -> str:
        return f"{self._mqtt_prefix}/energy_manager/{self._mqtt_slug}/sensor/{uid}/attributes"

    def _cmd_topic(self, platform: str, uid: str) -> str:
        return f"{self._mqtt_prefix}/energy_manager/{self._mqtt_slug}/{platform}/{uid}/set"

    def _discovery_topic(self, platform: str, uid: str) -> str:
        # Scope the topic path to device_id to ensure MQTT doesn't create duplicates when
        # unique_ids match. This prevents HA from appending _2 when old and new entities
        # compete for the same entity_id.
        scoped = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        return f"{self._mqtt_prefix}/{platform}/{scoped}/config"

    # ── Low-level publish ──────────────────────────────────────────────────────

    def _mqtt_publish(self, topic: str, payload: str, retain: bool = True) -> None:
        try:
            self.call_service(
                "mqtt/publish",
                topic=topic,
                payload=payload,
                retain=retain,
                namespace=self._mqtt_ns,
            )
        except Exception as exc:
            self.log(f"MQTT publish failed on {topic}: {exc}", level="WARNING")

    # ── Discovery publishers ────────────────────────────────────────────────────

    def _mqtt_publish_sensor_discovery(
        self,
        uid: str,
        name: str,
        unit: str,
        icon: str,
        dc: str | None,
        sc: str | None,
        json_attrs_topic: str | None = None,
    ) -> None:
        # Recorded before the publish, so a failed discovery publish still leaves the uid known.
        if unit or sc or (dc and dc not in _TEXT_DEVICE_CLASSES):
            self._mqtt_nullable_sensor_set().add(uid)
        # Scope unique_id and object_id to device context to avoid collisions
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "state_topic": self._state_topic(uid),
            "availability_topic": self._mqtt_avail_topic,
            "icon": icon,
            "device": self._mqtt_device,
        }
        if unit:
            payload["unit_of_measurement"] = unit
        if dc:
            payload["device_class"] = dc
        if sc:
            payload["state_class"] = sc
        if json_attrs_topic:
            payload["json_attributes_topic"] = json_attrs_topic
        self._mqtt_publish(self._discovery_topic("sensor", uid), json.dumps(payload))

    def _mqtt_publish_binary_sensor_discovery(
        self, uid: str, name: str, icon: str, dc: str | None, json_attrs_topic: str | None = None
    ) -> None:
        self._mqtt_nullable_sensor_set().add(uid)  # before the publish, see _mqtt_publish_sensor_discovery
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "state_topic": self._state_topic(uid),
            "availability_topic": self._mqtt_avail_topic,
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": icon,
            "device": self._mqtt_device,
        }
        if dc:
            payload["device_class"] = dc
        if json_attrs_topic:
            payload["json_attributes_topic"] = json_attrs_topic
        self._mqtt_publish(self._discovery_topic("binary_sensor", uid), json.dumps(payload))

    def _mqtt_publish_button_discovery(self, uid: str, name: str, icon: str) -> None:
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "command_topic": self._cmd_topic("button", uid),
            "availability_topic": self._mqtt_avail_topic,
            "payload_press": "PRESS",
            "icon": icon,
            "device": self._mqtt_device,
        }
        self._mqtt_publish(self._discovery_topic("button", uid), json.dumps(payload))

    def _mqtt_publish_number_discovery(
        self,
        uid: str,
        name: str,
        unit: str,
        min_val: float,
        max_val: float,
        step: float,
        icon: str,
        mode: str = "box",
    ) -> None:
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "command_topic": self._cmd_topic("number", uid),
            "state_topic": self._state_topic(uid),
            "availability_topic": self._mqtt_avail_topic,
            "unit_of_measurement": unit,
            "min": min_val,
            "max": max_val,
            "step": step,
            "mode": mode,
            "icon": icon,
            "device": self._mqtt_device,
        }
        self._mqtt_publish(self._discovery_topic("number", uid), json.dumps(payload))

    def _mqtt_publish_select_discovery(self, uid: str, name: str, options: list[str], icon: str) -> None:
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "command_topic": self._cmd_topic("select", uid),
            "state_topic": self._state_topic(uid),
            "availability_topic": self._mqtt_avail_topic,
            "options": options,
            "icon": icon,
            "device": self._mqtt_device,
        }
        self._mqtt_publish(self._discovery_topic("select", uid), json.dumps(payload))

    def _mqtt_publish_switch_discovery(self, uid: str, name: str, icon: str) -> None:
        scoped_uid = f"{self._mqtt_device['identifiers'][0]}_{uid}"
        payload: dict = {
            "name": name,
            "unique_id": scoped_uid,
            "object_id": scoped_uid,
            "command_topic": self._cmd_topic("switch", uid),
            "state_topic": self._state_topic(uid),
            "availability_topic": self._mqtt_avail_topic,
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": icon,
            "device": self._mqtt_device,
        }
        self._mqtt_publish(self._discovery_topic("switch", uid), json.dumps(payload))

    # ── State publishers ────────────────────────────────────────────────────────

    def _mqtt_set_sensor(self, uid: str, value: Any) -> None:
        """Publish a numeric sensor value; NaN and infinity go out as unknown."""
        try:
            val = float(value)
            if math.isnan(val) or math.isinf(val):
                val = "unknown"
        except (TypeError, ValueError):
            val = value
        self._mqtt_publish(self._state_topic(uid), self._mqtt_state_payload(uid, str(val)))

    def _mqtt_set_sensor_raw(self, uid: str, value_str: str) -> None:
        """Publish a pre-formatted string state."""
        self._mqtt_publish(self._state_topic(uid), self._mqtt_state_payload(uid, value_str))

    def _mqtt_publish_sensor_attributes(self, uid: str, attrs: dict) -> None:
        self._mqtt_publish(self._attrs_topic(uid), json.dumps(attrs))

    def _mqtt_publish_availability(self, payload: str) -> None:
        self._mqtt_publish(self._mqtt_avail_topic, payload)

    # ── Command subscriptions ───────────────────────────────────────────────────

    def _mqtt_subscribe_command(self, platform: str, uid: str, callback: Any) -> None:
        """Subscribe to a command topic; callback receives (event_name, data, kwargs)."""
        topic = self._cmd_topic(platform, uid)
        self.listen_event(
            callback,
            "MQTT_MESSAGE",
            topic=topic,
            namespace=self._mqtt_ns,
        )

    # ── Cleanup helpers ─────────────────────────────────────────────────────────

    def _mqtt_clear_discovery_topics(self, specs: list[tuple[str, str]]) -> None:
        """Clear retained discovery messages for a list of (platform, node_id) pairs.

        Publishes an empty retained payload to ``{prefix}/{platform}/{node_id}/config``
        for every entry, which removes the retained message from the broker and
        causes HA to delete the corresponding entity.
        """
        for platform, node_id in specs:
            topic = f"{self._mqtt_prefix}/{platform}/{node_id}/config"
            self._mqtt_publish(topic, "", retain=True)
