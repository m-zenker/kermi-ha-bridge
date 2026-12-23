# Safe deploy.py Implementation Plan (decision 1)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** `scripts/deploy.py` never damages the live config, never restarts AppDaemon during a legionella cycle, and leaves a backup.

**Architecture:** Turn the top-level script into functions with `main(conn=None) -> int`. Order: read everything, check, back up, write, verify, check again, restart.

**Tech Stack:** Python 3.13, pysmb, pyyaml, urllib.

**Spec:** `docs/2026-12-23-local-review-report.md` on branch `docs/local-review`; owner approved all decisions except #8 on 2026-12-23.

## Global Constraints
- Base `9b52f7c` (`fix/mqtt-unknown-state`), 530 tests green. No push, merge, deploy or live write.
- Tests: `/home/jovyan/my_envs/kermi-ha-bridge/bin/python -m pytest tests/ -q`.
- Exit codes as in ha-energy-manager: 1 error, 3 blocked by legionella before any write, 4 files uploaded but AppDaemon NOT restarted.
- The legionella check is a small copy: this repo is public and must work without ha-energy-manager.

## Decisions
- **Config:** `config.yaml` is written only if it is missing. Only then are `KERMI_HOST`, `KERMI_PASSWORD`, `KERMI_CIRCUITS` needed (all three required, circuits checked against MK1/MK2/HK), written with `yaml.safe_dump`.
- **Missing or unreadable:** pysmb reports "Unable to open file" for every reason, so only NT status 0xC0000034 or 0xC000003A counts as missing. Any other read error ends the run with exit 1 before the first write.
- **Backup:** local, `temp/deploy_backup_<YYYYmmdd-HHMMSS>/` (gitignored), every live file that will be overwritten. Not on the share under `apps/`, where AppDaemon would load it.
- **Upload:** only files whose content differs. Order: config.yaml (if missing), other modules, `kermi_bridge.py`, apps.yaml (if the entry is missing), because AppDaemon may reload in between. The folder is created on a first install. Each upload is read back; on an error or mismatch the old content is put back (a new file is removed), exit 1, no restart, backup path printed.
- **apps.yaml:** never parsed (other apps may use `!secret`). The entry counts as present if a line matches `^kermi_bridge\s*:` or `^\s+module:\s*kermi_bridge\.kermi_bridge\b`. A new entry gets `em_config_path: /config/apps/kermi_bridge/config.yaml`, the path that belongs to the `addon_configs` share this script writes to. A missing apps.yaml is created.
- **Legionella check:** file `a0d7b954_appdaemon/apps/energy_manager/legionella_gate/state.json`, before the first write (exit 3) and again before the restart (exit 4). There is no override. Exit 3 comes before the upload, so a stuck `boost` state blocks the script until ha-energy-manager writes a new state.

| Gate file | Result |
|---|---|
| missing (no ha-energy-manager) | note, continue |
| state `starting`, `preheat`, `boost_deferred`, `boost` | block |
| `transition_ts` less than 30 s ago, in the future, missing or without a zone | block |
| `planned`, due between 30 min ahead and 2 h past | block |
| other known state, or planned at another time | continue |
| `planned` without a valid date and hour | block |
| unreadable or unknown content | block |

  `planned_date`/`planned_hour` are local time. The zone comes from HA `GET /api/config` (`time_zone`), which also proves the token before the first write.
- **Restart:** 15 s timeout; on failure exit 1 with "files uploaded, restart AppDaemon manually".
- The repo's `apps.yaml` is no longer copied; it stays as the manual-install example.

## Review Focus
- A password with `"`, `\` or `#` survives a first install.
- `!secret` in another app does not stop the run.
- An SMB error that is not "not found" while reading the config: no write at all.
- A cycle starts between upload and restart: exit 4, no restart.
- Second run with nothing changed: no upload, no backup directory, still restarts and says so.

### Task 1: safe reads, config, backup, apps.yaml
**Files:** Modify `scripts/deploy.py`; Create `tests/test_deploy.py` (load by path as `test_diagnose_kermi.py` does; fake connection = dict of path -> bytes with `retrieveFile`/`storeFile`).
**Interfaces:** Produces `main(conn=None) -> int`, `new_config(env: Mapping[str, str]) -> bytes`, `patched_apps_yaml(live: str | None) -> str | None` (None = nothing to do), `ha_time_zone(token: str) -> ZoneInfo`, `restart_appdaemon(token: str) -> None`.
- [x] Failing tests: `test_existing_config_is_never_written`, `test_missing_config_needs_all_three_variables`, `test_new_config_round_trips_special_characters`, `test_unknown_circuit_is_refused`, `test_read_error_stops_before_any_write`, `test_overwritten_files_are_backed_up_first`, `test_unchanged_files_are_not_uploaded`, `test_bridge_module_is_uploaded_last`, `test_readback_mismatch_means_no_restart`, `test_apps_yaml_with_secret_tag`, `test_new_apps_entry_uses_the_addon_path`.
- [x] Run: all fail (the script connects on import today). Implement. Run: pass. Commit.

### Task 2: legionella check
**Interfaces:** Produces `gate_decision(raw: bytes | None, now: datetime) -> tuple[bool, str]` (blocked, reason).
- [x] Failing tests: the table above, parametrised, plus `test_block_before_write_is_exit_3`, `test_cycle_started_during_upload_is_exit_4`.
- [x] Implement, full suite, CHANGELOG, script docstring. Commit.

## Review
Independent review 2026-12-23: "not found" must come from the NT status, folder creation, upload order, failing uploads, restart timeout and gate edge cases. All worked in above. Not taken: an override for a gate that never clears; that is the owner's decision.
