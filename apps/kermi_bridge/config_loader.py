"""Load and validate kermi_bridge config.yaml in pure Python (stdlib + pyyaml only; no voluptuous)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

_LOGGER = logging.getLogger(__name__)

_VALID_CIRCUITS = {"MK1", "MK2", "HK"}


class ConfigError(Exception):
    """Raised when the configuration file is invalid."""


_ROOT_KEY = "kermi_bridge"

# key -> (default, minimum); all coerced with int()
_INT_KEYS = {
    "poll_interval_s": (30, 10),
    "max_failures": (5, 1),
    "timeout_s": (10, 1),
}


def _fail(path: tuple[str, ...], msg: str) -> ConfigError:
    key_path = " → ".join(path) if path else "(root)"
    return ConfigError(f"Configuration error at '{key_path}': {msg}")


def _coerce(key: str, value: Any, typ: type) -> Any:
    """Coerce like ``vol.Coerce``: ``int("30")`` -> 30, ``float("2.5")`` -> 2.5."""
    try:
        return typ(value)
    except (TypeError, ValueError, OverflowError):
        name = "an integer" if typ is int else "a number"
        raise _fail((_ROOT_KEY, key), f"{key} must be {name}, got {value!r}") from None


def _validate_bridge(bridge: Any) -> dict[str, Any]:
    if not isinstance(bridge, dict):
        raise _fail((_ROOT_KEY,), "expected a dictionary")

    out = dict(bridge)  # extra keys are allowed and preserved

    for key in ("host", "password"):
        if key not in bridge:
            raise _fail((_ROOT_KEY, key), "required key not provided")
        if not isinstance(bridge[key], str):
            raise _fail((_ROOT_KEY, key), f"{key} must be a string")
    if "device_id" in bridge and not isinstance(bridge["device_id"], str):
        raise _fail((_ROOT_KEY, "device_id"), "device_id must be a string")

    for key, (default, minimum) in _INT_KEYS.items():
        value = _coerce(key, bridge.get(key, default), int)
        if value < minimum:
            raise _fail((_ROOT_KEY, key), f"{key} must be >= {minimum}, got {value}")
        out[key] = value

    circuits = bridge.get("circuits", ("MK1", "MK2"))
    if not isinstance(circuits, list | tuple):
        raise _fail((_ROOT_KEY, "circuits"), "circuits must be a list")
    if not circuits:
        raise _fail((_ROOT_KEY, "circuits"), "circuits must not be empty")
    for c in circuits:
        if not isinstance(c, str) or c not in _VALID_CIRCUITS:
            raise _fail((_ROOT_KEY, "circuits"), f"Invalid circuit '{c}'. Valid: {sorted(_VALID_CIRCUITS)}")
    out["circuits"] = list(circuits)

    delay = _coerce("readback_delay_s", bridge.get("readback_delay_s", 2.0), float)
    if not 1 <= delay <= 60:  # also rejects NaN
        raise _fail((_ROOT_KEY, "readback_delay_s"), f"readback_delay_s must be between 1 and 60, got {delay}")
    out["readback_delay_s"] = delay

    return out


def _validate(raw: dict[str, Any]) -> dict[str, Any]:
    if _ROOT_KEY not in raw:
        raise _fail((_ROOT_KEY,), "required key not provided")
    return {**raw, _ROOT_KEY: _validate_bridge(raw[_ROOT_KEY])}  # extra top-level keys preserved


def load_config(path: str | Path) -> dict[str, Any]:
    """Load and validate kermi_bridge config.

    Args:
        path: Path to the YAML config file.

    Returns:
        Validated config dict with defaults applied.

    Raises:
        ConfigError: If file is missing, unparseable, or fails validation.
    """
    path = Path(path)

    if not path.exists():
        raise ConfigError(f"Configuration file not found: {path}")

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        # Position only, and no chained error: the YAML text quotes the file, which holds the password.
        end = getattr(exc, "problem_mark", None)
        start = getattr(exc, "context_mark", None) or end
        where = f" at line {start.line + 1}, column {start.column + 1}" if start else ""
        if end and end.line != start.line:
            where += f" (noticed at line {end.line + 1})"
        raise ConfigError(f"Failed to parse {path}: YAML syntax error{where}") from None

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a YAML mapping, got {type(raw).__name__}")

    config = _validate(raw)

    _LOGGER.debug("KermiBridge configuration loaded from %s", path)
    return config
