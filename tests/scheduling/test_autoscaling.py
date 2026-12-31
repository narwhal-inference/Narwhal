"""Tests for capacity-weighted P0 and P1 autoscaling, hysteresis, and P2 exclusion."""

from __future__ import annotations

import math

import pytest

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.observability.journal import RunJournal
from narwhal.observability.metrics.render import render
from narwhal.scheduling.autoscaling import (
    AutoscalingConfig,
    AutoscalingPolicy,
    RefusalPressureTracker,
    disabled_autoscaling_snapshot,
)
from narwhal.scheduling.capacity import batched_prefill_seconds
from narwhal.scheduling.consolidation import ConsolidationEvidence
from narwhal.serving.admission import PlacementRefused
from narwhal.serving.lifecycle import RequestLifecycle
from narwhal.serving.records import refuse_request
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.serving.schemas import StateOut
from narwhal.types import Phase, Request, Role


def _closed_evidence(closed: bool = True, allowed: bool = True) -> ConsolidationEvidence:
    return ConsolidationEvidence(
        span_s=60.0 if closed else 5.0,
        arrivals=20 if closed else 2,
        required_span_s=30.0,
        required_arrivals=10,
        max_span_s=60.0,
        closed=closed,
        risk_kind=None,
        risk_age_s=None,
        short_decode_engines=0.1,
        long_decode_engines=0.1,
        blocked_gate="none" if allowed else "evidence",
        reason="" if allowed else "evidence open",
    )


def _record_arrivals(
    controller,
    clock,
    *,
    count: int,
    input_len: int,
    wanted_len: int,
    span_s: float,
    priority: str = "P0",
) -> None:
    if count <= 0:
        return
    dt = span_s / count
    for idx in range(count):
        at = clock.now - span_s + (idx + 0.5) * dt
        controller.saw_arrival(input_len, wanted_len=wanted_len, at=at, priority=priority)


def test_refusal_pressure_tracker_excludes_p2_and_non_overload_causes():
    tracker = RefusalPressureTracker(window_s=30.0)

    assert not tracker.record("queue", priority="P2", at=100.0)
    assert not tracker.record("slot_wait", priority="P2", at=101.0)
    assert not tracker.record("kv_capacity", priority="P2", at=102.0)
    assert not tracker.record("tpot", priority="P2", at=103.0)
    assert not tracker.record("prompt", priority="P0", at=104.0)
    assert not tracker.record("priority_pressure", priority="P1", at=105.0)
    assert tracker.count(105.0) == 0

    assert tracker.record("queue", priority="P0", at=100.0)
    assert tracker.record("slot_wait", priority="P1", at=110.0)
    assert tracker.record("kv_capacity", priority="P0", at=120.0)
    assert tracker.record("tpot", priority="P1", at=125.0)
    assert tracker.count(125.0) == 4
    assert tracker.count(135.0) == 3
    assert tracker.count(160.0) == 0


def test_pure_ratio_shift_holds_target_engines_flat_while_roles_shift(build, controller_for, clock):
    scheduler = build("PPDD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=8,
            target_utilization=0.75,
            hysteresis_margin=0.10,
            scale_up_confirmations=2,
            scale_down_confirmations=3,
            scale_up_cooldown_s=30.0,
            scale_down_cooldown_s=120.0,
        ),
        clock=clock,
    )
    controller = controller_for(
        scheduler,
        window_s=60.0,
        step_s=5.0,
        confirmations=2,
        evidence_span_s=10.0,
        evidence_max_span_s=30.0,
        autoscaling=policy,
    )
    controller.demand.started_at = clock.now - 60.0

    # Profile: prefill_time(L) = 0.001*L + 0.01; decode_rps(tpot, context, output_len)
    # with context = input_len + output_len / 2.
    # Compute arrival rates for 8:1 prompt-heavy (2048, 256) vs 1:8 decode-heavy (256, 2048)
    # that produce equal aggregate load (~2.0 engines -> ceil(2.0 / 0.75) = 3 engines),
    # while separate-phase ceil(p/0.75) + ceil(d/0.75) would churn between 3 and 4.
    prof = scheduler.profiles.get("p0")
    assert prof is not None
    p_heavy_shape = (2048, 256)
    d_heavy_shape = (256, 2048)
    p_unit_p = batched_prefill_seconds(prof, p_heavy_shape[0])
    p_unit_d = 1.0 / prof.decode_rps(
        0.05, p_heavy_shape[0] + p_heavy_shape[1] / 2.0, p_heavy_shape[1]
    )
    d_unit_p = batched_prefill_seconds(prof, d_heavy_shape[0])
    d_unit_d = 1.0 / prof.decode_rps(
        0.05, d_heavy_shape[0] + d_heavy_shape[1] / 2.0, d_heavy_shape[1]
    )

    target_aggregate = 2.0
    rate_p_heavy = target_aggregate / (p_unit_p + p_unit_d)
    rate_d_heavy = target_aggregate / (d_unit_p + d_unit_d)

    # Confirm the two phases have opposite prefill/decode dominance.
    assert rate_p_heavy * p_unit_p > rate_p_heavy * p_unit_d
    assert rate_d_heavy * d_unit_d > rate_d_heavy * d_unit_p
    # Separate ceilings would request 4 engines in at least one phase.
    sep_p = math.ceil((rate_p_heavy * p_unit_p) / 0.75) + math.ceil(
        (rate_p_heavy * p_unit_d) / 0.75
    )
    sep_d = math.ceil((rate_d_heavy * d_unit_p) / 0.75) + math.ceil(
        (rate_d_heavy * d_unit_d) / 0.75
    )
    assert max(sep_p, sep_d) >= 4

    # Establish steady 3-engine baseline under p_heavy load.
    scheduler3 = build("PPD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy3 = AutoscalingPolicy(policy.config, clock=clock)
    controller3 = controller_for(
        scheduler3,
        window_s=60.0,
        step_s=5.0,
        confirmations=2,
        evidence_span_s=10.0,
        evidence_max_span_s=30.0,
        autoscaling=policy3,
    )
    controller3.demand.started_at = clock.now - 60.0
    _record_arrivals(
        controller3,
        clock,
        count=round(rate_p_heavy * 60.0),
        input_len=p_heavy_shape[0],
        wanted_len=p_heavy_shape[1],
        span_s=60.0,
    )
    first = policy3.evaluate(controller3, now=clock.now, evidence=_closed_evidence())
    assert first.desired_swing == 3
    assert first.action == "hold"

    # Now transition continuously to d_heavy at constant aggregate load over 120s (24 steps of 5s).
    decisions = []
    acc = 0.0
    for _ in range(24):
        step_s = 5.0
        acc += rate_d_heavy * step_s
        n_arr = int(acc)
        acc -= n_arr
        for k in range(n_arr):
            at = clock.now + (k + 0.5) * (step_s / max(1, n_arr))
            controller3.saw_arrival(
                d_heavy_shape[0], wanted_len=d_heavy_shape[1], at=at, priority="P0"
            )
        clock.advance(step_s)
        controller3.sample()
        controller3.step(scheduled=True)
        assert policy3.last_decision is not None
        decisions.append(policy3.last_decision)

    assert all(d.desired_swing == 3 for d in decisions)
    assert all(d.action == "hold" for d in decisions)
    # Verify role controller switched from 2P/1D toward decode during the decode-heavy phase.
    assert len(scheduler3.monitor.pool(Role.DECODE)) == 2


def test_p2_arrivals_decode_tokens_and_refusals_never_increase_target(build, controller_for, clock):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=8,
            target_utilization=0.75,
            kv_headroom_ratio=0.80,
            refusal_count_trigger=1,
            scale_up_confirmations=1,
        ),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)
    controller.demand.started_at = clock.now - 60.0

    # Flood P2 arrivals, P2 decode tokens (95% of 100k KV cap), and P2 overload refusals.
    _record_arrivals(
        controller,
        clock,
        count=200,
        input_len=4000,
        wanted_len=2000,
        span_s=60.0,
        priority="P2",
    )
    p2_req = Request("p2-dec", 95_000, Phase.DECODE, priority="P2")
    scheduler.monitor.dispatched("d1", p2_req)
    scheduler.monitor.output_token("d1", "p2-dec")
    controller.sample()
    for cause in ("queue", "slot_wait", "kv_capacity", "tpot"):
        assert not policy.note_refusal(cause, priority="P2", at=clock.now)

    decision = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert decision.p01_prefill_work == 0.0
    assert decision.p01_decode_work == 0.0
    assert decision.p01_aggregate_work == 0.0
    assert decision.decode_kv_utilization == 0.0
    assert decision.refusal_count == 0
    assert decision.desired_swing == 2
    assert decision.action == "hold"

    # Now add a single P1 overload refusal -> triggers +1 scale-up immediately (confirmations=1).
    assert policy.note_refusal("slot_wait", priority="P1", at=clock.now)
    clock.advance(5.0)
    p1_decision = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert p1_decision.refusal_count == 1
    assert p1_decision.action == "scale_up"
    assert p1_decision.reason == "refusal_pressure"
    assert p1_decision.desired_swing == 3


def test_scale_up_confirmations_cooldown_kv_headroom_and_max_cap(build, controller_for, clock):
    scheduler = build("PPDD", slo=SLO(ttft_s=1.0, tpot_s=0.05), pinned=frozenset({"p0"}))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=6,
            target_utilization=0.75,
            kv_headroom_ratio=0.80,
            scale_up_cooldown_s=30.0,
            scale_down_cooldown_s=120.0,
            scale_up_confirmations=2,
            scale_down_confirmations=2,
        ),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)
    controller.demand.started_at = clock.now - 60.0

    # High P0 prefill demand requiring >3 swing engines (1 pinned + 3 active swing = 4 total).
    _record_arrivals(
        controller,
        clock,
        count=300,
        input_len=1000,
        wanted_len=100,
        span_s=60.0,
        priority="P0",
    )
    d1 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert d1.action == "hold"
    assert d1.reason == "confirming_scale_up"
    assert d1.desired_swing == 3
    assert d1.pinned_total == 1

    clock.advance(5.0)
    d2 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert d2.action == "scale_up"
    assert d2.reason == "utilization"
    assert d2.desired_total == 6  # Capped at max_engines=6 (5 swing + 1 pinned)
    assert d2.desired_swing == 5

    # Inside scale-up cooldown, extra demand holds.
    clock.advance(10.0)
    d3 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert d3.action == "hold"
    assert d3.desired_swing == 5

    # Separate policy testing KV headroom scale-up on non-P2 resident tokens.
    scheduler_kv = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    kv_policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=6,
            kv_headroom_ratio=0.50,
            scale_up_confirmations=1,
        ),
        clock=clock,
    )
    kv_controller = controller_for(scheduler_kv, window_s=60.0, step_s=5.0, autoscaling=kv_policy)
    kv_controller.demand.started_at = clock.now - 60.0
    p0_dec = Request("p0-big", 70_000, Phase.DECODE, priority="P0")
    scheduler_kv.monitor.dispatched("d1", p0_dec)
    d_kv = kv_policy.evaluate(kv_controller, now=clock.now, evidence=_closed_evidence())
    assert d_kv.decode_kv_utilization == pytest.approx(0.70)
    assert d_kv.action == "scale_up"
    assert d_kv.reason == "kv_headroom"
    assert d_kv.desired_swing == 3


def test_scale_down_gates_on_evidence_hysteresis_cooldown_and_confirmations(
    build, controller_for, clock
):
    scheduler = build("PPDD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=8,
            target_utilization=0.75,
            hysteresis_margin=0.10,
            scale_up_cooldown_s=30.0,
            scale_down_cooldown_s=60.0,
            scale_up_confirmations=1,
            scale_down_confirmations=3,
        ),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)
    controller.demand.started_at = clock.now - 60.0

    # First test hysteresis deadband: active=4, threshold for scaling to 3 is
    # 3 * 0.75 * 0.90 = 2.025. Aggregate load ~2.15 lies in (2.025, 2.25) -> hold.
    prof = scheduler.profiles.get("p0")
    assert prof is not None
    unit_work = prof.prefill_time(1000) + 1.0 / prof.decode_rps(0.05, 1000, 100)
    count_band = round((2.15 / unit_work) * 60.0)
    _record_arrivals(
        controller, clock, count=count_band, input_len=1000, wanted_len=100, span_s=60.0
    )
    d_band = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert d_band.action == "hold"
    assert d_band.reason == "within_band"
    assert d_band.desired_swing == 4

    # Advance past window so load drops to 0. Unclosed risk evidence must block scale-down.
    clock.advance(70.0)
    risk_open = ConsolidationEvidence(
        span_s=5.0,
        arrivals=2,
        required_span_s=30.0,
        required_arrivals=10,
        max_span_s=60.0,
        closed=False,
        risk_kind="p_to_d_recovery",
        risk_age_s=5.0,
        short_decode_engines=0.0,
        long_decode_engines=0.0,
        blocked_gate="risk",
        reason="re-collecting one evidence window",
    )
    d_open = policy.evaluate(controller, now=clock.now, evidence=risk_open)
    assert d_open.action == "hold"
    assert d_open.reason == "evidence_open"
    assert d_open.desired_swing == 4

    # With closed evidence, require 3 confirmations before scaling down to min_engines=2.
    d_c1 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert (d_c1.action, d_c1.reason, d_c1.desired_swing) == ("hold", "confirming_scale_down", 4)
    clock.advance(5.0)
    d_c2 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert (d_c2.action, d_c2.reason, d_c2.desired_swing) == ("hold", "confirming_scale_down", 4)
    clock.advance(5.0)
    d_c3 = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert (d_c3.action, d_c3.reason, d_c3.desired_swing) == ("scale_down", "underutilized", 2)

    # Verify scale-down cooldown after a scale-up blocks immediate scale-down.
    scheduler2 = build("PPPDD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy2 = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=8,
            scale_down_cooldown_s=60.0,
            scale_up_confirmations=1,
            scale_down_confirmations=1,
        ),
        clock=clock,
    )
    controller2 = controller_for(scheduler2, window_s=60.0, step_s=5.0, autoscaling=policy2)
    controller2.demand.started_at = clock.now - 60.0
    policy2.note_refusal("queue", priority="P0", at=clock.now)
    up = policy2.evaluate(controller2, now=clock.now, evidence=_closed_evidence())
    assert up.action == "scale_up"
    clock.advance(35.0)
    dn_wait = policy2.evaluate(controller2, now=clock.now, evidence=_closed_evidence())
    assert dn_wait.action == "hold"
    assert dn_wait.reason == "scale_down_cooldown"
    assert dn_wait.cooldown_remaining_s == pytest.approx(25.0)


def test_mixed_size_fleet_weights_demand_by_capacity(build, controller_for, clock):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    # Replace d1 with a 2x slower engine so mixed-size weighting differs from unit profiles.
    fast_p = scheduler.profiles.get("p0")
    assert fast_p is not None
    slow_d = fast_p.__class__(
        iid="d1",
        ttft_a=0.0,
        ttft_b=0.002,
        ttft_c=0.02,
        tpot_slope=2e-6,
        tpot_intercept=0.01,
        kv_capacity_tokens=50_000,
        decode_min_requests=1,
        decode_max_requests=64,
        decode_min_kv_tokens=1,
        decode_max_kv_tokens=50_000,
        decode_fit_mape=0.01,
        decode_cv_mape=0.01,
    )
    scheduler.profiles.put(slow_d)
    policy = AutoscalingPolicy(
        AutoscalingConfig(advisory=True, min_engines=2, max_engines=8, scale_up_confirmations=1),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)
    controller.demand.started_at = clock.now - 60.0
    _record_arrivals(controller, clock, count=120, input_len=1000, wanted_len=200, span_s=60.0)

    mixed_decision = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert mixed_decision.p01_prefill_work > 0.0
    assert mixed_decision.p01_decode_work > 0.0
    assert mixed_decision.p01_aggregate_work == pytest.approx(
        mixed_decision.p01_prefill_work + mixed_decision.p01_decode_work
    )


def test_unset_fleet_has_zero_p01_shadow_tracking_and_disabled_state(
    build, controller_for, tmp_path
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    controller = controller_for(scheduler)
    assert not controller.demand.track_p01
    assert controller.demand.p01_arrivals is None
    assert controller.demand.p01_residency is None
    assert controller.evaluate_autoscaling() is None

    disabled = disabled_autoscaling_snapshot(scheduler)
    assert disabled["enabled"] is False
    assert disabled["active_total"] == 2
    assert disabled["desired_total"] == 2

    cfg = FleetConfig(
        model="m",
        engines=[
            EngineSpec("p0", "http://p0:8000", Role.PREFILL),
            EngineSpec("d0", "http://d0:8000", Role.DECODE),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        profiles_path=tmp_path / "profiles.json",
    )
    router = NarwhalRouter(cfg, RunJournal(tmp_path / "journal.jsonl"))
    assert router.autoscaling is None
    state = router.state()
    parsed = StateOut.model_validate(state)
    assert parsed.autoscaling.enabled is False
    names = {family.name for family in render(state)}
    assert "narwhal_autoscaling_enabled" in names


def test_router_records_non_p2_refusals_and_exposes_state_and_metrics(tmp_path):
    now = [100.0]
    cfg = FleetConfig(
        model="m",
        engines=[
            EngineSpec("p0", "http://p0:8000", Role.PREFILL),
            EngineSpec("d0", "http://d0:8000", Role.DECODE),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        profiles_path=tmp_path / "profiles.json",
        autoscaling=AutoscalingConfig(advisory=True, min_engines=2, max_engines=6),
    )
    router = NarwhalRouter(cfg, RunJournal(tmp_path / "journal.jsonl"), clock=lambda: now[0])
    assert router.autoscaling is not None
    assert router.controller.demand.track_p01

    lc_p2 = RequestLifecycle(router, Request("r-p2", 100, priority="P2"), arrived=now[0])
    refuse_request(lc_p2, PlacementRefused(3.0, cause="queue"))
    assert router.autoscaling.refusals.count(now[0]) == 0

    lc_p1 = RequestLifecycle(router, Request("r-p1", 100, priority="P1"), arrived=now[0])
    refuse_request(lc_p1, PlacementRefused(3.0, cause="slot_wait"))
    assert router.autoscaling.refusals.count(now[0]) == 1

    decision = router.controller.evaluate_autoscaling(now=now[0])
    assert decision is not None
    state = router.state()
    parsed = StateOut.model_validate(state)
    assert parsed.autoscaling.enabled is True
    assert parsed.autoscaling.refusal_count == 1
    assert parsed.autoscaling.last_decision is not None

    families = {family.name: family for family in render(state)}
    for name in (
        "narwhal_autoscaling_enabled",
        "narwhal_autoscaling_advisory",
        "narwhal_autoscaling_target_swing_engines",
        "narwhal_autoscaling_active_swing_engines",
        "narwhal_autoscaling_target_total_engines",
        "narwhal_autoscaling_demand_engines",
        "narwhal_autoscaling_decisions",
    ):
        assert name in families


def test_scale_down_closes_idle_evidence_and_ignores_p2_decode_ramp(build, controller_for, clock):
    scheduler = build("PPDD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=8,
            scale_down_cooldown_s=120.0,
            scale_up_confirmations=1,
            scale_down_confirmations=1,
        ),
        clock=clock,
    )
    controller = controller_for(
        scheduler,
        window_s=120.0,
        step_s=5.0,
        evidence_span_s=60.0,
        evidence_max_span_s=120.0,
        evidence_min_arrivals=10,
        autoscaling=policy,
    )

    # Burst then drop to zero arrivals past the 120s window so arrivals age out completely.
    _record_arrivals(controller, clock, count=20, input_len=1000, wanted_len=100, span_s=10.0)
    clock.advance(130.0)

    # Ramp P2 decode load while P0/P1 stays completely idle.
    _record_arrivals(
        controller, clock, count=40, input_len=512, wanted_len=1000, span_s=15.0, priority="P2"
    )
    decision = controller.evaluate_autoscaling(now=clock.now)
    assert decision is not None
    assert decision.action == "scale_down"
    assert decision.reason == "underutilized"
    assert decision.desired_swing == 2


def test_refusal_pressure_caps_at_active_swing_plus_one_without_ratchet(
    build, controller_for, clock
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.05))
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            advisory=True,
            min_engines=2,
            max_engines=0,
            scale_up_cooldown_s=30.0,
            scale_up_confirmations=1,
            refusal_window_s=30.0,
            refusal_count_trigger=1,
        ),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)

    policy.note_refusal("slot_wait", priority="P0", at=clock.now)
    first = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert (first.action, first.reason, first.desired_swing) == ("scale_up", "refusal_pressure", 3)

    # Continued refusals on unchanged active_swing=2 must hold at 3 instead of ratcheting to 4+.
    clock.advance(35.0)
    policy.note_refusal("slot_wait", priority="P0", at=clock.now)
    second = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())
    assert (second.action, second.reason, second.desired_swing) == ("hold", "refusal_hold", 3)


def test_autoscaling_prices_single_role_ep_profiles_with_swing_engines(
    clock, store, make_profile, controller_for
):
    from narwhal.scheduling.monitor import InstanceMonitor
    from narwhal.scheduling.scheduler.placement import GlobalScheduler
    from narwhal.types import Instance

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
    swing = {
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
        "prefill_min_tokens": 128,
        "prefill_max_tokens": 8192,
    }

    monitor = InstanceMonitor(clock, store)
    for idx, (iid, role, fields) in enumerate(
        [
            ("p_ep", Role.PREFILL, prefill_only),
            ("d_ep", Role.DECODE, decode_only),
            ("s1", Role.PREFILL, swing),
            ("s2", Role.DECODE, swing),
        ]
    ):
        monitor.add(Instance(iid, f"http://{iid}:{8000 + idx}", role))
        store.put(make_profile(iid, **fields))
    scheduler = GlobalScheduler(
        monitor,
        store,
        SLO(ttft_s=1.0, tpot_s=0.05),
        clock=clock,
        pinned=frozenset({"p_ep", "d_ep"}),
    )
    policy = AutoscalingPolicy(
        AutoscalingConfig(
            enabled=True,
            advisory=True,
            min_engines=2,
            max_engines=8,
            target_utilization=0.75,
            scale_up_confirmations=1,
            scale_down_confirmations=1,
        ),
        clock=clock,
    )
    controller = controller_for(scheduler, window_s=60.0, step_s=5.0, autoscaling=policy)
    controller.demand.started_at = clock.now - 60.0

    # 240 arrivals of 1000 tokens over 60s = 4.0 req/s.
    # Prefill capacity: p_ep handles 2.0 req/s, each swing handles 1.0 req/s.
    # At target_utilization=0.75: p_ep absorbs 1.5 req/s, remaining 2.5 req/s needs 2.5 / 0.75
    # = 3.33 swing engines for prefill alone -> scale_up to >= 4 swing engines!
    _record_arrivals(controller, clock, count=240, input_len=1000, wanted_len=200, span_s=60.0)
    decision = policy.evaluate(controller, now=clock.now, evidence=_closed_evidence())

    assert decision.p01_prefill_work == pytest.approx(3.0)
    assert decision.p01_decode_work > 0.0
    assert decision.action == "scale_up"
    assert decision.reason == "utilization"
    assert decision.desired_swing >= 4
    assert decision.desired_total == decision.desired_swing + 2
