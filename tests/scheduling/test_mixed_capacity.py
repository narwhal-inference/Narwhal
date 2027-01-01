"""Tests for capacity-weighted demand, split scoring, opening split, and donor selection."""

from __future__ import annotations

import pytest

from narwhal.scheduling.control import Thresholds
from narwhal.scheduling.demand import DemandModel
from narwhal.scheduling.opening import open_fleet, open_split, opening_target, profiled_prefill
from narwhal.types import Instance, Role

# 1x baseline matches conftest PROFILE_FIELDS: 1 ms/token prefill, 40k token TPOT headroom.
SMALL_ENGINE = {
    "ttft_a": 0.0,
    "ttft_b": 0.001,
    "ttft_c": 0.01,
    "tpot_slope": 1e-6,
    "tpot_intercept": 0.01,
    "kv_capacity_tokens": 100_000,
    "decode_min_requests": 1,
    "decode_max_requests": 64,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 100_000,
}

# 2x engine: half the prefill slope, half the TPOT slope, double KV and request ceilings.
BIG_ENGINE = {
    "ttft_a": 0.0,
    "ttft_b": 0.0005,
    "ttft_c": 0.01,
    "tpot_slope": 5e-7,
    "tpot_intercept": 0.01,
    "kv_capacity_tokens": 200_000,
    "decode_min_requests": 1,
    "decode_max_requests": 128,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 200_000,
}


@pytest.fixture
def mixed_fleet(clock, store, make_profile, controller_for):
    """Build a scheduler and controller with per-engine role and profile specs."""

    def make(
        specs: list[tuple[str, Role, dict[str, object]]],
        *,
        thresholds: Thresholds | None = None,
        controller: dict[str, object] | None = None,
        **scheduler_kwargs: object,
    ):
        from narwhal.scheduling.control import SLO
        from narwhal.scheduling.monitor import InstanceMonitor
        from narwhal.scheduling.scheduler.placement import GlobalScheduler

        monitor = InstanceMonitor(clock, store)
        for idx, (iid, role, fields) in enumerate(specs):
            monitor.add(Instance(iid, f"http://{iid}:{8000 + idx}", role))
            store.put(make_profile(iid, **fields))
        scheduler = GlobalScheduler(
            monitor,
            store,
            SLO(ttft_s=1.0, tpot_s=0.05),
            thresholds=thresholds or Thresholds(cooldown_s=0.0, sustained_intervals=1),
            clock=clock,
            **scheduler_kwargs,
        )
        ctrl = controller_for(scheduler, **(controller or {}))
        clock.advance(10.0)
        return scheduler, ctrl

    return make


def offer_evenly(controller, clock, count: int, input_len: int, wanted_len: int) -> None:
    """Record evenly spaced arrivals over the last 10 s."""
    for idx in range(count):
        controller.saw_arrival(
            input_len,
            wanted_len=wanted_len,
            at=clock() - 10.0 + idx * 10.0 / count,
        )


def test_mixed_prefill_demand_uses_harmonic_mean_rate(mixed_fleet, clock):
    scheduler, _ = mixed_fleet(
        [
            ("p0", Role.PREFILL, BIG_ENGINE),
            ("d1", Role.DECODE, SMALL_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
    clock.advance(10.0)
    # 40 arrivals of 1,000 tokens over 10 s = 4.0 req/s.
    # Combined fleet rate is 2.0 + 1.0 + 1.0 = 4.0 req/s across 3 engines -> 3.0 fleet-avg engines.
    for _ in range(40):
        model.saw_arrival(1000)

    prefill, _ = model.estimate(clock(), window_s=60.0, step_s=1.0)

    assert prefill == pytest.approx(3.0)


def test_mixed_resident_decode_sample_weights_by_engine_capacity(mixed_fleet, clock, request_for):
    scheduler, _ = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, BIG_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
    clock.advance(10.0)
    # d1 (2x, ceiling 80k) holds 80k tokens (100% of d1 = 1.5 fleet-avg engines).
    scheduler.monitor.dispatched("d1", request_for("r-big", 80_000, "decode"))
    model.sample()
    _, big_resident = model.estimate(clock(), window_s=60.0, step_s=1.0)

    scheduler.monitor.finished("d1", "r-big")
    model.residency.clear()
    # d2 (1x, ceiling 40k) holds 40k tokens (100% of d2 = 0.75 fleet-avg engines).
    scheduler.monitor.dispatched("d2", request_for("r-small", 40_000, "decode"))
    model.sample()
    _, small_resident = model.estimate(clock(), window_s=60.0, step_s=1.0)

    assert big_resident == pytest.approx(1.5)
    assert small_resident == pytest.approx(0.75)


def test_mixed_pool_load_weights_engines_by_capacity(mixed_fleet, request_for, clock):
    scheduler, _ = mixed_fleet(
        [
            ("p0", Role.PREFILL, BIG_ENGINE),
            ("p1", Role.PREFILL, SMALL_ENGINE),
            ("d2", Role.DECODE, BIG_ENGINE),
            ("d3", Role.DECODE, SMALL_ENGINE),
        ]
    )
    monitor = scheduler.monitor
    # p0 (2x): 1,600 tokens takes 0.81 s -> load 0.81.
    # p1 (1x): 200 tokens takes 0.21 s -> load 0.21.
    monitor.dispatched("p0", request_for("rp0", 1600))
    monitor.dispatched("p1", request_for("rp1", 200))
    # Weighted prefill load: (2 * 0.81 + 1 * 0.21) / 3 = 0.61 (unweighted would be 0.51).
    assert scheduler.pool_load(Role.PREFILL) == pytest.approx((2 * 0.81 + 0.21) / 3.0)

    # d2 (2x) at 0.8 TPOT load (0.042 s interval), d3 (1x) at 0.2 TPOT load (0.018 s interval).
    for iid, rid, gap in (("d2", "rd2", 0.042), ("d3", "rd3", 0.018)):
        monitor.dispatched(iid, request_for(rid, 100, "decode"))
        monitor.first_token("p0", rid)
        monitor.output_token(iid, rid)
        clock.advance(gap)
        monitor.output_token(iid, rid)
    monitor.roll_interval()

    # Decode capacity ratio is ~2:1, so weighted decode load is close to (2 * 0.8 + 0.2) / 3 = 0.6.
    assert scheduler.pool_load(Role.DECODE) == pytest.approx(0.6, abs=0.02)


def test_opening_split_keeps_single_2x_prefill_against_two_1x_decode(mixed_fleet):
    # At 1,024 tokens / 256 output, a 1x engine prefills at 0.977 req/s and decodes at ~2.7 req/s.
    # Match prefill and decode rates per unit capacity so 50%/50% capacity is optimal.
    small = SMALL_ENGINE | {"ttft_b": 0.0004}
    big = BIG_ENGINE | {"ttft_b": 0.0002}
    scheduler, _ = mixed_fleet(
        [("p0", Role.PREFILL, big), ("d1", Role.DECODE, small), ("d2", Role.DECODE, small)]
    )

    assert opening_target(scheduler, 0) == (1, "profiles")
    open_fleet(scheduler, 0)
    assert [inst.iid for inst in scheduler.monitor.pool(Role.PREFILL)] == ["p0"]


def test_opening_split_moves_1x_not_2x_decode_to_balance_capacity(mixed_fleet):
    small = SMALL_ENGINE | {"ttft_b": 0.0004}
    big = BIG_ENGINE | {"ttft_b": 0.0002}
    # Put d1 (big) ahead of d2 (small) so insertion-order donor selection would move d1 wrongly.
    scheduler, _ = mixed_fleet(
        [("p0", Role.PREFILL, small), ("d1", Role.DECODE, big), ("d2", Role.DECODE, small)]
    )

    open_fleet(scheduler, 0)

    assert sorted(inst.iid for inst in scheduler.monitor.pool(Role.PREFILL)) == ["d2", "p0"]
    assert [inst.iid for inst in scheduler.monitor.pool(Role.DECODE)] == ["d1"]


def test_opening_split_keeps_decode_strong_engine_in_decode(mixed_fleet):
    # d1 is 3x decode and 1x prefill; d2 is 2x prefill and 1x decode.
    base = SMALL_ENGINE | {"ttft_b": 0.0004}
    decode_strong = base | {
        "tpot_slope": 3.33e-7,
        "kv_capacity_tokens": 300_000,
        "decode_max_kv_tokens": 300_000,
        "decode_max_requests": 192,
    }
    prefill_strong = base | {"ttft_b": 0.0002}
    scheduler, _ = mixed_fleet(
        [
            ("p0", Role.PREFILL, base),
            ("d1", Role.DECODE, decode_strong),
            ("d2", Role.DECODE, prefill_strong),
        ]
    )

    open_fleet(scheduler, 0)

    assert sorted(inst.iid for inst in scheduler.monitor.pool(Role.PREFILL)) == ["d2", "p0"]
    assert [inst.iid for inst in scheduler.monitor.pool(Role.DECODE)] == ["d1"]


def test_opening_split_spreads_hosts_within_equal_capacity_class(mixed_fleet):
    small = SMALL_ENGINE | {"ttft_b": 0.0003}
    big = BIG_ENGINE | {"ttft_b": 0.00015}
    scheduler, _ = mixed_fleet(
        [
            ("p0", Role.PREFILL, small),
            ("d1", Role.DECODE, big),
            ("d2", Role.DECODE, small),
            ("d3", Role.DECODE, small),
        ]
    )
    scheduler.monitor.instances["p0"].node = "node-a"
    scheduler.monitor.instances["d1"].node = "node-b"
    scheduler.monitor.instances["d2"].node = "node-a"
    scheduler.monitor.instances["d3"].node = "node-b"

    assert open_split(scheduler, 2) == 2
    assert sorted(inst.iid for inst in scheduler.monitor.pool(Role.PREFILL)) == ["d3", "p0"]


def test_profiled_prefill_uses_exact_capacity_for_mixed_profiles(make_profile):
    small = SMALL_ENGINE | {"ttft_b": 0.0004}
    big = BIG_ENGINE | {"ttft_b": 0.0002}
    profiles = [make_profile("e0", **big), make_profile("e1", **small), make_profile("e2", **small)]

    # Best balanced split has 2 units in each role: {e0} vs {e1, e2} (1 prefill)
    # or {e1, e2} vs {e0} (2 prefill).
    assert profiled_prefill(profiles, 0.05, low=1, high=2) in (1, 2)


def test_decode_to_prefill_moves_1x_over_idle_2x_to_avoid_decode_overload(
    mixed_fleet, clock, request_for
):
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, BIG_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    # Give d2 (1x) a resident decode request while d1 (2x) is idle so flip_cost prefers d1.
    scheduler.monitor.dispatched("d2", request_for("res-d2", 500, "decode"))
    # 15 arrivals in 10 s (1.5 req/s) with 1,000-token prompts and 400-token outputs:
    # 1x prefill needs 1.5 small engines; 1x decode (~1.58 req/s) needs ~0.95 small engines.
    # Moving d2 -> {p0, d2} (2x P) vs {d1} (2x D) puts both roles below 1.0.
    # Moving d1 -> {p0, d1} (3x P) vs {d2} (1x D) overloads d2 above 1.2!
    offer_evenly(ctrl, clock, 15, 1000, 400)

    moved = ctrl.step()

    assert moved is not None
    assert (moved.iid, moved.role) == ("d2", Role.PREFILL)
    # Subsequent step stays settled with no oscillation.
    clock.advance(1.0)
    assert ctrl.step() is None


def test_decode_to_prefill_moves_2x_over_idle_1x_for_heavy_prefill(mixed_fleet, clock, request_for):
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, BIG_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    # Make d1 (2x) busier than d2 (1x) so flip_cost would pick d2.
    scheduler.monitor.dispatched("d1", request_for("res-d1", 500, "decode"))
    # 23 arrivals in 10 s (2.3 req/s) with 1,000-token prompts and 60-token outputs:
    # Prefill needs 2.3 small engines; decode needs ~0.4 small engines.
    # Moving d1 (2x) gives 3x P (0.96) vs 1x D (0.50); moving d2 gives 2x P (1.44).
    offer_evenly(ctrl, clock, 23, 1000, 60)

    moved = ctrl.step()

    assert moved is not None
    assert (moved.iid, moved.role) == ("d1", Role.PREFILL)


def test_prefill_to_decode_selects_donor_by_capacity_fit(mixed_fleet, clock):
    # Balanced traffic: P={p0(2x), p1(1x)}, D={d2(1x)} should move p1(1x) -> {p0} vs {d2, p1}.
    _, ctrl_bal = mixed_fleet(
        [
            ("p0", Role.PREFILL, BIG_ENGINE),
            ("p1", Role.PREFILL, SMALL_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    offer_evenly(ctrl_bal, clock, 14, 1000, 600)
    moved_bal = ctrl_bal.step()

    assert moved_bal is not None
    assert (moved_bal.iid, moved_bal.role) == ("p1", Role.DECODE)

    # Heavy decode traffic: P={p0(2x), p1(1x)}, D={d2(1x)} should move p0(2x) -> {p1} vs {d2, p0}.
    _, ctrl_dec = mixed_fleet(
        [
            ("p0", Role.PREFILL, BIG_ENGINE),
            ("p1", Role.PREFILL, SMALL_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    offer_evenly(ctrl_dec, clock, 7, 1000, 4500)
    moved_dec = ctrl_dec.step()

    assert moved_dec is not None
    assert (moved_dec.iid, moved_dec.role) == ("p0", Role.DECODE)


def test_mixed_kv_capacity_scales_proportionally_across_decode_engines(
    mixed_fleet, clock, request_for
):
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, BIG_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
            ("d3", Role.DECODE, SMALL_ENGINE),
        ]
    )
    # 240k total resident tokens fit proportionally on {d1 (200k), d2 (100k)} as 160k + 80k,
    # even though 240k / 2 = 120k exceeds min(200k, 100k) = 100k.
    scheduler.monitor.dispatched("d1", request_for("r1", 160_000, "decode"))
    scheduler.monitor.dispatched("d2", request_for("r2", 80_000, "decode"))
    offer_evenly(ctrl, clock, 10, 1000, 100)
    ctrl.demand.estimate(clock(), window_s=60.0, step_s=1.0)

    snapshot = ctrl.scorer.capture(
        clock(),
        ctrl.last_demand,
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )
    moving_small = snapshot.score(2, donor="d3")
    moving_big = snapshot.score(2, donor="d1")

    assert moving_small.decode_kv_capacity_safe is True
    assert moving_big.decode_kv_capacity_safe is False


def test_mixed_decode_wait_ratios_use_candidate_pool_slot_counts(mixed_fleet, clock, request_for):
    small_slot = SMALL_ENGINE | {"tpot_slope": 0.0, "decode_max_requests": 1}
    big_slot = BIG_ENGINE | {"tpot_slope": 0.0, "decode_max_requests": 2}
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, small_slot),
            ("d1", Role.DECODE, big_slot),
            ("d2", Role.DECODE, small_slot),
        ]
    )
    monitor = scheduler.monitor
    monitor.dispatched("p0", request_for("r0", 100, wanted_len=40))
    monitor.first_token("p0", "r0")
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=40))
    monitor.output_token("d1", "r0")
    for idx in range(3):
        scheduler.slot_refusals.note(request_for(f"ref{idx}", 100, wanted_len=40))
    offer_evenly(ctrl, clock, 5, 100, 40)
    ctrl.demand.estimate(clock(), window_s=60.0, step_s=1.0)

    snapshot = ctrl.scorer.capture(
        clock(),
        ctrl.last_demand,
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
        refused_span_s=5.0,
    )
    keep_big = snapshot.score(2, donor="d2")
    keep_small = snapshot.score(2, donor="d1")

    # Keeping d1 (2 slots) serves 3 refused requests with much lower wait than keeping d2 (1 slot).
    assert keep_big.decode_queue_ratio < keep_small.decode_queue_ratio


def test_noisy_identical_engines_prefer_least_busy_donor_and_confirm(
    mixed_fleet, clock, request_for
):
    # 0.5% profiling jitter across nominally identical engines.
    p0 = SMALL_ENGINE
    d1 = SMALL_ENGINE | {"ttft_b": 0.001005, "tpot_slope": 1.005e-6}
    d2 = SMALL_ENGINE | {"ttft_b": 0.000995, "tpot_slope": 0.995e-6}
    d3 = SMALL_ENGINE | {"ttft_b": 0.001002, "tpot_slope": 1.002e-6}
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, p0),
            ("d1", Role.DECODE, d1),
            ("d2", Role.DECODE, d2),
            ("d3", Role.DECODE, d3),
        ],
        thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1, expand=100.0),
        controller={"confirmations": 2},
    )
    # d2 is slightly faster (0.5%) but carries 10 decode requests; d1 is idle.
    for idx in range(10):
        scheduler.monitor.dispatched("d2", request_for(f"res-{idx}", 100, "decode"))
    offer_evenly(ctrl, clock, 30, 1000, 10)

    # First step confirms (1 of 2) with idle d1.
    assert ctrl.step() is None
    # Now d1 gets busy and d3 is idle; confirmation should still advance to 2 and flip d3!
    scheduler.monitor.dispatched("d1", request_for("res-d1", 100, "decode"))
    clock.advance(1.0)
    moved = ctrl.step()

    assert moved is not None
    assert (moved.iid, moved.role) == ("d3", Role.PREFILL)


def test_engine_side_switch_holds_and_drains_capacity_selected_donor(
    mixed_fleet, clock, request_for
):
    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, BIG_ENGINE),
            ("p1", Role.PREFILL, SMALL_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ]
    )
    scheduler.switch_requires_idle = True
    # p0 (2x) has less prefill work than p1 (1x), so flip_cost would hold p0,
    # but balanced demand requires moving p1 (1x) to keep 2x in prefill and 2x in decode.
    scheduler.monitor.dispatched("p0", request_for("rp0", 100, wanted_len=600))
    scheduler.monitor.dispatched("p1", request_for("rp1", 400, wanted_len=600))
    offer_evenly(ctrl, clock, 14, 1000, 600)

    assert ctrl.step() is None
    assert scheduler.roles.held_donor == "p1"
    scheduler.monitor.first_token("p1", "rp1")
    clock.advance(1.0)
    moved = ctrl.step()

    assert moved is not None
    assert (moved.iid, moved.role) == ("p1", Role.DECODE)


def test_homogeneous_fleet_uses_fast_path_and_matches_equal_weight_scores(
    build, controller_for, clock
):
    scheduler = build("PDDD", thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1))
    ctrl = controller_for(scheduler)
    clock.advance(10.0)
    offer_evenly(ctrl, clock, 30, 1000, 10)
    ctrl.demand.estimate(clock(), window_s=60.0, step_s=1.0)

    snapshot = ctrl.scorer.capture(
        clock(),
        ctrl.last_demand,
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )

    assert snapshot.candidates == ()
    assert snapshot.score(2).ttft_ratio == pytest.approx(3.0 / (2 * 0.8))
    moved = ctrl.step()
    assert moved is not None
    assert (moved.iid, moved.role) == ("d1", Role.PREFILL)


def test_sample_resident_decode_unbiased_after_ejection(mixed_fleet, clock, request_for):
    scheduler, ctrl = mixed_fleet(
        [
            ("n1", Role.PREFILL, BIG_ENGINE),
            ("n2", Role.DECODE, SMALL_ENGINE),
            ("n3", Role.DECODE, SMALL_ENGINE),
        ]
    )
    # Eject the large engine so live engines [n2, n3] are uniform SMALL_ENGINE.
    scheduler.eject("n1", "drift")
    scheduler.monitor.dispatched("n2", request_for("r1", 1000, "decode"))
    ctrl.demand.sample()
    profile_n2 = scheduler.profiles.get("n2")
    assert profile_n2 is not None
    ceiling = profile_n2.max_tokens(scheduler.slo.tpot_s, 1)
    assert ctrl.demand.resident_demand(clock(), 10.0) == pytest.approx(1000.0 / ceiling)


def test_sample_resident_decode_reweights_after_small_ejection(mixed_fleet, clock, request_for):
    scheduler, ctrl = mixed_fleet(
        [
            ("n1", Role.DECODE, BIG_ENGINE),
            ("n2", Role.PREFILL, SMALL_ENGINE),
            ("n3", Role.DECODE, SMALL_ENGINE),
        ]
    )
    # Eject small n3 so live engines are [n1 (2x), n2 (1x)]: live mean is 1.5x, so n1 weight is 4/3.
    scheduler.eject("n3", "drift")
    scheduler.monitor.dispatched("n1", request_for("r1", 1000, "decode"))
    ctrl.demand.sample()
    profile_n1 = scheduler.profiles.get("n1")
    assert profile_n1 is not None
    ceiling_big = profile_n1.max_tokens(scheduler.slo.tpot_s, 1)
    assert ctrl.demand.resident_demand(clock(), 10.0) == pytest.approx(
        (1000.0 / ceiling_big) * (4.0 / 3.0)
    )


def test_onward_move_respects_resident_decode_load_on_mixed_fleet(mixed_fleet, clock, request_for):
    from narwhal.scheduling.consolidation import ConsolidationEvidence
    from narwhal.scheduling.reactive import Departure, _Choice

    scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, SMALL_ENGINE),
            ("d2", Role.DECODE, BIG_ENGINE),
            ("d3", Role.DECODE, SMALL_ENGINE),
        ],
        thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1, expand=1.0),
        controller={"confirmations": 3},
    )
    # Heavy resident decode load on d1..d3 with tiny recent arrivals (prefill surge only).
    profile_d1 = scheduler.profiles.get("d1")
    assert profile_d1 is not None
    ceiling_small = profile_d1.max_tokens(scheduler.slo.tpot_s, 1)
    for idx, iid in enumerate(("d1", "d2", "d3")):
        scheduler.monitor.dispatched(
            iid, request_for(f"res-{idx}", int(ceiling_small * 0.9), "decode")
        )
    for _ in range(5):
        ctrl.demand.sample()
        clock.advance(1.0)
    offer_evenly(ctrl, clock, 35, 1000, 10)
    now = clock()
    demand = ctrl.demand.estimate(now, window_s=60.0, step_s=1.0)
    snap = ctrl.scorer.capture(
        now,
        ctrl.last_demand,
        utilization=ctrl.utilization,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )
    short_snap = ctrl.scorer.capture(
        now,
        ctrl.last_demand,
        utilization=ctrl.utilization,
        observed_load=(0.0, 0.0),
        window_s=3 * ctrl.step_s,
        step_s=ctrl.step_s,
    )
    cand = snap.score(2, donor="d1")
    current_score = snap.score(1)
    short_current = short_snap.score(1)
    choice = _Choice(
        controller=ctrl,
        now=now,
        current=current_score,
        short_current=short_current,
        demand=ctrl.last_demand,
        envelope_demand=ctrl.last_demand,
        short_demand=ctrl.last_demand,
        snapshot=snap,
        evidence=ConsolidationEvidence(
            0.0, 0, 0.0, 0, 0.0, False, None, None, 0.0, 0.0, "none", ""
        ),
        departure=Departure(heading=1, started_at=now - 10.0, moved=True, leading=True),
        held_reverse=set(),
        horizons={},
        short_ttft={},
        decode_need=demand[1],
        observed_load=(0.0, 0.0),
        recovery=False,
        steady=False,
        prefill_relief=False,
        prefill_surge=False,
        decode_surge=False,
        urgent_rule="none",
        urgent_ready=False,
        decode_ready=False,
        prefill_recovery=None,
        decode_recovery=None,
        urgent_candidate=None,
        reverses_prefill_move=False,
        early_decode_recent=False,
        confirmation_s=3 * ctrl.step_s,
        short_snapshot=short_snap,
    )
    row = choice.evaluate(cand, current_score)
    assert choice.onward_move(row) is False


def test_all_decode_engines_pinned_holds_cleanly_on_mixed_fleet(mixed_fleet, clock):
    _scheduler, ctrl = mixed_fleet(
        [
            ("p0", Role.PREFILL, SMALL_ENGINE),
            ("d1", Role.DECODE, BIG_ENGINE),
            ("d2", Role.DECODE, SMALL_ENGINE),
        ],
        thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1),
        pinned={"d1", "d2"},
    )
    offer_evenly(ctrl, clock, 60, 1000, 10)
    ctrl.demand.estimate(clock(), window_s=60.0, step_s=1.0)
    snapshot = ctrl.scorer.capture(
        clock(),
        ctrl.last_demand,
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )
    assert all(c.prefill <= 1 for c in snapshot.candidates)
    assert ctrl.step() is None


def test_single_role_ep_profiles_capacity_weights_demand_and_scoring(
    mixed_fleet, clock, make_profile, request_for
):
    from narwhal.profiling.model import has_decode_model, has_prefill_model
    from narwhal.scheduling.capacity import (
        decode_token_weights,
        decode_weights,
        prefill_weights,
        reference_prompts,
    )

    prefill_only = {
        "ttft_a": 0.0,
        "ttft_b": 0.0005,
        "ttft_c": 0.01,
        "tpot_slope": 0.0,
        "tpot_request_slope": 0.0,
        "tpot_intercept": 0.0,
        "kv_capacity_tokens": 200_000,
        "decode_min_requests": 1,
        "decode_max_requests": 2,
        "decode_min_kv_tokens": 1,
        "decode_max_kv_tokens": 2,
        "prefill_min_tokens": 256,
        "prefill_max_tokens": 4096,
    }
    decode_only = {
        "ttft_a": 0.0,
        "ttft_b": 0.0,
        "ttft_c": 0.0,
        "tpot_slope": 5e-7,
        "tpot_intercept": 0.01,
        "kv_capacity_tokens": 200_000,
        "decode_min_requests": 1,
        "decode_max_requests": 128,
        "decode_min_kv_tokens": 1,
        "decode_max_kv_tokens": 200_000,
        "prefill_min_tokens": None,
        "prefill_max_tokens": None,
    }
    swing = SMALL_ENGINE | {"prefill_min_tokens": 128, "prefill_max_tokens": 8192}

    p_ep = make_profile("p_ep", **prefill_only)
    d_ep = make_profile("d_ep", **decode_only)
    s1 = make_profile("s1", **swing)
    s2 = make_profile("s2", **swing)
    profiles = (p_ep, d_ep, s1, s2)

    assert (has_prefill_model(p_ep), has_decode_model(p_ep)) == (True, False)
    assert (has_prefill_model(d_ep), has_decode_model(d_ep)) == (False, True)
    assert (has_prefill_model(s1), has_decode_model(s1)) == (True, True)

    # Decode-only None prefill bounds must not collapse reference_prompts to (1024,).
    assert reference_prompts(profiles) == (256, 1024, 4096)

    # Prefill weights: 2x p_ep + 1x s1 + 1x s2 over 3 prefill-capable engines -> 1.5, 0.75, 0.75;
    # decode-only d_ep receives 0.0.
    pw = prefill_weights(profiles)
    assert pw["d_ep"] == 0.0
    assert pw["p_ep"] == pytest.approx(1.5)
    assert pw["s1"] == pytest.approx(0.75)
    assert pw["s2"] == pytest.approx(0.75)
    assert sum(pw.values()) == pytest.approx(3.0)

    # Decode token & throughput weights: 2x d_ep + 1x s1 + 1x s2 over 3 decode-capable engines;
    # prefill-only p_ep receives 0.0.
    dtw = decode_token_weights(profiles, 0.05)
    assert dtw["p_ep"] == 0.0
    assert dtw["d_ep"] == pytest.approx(1.5)
    assert dtw["s1"] == pytest.approx(0.75)
    assert dtw["s2"] == pytest.approx(0.75)
    assert sum(dtw.values()) == pytest.approx(3.0)

    dw = decode_weights(profiles, 0.05)
    assert dw["p_ep"] == 0.0
    assert dw["d_ep"] > dw["s1"] == pytest.approx(dw["s2"])
    assert sum(dw.values()) == pytest.approx(3.0)

    # Edge cases: pools with no capable profile return all 0.0 weights.
    assert prefill_weights((d_ep,)) == {"d_ep": 0.0}
    assert decode_weights((p_ep,), 0.05) == {"p_ep": 0.0}
    assert decode_token_weights((p_ep,), 0.05) == {"p_ep": 0.0}

    # Live DemandModel pricing, resident sampling, pool_load, and SplitScorer.
    scheduler, ctrl = mixed_fleet(
        [
            ("p_ep", Role.PREFILL, prefill_only),
            ("d_ep", Role.DECODE, decode_only),
            ("s1", Role.PREFILL, swing),
            ("s2", Role.DECODE, swing),
        ],
        pinned=frozenset({"p_ep", "d_ep"}),
    )
    model = ctrl.demand
    model.started_at = clock() - 10.0

    # 40 arrivals of 1024 tokens / 256 output over 10 s = 4.0 req/s (powers of 2 avoid bucket
    # rounding). Prefill-capable combined rate = 2.0 (p_ep) + 1.0 (s1) + 1.0 (s2) = 4.0 req/s
    # across 3 prefill-capable engines -> 3.0 average prefill-capable engines.
    # Decode-capable average rps = mean(d_ep, s1, s2) (NOT diluted by p_ep's 0.0).
    for _ in range(40):
        model.saw_arrival(1024, wanted_len=256)
    priced = model.price_profiles(
        clock(),
        window_s=60.0,
        step_s=1.0,
        profiles=profiles,
        prefill_iids={"p_ep", "s1"},
    )
    decode_only_priced = model.price_profiles(
        clock(),
        window_s=60.0,
        step_s=1.0,
        profiles=(d_ep, s1, s2),
        prefill_iids={"s1"},
    )
    assert priced.complete is True
    assert priced.prefill_engines == pytest.approx(3.0 * 1.024)
    assert priced.arrivals_beyond_profile == 0
    expected_mean_rps = sum(p.decode_rps(0.05, 1024 + 128.0, 256.0) for p in (d_ep, s1, s2)) / 3.0
    assert priced.decode_engines == pytest.approx(4.0 / expected_mean_rps)
    assert priced.decode_engines == pytest.approx(decode_only_priced.decode_engines)

    # Arrival past p_ep's prefill_max_tokens (4096) is counted against prefill-capable profiles.
    model.saw_arrival(5000, wanted_len=200)
    beyond = model.price_profiles(
        clock(),
        window_s=60.0,
        step_s=1.0,
        profiles=profiles,
        prefill_iids={"p_ep", "s1"},
    )
    assert beyond.arrivals_beyond_profile == 1

    # Resident decode sampling ignores prefill-only p_ep (even for non-live fallback mean_live_cap).
    scheduler.monitor.dispatched("d_ep", request_for("r-dep", 80_000, "decode"))
    model.sample()
    assert model.resident_demand(clock(), 60.0) == pytest.approx(1.5)

    # Draining decode engine not in live_instances uses mean_live_cap over decode-capable only.
    scheduler.drain("d_ep")
    model.residency.clear()
    model.sample()
    # Remaining live decode-capable engines are s1 and s2 (each 40k cap); d_ep has 80k cap -> 2.0x.
    assert model.resident_demand(clock(), 60.0) == pytest.approx(2.0)
    scheduler.finish_drain("d_ep")

    # pool_load, SplitScorer.capture, and SplitScorer.score_join stay finite and well-scaled.
    assert scheduler.pool_load(Role.PREFILL) == 0.0
    assert scheduler.pool_load(Role.DECODE) >= 0.0
    prefill_est, decode_est = model.estimate(clock(), window_s=60.0, step_s=1.0)
    assert prefill_est > 0.0
    assert decode_est > 0.0
    snap = ctrl.scorer.capture(
        clock(),
        ctrl.last_demand,
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )
    current = snap.score(2)
    assert current.prefill_capacity == pytest.approx(2.25)
    assert current.decode_capacity == pytest.approx(dw["d_ep"] + dw["s2"])
    join_scores = ctrl.scorer.score_join(
        clock(),
        profile=make_profile("s3", **swing),
        utilization=0.8,
        observed_load=(0.0, 0.0),
        window_s=60.0,
        step_s=1.0,
    )
    assert join_scores[Role.PREFILL].prefill_capacity is not None
    assert join_scores[Role.DECODE].decode_capacity is not None
