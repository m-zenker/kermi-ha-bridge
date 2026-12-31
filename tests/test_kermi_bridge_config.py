"""Schema tests for kermi_bridge config_loader."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from kermi_bridge.config_loader import ConfigError, load_config

# ── Helpers ───────────────────────────────────────────────────────────────────

MINIMAL_CONFIG = {
    "kermi_bridge": {
        "host": "192.168.1.100",
        "password": "test1234",
    }
}


def _write(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "kermi_bridge.yaml"
    p.write_text(yaml.dump(data), encoding="utf-8")
    return p


# ── TestMissingRequiredFields ─────────────────────────────────────────────────


class TestMissingRequiredFields:
    def test_missing_host(self, tmp_path):
        p = _write(tmp_path, {"kermi_bridge": {"password": "test"}})
        with pytest.raises(ConfigError, match="host"):
            load_config(p)

    def test_missing_password(self, tmp_path):
        p = _write(tmp_path, {"kermi_bridge": {"host": "192.168.1.100"}})
        with pytest.raises(ConfigError, match="password"):
            load_config(p)

    def test_missing_kermi_bridge_section(self, tmp_path):
        p = _write(tmp_path, {"other_section": {}})
        with pytest.raises(ConfigError):
            load_config(p)


# ── TestDefaults ──────────────────────────────────────────────────────────────


class TestDefaults:
    def test_poll_interval_default(self, tmp_path):
        cfg = load_config(_write(tmp_path, MINIMAL_CONFIG))
        assert cfg["kermi_bridge"]["poll_interval_s"] == 30

    def test_max_failures_default(self, tmp_path):
        cfg = load_config(_write(tmp_path, MINIMAL_CONFIG))
        assert cfg["kermi_bridge"]["max_failures"] == 5

    def test_timeout_s_default(self, tmp_path):
        cfg = load_config(_write(tmp_path, MINIMAL_CONFIG))
        assert cfg["kermi_bridge"]["timeout_s"] == 10

    def test_circuits_default(self, tmp_path):
        cfg = load_config(_write(tmp_path, MINIMAL_CONFIG))
        assert cfg["kermi_bridge"]["circuits"] == ["MK1", "MK2"]

    def test_device_id_absent_when_not_provided(self, tmp_path):
        cfg = load_config(_write(tmp_path, MINIMAL_CONFIG))
        assert cfg["kermi_bridge"].get("device_id") is None

    def test_explicit_device_id_preserved(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "device_id": "test-uuid-1234"}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["device_id"] == "test-uuid-1234"


# ── TestRangeValidation ───────────────────────────────────────────────────────


class TestRangeValidation:
    def test_poll_interval_below_minimum_rejected(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "poll_interval_s": 9}}
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError, match="poll_interval_s"):
            load_config(p)

    def test_poll_interval_exactly_10_accepted(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "poll_interval_s": 10}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["poll_interval_s"] == 10

    def test_poll_interval_large_value_accepted(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "poll_interval_s": 300}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["poll_interval_s"] == 300

    def test_max_failures_zero_rejected(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "max_failures": 0}}
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError):
            load_config(p)

    def test_max_failures_one_accepted(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "max_failures": 1}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["max_failures"] == 1

    def test_timeout_zero_rejected(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "timeout_s": 0}}
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError):
            load_config(p)


# ── TestCircuitValidation ─────────────────────────────────────────────────────


class TestCircuitValidation:
    def test_all_valid_circuits(self, tmp_path):
        data = {
            "kermi_bridge": {
                **MINIMAL_CONFIG["kermi_bridge"],
                "circuits": ["MK1", "MK2", "HK"],
            }
        }
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["circuits"] == ["MK1", "MK2", "HK"]

    def test_single_circuit(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "circuits": ["HK"]}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["circuits"] == ["HK"]

    def test_invalid_circuit_name_rejected(self, tmp_path):
        data = {
            "kermi_bridge": {
                **MINIMAL_CONFIG["kermi_bridge"],
                "circuits": ["MK1", "MK3"],
            }
        }
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError, match="MK3"):
            load_config(p)

    def test_circuits_not_a_list_rejected(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "circuits": "MK1"}}
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError):
            load_config(p)

    def test_empty_circuit_list_rejected(self, tmp_path):
        data = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "circuits": []}}
        p = _write(tmp_path, data)
        with pytest.raises(ConfigError, match="empty"):
            load_config(p)


# ── TestFileErrors ────────────────────────────────────────────────────────────


class TestFileErrors:
    def test_missing_file(self, tmp_path):
        with pytest.raises(ConfigError, match="not found"):
            load_config(tmp_path / "nonexistent.yaml")

    def test_bad_yaml(self, tmp_path):
        p = tmp_path / "bad.yaml"
        p.write_text("key: [unclosed bracket", encoding="utf-8")
        with pytest.raises(ConfigError, match="parse"):
            load_config(p)

    def test_yaml_error_does_not_show_the_password(self, tmp_path):
        p = tmp_path / "bad.yaml"
        p.write_text('kermi_bridge:\n  password: "s3cret-word\n  host: h\n', encoding="utf-8")
        with pytest.raises(ConfigError, match="line 2") as err:
            load_config(p)
        assert "s3cret" not in str(err.value)
        assert err.value.__cause__ is None and err.value.__suppress_context__

    def test_yaml_error_without_a_position(self, tmp_path):
        p = tmp_path / "bad.yaml"
        p.write_text("kermi_bridge:\n  host: \x07\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="YAML syntax error$"):
            load_config(p)

    def test_non_mapping_yaml(self, tmp_path):
        p = tmp_path / "list.yaml"
        p.write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(p)

    def test_extra_keys_in_top_level_allowed(self, tmp_path):
        data = {**MINIMAL_CONFIG, "other_app": {"foo": "bar"}}
        cfg = load_config(_write(tmp_path, data))
        assert cfg["kermi_bridge"]["host"] == "192.168.1.100"


# ── readback_delay_s (write readback, Plan 3 Task 3) ──────────────────────────


class TestReadbackDelay:
    def test_default_is_two_seconds(self, tmp_path):
        assert load_config(_write(tmp_path, MINIMAL_CONFIG))["kermi_bridge"]["readback_delay_s"] == 2.0

    def test_accepts_float_in_range(self, tmp_path):
        cfg = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "readback_delay_s": 1.5}}
        assert load_config(_write(tmp_path, cfg))["kermi_bridge"]["readback_delay_s"] == 1.5

    @pytest.mark.parametrize("bad", [0.5, 0, 61, -1])
    def test_rejects_out_of_range(self, tmp_path, bad):
        cfg = {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], "readback_delay_s": bad}}
        with pytest.raises(ConfigError, match="readback_delay_s"):
            load_config(_write(tmp_path, cfg))


# ── Dependency guards (regression: voluptuous was re-introduced by a sync) ────

_APPS_DIR = Path(__file__).resolve().parent.parent / "apps"
_ALLOWED_THIRD_PARTY = {"aiohttp", "yaml", "appdaemon"}


def test_config_loader_imports_without_voluptuous(tmp_path):
    """A fresh interpreter with voluptuous blocked must import and load a valid config."""
    cfg_path = _write(tmp_path, MINIMAL_CONFIG)
    code = (
        "import sys\n"
        "sys.modules['voluptuous'] = None\n"  # makes `import voluptuous` raise ImportError
        f"sys.path.insert(0, {str(_APPS_DIR)!r})\n"
        "from kermi_bridge.config_loader import load_config\n"
        f"cfg = load_config({str(cfg_path)!r})\n"
        "assert cfg['kermi_bridge']['poll_interval_s'] == 30\n"
        "print('OK')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_app_modules_import_only_allowed_third_party():
    """Every app module may import only stdlib, kermi_bridge itself, aiohttp, yaml or appdaemon."""
    allowed = set(sys.stdlib_module_names) | {"kermi_bridge"} | _ALLOWED_THIRD_PARTY
    files = sorted((_APPS_DIR / "kermi_bridge").glob("*.py"))
    assert files
    offenders = []
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            else:
                continue
            offenders += [f"{f.name}:{node.lineno} imports {m}" for m in mods if m not in allowed]
    assert not offenders, offenders


# ── Behaviour parity with the former voluptuous schema ────────────────────────


def _kb(**extra):
    return {"kermi_bridge": {**MINIMAL_CONFIG["kermi_bridge"], **extra}}


class TestSchemaParity:
    def test_readback_delay_bounds_inclusive(self, tmp_path):
        assert load_config(_write(tmp_path, _kb(readback_delay_s=1)))["kermi_bridge"]["readback_delay_s"] == 1.0
        assert load_config(_write(tmp_path, _kb(readback_delay_s=60)))["kermi_bridge"]["readback_delay_s"] == 60.0

    @pytest.mark.parametrize("bad", [0.5, 61])
    def test_readback_delay_outside_bounds_rejected(self, tmp_path, bad):
        with pytest.raises(ConfigError, match="readback_delay_s"):
            load_config(_write(tmp_path, _kb(readback_delay_s=bad)))

    def test_readback_delay_coerces_string_to_float(self, tmp_path):
        v = load_config(_write(tmp_path, _kb(readback_delay_s="2.5")))["kermi_bridge"]["readback_delay_s"]
        assert v == 2.5 and isinstance(v, float)

    def test_int_keys_coerce_strings(self, tmp_path):
        kb = load_config(_write(tmp_path, _kb(poll_interval_s="30", max_failures="3", timeout_s="7")))["kermi_bridge"]
        assert (kb["poll_interval_s"], kb["max_failures"], kb["timeout_s"]) == (30, 3, 7)
        assert all(isinstance(kb[k], int) for k in ("poll_interval_s", "max_failures", "timeout_s"))

    @pytest.mark.parametrize("key", ["poll_interval_s", "max_failures", "timeout_s", "readback_delay_s"])
    def test_non_numeric_rejected_with_key_path(self, tmp_path, key):
        with pytest.raises(ConfigError, match=f"kermi_bridge → {key}"):
            load_config(_write(tmp_path, _kb(**{key: "abc"})))

    def test_null_numeric_rejected(self, tmp_path):
        with pytest.raises(ConfigError, match="timeout_s"):
            load_config(_write(tmp_path, _kb(timeout_s=None)))

    def test_circuits_tuple_returned_as_list(self, tmp_path, monkeypatch):
        parsed = {"kermi_bridge": {"host": "h", "password": "p", "circuits": ("HK", "MK1")}}
        monkeypatch.setattr("kermi_bridge.config_loader.yaml.safe_load", lambda _text: parsed)
        circuits = load_config(_write(tmp_path, MINIMAL_CONFIG))["kermi_bridge"]["circuits"]
        assert isinstance(circuits, list)
        assert circuits == ["HK", "MK1"]

    @pytest.mark.parametrize("bad", [[["MK1"]], [1], [None]])
    def test_non_string_circuit_item_rejected(self, tmp_path, bad):
        with pytest.raises(ConfigError, match="kermi_bridge → circuits"):
            load_config(_write(tmp_path, _kb(circuits=bad)))

    def test_default_circuits_is_fresh_list(self, tmp_path):
        a = load_config(_write(tmp_path, MINIMAL_CONFIG))["kermi_bridge"]["circuits"]
        a.append("HK")
        assert load_config(_write(tmp_path, MINIMAL_CONFIG))["kermi_bridge"]["circuits"] == ["MK1", "MK2"]

    def test_extra_keys_in_bridge_section_preserved(self, tmp_path):
        kb = load_config(_write(tmp_path, _kb(custom_flag=True)))["kermi_bridge"]
        assert kb["custom_flag"] is True

    def test_extra_top_level_keys_preserved(self, tmp_path):
        cfg = load_config(_write(tmp_path, {**MINIMAL_CONFIG, "other_app": {"foo": "bar"}}))
        assert cfg["other_app"] == {"foo": "bar"}

    @pytest.mark.parametrize("section", ["a string", ["x"], None, 5])
    def test_non_mapping_bridge_section_rejected(self, tmp_path, section):
        with pytest.raises(ConfigError, match="kermi_bridge"):
            load_config(_write(tmp_path, {"kermi_bridge": section}))

    @pytest.mark.parametrize("key", ["host", "password", "device_id"])
    def test_string_keys_reject_non_strings(self, tmp_path, key):
        with pytest.raises(ConfigError, match=key):
            load_config(_write(tmp_path, _kb(**{key: 123})))

    def test_error_message_names_key_path(self, tmp_path):
        with pytest.raises(ConfigError) as ei:
            load_config(_write(tmp_path, _kb(poll_interval_s=5)))
        assert str(ei.value) == (
            "Configuration error at 'kermi_bridge → poll_interval_s': poll_interval_s must be >= 10, got 5"
        )

    def test_missing_required_key_message(self, tmp_path):
        with pytest.raises(ConfigError) as ei:
            load_config(_write(tmp_path, {"kermi_bridge": {"password": "x"}}))
        assert str(ei.value).startswith("Configuration error at 'kermi_bridge → host'")

    def test_input_not_mutated_defaults_applied(self, tmp_path, monkeypatch):
        parsed = {"kermi_bridge": {"host": "h", "password": "p"}}
        monkeypatch.setattr("kermi_bridge.config_loader.yaml.safe_load", lambda _text: parsed)
        kb = load_config(_write(tmp_path, MINIMAL_CONFIG))["kermi_bridge"]
        assert kb["readback_delay_s"] == 2.0 and kb["circuits"] == ["MK1", "MK2"]
        assert parsed == {"kermi_bridge": {"host": "h", "password": "p"}}
