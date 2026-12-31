# Outage and Login Status Implementation Plan (decisions 2 and 11)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** When the x-center is unreachable or refuses the login, Home Assistant shows it, and the bridge recovers by itself.

**Architecture:** After `max_failures` failed polls, or at once on a rejected login, the measuring sensors go to "no value" through the existing placeholder path. The shared availability topic is only used for app start and stop, so `kermi_bridge_status` stays visible. One lock keeps polls from overlapping.

**Spec:** `docs/2026-12-23-local-review-report.md` on branch `docs/local-review`; owner approved all decisions except #8 on 2026-12-23.

## Global Constraints
- Base `9b52f7c` (`fix/mqtt-unknown-state`), 530 tests green. No push, merge, deploy or live write.
- Tests: `/home/jovyan/my_envs/kermi-ha-bridge/bin/python -m pytest tests/ -q`.
- Existing tests change only where this plan names them. CHANGELOG `[Unreleased]` entry; README where behaviour changes.
- No new entity, config key or discovery change. ha-energy-manager needs no change (evidence below).

## Decisions
- **What loses its value:** MQTT mode: every uid in `_SENSOR_DISCOVERY` plus `kermi_evu_lock` and `kermi_global_alarm`. Not the selects, numbers, switch and buttons: they are controls, commands sent during an outage must still reach the bridge and be recorded as failed in `kermi_write_verify`, and EM's dead-man automations time their last value. Legacy mode: `_ALL_SENSOR_ENTITIES`, as today on a login error.
- **When:** from failure number `max_failures` on (default 5 x 30 s), at every failed poll, because a single publish can get lost. The event still fires once.
- **Login error:** status `auth_error`, next automatic try after 300 s, then every 1800 s (constants). The short first pause is a small deviation from the approved 30 min: with 30 min, one refused login while the x-center starts would always abort a running legionella cycle. The `kermi_bridge_auth_error` event fires once per streak. A manual refresh tries at once. The availability topic is no longer set to `offline`.
- **Overlap:** `asyncio.Lock`. A timer poll is skipped while one runs; a refresh waits for it and then polls.
- **Shutdown:** `terminate()` sets `_stopping` first; a poll that finishes later publishes nothing. Checked after the lock, after the sensor read (also on errors) and after the control read.
- **Old topics:** `_cleanup_old_mqtt_discovery` clears `kermi_heating_curve_shift_{circuit.lower()}` as well as the current spelling.

## ha-energy-manager, checked in `heat_pump.py` (train 8972aa93)
| Reader | With "no value" |
|---|---|
| tank, compressor, output, hp_state, DHW counter | `is_ha_state_unavailable` -> None, handled |
| running legionella cycle | polls every 300 s, aborts after 6 missing readings (30 min). Its revert is verified, retried once shortly after, then hourly for up to 6 h: after the connection returns, WEZ can stay on BOTH with the raised setpoint for up to about 1 h. After an outage of more than 6 h nothing retries. The critical alert `legionella_revert_unconfirmed` fires |
| evening hot-water preheat check | skips that day without a retry |
| EVU lock | unknown counts as not locked; commands then fail and are recorded |
| unbooked-DHW guard | pauses, re-seeds after the gap |
| `kermi_bridge_status` | must be `ok` to trust setpoint and counter; unchanged |

## Review Focus
- Outage shorter than `max_failures`: values stay.
- Login refused, then connection lost, then good: status and values follow each step.
- AppDaemon stops during a poll: the last availability message is `offline`.
- A slow poll and the 30 s timer: no queue of waiting polls.
- Recovery republishes every value.

### Task 1: no value on outage and login error
**Files:** Modify `apps/kermi_bridge/kermi_bridge.py` (`initialize`, `_poll`, `_mark_all_unavailable`), `tests/test_kermi_bridge.py`, README (status table, "Missing values", events, troubleshooting).
**Interfaces:** Produces `_poll_once(self) -> None` (takes the lock), `_poll(kwargs)` (timer entry), `_auth_retry_at: float | None` (replaces `_polling_active`).
- [x] Changed tests: `test_polling_remains_active`, `test_polling_stopped` (assert `_auth_retry_at`), `test_auth_error_publishes_offline` (now: no `offline`, status `auth_error`, temperature payload `None`).
- [x] New failing tests: `test_sensors_lose_their_value_at_max_failures` (none before, from 3 on; numeric -> `None`, text -> `unavailable`), `test_controls_keep_their_value_in_an_outage`, `test_login_is_retried_after_5_min_then_every_30`, `test_auth_event_fires_once_per_streak`, `test_refresh_retries_a_rejected_login_at_once`, `test_values_return_after_recovery`, legacy-mode variant of the first.
- [x] Implement; run; commit.

### Task 2: overlap, shutdown, cleanup
- [x] Failing tests: `test_timer_poll_is_skipped_while_one_runs`, `test_refresh_waits_for_the_running_poll`, `test_nothing_online_after_terminate`, `test_cleanup_covers_lower_case_curve_shift_topics`.
- [x] Implement, full suite, CHANGELOG. Commit.

## Review
Independent review 2026-12-23: shorter first login retry, exact shutdown checks, repeated publishing, corrected EM table. All worked in above. Optional EM follow-ups, not part of this plan: revert as soon as `kermi_bridge_status` is `ok` again; retry a skipped evening preheat.
