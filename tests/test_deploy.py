"""Tests for scripts/deploy.py (loaded by path; SMB and HA are faked)."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from smb.smb2_structs import SMB2Message
from smb.smb_structs import OperationFailure

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "deploy.py"
_spec = importlib.util.spec_from_file_location("kermi_deploy", _SCRIPT)
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

BASE = "a0d7b954_appdaemon/apps"
CONFIG = f"{BASE}/kermi_bridge/config.yaml"
APPS = f"{BASE}/apps.yaml"
GATE = f"{BASE}/energy_manager/legionella_gate/state.json"
BRIDGE = f"{BASE}/kermi_bridge/kermi_bridge.py"
CLIENT = f"{BASE}/kermi_bridge/kermi_client.py"
NOT_FOUND, PATH_NOT_FOUND, ACCESS_DENIED = 0xC0000034, 0xC000003A, 0xC0000022
ZONE = ZoneInfo("Europe/Zurich")
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=ZONE)
LIVE_APPS = b"other:\n  module: other\n  class: Other\n  key: !secret other_key\n"


def _failure(status):
    """What pysmb raises: the same "Unable to open file" text for every reason, the reason only in the status."""
    message = SMB2Message()
    message.status = status
    return OperationFailure("Failed to retrieve x on y: Unable to open file", [message])


class FakeShare:
    def __init__(self, files=None, dirs=()):
        self.files = dict(files or {})
        self.dirs = {BASE, *dirs, *(p.rsplit("/", 1)[0] for p in self.files)}
        self.written = []
        self.read_status = {}  # path -> NT status to fail with
        self.store_hook = lambda path, data: data  # may change the data or raise

    def retrieveFile(self, _share, path, buf):
        if path in self.read_status:
            raise _failure(self.read_status[path])
        if path not in self.files:
            raise _failure(NOT_FOUND if path.rsplit("/", 1)[0] in self.dirs else PATH_NOT_FOUND)
        buf.write(self.files[path])

    def storeFile(self, _share, path, buf):
        if path.rsplit("/", 1)[0] not in self.dirs:
            raise _failure(PATH_NOT_FOUND)
        self.files[path] = b""  # the share truncates first
        self.written.append(path)
        self.files[path] = self.store_hook(path, buf.read())

    def createDirectory(self, _share, path):
        if path in self.dirs:
            raise _failure(0xC0000035)
        self.dirs.add(path)

    def deleteFiles(self, _share, path):
        del self.files[path]

    def close(self):
        pass


def _local(name):
    return (deploy.APP_DIR / name).read_bytes()


def _live(**extra):
    """An installed bridge with an outdated client and bridge module."""
    files = {f"{BASE}/kermi_bridge/{p.name}": p.read_bytes() for p in deploy.APP_DIR.glob("*.py")}
    files |= {BRIDGE: b"# old bridge\n", CLIENT: b"# old client\n", CONFIG: b"kermi_bridge:\n  device_id: keep-me\n"}
    files[APPS] = LIVE_APPS + b"\nkermi_bridge:\n  module: kermi_bridge.kermi_bridge\n"
    return FakeShare(files | extra)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    """No credentials for a new config; HA answers; `restarts` counts restarts."""
    for name in ("KERMI_HOST", "KERMI_PASSWORD", "KERMI_CIRCUITS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EM_HA_TOKEN", "test-token")
    monkeypatch.setattr(deploy, "BACKUP_ROOT", tmp_path / "temp")
    monkeypatch.setattr(deploy, "ha_time_zone", lambda _token: ZONE)
    monkeypatch.setattr(deploy, "restart_appdaemon", lambda _token: env.restarts.append(1))
    env.restarts = []
    env.backups = tmp_path / "temp"


def _backups():
    return {str(p.relative_to(env.backups)).split("/", 1)[1]: p for p in env.backups.rglob("*") if p.is_file()}


def _new_install(monkeypatch, password="pw", circuits="MK1"):
    monkeypatch.setenv("KERMI_HOST", "192.0.2.10")
    monkeypatch.setenv("KERMI_PASSWORD", password)
    monkeypatch.setenv("KERMI_CIRCUITS", circuits)


# ── Config ────────────────────────────────────────────────────────────────────


def test_existing_config_is_never_written(monkeypatch):
    _new_install(monkeypatch)
    share = _live()
    assert deploy.main(share) == 0
    assert CONFIG not in share.written
    assert b"keep-me" in share.files[CONFIG]
    assert env.restarts == [1]


@pytest.mark.parametrize("missing", ["KERMI_HOST", "KERMI_PASSWORD", "KERMI_CIRCUITS"])
def test_missing_config_needs_all_three_variables(monkeypatch, capsys, missing):
    _new_install(monkeypatch)
    monkeypatch.delenv(missing)
    share = FakeShare({APPS: LIVE_APPS})
    assert deploy.main(share) == 1
    assert share.written == [] and env.restarts == []
    assert missing in capsys.readouterr().err


def test_new_config_round_trips_special_characters(monkeypatch):
    _new_install(monkeypatch, password='a"b\\c#d: e', circuits="mk1, HK")
    share = FakeShare({APPS: LIVE_APPS})
    assert deploy.main(share) == 0
    section = yaml.safe_load(share.files[CONFIG])["kermi_bridge"]
    assert section["password"] == 'a"b\\c#d: e'
    assert section["circuits"] == ["MK1", "HK"]


@pytest.mark.parametrize("circuits", ["MK9", "MK1,,HK", " "])
def test_unknown_circuit_is_refused(monkeypatch, circuits):
    _new_install(monkeypatch, circuits=circuits)
    share = FakeShare({APPS: LIVE_APPS})
    assert deploy.main(share) == 1
    assert share.written == []


# ── Reading and writing the share ─────────────────────────────────────────────


@pytest.mark.parametrize("path", [CONFIG, APPS, GATE, CLIENT])
def test_read_error_stops_before_any_write(monkeypatch, path):
    """ "Access denied" is not "missing": treating it so would overwrite the live file."""
    _new_install(monkeypatch)
    share = _live()
    share.read_status[path] = ACCESS_DENIED
    assert deploy.main(share) == 1
    assert share.written == [] and env.restarts == []


def test_first_install_creates_the_folder_and_writes_in_order(monkeypatch):
    _new_install(monkeypatch)
    share = FakeShare()
    assert deploy.main(share) == 0
    assert share.written[0] == CONFIG
    assert share.written[-2:] == [BRIDGE, APPS]
    assert share.files[CLIENT] == _local("kermi_client.py")


def test_only_changed_files_are_uploaded_bridge_last():
    share = _live()
    assert deploy.main(share) == 0
    assert share.written == [CLIENT, BRIDGE]


def test_overwritten_files_are_backed_up_first():
    share = _live()

    def _hook(_path, data):
        assert set(_backups()) == {"kermi_bridge/kermi_bridge.py", "kermi_bridge/kermi_client.py"}
        return data

    share.store_hook = _hook
    assert deploy.main(share) == 0
    assert _backups()["kermi_bridge/kermi_client.py"].read_bytes() == b"# old client\n"


def test_nothing_changed_restarts_without_a_backup(capsys):
    share = _live()
    assert deploy.main(share) == 0
    share.written.clear()
    count = len(_backups())
    assert deploy.main(share) == 0
    assert share.written == [] and len(_backups()) == count and env.restarts == [1, 1]
    assert "nothing to upload" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["mismatch", "exception"])
def test_failed_upload_means_no_restart_and_the_file_is_put_back(capsys, fault):
    share = _live()
    failed = []

    def _hook(path, data):
        if path == BRIDGE and not failed:
            failed.append(1)
            if fault == "exception":
                raise TimeoutError("timed out")
            return data[:10]
        return data

    share.store_hook = _hook
    assert deploy.main(share) == 1
    assert env.restarts == []
    assert share.files[BRIDGE] == b"# old bridge\n"
    assert str(env.backups) in capsys.readouterr().err


def test_failed_new_config_is_removed(monkeypatch):
    """A truncated new config would count as "existing" on the next run."""
    _new_install(monkeypatch)
    share = FakeShare({APPS: LIVE_APPS})
    share.store_hook = lambda path, data: data[:10] if path == CONFIG else data
    assert deploy.main(share) == 1
    assert CONFIG not in share.files


# ── apps.yaml ─────────────────────────────────────────────────────────────────


def test_apps_yaml_with_secret_tag_gets_the_entry_appended(monkeypatch):
    _new_install(monkeypatch)
    share = FakeShare({APPS: LIVE_APPS})
    assert deploy.main(share) == 0
    text = share.files[APPS].decode()
    assert text.startswith(LIVE_APPS.decode())
    entry = yaml.safe_load(text[len(LIVE_APPS) :])["kermi_bridge"]
    assert entry["em_config_path"] == "/config/apps/kermi_bridge/config.yaml"
    assert (entry["module"], entry["class"]) == ("kermi_bridge.kermi_bridge", "KermiBridge")


@pytest.mark.parametrize("live", ["kermi_bridge:\n  x: 1\n", "heat:\n  module: kermi_bridge.kermi_bridge\n"])
def test_existing_entry_is_left_alone(live):
    assert deploy.patched_apps_yaml(live) is None


# ── Legionella check ──────────────────────────────────────────────────────────


def _gate(state="idle", age_s=3600, **fields):
    data = {"state": state, "transition_ts": (NOW - timedelta(seconds=age_s)).astimezone(UTC).isoformat()}
    return json.dumps(data | fields).encode()


@pytest.mark.parametrize(
    ("raw", "blocked"),
    [
        (None, False),
        (_gate(), False),
        *[(_gate(s), True) for s in ("starting", "preheat", "boost_deferred", "boost")],
        (_gate(age_s=10), True),
        (_gate(age_s=-3600), True),
        (_gate(transition_ts=None), True),
        (_gate(transition_ts="soon"), True),
        (_gate(transition_ts="2026-12-23T08:00:00"), True),  # no zone
        (_gate("planned", planned_date="2026-12-23", planned_hour=13), False),
        (_gate("planned", planned_date="2026-12-23", planned_hour=12), True),
        (_gate("planned", planned_date="2026-12-23", planned_hour=11), True),
        (_gate("planned", planned_date="2026-12-23", planned_hour=9), False),
        (_gate("planned", planned_date="2026-12-24", planned_hour=12), False),
        (_gate("planned", planned_date=None, planned_hour=None), True),
        (_gate("planned", planned_date="2026-12-23", planned_hour=25), True),
        (_gate("something_new"), True),
        (b"[]", True),
        (b"{broken", True),
        (b"\xff\xfe", True),
    ],
)
def test_gate_decision(raw, blocked):
    assert deploy.gate_decision(raw, NOW)[0] is blocked


def test_block_before_write_is_exit_3(capsys):
    share = _live(**{GATE: _gate("boost")})
    assert deploy.main(share) == 3
    assert share.written == [] and env.restarts == []
    assert "boost" in capsys.readouterr().err


def test_cycle_started_during_upload_is_exit_4():
    share = _live(**{GATE: _gate(transition_ts="2026-01-01T00:00:00+00:00")})

    def _hook(_path, data):
        share.files[GATE] = _gate("boost")
        return data

    share.store_hook = _hook
    assert deploy.main(share) == 4
    assert share.files[BRIDGE] == _local("kermi_bridge.py")
    assert env.restarts == []


def test_unreadable_gate_after_the_upload_does_not_restart():
    share = _live()

    def _hook(_path, data):
        share.read_status[GATE] = ACCESS_DENIED
        return data

    share.store_hook = _hook
    assert deploy.main(share) == 4
    assert env.restarts == []


# ── Home Assistant ────────────────────────────────────────────────────────────


def test_unreachable_ha_stops_before_any_write(monkeypatch):
    def _refuse(_token):
        raise OSError("401")

    monkeypatch.setattr(deploy, "ha_time_zone", _refuse)
    share = _live()
    assert deploy.main(share) == 1
    assert share.written == []


def test_failed_restart_says_the_files_are_uploaded(monkeypatch, capsys):
    def _refuse(_token):
        raise TimeoutError("timed out")

    monkeypatch.setattr(deploy, "restart_appdaemon", _refuse)
    share = _live()
    assert deploy.main(share) == 1
    assert "restart AppDaemon manually" in capsys.readouterr().err
    assert share.written
