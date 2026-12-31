#!/usr/bin/env python3
"""Deploy kermi-ha-bridge to the live HA instance via Samba, then restart AppDaemon.

Uploads the changed source files. Writes config.yaml and the apps.yaml entry only if they are missing; existing ones
are never changed. Overwritten files are saved to temp/deploy_backup_<time>/ first, and every upload is read back.

Required env vars: EM_SMB_USER, EM_SMB_PASSWORD, EM_HA_TOKEN
First install only: KERMI_HOST, KERMI_PASSWORD, KERMI_CIRCUITS (comma-separated: MK1, MK2, HK)

Exit codes: 0 done; 1 error; 3 blocked by a legionella cycle, nothing written;
4 files uploaded, AppDaemon NOT restarted because of a legionella cycle (run again later).
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import sys
import urllib.request
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import yaml
from smb.base import NotConnectedError, NotReadyError, SMBTimeout
from smb.smb_structs import OperationFailure, ProtocolError
from smb.SMBConnection import SMBConnection

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "apps" / "kermi_bridge"
BACKUP_ROOT = REPO_ROOT / "temp"  # gitignored

HA_HOST = "homeassistant"
HA_PORT = 8123
SMB_SHARE = "addon_configs"
AD_BASE = "a0d7b954_appdaemon/apps"
ADDON = "a0d7b954_appdaemon"
CONFIG_PATH = f"{AD_BASE}/kermi_bridge/config.yaml"
APPS_PATH = f"{AD_BASE}/apps.yaml"
GATE_PATH = f"{AD_BASE}/energy_manager/legionella_gate/state.json"  # written by ha-energy-manager, if installed

APPS_ENTRY = """\
kermi_bridge:
  module: kermi_bridge.kermi_bridge
  class: KermiBridge
  em_config_path: /config/apps/kermi_bridge/config.yaml
"""
_ENTRY_RE = re.compile(r"^kermi_bridge\s*:|^\s+module:\s*kermi_bridge\.kermi_bridge\b", re.MULTILINE)

_CIRCUITS = ("MK1", "MK2", "HK")
_NT_MISSING = (0xC0000034, 0xC000003A)  # object name / object path not found
_SMB_ERRORS = (OperationFailure, ProtocolError, NotConnectedError, NotReadyError, SMBTimeout, OSError)
_GATE_BUSY = ("starting", "preheat", "boost_deferred", "boost")


class DeployError(Exception):
    """Message for the operator; the run ends with exit code 1."""


def _env(name: str, env: Mapping[str, str] = os.environ) -> str:
    value = env.get(name, "")
    if not value.strip():
        raise DeployError(f"required env var {name!r} not set")
    return value


# ── Share ─────────────────────────────────────────────────────────────────────


def _is_missing(exc: OperationFailure) -> bool:
    """pysmb says "Unable to open file" for every reason; only the NT status tells "missing" from "access denied"."""
    status = getattr(exc.smb_messages[-1], "status", None) if exc.smb_messages else None
    return getattr(status, "internal_value", status) in _NT_MISSING  # SMB1 wraps the number


def _read(conn, path: str) -> bytes | None:
    """File content, or None if it does not exist. Any other error propagates."""
    buf = io.BytesIO()
    try:
        conn.retrieveFile(SMB_SHARE, path, buf)
    except OperationFailure as exc:
        if _is_missing(exc):
            return None
        raise
    return buf.getvalue()


def _write(conn, path: str, data: bytes, old: bytes | None) -> None:
    """Store and read back. On failure put the old content back (or remove a new file) and raise."""
    try:
        conn.storeFile(SMB_SHARE, path, io.BytesIO(data))
        if _read(conn, path) == data:
            return
        reason = "content differs after the upload"
    except _SMB_ERRORS as exc:
        reason = _short(exc)
    try:
        if old is None:
            conn.deleteFiles(SMB_SHARE, path)
        else:
            conn.storeFile(SMB_SHARE, path, io.BytesIO(old))
        state = "previous state of this file restored"
    except _SMB_ERRORS:
        state = "this file may be damaged and could NOT be restored"
    raise DeployError(f"upload of {path} failed ({reason}); {state}")


def _short(exc: Exception) -> str:
    return (str(exc).splitlines() or [""])[0] or type(exc).__name__  # pysmb appends packet dumps


# ── File contents ─────────────────────────────────────────────────────────────


def new_config(env: Mapping[str, str]) -> bytes:
    """config.yaml for a first install."""
    host, password, names = (_env(n, env) for n in ("KERMI_HOST", "KERMI_PASSWORD", "KERMI_CIRCUITS"))
    circuits = [c.strip().upper() for c in names.split(",")]
    if not set(circuits) <= set(_CIRCUITS):
        raise DeployError(f"KERMI_CIRCUITS must be a comma-separated list of {', '.join(_CIRCUITS)}, got {names!r}")
    section = {"host": host, "password": password, "circuits": circuits}
    section |= {"timeout_s": 10, "poll_interval_s": 30, "max_failures": 5}
    return yaml.safe_dump({"kermi_bridge": section}, sort_keys=False, allow_unicode=True).encode()


def patched_apps_yaml(live: str | None) -> str | None:
    """apps.yaml with the bridge entry appended; None if it is there. Not parsed: other apps may use !secret."""
    if live is None or not live.strip():
        return APPS_ENTRY
    return None if _ENTRY_RE.search(live) else live.rstrip() + "\n\n" + APPS_ENTRY


# ── Legionella check ──────────────────────────────────────────────────────────


def gate_decision(raw: bytes | None, now: datetime) -> tuple[bool, str]:
    """(blocked, reason) from ha-energy-manager's gate file; `now` in site time. Unclear content blocks."""
    if raw is None:
        return False, "no gate file (ha-energy-manager not installed)"
    try:
        gate = json.loads(raw)
        state = gate["state"]
        age = now - datetime.fromisoformat(gate["transition_ts"]).astimezone(UTC)
        if datetime.fromisoformat(gate["transition_ts"]).tzinfo is None:
            raise ValueError("transition_ts without time zone")
        if state in _GATE_BUSY:
            return True, f"legionella cycle running (state {state})"
        if age < timedelta(seconds=30):
            return True, f"legionella state changed less than 30 s ago (now {state})"
        if state == "planned":
            day = date.fromisoformat(gate["planned_date"])
            due = datetime(day.year, day.month, day.day, int(gate["planned_hour"]), tzinfo=now.tzinfo)
            when = f"legionella cycle planned for {due:%Y-%m-%d %H:%M}"
            return -timedelta(hours=2) <= due - now <= timedelta(minutes=30), when
        if state == "idle":
            return False, "no legionella cycle"
        raise ValueError(f"unknown state {state!r}")
    except (ValueError, TypeError, KeyError) as exc:
        return True, f"gate file not understood ({type(exc).__name__}: {exc})"


# ── Home Assistant ────────────────────────────────────────────────────────────


def _ha_request(token: str, path: str, body: dict | None = None) -> bytes:
    req = urllib.request.Request(
        f"http://{HA_HOST}:{HA_PORT}/api/{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


def ha_time_zone(token: str) -> ZoneInfo:
    """Site time zone; also proves host and token before anything is written."""
    return ZoneInfo(json.loads(_ha_request(token, "config"))["time_zone"])


def restart_appdaemon(token: str) -> None:
    _ha_request(token, "services/hassio/addon_restart", {"addon": ADDON})


# ── Run ───────────────────────────────────────────────────────────────────────


def _connect() -> SMBConnection:
    conn = SMBConnection(_env("EM_SMB_USER"), _env("EM_SMB_PASSWORD"), "deploy", HA_HOST, use_ntlm_v2=True)
    if not conn.connect(HA_HOST, 445, timeout=15):
        raise DeployError("SMB login refused")
    return conn


def _planned_writes(conn) -> list[tuple[str, bytes, bytes | None]]:
    """(path, new, old) in upload order: config, modules, main module, apps.yaml. AppDaemon may reload in between."""
    writes = []
    if _read(conn, CONFIG_PATH) is None:
        writes.append((CONFIG_PATH, new_config(os.environ), None))
    for file in sorted(APP_DIR.glob("*.py"), key=lambda p: (p.name == "kermi_bridge.py", p.name)):
        path = f"{AD_BASE}/kermi_bridge/{file.name}"
        new, old = file.read_bytes(), _read(conn, path)
        if new != old:
            writes.append((path, new, old))
    apps = _read(conn, APPS_PATH)
    patched = patched_apps_yaml(None if apps is None else apps.decode())
    if patched is not None:
        writes.append((APPS_PATH, patched.encode(), apps))
    return writes


def _back_up(writes: list[tuple[str, bytes, bytes | None]]) -> pathlib.Path | None:
    """Local copy, not on the share: AppDaemon would load a second copy under apps/."""
    folder = BACKUP_ROOT / f"deploy_backup_{datetime.now():%Y%m%d-%H%M%S}"
    old_files = [(path, old) for path, _new, old in writes if old is not None]
    for path, old in old_files:
        target = folder / path.removeprefix(f"{AD_BASE}/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old)
    return folder if old_files else None


def _deploy(conn, token: str) -> int:
    zone = ha_time_zone(token)
    blocked, reason = gate_decision(_read(conn, GATE_PATH), datetime.now(zone))
    print(f"Legionella check: {reason}")
    if blocked:
        print(f"BLOCKED, nothing written: {reason}. Run again later.", file=sys.stderr)
        return 3

    writes = _planned_writes(conn)
    backup = _back_up(writes)
    print(f"Backup: {backup}" if backup else "Backup: no existing file is overwritten")
    if not writes:
        print("All files are up to date, nothing to upload")
    try:
        if any(old is None for _path, _new, old in writes):
            try:
                conn.createDirectory(SMB_SHARE, f"{AD_BASE}/kermi_bridge")
            except OperationFailure:
                pass  # exists already; otherwise the first upload fails
        for path, new, old in writes:
            _write(conn, path, new, old)
            print(f"  uploaded {path}")
    except DeployError as exc:
        raise DeployError(f"{exc}. AppDaemon NOT restarted. Run again to repair; backup: {backup}") from None

    try:
        blocked, reason = gate_decision(_read(conn, GATE_PATH), datetime.now(zone))
    except _SMB_ERRORS as exc:
        blocked, reason = True, f"gate file not readable ({_short(exc)})"
    if blocked:
        print(f"Files uploaded, AppDaemon NOT restarted: {reason}. Run again later.", file=sys.stderr)
        return 4
    try:
        restart_appdaemon(token)
    except OSError as exc:
        raise DeployError(f"files uploaded, but the restart failed ({exc}): restart AppDaemon manually") from None
    print("AppDaemon restart triggered, takes about 2 minutes.")
    return 0


def main(conn=None) -> int:
    try:
        token = _env("EM_HA_TOKEN")
        conn = conn or _connect()
        try:
            return _deploy(conn, token)
        finally:
            conn.close()
    except DeployError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
    except (*_SMB_ERRORS, ValueError, KeyError) as exc:
        print(f"ERROR: {type(exc).__name__}: {_short(exc)}. Nothing written.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
