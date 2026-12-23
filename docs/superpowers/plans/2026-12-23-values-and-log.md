# Values and Log Text Implementation Plan (decisions 4, 5 and 6)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** No password in the log, no invented 0.0, and a readable EVU lock.

**Spec:** `docs/2026-12-23-local-review-report.md` on branch `docs/local-review`; owner approved all decisions except #8 on 2026-12-23.

## Global Constraints
- Base `9b52f7c` (`fix/mqtt-unknown-state`), 530 tests green. No push, merge, deploy or live write.
- Tests: `/home/jovyan/my_envs/kermi-ha-bridge/bin/python -m pytest tests/ -q`.
- Existing tests stay unchanged unless they assert the old 0.0 or `lock` class. CHANGELOG `[Unreleased]` entry; README where behaviour changes.

## Decisions
- **YAML error (4):** `load_config` reports `Failed to parse <path>: YAML syntax error at line L, column C` (1-based) where the broken element starts, plus the line where it was noticed, or without the position if there is none. Raised `from None`, so a traceback does not print the text either.
- **NaN and infinity (5):** become "no value" at the source: `_float` in `KermiClient._parse_sensors` returns None. `_mqtt_set_sensor` publishes `unknown` instead of 0.0 as a second guard; the existing placeholder rule turns that into `None` for numeric sensors. The control read and the write readback treat such a setpoint or curve shift as unreadable, also when the conversion raises `OverflowError`.
- **EVU lock (6):** no `device_class` in discovery and in `_ENTITY_ATTRS`. HA then shows On/Off instead of Locked/Unlocked. State values, entity id and icon stay, so automations and ha-energy-manager (`on`/`off`) are unaffected.

## Review Focus
- Syntax error directly on the password line: no part of the password in the message or the exception chain.
- Energy counter NaN: `None` published, not 0.0.
- `Infinity` in both modes.
- Setpoint readback NaN: the number entity keeps its value, no HA error.

### Task 1: log text
**Files:** `apps/kermi_bridge/config_loader.py`, `tests/test_kermi_bridge_config.py`.
- [x] Failing test `test_yaml_error_does_not_show_the_password`: an unclosed quote on the password line; assert the password is not in `str(exc)`, `exc.__cause__ is None`, `exc.__suppress_context__`, and `line` is in the text. Implement; commit.

### Task 2: NaN and infinity
**Files:** `kermi_client.py`, `mqtt_mixin.py`, `kermi_bridge.py`, their tests, README if it mentions 0.0.
- [x] Failing tests: `test_non_finite_value_is_none` (client, parametrised nan/inf/-inf), `test_non_finite_number_is_unknown` (mixin), `test_non_finite_setpoint_is_not_published` (control read). Implement; commit.

### Task 3: EVU lock
- [x] Failing test `test_evu_lock_has_no_device_class` (discovery payload and legacy attributes). Implement, README, CHANGELOG, full suite. Commit.

## Review
Independent review 2026-12-23: filter in the shared normaliser so that both read paths are covered, `OverflowError` on infinity (it would have ended the whole poll), YAML errors without a position. All worked in above.
