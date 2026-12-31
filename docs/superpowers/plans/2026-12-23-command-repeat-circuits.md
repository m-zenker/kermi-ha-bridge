# Command Repeats and Circuits Implementation Plan (decisions 3 and 7)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Changing a setting A, B, A within 5 s ends on A, and service calls use the configured circuits.

**Spec:** `docs/2026-12-23-local-review-report.md` on branch `docs/local-review`; owner approved all decisions except #8 on 2026-12-23.

## Global Constraints
- Base `9b52f7c` (`fix/mqtt-unknown-state`), 530 tests green. No push, merge, deploy or live write.
- Tests: `/home/jovyan/my_envs/kermi-ha-bridge/bin/python -m pytest tests/ -q`.
- Existing tests change only where this plan names them. CHANGELOG `[Unreleased]` entry; README where behaviour changes.

## Decisions
- **Repeats:** `_cmd_allowed(key: str, value: object = None, cooldown_s: float = 5.0) -> bool` keeps the last accepted `(value, time)` per setting. It drops a command only if the value equals the last accepted one and is younger than the cooldown. Keys become the setting (`energy_mode_mk1`, `dhw_setpoint`, ...), values the parsed command. Buttons use no value, so nothing changes for them.
- **Order:** A, B, A for verified settings is written in that order: `AsyncWriteVerifier` holds a FIFO lock per key and does not merge with a newer command in flight. The one-shot setpoint has no verifier; a lock keeps its writes in order.
- **Invalid curve shifts** are rejected before the repeat check, like in the other handlers.
- **Circuits:** `set_heating_curve_shift` without `circuits` uses the configured circuits (was MK1+MK2). Both services accept one name (`MK1`) or a list. Anything else, or an empty list, is an error and nothing is written. Services exist only in legacy mode (`mqtt_discovery: false`), so this changes nothing in MQTT mode. HK is now included if configured. The client's own default stays.

## Review Focus
- A, A within 5 s: still one write.
- `52` and `52.0` count as the same setpoint.
- `circuits: ""` and `circuits: [1]`: error, no write, no exception.
- Only MK1 configured, no circuits given: MK2 is not touched.

### Task 1: repeats per setting
**Files:** Modify `apps/kermi_bridge/kermi_bridge.py` (`_cmd_allowed` and its callers), `tests/test_kermi_bridge.py`, CHANGELOG.
- [x] Failing tests: `test_back_and_forth_ends_on_the_last_value` for energy mode, WEZ mode, DHW setpoint, one-shot setpoint, quiet mode and curve shift; `test_same_number_written_differently_is_a_repeat`; `test_back_and_forth_is_written_in_order` (real verifier, client mock records `COMFORT, ECO, COMFORT`).
- [x] Implement; run; commit.

### Task 2: circuits
**Interfaces:** Produces `_service_circuits(self, label: str, circuits: Any) -> list[str] | None` (None = refused, already logged).
- [x] Changed tests: `test_calls_client_default_circuits` and `test_curve_shift_default_circuits_pass_none_to_the_client` (expect the configured list); two tests pass a list to `_do_set_heating_curve_shift` instead of a name.
- [x] Failing tests: `test_curve_shift_defaults_to_the_configured_circuits` (config `[MK1]`), `test_single_circuit_name` for both services, `test_bad_circuits_are_refused` parametrised `"", [], [1], 5`.
- [x] Implement, full suite, README service table, CHANGELOG. Commit.

## Review
Independent review 2026-12-23: second affected test, order test with a blocked first write, lock for the one-shot setpoint, legacy-only note. All worked in above.
