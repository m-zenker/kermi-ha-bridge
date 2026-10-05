"""Async write verifier for kermi_bridge (bridge write readback spec §1, §3, §4.3).

Standalone: this repo has no dependency on energy_manager, so it mirrors the states, record schema
and universal retry rule of EM's WriteVerifier in async form. No AppDaemon imports.

Phases of ``write_and_verify``:
  1. register (generation++ per key) on the loop thread, before any await;
  2. under the per-key locks: read ``prior``, perform ONE write for the whole group, record ``pending``;
  3. (lock released) one tracked background task per key: sleep ``delay_s``, read back, classify,
     retry once under the lock if the write demonstrably had no effect, settle the record.
A write is never cancelled; only phase 3 exits early when its generation is stale.
"""

from __future__ import annotations

import asyncio
import math
import operator
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

SCHEMA = 1

PENDING = "pending"
OK = "ok"
OK_CLAMPED = "ok_clamped"
OVERRIDDEN = "overridden"
FAILED = "failed"
UNVERIFIABLE_STATE = "unverifiable"
_RETRY = "retry"  # internal verdict, never stored


class _Unverifiable:
    def __repr__(self) -> str:
        return "UNVERIFIABLE"


UNVERIFIABLE = _Unverifiable()


def matches_float(a: Any, b: Any) -> bool:
    """Float comparison tolerant of the device's single-precision rounding (0.05 K/°C)."""
    return math.isclose(float(a), float(b), abs_tol=0.05)


@dataclass
class VerifyItem:
    key: str
    requested: Any
    expected: Any
    read_fn: Callable[[], Awaitable[Any]]  # canonical value, or None when unavailable
    matches: Callable[[Any, Any], bool] = operator.eq
    clamp_bound: Any = None  # firmware upper bound (spec §4.3 item 4)
    retry_write_fn: Callable[[], Awaitable[None]] | None = None  # per-key retry; defaults to the group write_fn
    on_written: Callable[[], None] | None = None  # optimistic echo after a successful write
    on_readback: Callable[[Any], None] | None = None  # device value after a readback (never UNVERIFIABLE)


def _json(value: Any) -> Any:
    return None if value is UNVERIFIABLE else value


class AsyncWriteVerifier:
    def __init__(
        self,
        *,
        publish: Callable[[dict], None],
        log: Callable[[str, str], None],
        delay_s: float,
        now_fn: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        mono_fn: Callable[[], float] | None = None,
    ) -> None:
        self._publish = publish
        self._log = log
        self._delay_s = delay_s
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._sleep = sleep or asyncio.sleep
        self._mono = mono_fn or time.monotonic
        self._records: dict[str, dict[str, Any]] = {}
        self._gen: dict[str, int] = {}
        self._inflight: dict[str, int] = {}  # keys registered but not yet written
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_write: dict[str, float] = {}
        self._failures: deque[datetime] = deque()
        self._last_failure: str | None = None
        self._last_logged: dict[tuple[str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()

    # ── Public API ────────────────────────────────────────────────────────────

    async def write_and_verify(self, items: list[VerifyItem], write_fn: Callable[[], Awaitable[None]]) -> None:
        """Write once for the whole group, then verify each item in a background task."""
        keys = [i.key for i in items]
        if len(set(keys)) != len(keys):
            raise ValueError(f"duplicate verify keys in one write: {keys}")  # would lock the same key twice
        now = self._now()
        repeats = [self._pending_repeat(item) for item in items]
        if all(repeats):
            # Same `expected` re-issued for every key while checks are pending: keep timers and attempts, but
            # move cmd_ts so a consumer that re-issued still recognises the record as current (spec §2).
            for rec in repeats:
                rec["cmd_ts"] = now.isoformat()
            self._emit()
            return
        # Any fresh item: the group write rewrites every key, so every key is registered and verified.
        fresh = list(items)

        cmd_ts = now.isoformat()
        gens: dict[str, int] = {}
        for item in fresh:  # register on the loop thread, before any await
            self._gen[item.key] = gens[item.key] = self._gen.get(item.key, 0) + 1
            self._inflight[item.key] = self._inflight.get(item.key, 0) + 1
        locks = [self._locks.setdefault(i.key, asyncio.Lock()) for i in sorted(fresh, key=lambda i: i.key)]
        priors: dict[str, Any] = {}
        try:
            async with AsyncExitStack() as stack:
                for lock in locks:
                    await stack.enter_async_context(lock)
                for item in fresh:
                    priors[item.key] = await self._safe_read(item.read_fn)
                try:
                    await write_fn()
                except Exception as exc:  # noqa: BLE001 - any dispatch failure is a failed write
                    for item in fresh:
                        self._record_failed_write(item, gens[item.key], cmd_ts, priors[item.key], exc)
                    return
                mono = self._mono()
                for item in fresh:
                    self._last_write[item.key] = mono
                    self._hook(item.on_written)
                    self._put(
                        item.key,
                        gens[item.key],
                        {
                            "requested": item.requested,
                            "expected": item.expected,
                            "prior": _json(priors[item.key]),
                            "applied": _json(priors[item.key]),
                            "state": PENDING,
                            "attempts": 1,
                            "cmd_ts": cmd_ts,
                            "ts": self._now().isoformat(),
                            "reason": "",
                        },
                    )
        except BaseException:
            # Cancelled (or otherwise aborted) before this command produced a record: the older pending record
            # is stale and its verify exits on the generation check, so write a terminal record or it hangs.
            for item in fresh:
                self._record_aborted(item, gens[item.key], cmd_ts, priors.get(item.key, UNVERIFIABLE))
            raise
        finally:
            for item in fresh:
                self._inflight[item.key] -= 1
        for item in fresh:
            self._spawn(self._verify(item, gens[item.key], priors[item.key], write_fn))

    def _pending_repeat(self, item: VerifyItem) -> dict[str, Any] | None:
        rec = self._records.get(item.key)
        if (
            rec is not None
            and rec["state"] == PENDING
            and self._inflight.get(item.key, 0) == 0  # a newer command mid-write makes this record stale
            and item.matches(rec["expected"], item.expected)
        ):
            return rec
        return None

    def check_drift(
        self,
        key: str,
        current: Any,
        matches: Callable[[Any, Any], bool] = operator.eq,
        *,
        since: float | None = None,
    ) -> None:
        """Poll hook: a settled ok/ok_clamped record whose device value changed becomes `overridden`.

        `since` is the poll's start (see `now`): a value read before a write to this key cannot be drift.
        """
        rec = self._records.get(key)
        if (
            rec is None
            or rec["state"] not in (OK, OK_CLAMPED)
            or current is None
            or self.is_busy(key)
            or (since is not None and self.written_since(key, since))
        ):
            return
        target = rec["applied"] if rec["state"] == OK_CLAMPED else rec["expected"]
        if matches(current, target):
            return
        rec.update(state=OVERRIDDEN, applied=current, ts=self._now().isoformat(), reason="changed after verify")
        self._account(key, OVERRIDDEN, rec["reason"])
        self._emit()

    def is_busy(self, key: str) -> bool:
        """True while a verify is in flight or the key was written within 2 x delay (poll must not republish)."""
        rec = self._records.get(key)
        if self._inflight.get(key, 0) > 0 or (rec is not None and rec["state"] == PENDING):
            return True
        last = self._last_write.get(key)
        return last is not None and self._mono() - last < 2 * self._delay_s

    def now(self) -> float:
        """Monotonic clock of the verifier; take it at the start of a poll for `written_since`."""
        return self._mono()

    def written_since(self, key: str, since: float | None) -> bool:
        """True if `key` is busy or was written at/after `since`: a value read before `since` is stale for it."""
        last = self._last_write.get(key)
        return self.is_busy(key) or (since is not None and last is not None and last >= since)

    def snapshot(self) -> dict[str, Any]:
        cutoff = self._now() - timedelta(hours=24)
        while self._failures and self._failures[0] < cutoff:
            self._failures.popleft()
        return {
            "schema": SCHEMA,
            "failures_24h": len(self._failures),
            "records": {k: dict(v) for k, v in self._records.items()},
            "last_failure": self._last_failure,
        }

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # ── Verification phase ────────────────────────────────────────────────────

    async def _verify(self, item: VerifyItem, gen: int, prior: Any, write_fn: Callable[[], Awaitable[None]]) -> None:
        try:
            for attempt in (1, 2):
                await self._sleep(self._delay_s)
                if self._gen.get(item.key) != gen:
                    return  # a newer command owns this key (spec §4.3 item 3)
                applied = await self._safe_read(item.read_fn)
                verdict, reason = self._classify(item, prior, applied, second=attempt == 2)
                if verdict != _RETRY:
                    self._settle(item, gen, verdict, reason, applied)
                    return
                async with self._locks[item.key]:
                    if self._gen.get(item.key) != gen:
                        return  # re-check under the lock, before the retry write
                    try:
                        await (item.retry_write_fn or write_fn)()
                    except Exception as exc:  # noqa: BLE001
                        self._settle(item, gen, FAILED, f"retry write error: {exc}", applied)
                        return
                    self._last_write[item.key] = self._mono()
                    rec = self._records.get(item.key)
                    if rec is not None:
                        rec.update(attempts=2, applied=_json(applied), ts=self._now().isoformat())
                        self._emit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never leave a record pending because of a bug
            self._log(f"write verify {item.key}: unexpected error {exc!r}", "ERROR")
            self._settle(item, gen, UNVERIFIABLE_STATE, f"verifier error: {exc!r}", UNVERIFIABLE)

    @staticmethod
    def _classify(item: VerifyItem, prior: Any, applied: Any, *, second: bool) -> tuple[str, str]:
        if applied is UNVERIFIABLE:
            return UNVERIFIABLE_STATE, "readback unavailable"
        if item.matches(applied, item.expected):
            return OK, ""
        if (
            item.clamp_bound is not None
            and item.matches(applied, item.clamp_bound)
            and item.expected > item.clamp_bound
        ):
            return OK_CLAMPED, f"device clamped {item.expected!r} to {applied!r}"
        if prior is UNVERIFIABLE:
            return UNVERIFIABLE_STATE, "value before the write was unknown; cannot tell no-effect from override"
        if item.matches(applied, prior):
            return (FAILED, f"value still {applied!r} after retry") if second else (_RETRY, "")
        return OVERRIDDEN, f"device holds {applied!r}, neither expected {item.expected!r} nor prior {prior!r}"

    # ── Records, accounting, publishing ───────────────────────────────────────

    async def _safe_read(self, read_fn: Callable[[], Awaitable[Any]]) -> Any:
        try:
            value = await read_fn()
        except Exception:  # noqa: BLE001 - a failed read is "unverifiable", never a retry trigger
            return UNVERIFIABLE
        return UNVERIFIABLE if value is None else value

    def _put(self, key: str, gen: int, record: dict[str, Any]) -> None:
        if self._gen.get(key) != gen:
            return  # a newer command registered; it owns the record
        self._records[key] = record
        self._emit()

    def _record_failed_write(self, item: VerifyItem, gen: int, cmd_ts: str, prior: Any, exc: Exception) -> None:
        reason = f"write error: {exc}"
        self._put(
            item.key,
            gen,
            {
                "requested": item.requested,
                "expected": item.expected,
                "prior": _json(prior),
                "applied": _json(prior),
                "state": FAILED,
                "attempts": 1,
                "cmd_ts": cmd_ts,
                "ts": self._now().isoformat(),
                "reason": reason,
            },
        )
        if self._gen.get(item.key) == gen:
            self._account(item.key, FAILED, reason)
            self._emit()

    def _record_aborted(self, item: VerifyItem, gen: int, cmd_ts: str, prior: Any) -> None:
        if self._gen.get(item.key) != gen:
            return
        rec = self._records.get(item.key)
        if rec is not None and rec["cmd_ts"] == cmd_ts:
            return  # this command already has its record
        reason = "write cancelled before completion; device state unknown"
        self._records[item.key] = {
            "requested": item.requested,
            "expected": item.expected,
            "prior": _json(prior),
            "applied": None,
            "state": UNVERIFIABLE_STATE,
            "attempts": 1,
            "cmd_ts": cmd_ts,
            "ts": self._now().isoformat(),
            "reason": reason,
        }
        self._account(item.key, UNVERIFIABLE_STATE, reason)
        self._emit()

    def _settle(self, item: VerifyItem, gen: int, state: str, reason: str, applied: Any) -> None:
        rec = self._records.get(item.key)
        if rec is None or self._gen.get(item.key) != gen:
            return
        rec.update(state=state, applied=_json(applied), ts=self._now().isoformat(), reason=reason)
        if applied is not UNVERIFIABLE:
            self._hook(item.on_readback, applied)
        self._account(item.key, state, reason)
        self._emit()

    def _account(self, key: str, state: str, reason: str) -> None:
        now = self._now()
        if state == FAILED:
            self._failures.append(now)
            self._last_failure = f"{key} @ {now.isoformat()}: {reason}"
            self._log_limited(key, "ERROR", f"write verify {key} failed: {reason}", 3600)
        elif state == OVERRIDDEN:
            self._log(f"write verify {key} overridden: {reason}", "INFO")
        elif state == UNVERIFIABLE_STATE:
            self._log_limited(key, "WARNING", f"write verify {key} unverifiable: {reason}", 3600)
        elif state == OK_CLAMPED:
            self._log_limited(key, "WARNING", f"write verify {key}: {reason}", 86400)

    def _log_limited(self, key: str, level: str, message: str, interval_s: float) -> None:
        now = self._mono()
        prev = self._last_logged.get((key, level))
        if prev is not None and now - prev < interval_s:
            return
        self._last_logged[(key, level)] = now
        self._log(message, level)

    def _hook(self, fn: Callable[..., None] | None, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - an echo/publish hook must never break verification
            self._log(f"write verify hook failed: {exc!r}", "WARNING")

    def _emit(self) -> None:
        try:
            self._publish(self.snapshot())
        except Exception as exc:  # noqa: BLE001
            self._log(f"verify sensor publish failed: {exc}", "WARNING")

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
