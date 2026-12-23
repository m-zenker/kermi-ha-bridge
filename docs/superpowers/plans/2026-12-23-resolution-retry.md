# Catalogue Retry and Diagnose Tables Implementation Plan (decisions 9 and 10)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** A datapoint catalogue that could not be read at start is read again later, and `diagnose_kermi.py` knows every datapoint the bridge knows.

**Spec:** `docs/2026-12-23-local-review-report.md` on branch `docs/local-review`; owner approved all decisions except #8 on 2026-12-23.

## Global Constraints
- Base `9b52f7c` (`fix/mqtt-unknown-state`), 530 tests green. No push, merge, deploy or live write.
- Tests: `/home/jovyan/my_envs/kermi-ha-bridge/bin/python -m pytest tests/ -q`. Existing tests stay unchanged.
- `diagnose_kermi.py` stays one self-contained stdlib file: users download it alone.

## Decisions
- **Trigger (10):** `_resolve_guids` notes a *failed* read of a device type: `KermiError`, or `StatusCode != 0`. An empty catalogue is an answer, not a failure, and causes no retry.
- **Retry:** no reconnect. The poll asks only the device types without a catalogue again: after 3600 s (`_RESOLVE_RETRY_S`), then at doubling intervals up to 24 h. The catalogues read before are kept, so a retry never loses an address. If at least one type answers, the mapping is rebuilt from all catalogues without an `await` in between; otherwise nothing changes. The deadline moves before the first request, so two polls never retry together. A login error during the retry is ignored here; the normal read reports it. The answer is dropped if the connection changed or closed meanwhile.
- **No list in a good answer** counts as an empty catalogue.
- **Tables (9):** the report suggested reading the table from the client. That would need aiohttp and the package beside the script. Instead the script keeps its own copy and a test compares it with the client: `_DP` equal, `_WKN_TO_DP` equal to the inverted `_DP_TO_WKN`, and `_ALT_GUIDS` equal to `_DP_ALT_GUIDS`, shown as known in the catalogue section.

## Review Focus
- Catalogue fails at start and works an hour later: Rubin addresses are used without a restart.
- Classic unit with a permanently empty device type: no hourly reconnect.
- The retry falls together with a command: the command uses one consistent address set.
- A 401 re-login does not lose the retry.

### Task 1: retry
**Files:** `apps/kermi_bridge/kermi_client.py`, `tests/test_kermi_client.py`, README line "Reconnect will retry resolution" (say: retried every hour).
**Interfaces:** Produces `_resolve_retry_at: float | None`, set in `_resolve_guids`, using `self._clock`.
- [x] Failing tests: class `TestCatalogueRetry` (read again after an hour without login; a failed retry changes nothing and waits longer; the working type keeps its addresses; empty is not retried; login error; late answer after reconnect or close).
- [x] Implement; run; commit.

### Task 2: diagnose tables
**Files:** `diagnose_kermi.py`, `tests/test_diagnose_kermi.py`.
- [x] Failing tests: `test_tables_match_the_client`, one for a Rubin name in the summary (several names lead to one datapoint), one for catalogue rows found by name or alternative GUID. Update the tables and the outdated version comment, full suite, CHANGELOG. Commit.

## Review
Independent review 2026-12-23: the first draft reconnected completely. That could have replaced working addresses with worse ones every hour, blocked commands and ended polling on a refused login. Replaced by the in-place retry above. Also: the summary must accept every name of a datapoint.
