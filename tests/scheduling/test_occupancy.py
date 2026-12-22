"""Tests for decode occupancy projection, slot wait headroom and decode admission checks."""

from __future__ import annotations

import math

import pytest

from narwhal.scheduling.demand import DemandModel
from narwhal.scheduling.scheduler.occupancy import (
    SlotRefusals,
    SlotWaitHeadroom,
    decode_admits,
    decode_check,
    decode_occupancy,
    decode_refusal,
    decode_span,
    peak_holds,
    remaining_output,
)
from narwhal.scheduling.scoring import SplitScorer


@pytest.mark.parametrize(
    ("estimate", "fields", "left"),
    [
        pytest.param(50, {"output_len": 10}, 40, id="estimate-ahead"),
        pytest.param(5, {"output_len": 10, "wanted_len": 30}, 20, id="requested-cap"),
        pytest.param(5, {"output_len": 40, "wanted_len": 30}, 0, id="past-the-cap"),
        pytest.param(0, {"output_len": 10}, None, id="unknown"),
    ],
)
def test_remaining_output_uses_the_estimate_then_the_requested_cap(
    request_for, estimate, fields, left
):
    assert remaining_output(request_for("r", **fields), lambda r: estimate) == left


def test_decode_span_holds_the_prompt_and_output_until_the_last_token(request_for):
    request = request_for("r", 100, output_len=10, wanted_len=30)

    assert decode_span(request, 5.0, 0.5, lambda r: 0) == (5.0, 15.0, 130)
    assert decode_span(request, 5.0, 0.5, lambda r: 0, handoff_s=0.4) == (5.0, 15.4, 130)
    assert decode_span(request_for("r", 100), 5.0, 0.5, lambda r: 0, handoff_s=0.4) == (
        5.0,
        math.inf,
        100,
    )


def test_peak_holds_counts_overlapping_holds_inside_the_span():
    spans = [(0.0, 10.0, 100), (5.0, 15.0, 200), (10.0, 20.0, 400), (30.0, 40.0, 800)]

    assert peak_holds(spans, 2.0, 25.0) == (2, 600.0)
    assert peak_holds(spans, 2.0, 25.0, held=1, held_kv=50.0) == (3, 650.0)


def test_slot_wait_headroom_is_zero_until_enough_samples(clock):
    headroom = SlotWaitHeadroom(clock, quantile=0.5, min_samples=3)
    headroom.note(1.0)
    headroom.note(2.0)

    assert headroom.seconds() == 0.0
    headroom.note(3.0)
    assert headroom.seconds() == 2.0
    assert headroom.seconds(limit_s=1.5) == 1.5


def test_slot_wait_headroom_forgets_samples_past_its_window(clock):
    headroom = SlotWaitHeadroom(clock, quantile=0.5, window_s=10.0, min_samples=1)
    headroom.note(5.0)
    clock.advance(6.0)
    headroom.note(-1.0)

    assert headroom.seconds() == 5.0
    clock.advance(6.0)
    assert headroom.seconds() == 0.0


def test_slot_refusals_report_recent_refusals_as_decode_legs(clock, request_for):
    refusals = SlotRefusals(clock, retained_s=10.0)
    refusals.note(request_for("r0", output_len=4))
    clock.advance(11.0)
    refusals.note(request_for("r1"))
    clock.advance(1.0)
    refusals.note(request_for("r2"))

    assert [(r.rid, r.phase.value, r.output_len) for r in refusals.since(5.0)] == [
        ("r1", "decode", 0),
        ("r2", "decode", 0),
    ]
    assert [r.rid for r in refusals.since(0.5)] == ["r2"]
    assert refusals.latest_at() == 1012.0


def test_slot_refusals_busiest_returns_the_step_with_the_most_refusals(clock, request_for):
    refusals = SlotRefusals(clock)
    assert refusals.latest_at() is None
    refusals.note(request_for("r0"))
    clock.advance(5.0)
    refusals.note(request_for("r1"))
    refusals.note(request_for("r2"))

    assert [r.rid for r in refusals.busiest(2.0, 10.0)] == ["r1", "r2"]
    assert refusals.busiest(0.0, 10.0) == []


def test_decode_occupancy_needs_live_decode_engines_with_request_limits(build):
    assert decode_occupancy(build("P"), 100) is None
    assert decode_occupancy(build("PD", unprofiled=("d1",)), 100) is None


def test_decode_occupancy_projects_residents_and_queued_handoffs(build, request_for, clock):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.dispatched("p0", request_for("r1", 990, arrived_at=999.5, wanted_len=50))
    monitor.waiting["r2"] = request_for("r2", 100, "decode", wanted_len=10)

    occupancy = decode_occupancy(scheduler, 100)

    assert (occupancy.slots, occupancy.tokens) == (64, 100_000.0)
    assert occupancy.step == pytest.approx(0.01)
    assert occupancy.residents == (pytest.approx((0.0, 1.0, 200)),)
    assert occupancy.queued == (
        pytest.approx((0.0, 0.1, 110)),
        pytest.approx((1.0, 1.5, 1040)),
    )
    assert occupancy.deadlines == (1.0, 0.5)
    assert occupancy.ends == {("d1", "r0"): pytest.approx(1.0)}


def test_decode_occupancy_counts_one_build(build, request_for):
    scheduler = build("PPDD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    scheduler.builds = {"p0": "current", "p1": "next", "d2": "current", "d3": "next"}
    scheduler.monitor.dispatched("d2", request_for("r0", 100, "decode", wanted_len=100))
    scheduler.monitor.dispatched("p0", request_for("r1", 990, wanted_len=50))
    scheduler.monitor.waiting["w0"] = request_for("w0", 100, "decode", prefill_instance="p1")

    current = decode_occupancy(scheduler, 100, build="current")
    upcoming = decode_occupancy(scheduler, 100, build="next")

    assert (current.slots, len(current.residents), len(current.queued)) == (64, 1, 1)
    assert (upcoming.slots, upcoming.residents, len(upcoming.queued)) == (64, (), 1)


def test_decode_occupancy_leaves_out_excluded_engines(build, request_for):
    scheduler = build("PDD", unprofiled=("d2",))
    scheduler.monitor.dispatched("d2", request_for("r0", 100, "decode", wanted_len=100))

    occupancy = decode_occupancy(scheduler, 100, exclude={"d2"})

    assert [inst.iid for inst in occupancy.engines] == ["d1"]
    assert (occupancy.slots, occupancy.residents) == (64, ())


def test_decode_occupancy_skips_single_leg_prefill(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    scheduler.monitor.dispatched("p0", request_for("r1", 990, wanted_len=1, single_leg=True))

    assert decode_occupancy(scheduler, 100).queued == ()


def test_occupancy_schedule_starts_holds_as_slots_free(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.waiting["r1"] = request_for("r1", 100, "decode", wanted_len=10)
    occupancy = decode_occupancy(scheduler, 100)

    started, joined = occupancy.schedule(1, ((0.5, 0.7, 50),))

    assert started == (pytest.approx((1.0, 1.1, 110)),)
    assert joined == (pytest.approx((1.1, 1.3, 50)),)
    assert occupancy.schedule(0)[0] == ((math.inf, math.inf, 110),)


def test_a_seat_limit_queues_legs_inside_the_engine(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.sequence_limit = lambda iid: 1
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.dispatched("d1", request_for("r1", 100, "decode", wanted_len=10))
    monitor.dispatched("p0", request_for("r1", 100, wanted_len=10))

    occupancy = decode_occupancy(scheduler, 100, seats={"d1": 2})

    assert occupancy.slots == 2
    assert occupancy.ends == {("d1", "r0"): pytest.approx(1.0), ("d1", "r1"): pytest.approx(1.21)}
    assert occupancy.queued == (pytest.approx((0.0, 0.21, 110)),)


@pytest.mark.parametrize(("queue_unattested", "queued"), [(False, 0), (True, 1)])
def test_legs_past_an_unattested_limit_queue_only_on_request(
    build, request_for, queue_unattested, queued
):
    scheduler = build("PD", profile_fields={"decode_max_requests": 1})
    for rid in ("r0", "r1"):
        scheduler.monitor.dispatched("d1", request_for(rid, 100, "decode", wanted_len=10))

    occupancy = decode_occupancy(scheduler, 100, queue_unattested=queue_unattested)

    assert len(occupancy.queued) == queued


def test_decode_check_admits_a_request_on_an_idle_fleet(build, request_for):
    scheduler = build("PD")
    request = request_for("r", 100, wanted_len=10)

    assert decode_check(scheduler, request).refusal is None
    assert decode_admits(scheduler, request) is True
    assert decode_refusal(build("P"), request) is None


@pytest.fixture
def busy(build, request_for):
    """Builder for schedulers whose decode engine holds the given resident legs."""

    def make(*residents: tuple[int, int], **profile_fields):
        scheduler = build("PD", profile_fields=profile_fields)
        for n, (input_len, wanted_len) in enumerate(residents):
            leg = request_for(f"r{n}", input_len, "decode", wanted_len=wanted_len)
            scheduler.monitor.dispatched("d1", leg)
        return scheduler

    return make


def test_decode_check_refuses_a_slot_wait_past_the_ttft_budget(busy, request_for):
    scheduler = busy((100, 1000), decode_max_requests=1)

    check = decode_check(scheduler, request_for("r", 100, wanted_len=10), ready_s=0.2)

    assert check.refusal == "slot_wait"
    assert check.slot_wait_s == pytest.approx(9.9)


def test_slot_headroom_and_margin_widen_or_narrow_the_slot_wait_budget(busy, request_for):
    scheduler = busy((100, 50), decode_max_requests=1)
    request = request_for("r", 100, wanted_len=10)

    assert decode_refusal(scheduler, request, ready_s=0.2) is None
    assert decode_refusal(scheduler, request, ready_s=0.2, slot_headroom_s=0.5) == "slot_wait"
    assert decode_refusal(scheduler, request, ready_s=0.2, ttft_s=0.1, slot_headroom_s=0.5) is None


def test_decode_check_refuses_work_past_the_kv_capacity(busy, request_for):
    scheduler = busy((600, 100), kv_capacity_tokens=1000, decode_max_kv_tokens=1000)

    check = decode_check(scheduler, request_for("r", 600, wanted_len=100))

    assert check.refusal == "kv_capacity"


def test_decode_check_refuses_a_request_that_misses_tpot_beside_the_residents(busy, request_for):
    scheduler = busy((39_000, 1000))

    assert decode_refusal(scheduler, request_for("r", 2000, wanted_len=10)) == "tpot"


def test_decode_check_admits_a_request_that_fits_once_residents_finish(busy, request_for):
    scheduler = busy((39_000, 1), (100, 1000), decode_max_requests=2)

    assert decode_refusal(scheduler, request_for("r", 2000, wanted_len=10)) is None


def test_decode_check_passes_a_request_no_engine_could_serve_alone(busy, request_for):
    scheduler = busy((100, 10))

    assert decode_refusal(scheduler, request_for("r", 60_000, wanted_len=10)) is None


def test_queued_handoffs_finish_prefill_before_a_request_placed_behind_them(build, request_for):
    # Prefill takes 1 ms per token plus a constant of 100 ms; a decode step takes 10 ms.
    scheduler = build(
        "PD",
        profile_fields={
            "ttft_c": 0.1,
            "tpot_slope": 0.0,
            "tpot_intercept": 0.01,
            "decode_max_requests": 1,
        },
    )
    scheduler.monitor.dispatched("d1", request_for("r", 50, "decode", wanted_len=10))
    for n in range(5):
        scheduler.monitor.dispatched("p0", request_for(f"q{n}", 50, wanted_len=10))
    request = request_for("new", 50, wanted_len=10)
    ready_s = scheduler.prefill_ready_s(request, scheduler.monitor.instances["p0"])

    occupancy = decode_occupancy(scheduler, 50)
    started, ((start, _, _),) = occupancy.schedule(1, ((ready_s, ready_s + 0.1, 60),))

    assert ready_s == pytest.approx(0.5)
    handoffs = [first for first, _, _ in occupancy.queued]
    assert handoffs == pytest.approx([0.15, 0.2, 0.25, 0.3, 0.35])
    assert start == pytest.approx(max(end for _, end, _ in started))


def test_queued_handoffs_follow_the_order_prefills_reach_the_engine(build, request_for):
    # Prefill takes 1 ms per token plus a constant of 100 ms.
    scheduler = build("PD", profile_fields={"ttft_c": 0.1})
    scheduler.monitor.dispatched("p0", request_for("held", 300, wanted_len=10))
    scheduler.monitor.dispatched("p0", request_for("sent", 50, wanted_len=10))
    scheduler.monitor.prefill_sent("p0", "sent")

    occupancy = decode_occupancy(scheduler, 50)

    assert [(first, kv) for first, _, kv in occupancy.queued] == [
        (pytest.approx(0.15), 60),
        (pytest.approx(0.45), 310),
    ]


def _publish_handoff(scheduler, request_for, clock, *, delay_s: float, iid: str = "d1") -> None:
    monitor = scheduler.monitor
    for idx, wait_s in enumerate((0.05, delay_s)):
        rid = f"warm-{iid}-{idx}"
        prefill = request_for(rid, 50, wanted_len=4)
        monitor.dispatched("p0", prefill)
        monitor.first_token("p0", rid)
        decode = request_for(rid, 50, "decode", wanted_len=4)
        monitor.dispatched(iid, decode)
        clock.advance(wait_s)
        monitor.output_token(iid, rid)
        monitor.finished(iid, rid)
    monitor.roll_interval()


def test_decode_occupancy_includes_remaining_handoff_until_first_decode_token(
    build, request_for, clock
):
    scheduler = build(
        "PD",
        profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01, "decode_max_requests": 1},
    )
    _publish_handoff(scheduler, request_for, clock, delay_s=0.4)
    monitor = scheduler.monitor
    monitor.sequence_limit = lambda iid: 1

    monitor.dispatched("p0", request_for("r0", 100, wanted_len=3))
    monitor.first_token("p0", "r0")
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=3))
    clock.advance(0.15)

    monitor.dispatched("d1", request_for("r1", 100, "decode", wanted_len=3))
    monitor.waiting["r2"] = request_for("r2", 100, "decode", wanted_len=3)
    monitor.dispatched("p0", request_for("r3", 90, wanted_len=3))

    occupancy = decode_occupancy(scheduler, 100)

    # r0 has 0.25 s of its 0.40 s handoff left plus 0.03 s of generation = 0.28 s.
    assert occupancy.handoff_s == pytest.approx(0.4)
    assert occupancy.residents == (pytest.approx((0.0, 0.28, 103)),)
    # r1 is unseated on d1 behind r0 (0.28 s) and holds 0.40 s handoff + 0.03 s generation.
    assert occupancy.ends == {
        ("d1", "r0"): pytest.approx(0.28),
        ("d1", "r1"): pytest.approx(0.71),
    }
    assert occupancy.queued == (
        pytest.approx((0.0, 0.43, 103)),
        pytest.approx((0.0, 0.43, 103)),
        pytest.approx((0.1, 0.53, 93)),
    )

    # Once r0 emits its first decode token, only its 2 remaining tokens (0.02 s) hold the seat.
    monitor.output_token("d1", "r0")
    started = decode_occupancy(scheduler, 100)
    assert started.residents == (pytest.approx((0.0, 0.02, 103)),)


def test_decode_check_counts_handoff_occupancy_on_short_output_bursts(build, request_for, clock):
    scheduler = build(
        "PD",
        profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01, "decode_max_requests": 1},
    )
    _publish_handoff(scheduler, request_for, clock, delay_s=0.45)
    monitor = scheduler.monitor
    monitor.sequence_limit = lambda iid: 1
    for idx in range(2):
        rid = f"b{idx}"
        monitor.dispatched("p0", request_for(rid, 100, wanted_len=3))
        monitor.first_token("p0", rid)
        monitor.dispatched("d1", request_for(rid, 100, "decode", wanted_len=3))

    # Two unstarted 3-token legs hold the single seat for 2 * (0.45 + 0.03) = 0.96 s.
    within_budget = decode_check(
        scheduler, request_for("ok", 100, wanted_len=3), ready_s=0.5, ttft_s=0.5
    )
    assert within_budget.refusal is None
    assert within_budget.slot_wait_s == pytest.approx(0.46)

    over_budget = decode_check(
        scheduler, request_for("late", 100, wanted_len=3), ready_s=0.2, ttft_s=0.6
    )
    assert over_budget.refusal == "slot_wait"
    assert over_budget.slot_wait_s == pytest.approx(0.76)


def test_promoted_engine_queued_leg_starts_its_handoff_when_seated(build, request_for, clock):
    scheduler = build(
        "PD",
        profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01, "decode_max_requests": 1},
    )
    _publish_handoff(scheduler, request_for, clock, delay_s=0.4)
    monitor = scheduler.monitor
    monitor.sequence_limit = lambda iid: 1

    monitor.dispatched("p0", request_for("r0", 100, wanted_len=3))
    monitor.first_token("p0", "r0")
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=3))
    clock.advance(0.15)

    for rid in ("r1", "r2"):
        monitor.dispatched("p0", request_for(rid, 100, wanted_len=3))
        monitor.first_token("p0", rid)
        monitor.dispatched("d1", request_for(rid, 100, "decode", wanted_len=3))

    clock.advance(0.10)
    monitor.finished("d1", "r2")

    # r1 waited 0.28 s (> 0.25 s) unseated; its 0.40 s handoff starts only when r0 frees the seat.
    clock.advance(0.18)
    monitor.finished("d1", "r0")
    promoted = decode_occupancy(scheduler, 100)
    assert promoted.residents == (pytest.approx((0.0, 0.43, 103)),)

    clock.advance(0.10)
    decaying = decode_occupancy(scheduler, 100)
    assert decaying.residents == (pytest.approx((0.0, 0.33, 103)),)


def test_concurrent_prefilling_resident_keeps_full_handoff_until_prefill_ends(
    build, request_for, clock
):
    scheduler = build(
        "PD",
        profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01, "decode_max_requests": 1},
    )
    _publish_handoff(scheduler, request_for, clock, delay_s=0.4)
    monitor = scheduler.monitor

    # Concurrent leg holds both p0 (0.50 s prefill) and d1 before prefill finishes.
    monitor.dispatched("p0", request_for("c0", 490, wanted_len=3))
    monitor.dispatched("d1", request_for("c0", 490, "decode", wanted_len=3))
    clock.advance(0.25)

    while_prefilling = decode_occupancy(scheduler, 100)
    assert while_prefilling.residents == (pytest.approx((0.0, 0.93, 493)),)

    monitor.first_token("p0", "c0")
    clock.advance(0.15)
    after_prefill = decode_occupancy(scheduler, 100)
    assert after_prefill.residents == (pytest.approx((0.0, 0.28, 493)),)


def test_split_scorer_compounds_handoff_delay_across_refused_short_requests(
    build, request_for, clock
):
    scheduler = build(
        "PD",
        profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01, "decode_max_requests": 1},
    )
    _publish_handoff(scheduler, request_for, clock, delay_s=0.4)
    monitor = scheduler.monitor
    monitor.dispatched("p0", request_for("r0", 100, wanted_len=4))
    monitor.first_token("p0", "r0")
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=4))
    monitor.output_token("d1", "r0")
    for idx in range(3):
        scheduler.slot_refusals.note(request_for(f"ref{idx}", 100, wanted_len=3))

    scorer = SplitScorer(DemandModel(monitor, scheduler, clock, window_s=60.0, bucket_s=5.0))
    ratios = dict(scorer.decode_wait_ratios((1, 2), refused_s=1.0, refused_span_s=5.0))

    # r0 has 0.03 s left; each refused request holds 0.40 + 0.03 = 0.43 s, so the third waits
    # 0.03 + 0.86 = 0.89 s on 1 decode seat vs 0.43 s behind ref0 on 2 decode seats.
    assert ratios[1] == pytest.approx(0.89)
    assert ratios[2] == pytest.approx(0.43)
