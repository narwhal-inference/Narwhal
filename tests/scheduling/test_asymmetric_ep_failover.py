"""Tests for scheduler-level pinned wide-EP decode failover and role-floor restoration."""

from __future__ import annotations

from narwhal.scheduling.control import Thresholds
from narwhal.types import Role


def test_restore_decode_floor_bypasses_cooldown_and_dwell_when_pinned_decode_is_ejected(build):
    events: list[dict] = []
    scheduler = build(
        "PPD",
        pinned=frozenset({"d2"}),
        min_prefill=1,
        min_decode=1,
        thresholds=Thresholds(cooldown_s=30.0, dwell_s=60.0),
        on_control_event=events.append,
    )
    scheduler.roles.joined("p0")
    scheduler.roles.joined("p1")

    scheduler.eject("d2", "liveness")
    moved = scheduler.roles.restore_decode_floor()

    assert moved is not None
    assert moved.iid in {"p0", "p1"}
    assert moved.role is Role.DECODE
    assert scheduler.decode_live() == 1
    assert scheduler.prefill_live() == 1
    assert events[-1]["event"] == "decode_floor_restored"


def test_restore_decode_floor_promotes_least_busy_swing_engine_when_pinned_decode_drains(
    build, request_for
):
    scheduler = build(
        "PPD",
        pinned=frozenset({"d2"}),
        min_prefill=1,
        min_decode=1,
        thresholds=Thresholds(cooldown_s=30.0, dwell_s=60.0),
    )
    scheduler.roles.joined("p0")
    scheduler.roles.joined("p1")
    scheduler.monitor.dispatched("p0", request_for("r-busy", 400))

    scheduler.drain("d2")
    moved = scheduler.roles.restore_decode_floor()

    assert moved is not None
    assert moved.iid == "p1"
    assert moved.role is Role.DECODE
    assert scheduler.decode_live() == 1
    assert scheduler.prefill_live() == 1
