"""AsyncWriteVerifier (bridge write readback, Plan 3 Task 2). No AppDaemon, no network."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from kermi_bridge.write_verifier import (
    UNVERIFIABLE,
    AsyncWriteVerifier,
    VerifyItem,
    matches_float,
)

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)


async def _instant(_s):
    await asyncio.sleep(0)


class Device:
    """Scriptable single-value device."""

    def __init__(self, value, *, ignore_writes=0, clamp_to=None):
        self.value = value
        self.ignore = ignore_writes
        self.clamp_to = clamp_to
        self.writes: list = []
        self.reads = 0
        self.read_error = False
        self.write_error = False

    async def read(self):
        self.reads += 1
        if self.read_error:
            raise RuntimeError("read boom")
        return self.value

    def writer(self, value):
        async def _write():
            if self.write_error:
                raise RuntimeError("write boom")
            self.writes.append(value)
            if self.ignore > 0:
                self.ignore -= 1
                return
            self.value = value if self.clamp_to is None else min(value, self.clamp_to)

        return _write


def _verifier(sleep=_instant, now=None, mono=None, delay_s=2.0):
    pubs: list = []
    logs: list = []
    v = AsyncWriteVerifier(
        publish=pubs.append,
        log=lambda msg, level="INFO": logs.append((level, msg)),
        delay_s=delay_s,
        sleep=sleep,
        now_fn=now,
        mono_fn=mono,
    )
    return v, pubs, logs


def _item(dev, key="quiet_mode", requested=True, expected=True, **kw):
    return VerifyItem(key=key, requested=requested, expected=expected, read_fn=dev.read, **kw)


async def _run(v, dev, target, **kw):
    await v.write_and_verify([_item(dev, requested=target, expected=target, **kw)], dev.writer(target))
    await v.wait_idle()
    return v.snapshot()["records"]["quiet_mode"]


def test_sentinel_repr_and_float_matcher():
    assert repr(UNVERIFIABLE) == "UNVERIFIABLE"
    assert matches_float(25, 25.04) and not matches_float(25, 25.2)


@pytest.mark.asyncio
async def test_ok_on_first_readback():
    v, pubs, _ = _verifier()
    dev = Device(False)
    rec = await _run(v, dev, True)
    assert rec["state"] == "ok" and rec["attempts"] == 1 and rec["prior"] is False and rec["applied"] is True
    assert dev.writes == [True]
    assert pubs[-1]["schema"] == 1 and pubs[-1]["failures_24h"] == 0


@pytest.mark.asyncio
async def test_no_effect_then_retry_ok():
    v, _, _ = _verifier()
    dev = Device(False, ignore_writes=1)
    rec = await _run(v, dev, True)
    assert rec["state"] == "ok" and rec["attempts"] == 2
    assert dev.writes == [True, True]


@pytest.mark.asyncio
async def test_no_effect_after_retry_is_failed_with_exactly_two_writes():
    v, _, logs = _verifier()
    dev = Device(False, ignore_writes=5)
    rec = await _run(v, dev, True)
    assert rec["state"] == "failed" and rec["attempts"] == 2
    assert dev.writes == [True, True]
    snap = v.snapshot()
    assert snap["failures_24h"] == 1 and "quiet_mode" in snap["last_failure"]
    assert any(level == "ERROR" for level, _ in logs)


@pytest.mark.asyncio
async def test_third_value_is_overridden_and_never_retried():
    v, _, _ = _verifier()
    dev = Device(5, clamp_to=3)  # writing 4 ends up as 3: a third value, not the prior (5)
    rec = await _run(v, dev, 4)
    assert rec["state"] == "overridden" and rec["applied"] == 3
    assert dev.writes == [4]
    assert v.snapshot()["failures_24h"] == 0


@pytest.mark.asyncio
async def test_ok_clamped_only_at_the_bound_with_expected_beyond_it():
    v, _, logs = _verifier()
    dev = Device(45.0, clamp_to=60.0)
    rec = await _run(v, dev, 65.0, matches=matches_float, clamp_bound=60.0)
    assert rec["state"] == "ok_clamped" and rec["applied"] == 60.0
    assert any(level == "WARNING" for level, _ in logs)


@pytest.mark.asyncio
async def test_value_below_the_bound_is_overridden_not_clamped():
    v, _, _ = _verifier()
    dev = Device(45.0, clamp_to=55.0)
    rec = await _run(v, dev, 65.0, matches=matches_float, clamp_bound=60.0)
    assert rec["state"] == "overridden" and rec["applied"] == 55.0


@pytest.mark.asyncio
async def test_write_error_is_failed_without_readback():
    v, _, _ = _verifier()
    dev = Device(False)
    dev.write_error = True
    rec = await _run(v, dev, True)
    assert rec["state"] == "failed" and "write error" in rec["reason"] and rec["attempts"] == 1
    assert dev.reads == 1  # only the prior read; no readback after a failed write
    assert v.snapshot()["failures_24h"] == 1


@pytest.mark.asyncio
async def test_read_error_after_write_is_unverifiable():
    v, _, _ = _verifier()
    dev = Device(False)
    orig_writer = dev.writer(True)

    async def _write_then_break():
        await orig_writer()
        dev.read_error = True

    await v.write_and_verify([_item(dev)], _write_then_break)
    await v.wait_idle()
    rec = v.snapshot()["records"]["quiet_mode"]
    assert rec["state"] == "unverifiable" and v.snapshot()["failures_24h"] == 0


@pytest.mark.asyncio
async def test_unverifiable_prior_and_mismatch_goes_straight_to_unverifiable_without_retry():
    v, _, _ = _verifier()
    dev = Device(False, ignore_writes=5)
    dev.read_error = True  # prior read fails
    orig_writer = dev.writer(True)

    async def _write_then_heal():
        await orig_writer()
        dev.read_error = False  # readback works, but shows the old value (!= expected)

    await v.write_and_verify([_item(dev)], _write_then_heal)
    await v.wait_idle()
    rec = v.snapshot()["records"]["quiet_mode"]
    assert rec["state"] == "unverifiable" and rec["prior"] is None
    assert dev.writes == [True]  # no retry


@pytest.mark.asyncio
async def test_newer_command_stops_older_verify_no_rewrite():
    """AUTO verify in flight and AUTO had no effect; BOTH commanded: AUTO must never re-write after BOTH."""
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated)
    dev = Device("OLD", ignore_writes=2)  # AUTO and the first BOTH write are both ignored: device still shows prior

    def mk(target):
        return VerifyItem(key="wez_mode_1", requested=target, expected=target, read_fn=dev.read)

    await v.write_and_verify([mk("AUTO")], dev.writer("AUTO"))
    await v.write_and_verify([mk("BOTH")], dev.writer("BOTH"))
    gate.set()
    await v.wait_idle()
    # AUTO's verify is stale and exits without a retry; only BOTH's own verify retries (BOTH), never AUTO.
    assert dev.writes == ["AUTO", "BOTH", "BOTH"]
    rec = v.snapshot()["records"]["wez_mode_1"]
    assert rec["expected"] == "BOTH" and rec["state"] == "ok" and rec["attempts"] == 2


@pytest.mark.asyncio
async def test_repeat_of_older_command_while_newer_is_mid_write_is_not_skipped():
    """E1: AUTO pending, BOTH mid-write, AUTO re-sent: the re-send is the newest command, not a repeat."""
    gate = asyncio.Event()
    release_both = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated)
    dev = Device("OLD")

    def mk(target):
        return VerifyItem(key="wez_mode_1", requested=target, expected=target, read_fn=dev.read)

    async def slow_both():
        await release_both.wait()
        await dev.writer("BOTH")()

    await v.write_and_verify([mk("AUTO")], dev.writer("AUTO"))
    both = asyncio.ensure_future(v.write_and_verify([mk("BOTH")], slow_both))
    for _ in range(3):
        await asyncio.sleep(0)
    auto2 = asyncio.ensure_future(v.write_and_verify([mk("AUTO")], dev.writer("AUTO")))
    for _ in range(3):
        await asyncio.sleep(0)
    release_both.set()
    await asyncio.gather(both, auto2)
    gate.set()
    await v.wait_idle()
    assert dev.writes == ["AUTO", "BOTH", "AUTO"]  # the newest command was written
    rec = v.snapshot()["records"]["wez_mode_1"]
    assert rec["expected"] == "AUTO" and rec["state"] == "ok" and dev.value == "AUTO"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_while", ["write", "lock"])
async def test_cancelled_command_leaves_no_permanently_pending_record(cancel_while):
    """E3: caller cancelled after the generation was bumped: old pending record must become terminal."""
    gate = asyncio.Event()
    block = asyncio.Event()
    mono = {"t": 100.0}

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated, mono=lambda: mono["t"])
    dev = Device(False)
    await v.write_and_verify([_item(dev, expected=True)], dev.writer(True))
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "pending"

    async def blocked_write():
        await block.wait()

    holder = None
    if cancel_while == "lock":  # another command holds the key lock while the victim waits for it
        holder = asyncio.ensure_future(v.write_and_verify([_item(dev, expected=False, requested=False)], blocked_write))
        for _ in range(3):
            await asyncio.sleep(0)
    victim = asyncio.ensure_future(
        v.write_and_verify(
            [_item(dev, expected=5, requested=5)], blocked_write if cancel_while == "write" else dev.writer(5)
        )
    )
    for _ in range(3):
        await asyncio.sleep(0)
    victim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await victim
    if holder is not None:
        block.set()
        await holder
    gate.set()
    await v.wait_idle()
    mono["t"] += 100
    rec = v.snapshot()["records"]["quiet_mode"]
    if cancel_while == "write":
        assert rec["state"] == "unverifiable" and "cancelled" in rec["reason"]
    assert rec["state"] != "pending"
    assert v.is_busy("quiet_mode") is False


@pytest.mark.asyncio
async def test_newer_write_starts_while_older_verify_sleeps():
    """The per-key lock must not be held across the readback sleep."""
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated)
    dev = Device(0)
    item = lambda t: VerifyItem(key="heating_curve_shift_mk1", requested=t, expected=t, read_fn=dev.read)  # noqa: E731
    await v.write_and_verify([item(1)], dev.writer(1))
    for _ in range(3):
        await asyncio.sleep(0)  # let the first verify task start and block in its sleep
    try:
        # would time out if the lock were held across the first verify's sleep
        await asyncio.wait_for(v.write_and_verify([item(2)], dev.writer(2)), timeout=0.5)
    finally:
        gate.set()
    await v.wait_idle()
    assert dev.writes == [1, 2]


@pytest.mark.asyncio
async def test_multi_circuit_single_write_one_key_per_circuit_retry_per_circuit():
    v, _, _ = _verifier()
    devs = {"mk1": Device(0, ignore_writes=1), "mk2": Device(0)}
    group_writes: list = []

    async def group_write():
        group_writes.append("both")
        for k, d in devs.items():
            await d.writer(2)()

    items = [
        VerifyItem(
            key=f"heating_curve_shift_{k}", requested=2, expected=2, read_fn=d.read,
            retry_write_fn=d.writer(2),
        )
        for k, d in devs.items()
    ]  # fmt: skip
    await v.write_and_verify(items, group_write)
    await v.wait_idle()
    recs = v.snapshot()["records"]
    assert group_writes == ["both"]  # exactly one WriteValues for the group
    assert recs["heating_curve_shift_mk1"]["state"] == "ok" and recs["heating_curve_shift_mk1"]["attempts"] == 2
    assert recs["heating_curve_shift_mk2"]["state"] == "ok" and recs["heating_curve_shift_mk2"]["attempts"] == 1
    assert len(devs["mk1"].writes) == 2 and len(devs["mk2"].writes) == 1  # only mk1 was retried


@pytest.mark.asyncio
async def test_same_expected_reissue_while_pending_keeps_timer_and_skips_write():
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    clock = {"now": T0}
    v, _, _ = _verifier(sleep=_gated, now=lambda: clock["now"])
    dev = Device(False)
    await v.write_and_verify([_item(dev)], dev.writer(True))
    first_cmd_ts = v.snapshot()["records"]["quiet_mode"]["cmd_ts"]
    clock["now"] = T0 + timedelta(seconds=30)
    await v.write_and_verify([_item(dev)], dev.writer(True))  # identical command while pending
    rec = v.snapshot()["records"]["quiet_mode"]
    assert dev.writes == [True]  # no second write
    assert rec["state"] == "pending" and rec["attempts"] == 1
    assert rec["cmd_ts"] != first_cmd_ts and rec["cmd_ts"] == (T0 + timedelta(seconds=30)).isoformat()
    gate.set()
    await v.wait_idle()
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "ok"


@pytest.mark.asyncio
async def test_is_busy_covers_pending_and_the_post_write_window():
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    mono = {"t": 100.0}
    v, _, _ = _verifier(sleep=_gated, mono=lambda: mono["t"], delay_s=2.0)
    dev = Device(False)
    assert v.is_busy("quiet_mode") is False
    await v.write_and_verify([_item(dev)], dev.writer(True))
    assert v.is_busy("quiet_mode") is True  # pending
    gate.set()
    await v.wait_idle()
    assert v.is_busy("quiet_mode") is True  # settled, but inside 2 x delay of the write
    mono["t"] += 4.1
    assert v.is_busy("quiet_mode") is False


@pytest.mark.asyncio
async def test_drift_after_ok_becomes_overridden():
    v, pubs, logs = _verifier(mono=lambda: 1000.0)
    dev = Device(False)
    await _run(v, dev, True)
    v._last_write["quiet_mode"] = 0.0  # outside the busy window
    v.check_drift("quiet_mode", True)
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "ok"  # unchanged value: no drift
    v.check_drift("quiet_mode", False)
    rec = v.snapshot()["records"]["quiet_mode"]
    assert rec["state"] == "overridden" and rec["reason"] == "changed after verify" and rec["applied"] is False
    assert any(level == "INFO" and "overridden" in m for level, m in logs)
    assert pubs[-1]["records"]["quiet_mode"]["state"] == "overridden"


@pytest.mark.asyncio
async def test_drift_ignored_while_busy_or_for_unwritten_or_failed_keys():
    v, _, _ = _verifier(mono=lambda: 1000.0)
    v.check_drift("never_written", 1)  # no record: nothing happens
    dev = Device(False, ignore_writes=5)
    await _run(v, dev, True)  # failed
    v._last_write["quiet_mode"] = 0.0
    v.check_drift("quiet_mode", False)
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "failed"
    dev2 = Device(False)
    await _run(v, dev2, True)  # ok again
    v._last_write["quiet_mode"] = 999.5  # just written: busy
    v.check_drift("quiet_mode", False)
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "ok"


@pytest.mark.asyncio
async def test_drift_for_ok_clamped_compares_against_applied():
    v, _, _ = _verifier(mono=lambda: 1000.0)
    dev = Device(45.0, clamp_to=60.0)
    await _run(v, dev, 65.0, matches=matches_float, clamp_bound=60.0)
    v._last_write["quiet_mode"] = 0.0
    v.check_drift("quiet_mode", 60.0, matches=matches_float)  # still at the clamp: no drift
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "ok_clamped"
    v.check_drift("quiet_mode", 50.0, matches=matches_float)
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "overridden"


@pytest.mark.asyncio
async def test_failures_24h_window_and_error_log_rate_limit():
    clock = {"now": T0}
    mono = {"t": 0.0}
    v, _, logs = _verifier(now=lambda: clock["now"], mono=lambda: mono["t"])
    for _ in range(2):
        await _run(v, Device(False, ignore_writes=5), True)
    assert v.snapshot()["failures_24h"] == 2
    assert len([1 for lvl, _ in logs if lvl == "ERROR"]) == 1  # once per key per hour
    mono["t"] += 3601
    await _run(v, Device(False, ignore_writes=5), True)
    assert len([1 for lvl, _ in logs if lvl == "ERROR"]) == 2
    clock["now"] = T0 + timedelta(hours=25)
    assert v.snapshot()["failures_24h"] == 0


@pytest.mark.asyncio
async def test_hooks_fire_and_a_raising_hook_does_not_break_verification():
    v, _, _ = _verifier()
    dev = Device(False)
    seen: list = []

    def boom():
        seen.append("written")
        raise RuntimeError("hook boom")

    await v.write_and_verify(
        [_item(dev, on_written=boom, on_readback=lambda val: seen.append(("readback", val)))], dev.writer(True)
    )
    await v.wait_idle()
    assert seen == ["written", ("readback", True)]
    assert v.snapshot()["records"]["quiet_mode"]["state"] == "ok"


@pytest.mark.asyncio
async def test_publish_failure_is_logged_not_raised():
    v, _, logs = _verifier()

    def _bad_publish(_snap):
        raise RuntimeError("mqtt down")

    v._publish = _bad_publish
    dev = Device(False)
    await _run(v, dev, True)
    assert any(level == "WARNING" and "publish" in m for level, m in logs)


@pytest.mark.asyncio
async def test_aclose_cancels_pending_verify_tasks():
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated)
    dev = Device(False)
    await v.write_and_verify([_item(dev)], dev.writer(True))
    assert v._tasks
    await v.aclose()
    assert not v._tasks


@pytest.mark.asyncio
async def test_duplicate_item_keys_raise_instead_of_deadlocking():
    v, _, _ = _verifier()
    dev = Device(False)
    with pytest.raises(ValueError, match="duplicate"):
        await asyncio.wait_for(v.write_and_verify([_item(dev), _item(dev)], dev.writer(True)), 1.0)
    assert not v.is_busy("quiet_mode")


@pytest.mark.asyncio
async def test_group_with_any_fresh_item_rewrites_and_verifies_all_items():
    gate = asyncio.Event()

    async def _gated(_s):
        await gate.wait()

    v, _, _ = _verifier(sleep=_gated)
    a, b = Device(0), Device(0)
    ia = VerifyItem("a", 1, 1, a.read)
    await v.write_and_verify([ia], a.writer(1))  # pending a=1
    gen_a = v._gen["a"]

    async def _group():
        await a.writer(1)()
        await b.writer(1)()

    await v.write_and_verify([VerifyItem("a", 1, 1, a.read), VerifyItem("b", 1, 1, b.read)], _group)
    assert v._gen["a"] == gen_a + 1  # `a` was not skipped as a repeat: the group wrote it, so it is re-verified
    gate.set()
    await v.wait_idle()
    recs = v.snapshot()["records"]
    assert recs["a"]["state"] == "ok" and recs["b"]["state"] == "ok"
