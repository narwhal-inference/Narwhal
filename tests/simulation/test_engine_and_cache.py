"""Tests for the virtual clock, block-LRU prefix cache, and virtual engine pool."""

from __future__ import annotations

from dataclasses import replace

import pytest

from narwhal import backends
from narwhal.scheduling.control import SLO, Thresholds
from narwhal.simulation.cache import SimulatedPrefixCache
from narwhal.simulation.clock import EventLoop, VirtualClock
from narwhal.simulation.engine import SimulationConfig, VirtualEnginePool
from narwhal.simulation.traces import TraceArrival
from narwhal.types import Request, Role, RoleModel


def _backend_with(*, concurrent: bool, role_model: RoleModel) -> tuple[str, str]:
    """Installed backend and connector matching a leg order and role switch model."""
    for name in backends.names():
        loaded = backends.load(name)
        for connector_name, connector in loaded.connectors.items():
            switcher = loaded.role_switcher(connector_name)
            if connector.concurrent is concurrent and switcher.model is role_model:
                return name, connector_name
    raise AssertionError(f"no installed backend for concurrent={concurrent}, model={role_model}")


def test_virtual_clock_and_event_loop_preserve_insertion_order_and_cancellation():
    clock = VirtualClock(10.0)
    loop = EventLoop(clock)
    seen: list[str] = []

    loop.at(12.0, lambda: seen.append("c"))
    cancelled = loop.at(11.0, lambda: seen.append("cancelled"))
    loop.at(11.0, lambda: seen.append("a"))
    loop.at(11.0, lambda: seen.append("b"))
    cancelled.cancel()

    executed = loop.run_until(11.5)

    assert executed == 2
    assert seen == ["a", "b"]
    assert clock() == pytest.approx(11.5)
    assert loop.run() == 1
    assert seen == ["a", "b", "c"]
    assert clock.now == pytest.approx(12.0)


def test_virtual_clock_rejects_backward_time_travel():
    clock = VirtualClock(5.0)
    loop = EventLoop(clock)

    with pytest.raises(ValueError, match="monotonic"):
        clock.advance(-0.1)
    with pytest.raises(ValueError, match="monotonic"):
        clock.advance_to(4.9)
    with pytest.raises(ValueError, match="past"):
        loop.at(4.9, lambda: None)


def test_prefix_cache_matches_contiguous_blocks_and_evicts_lru_on_decode_growth():
    cache = SimulatedPrefixCache(block_size=64, kv_capacity_tokens=320, engines=("e0", "e1"))

    matched_cold = cache.acquire("e0", "r1", (10, 20, 30), active_tokens=200)
    assert matched_cold == 0
    cache.release("e0", "r1")
    assert cache.unpinned_blocks("e0") == (10, 20, 30)

    probe = Request("probe", input_len=256)
    cache.update_request(probe, (10, 20, 99, 100))
    assert probe.cached_tokens == {"e0": 128}

    cache.acquire("e0", "r2", (10, 40), active_tokens=150)
    cache.release("e0", "r2")
    assert cache.unpinned_blocks("e0") == (20, 30, 10, 40)

    assert cache.acquire("e0", "dec", (), active_tokens=64) == 0
    assert cache.unpinned_blocks("e0") == (20, 30, 10, 40)
    evicted = cache.set_generated_tokens("e0", 128)
    assert evicted == 2
    assert cache.free_capacity_tokens("e0") == 320 - 192
    assert cache.unpinned_blocks("e0") == (10, 40)
    assert cache.evictions("e0") == 2

    after = Request("after", input_len=256)
    cache.update_request(after, (10, 20, 30))
    assert after.cached_tokens == {"e0": 64}


def test_prefix_cache_never_evicts_pinned_blocks_under_kv_pressure():
    cache = SimulatedPrefixCache(block_size=64, kv_capacity_tokens=256, engines=("e0",))
    cache.acquire("e0", "warm", (1, 2), active_tokens=128)
    cache.release("e0", "warm")

    cache.acquire("e0", "pinned", (3, 4), active_tokens=160)
    cache.set_generated_tokens("e0", 96)

    assert cache.unpinned_blocks("e0") == ()
    assert set(cache.pinned_blocks("e0")) == {3, 4}
    probe = Request("probe", input_len=200)
    cache.update_request(probe, (3, 4))
    assert probe.cached_tokens == {"e0": 128}


@pytest.mark.parametrize(
    "slowdown",
    [0.0, 0.55, 1.25],
    ids=["no-slowdown", "sub-unit", "super-unit"],
)
def test_piecewise_cohort_stepping_matches_token_by_token_within_1e9s(make_sim_profile, slowdown):
    profile = make_sim_profile(
        decode_prefill_slowdown=slowdown if slowdown > 0 else None,
        decode_prefill_max_share=0.7 if slowdown > 0 else None,
        decode_max_requests=16,
        kv_capacity_tokens=120_000,
        decode_max_kv_tokens=120_000,
    )
    slo = SLO(ttft_s=5.0, tpot_s=0.10)
    arrivals = [
        TraceArrival(at_s=0.000, input_tokens=512, output_tokens=120, request_id="r0"),
        TraceArrival(at_s=0.037, input_tokens=1024, output_tokens=45, request_id="r1"),
        TraceArrival(at_s=0.083, input_tokens=768, output_tokens=90, request_id="r2"),
        TraceArrival(at_s=0.151, input_tokens=2048, output_tokens=30, request_id="r3"),
        TraceArrival(at_s=0.219, input_tokens=640, output_tokens=75, request_id="r4"),
        TraceArrival(at_s=0.410, input_tokens=1536, output_tokens=60, request_id="r5"),
    ]
    mode = "aggregated" if slowdown > 0 else "fixed"
    fixed_prefill = None if mode == "aggregated" else 1
    num_engines = 1 if mode == "aggregated" else 2

    cohort_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=num_engines,
            mode=mode,
            fixed_prefill=fixed_prefill,
            admission="none",
            max_num_seqs=16,
            block_size=64,
            handoff_base_s=0.005,
            decode_stepping="cohort",
        )
    )
    token_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=num_engines,
            mode=mode,
            fixed_prefill=fixed_prefill,
            admission="none",
            max_num_seqs=16,
            block_size=64,
            handoff_base_s=0.005,
            decode_stepping="token",
        )
    )

    cohort_res = cohort_pool.run(arrivals)
    token_res = token_pool.run(arrivals)

    assert cohort_res.completed == len(arrivals)
    assert token_res.completed == len(arrivals)
    assert cohort_pool.loop.executed_events < token_pool.loop.executed_events
    for c_out, t_out in zip(cohort_res.outcomes, token_res.outcomes, strict=True):
        assert c_out.request_id == t_out.request_id
        assert c_out.ttft_s == pytest.approx(t_out.ttft_s, abs=1e-9, rel=0.0)
        assert c_out.tpot_s == pytest.approx(t_out.tpot_s, abs=1e-9, rel=0.0)
        assert c_out.finished_at_s == pytest.approx(t_out.finished_at_s, abs=1e-9, rel=0.0)


def test_lent_prefill_slowdown_matches_token_by_token_within_1e9s(make_sim_profile):
    profile = make_sim_profile(
        decode_prefill_slowdown=0.65,
        decode_prefill_max_share=0.8,
        ttft_b=0.0002,
        ttft_c=0.05,
    )
    slo = SLO(ttft_s=4.0, tpot_s=0.08)
    arrivals = [
        TraceArrival(at_s=0.00, input_tokens=256, output_tokens=180, request_id="d-resident"),
        TraceArrival(at_s=0.10, input_tokens=4000, output_tokens=40, request_id="p-saturate-1"),
        TraceArrival(at_s=0.10, input_tokens=4000, output_tokens=40, request_id="p-saturate-2"),
        TraceArrival(at_s=0.11, input_tokens=512, output_tokens=30, request_id="borrowed-leg"),
    ]
    results = []
    for stepping in ("cohort", "token"):
        pool = VirtualEnginePool(
            SimulationConfig(
                profile=profile,
                slo=slo,
                num_engines=3,
                mode="fixed",
                fixed_prefill=1,
                admission="predictive",
                prefill_on_decode=True,
                max_num_seqs=16,
                block_size=64,
                handoff_base_s=0.004,
                decode_stepping=stepping,
            )
        )
        results.append(pool.run(arrivals))

    cohort_res, token_res = results
    assert any(r.prefill_iid == "e1" or r.prefill_iid == "e2" for r in cohort_res.outcomes)
    for c_out, t_out in zip(cohort_res.outcomes, token_res.outcomes, strict=True):
        assert c_out.finished_at_s == pytest.approx(t_out.finished_at_s, abs=1e-9, rel=0.0)
        assert c_out.ttft_s == pytest.approx(t_out.ttft_s, abs=1e-9, rel=0.0)
        assert c_out.tpot_s == pytest.approx(t_out.tpot_s, abs=1e-9, rel=0.0)


def test_sequential_vs_concurrent_connectors_track_slot_lead_and_seat_holds(
    make_sim_profile, default_slo
):
    seq_backend, seq_conn = _backend_with(concurrent=False, role_model=RoleModel.ROUTER)
    conc_backend, conc_conn = _backend_with(concurrent=True, role_model=RoleModel.ENGINE)
    profile = make_sim_profile(ttft_b=0.0001, ttft_c=0.10)
    arrivals = [
        TraceArrival(at_s=i * 0.05, input_tokens=1024, output_tokens=20, request_id=f"r{i}")
        for i in range(6)
    ]

    seq_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=default_slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            backend=seq_backend,
            connector=seq_conn,
            handoff_base_s=0.01,
        )
    )
    conc_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=default_slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            backend=conc_backend,
            connector=conc_conn,
            handoff_base_s=0.01,
        )
    )

    seq_res = seq_pool.run(arrivals)
    conc_res = conc_pool.run(arrivals)
    seq_pool.monitor.roll_interval()
    conc_pool.monitor.roll_interval()

    assert seq_res.completed == 6
    assert conc_res.completed == 6
    assert seq_pool.scheduler.slot_lead_s() == pytest.approx(0.0)
    assert conc_pool.scheduler.slot_lead_s() > 0.05


def test_router_assigned_vs_engine_held_role_switches_honor_idle_drain(make_sim_profile):
    router_backend, router_conn = _backend_with(concurrent=False, role_model=RoleModel.ROUTER)
    engine_backend, engine_conn = _backend_with(concurrent=True, role_model=RoleModel.ENGINE)
    profile = make_sim_profile(
        ttft_a=0.0,
        ttft_b=0.00025,
        ttft_c=0.02,
        tpot_slope=1e-8,
        tpot_request_slope=1e-4,
        tpot_intercept=0.02,
        decode_max_requests=32,
    )
    slo = SLO(ttft_s=1.0, tpot_s=0.045)
    arrivals = [
        *(
            TraceArrival(at_s=i * 0.25, input_tokens=128, output_tokens=160, request_id=f"d{i}")
            for i in range(20)
        ),
        *(
            TraceArrival(
                at_s=6.0 + i * 0.08, input_tokens=3000, output_tokens=16, request_id=f"p{i}"
            )
            for i in range(90)
        ),
    ]
    thresholds = Thresholds(cooldown_s=0.0, sustained_intervals=1)

    router_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=4,
            mode="adaptive",
            opening_prefill=1,
            backend=router_backend,
            connector=router_conn,
            thresholds=thresholds,
            reactive_step_s=1.0,
            reactive_confirmations=1,
            reactive_min_arrivals=3,
            reactive_evidence_span_s=4.0,
            reactive_evidence_min_arrivals=3,
        )
    )
    engine_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=4,
            mode="adaptive",
            opening_prefill=1,
            backend=engine_backend,
            connector=engine_conn,
            role_switch_delay_s=0.005,
            thresholds=thresholds,
            reactive_step_s=1.0,
            reactive_confirmations=1,
            reactive_min_arrivals=3,
            reactive_evidence_span_s=4.0,
            reactive_evidence_min_arrivals=3,
        )
    )

    router_res = router_pool.run(arrivals)
    engine_res = engine_pool.run(arrivals)

    assert router_res.role_switches
    assert any(flip.decode_inflight > 0 for flip in router_res.role_switches)
    assert engine_res.role_switches
    for flip in engine_res.role_switches:
        assert flip.prefill_inflight == 0
        assert flip.decode_inflight == 0


def test_decode_max_requests_admission_vs_max_num_seqs_execution_and_out_of_domain(
    make_sim_profile, default_slo
):
    profile = make_sim_profile(
        decode_max_requests=2,
        prefill_max_tokens=2048,
        decode_max_kv_tokens=8192,
        kv_capacity_tokens=16384,
    )
    arrivals = [
        TraceArrival(at_s=0.00, input_tokens=512, output_tokens=80, request_id="ok-0"),
        TraceArrival(at_s=0.01, input_tokens=512, output_tokens=80, request_id="ok-1"),
        TraceArrival(at_s=0.02, input_tokens=512, output_tokens=80, request_id="ok-2"),
        TraceArrival(at_s=0.03, input_tokens=512, output_tokens=80, request_id="ok-3"),
        TraceArrival(at_s=0.04, input_tokens=4096, output_tokens=32, request_id="bad-prefill"),
        TraceArrival(at_s=0.05, input_tokens=1024, output_tokens=8000, request_id="bad-kv"),
    ]

    unbounded = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=default_slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            admission="none",
            max_num_seqs=8,
        )
    )
    res_unbounded = unbounded.run(arrivals)

    assert res_unbounded.completed == 4
    assert res_unbounded.out_of_domain_requests == 2
    assert res_unbounded.out_of_domain_reasons == {
        "prefill_max_tokens": 1,
        "decode_max_kv_tokens": 1,
    }
    assert res_unbounded.above_measured_requests > 0

    tight_slo = SLO(ttft_s=0.25, tpot_s=0.04)
    predictive = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=tight_slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            admission="predictive",
            max_num_seqs=8,
        )
    )
    res_predictive = predictive.run(arrivals[:4])
    assert res_predictive.refused >= 1
    assert res_predictive.above_measured_requests == 0


def test_aggregated_mode_requires_measured_prefill_slowdown(make_sim_profile, default_slo):
    without_slowdown = make_sim_profile(slowdown=False)
    with pytest.raises(ValueError, match="decode_prefill_slowdown"):
        VirtualEnginePool(
            SimulationConfig(
                profile=without_slowdown,
                slo=default_slo,
                num_engines=2,
                mode="aggregated",
            )
        )


def test_cache_aware_placement_routes_warm_session_to_cached_prefill_engine(
    make_sim_profile, default_slo
):
    profile = make_sim_profile(
        ttft_b=0.0002,
        ttft_c=0.03,
        cached_ttft_a=0.0,
        cached_ttft_b=0.00002,
        cached_ttft_c=0.005,
        cached_ttft_d=0.0,
    )
    pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=default_slo,
            num_engines=3,
            mode="fixed",
            fixed_prefill=2,
            block_size=64,
        )
    )
    shared = tuple(range(1, 33))
    arrivals = [
        TraceArrival(
            at_s=0.0, input_tokens=2560, output_tokens=32, hash_ids=shared, request_id="t1"
        ),
        TraceArrival(
            at_s=1.0, input_tokens=2560, output_tokens=32, hash_ids=shared, request_id="t2"
        ),
    ]

    result = pool.run(arrivals)

    first, second = result.outcomes
    assert first.terminal == "completed"
    assert second.terminal == "completed"
    assert second.prefill_iid == first.prefill_iid
    assert second.cached_tokens == 2048
    assert second.prefill_ttft_s is not None
    assert first.prefill_ttft_s is not None
    assert second.prefill_ttft_s < first.prefill_ttft_s
    assert pool.scheduler.monitor.pool(Role.PREFILL)


def test_event_loop_introspection_step_after_args_and_bounds():
    with pytest.raises(ValueError, match="start_s"):
        VirtualClock(-1.0)
    with pytest.raises(ValueError, match="start_s"):
        VirtualClock(True)

    loop = EventLoop()
    assert len(loop) == 0
    assert not loop.has_pending()
    assert loop.next_time() is None
    assert loop.step() is False

    loop.clock.advance(2.0)
    assert loop.clock.now == pytest.approx(2.0)

    recorded: list[tuple[str, int]] = []
    h1 = loop.after(1.5, lambda tag, val: recorded.append((tag, val)), "first", 1)
    h2 = loop.at(4.0, lambda tag, val: recorded.append((tag, val)), "second", 2)
    assert len(loop) == 2
    assert loop.has_pending()
    assert loop.next_time() == pytest.approx(3.5)

    loop.cancel(None)
    loop.cancel(h1)
    loop.cancel(h1)
    assert len(loop) == 1
    assert loop.next_time() == pytest.approx(4.0)
    assert loop.step() is True
    assert recorded == [("second", 2)]
    assert not h2.cancelled

    loop.after(1.0, recorded.append, ("third", 3))
    loop.after(2.0, recorded.append, ("fourth", 4))
    with pytest.raises(RuntimeError, match="max_events=1"):
        loop.run(max_events=1)
    assert loop.run() == 1

    with pytest.raises(ValueError, match="finite"):
        loop.at(float("nan"), lambda: None)
    with pytest.raises(ValueError, match="nonnegative"):
        loop.after(-0.5, lambda: None)
    with pytest.raises(ValueError, match="until_s"):
        loop.run_until(0.0)
    with pytest.raises(ValueError, match="max_events"):
        loop.run(max_events=-1)


def test_prefix_cache_introspection_shared_pins_clear_and_validation():
    with pytest.raises(ValueError, match="block_size"):
        SimulatedPrefixCache(block_size=0)

    cache = SimulatedPrefixCache(block_size=64, kv_capacity_tokens={"e0": 256, "e1": 256})
    with pytest.raises(ValueError, match="nonempty"):
        cache.add_engine("", 256)
    with pytest.raises(ValueError, match="positive integer"):
        cache.add_engine("e2", 0)
    with pytest.raises(KeyError, match="unknown engine"):
        cache.kv_capacity_tokens("missing")

    assert cache.kv_capacity_tokens("e0") == 256
    assert cache.matched_prefix_tokens("e0", (), 128) == 0
    assert cache.matched_prefix_tokens("unknown", (1, 2), 128) == 0

    cache.acquire("e0", "r1", (10, 11), active_tokens=160)
    cache.acquire("e0", "r1", (10, 11), active_tokens=160)
    cache.acquire("e0", "r2", (10, 12), active_tokens=140)
    assert cache.active_tokens("e0") > 0
    assert set(cache.cached_blocks("e0")) == {10, 11, 12}
    assert cache.cached_tokens("e0") == 192
    assert cache.matched_prefix_tokens("e0", (10, 11), input_tokens=1) == 0

    cache.update_request_tokens("e0", "r2", 192)
    assert cache.release("e0", "unknown-rid") == 0
    cache.release("e0", "r1")
    assert 10 in cache.pinned_blocks("e0")
    cache.release("e0", "r2")
    assert cache.pinned_blocks("e0") == ()

    short_req = Request("short", input_len=1)
    assert cache.update_request(short_req, (10,)) == {}

    cache.acquire("e1", "r3", (99,), active_tokens=80)
    cache.release("e1", "r3")
    cache.clear("e0")
    assert cache.unpinned_blocks("e0") == ()
    assert cache.unpinned_blocks("e1") == (99,)
    cache.clear()
    assert cache.unpinned_blocks("e1") == ()
    assert cache.evictions() >= 0

    with pytest.raises(ValueError, match="nonnegative"):
        cache.acquire("e0", "bad", (1,), -1)
    with pytest.raises(ValueError, match="nonnegative"):
        cache.update_request_tokens("e0", "bad", -1)
    with pytest.raises(KeyError, match="not active"):
        cache.update_request_tokens("e0", "missing", 64)
    with pytest.raises(ValueError, match="nonnegative"):
        cache.set_generated_tokens("e0", -1)


def test_sim_admission_queue_fifo_grant_recheck_full_timeout_and_wake_all():
    from narwhal.serving.admission import QueueExpired, QueueFull
    from narwhal.simulation.engine import SimAdmissionQueue

    clock = VirtualClock(1.0)
    loop = EventLoop(clock)
    queue = SimAdmissionQueue[str](capacity=2, wait_s=5.0, loop=loop)

    events: list[tuple[str, object]] = []
    available: list[str] = []
    rechecks = 0

    def reserve() -> str | None:
        return available.pop(0) if available else None

    def check() -> float | None:
        nonlocal rechecks
        rechecks += 1
        return clock.now + 0.5 if rechecks == 1 else None

    queue.submit(
        reserve,
        deadline=0.5,
        on_granted=lambda v: events.append(("expired-grant", v)),
        on_error=lambda e: events.append(("pre-expired", isinstance(e, QueueExpired))),
    )
    assert events == [("pre-expired", True)]

    queue.submit(
        reserve,
        deadline=10.0,
        wait_s=0.0,
        on_granted=lambda v: events.append(("zero-wait", v)),
        on_error=lambda e: events.append(("zero-expired", isinstance(e, QueueExpired))),
    )
    assert events[-1] == ("zero-expired", True)

    queue.submit(
        reserve,
        deadline=10.0,
        check=check,
        on_granted=lambda v: events.append(("g1", v)),
        on_error=lambda e: events.append(("e1", type(e).__name__)),
    )
    queue.submit(
        reserve,
        deadline=10.0,
        wait_s=1.0,
        on_granted=lambda v: events.append(("g2", v)),
        on_error=lambda e: events.append(("e2", type(e).__name__)),
    )
    queue.submit(
        reserve,
        deadline=10.0,
        on_granted=lambda v: events.append(("g3", v)),
        on_error=lambda e: events.append(("e3", isinstance(e, QueueFull))),
    )
    assert len(queue) == 2
    assert events[-1] == ("e3", True)

    loop.run_until(1.6)
    queue.wake_all()
    loop.run_until(2.1)
    assert ("e2", "QueueExpired") in events

    available.append("seat-a")
    queue.notify()
    assert ("g1", "seat-a") in events
    assert len(queue) == 0


def test_simulation_config_from_card_instances_router_overhead_and_validation(
    make_sim_profile, default_slo
):
    from dataclasses import replace as dc_replace
    from types import SimpleNamespace

    prof = make_sim_profile()
    card = SimpleNamespace(
        profile=prof,
        environment=SimpleNamespace(
            backend=backends.DEFAULT_BACKEND,
            connector="",
            max_num_seqs=64,
            block_size=128,
            kv_bytes_per_token=2048,
        ),
        handoff=SimpleNamespace(
            median_s=0.002,
            per_token_s=1e-6,
            bandwidth_gbps=160.0,
        ),
    )
    cfg = SimulationConfig.from_card(
        card,
        slo=default_slo,
        instances=("node-0", "node-1"),
        router_overhead_s=0.05,
        mode="fixed",
        fixed_prefill=1,
    )
    assert cfg.num_engines == 2
    assert cfg.instances == ("node-0", "node-1")
    assert cfg.effective_slo.router_overhead_s == pytest.approx(0.05)
    assert cfg.handoff_seconds(1000) > 0.002

    per_engine = {
        "node-0": dc_replace(prof, iid="node-0", kv_capacity_tokens=None),
        "node-1": prof,
    }
    pool = VirtualEnginePool(dc_replace(cfg, profile=per_engine))
    pool.submit(TraceArrival(at_s=0.0, input_tokens=256, output_tokens=1, request_id="one-tok"))
    res = pool.run()
    assert res.completed == 1
    assert res.outcomes[0].prefill_iid == "node-0"
    assert res.outcomes[0].tpot_s is None

    with pytest.raises(ValueError, match="missing profile"):
        VirtualEnginePool(dc_replace(cfg, profile={"node-0": prof}))
    with pytest.raises(ValueError, match="kv_capacity_tokens"):
        VirtualEnginePool._resolve_kv_capacity(
            SimpleNamespace(iid="bare", kv_capacity_tokens=None, decode_max_kv_tokens=None)  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="instances"):
        SimulationConfig(profile=prof, slo=default_slo, instances=("dup", "dup"))
    with pytest.raises(ValueError, match="num_engines"):
        SimulationConfig(profile=prof, slo=default_slo, num_engines=0)
    with pytest.raises(ValueError, match="router_overhead_s"):
        SimulationConfig(profile=prof, slo=default_slo, router_overhead_s=-0.1)
    with pytest.raises(ValueError, match="simulation mode"):
        SimulationConfig(profile=prof, slo=default_slo, mode="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="admission mode"):
        SimulationConfig(profile=prof, slo=default_slo, admission="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="decode_stepping"):
        SimulationConfig(profile=prof, slo=default_slo, decode_stepping="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least 2 engines"):
        SimulationConfig(
            profile=prof, slo=default_slo, num_engines=1, mode="fixed", fixed_prefill=1
        )
    with pytest.raises(ValueError, match="fixed_prefill"):
        SimulationConfig(profile=prof, slo=default_slo, num_engines=4, mode="fixed")
    with pytest.raises(ValueError, match="max_num_seqs"):
        SimulationConfig(profile=prof, slo=default_slo, max_num_seqs=0)
    with pytest.raises(ValueError, match="block_size"):
        SimulationConfig(profile=prof, slo=default_slo, block_size=0)
    with pytest.raises(ValueError, match="queue_capacity"):
        SimulationConfig(profile=prof, slo=default_slo, queue_capacity=-1)
    with pytest.raises(ValueError, match="queue_timeout_s"):
        SimulationConfig(profile=prof, slo=default_slo, queue_capacity=4, queue_timeout_s=0.0)


def test_queued_placement_seat_promotion_and_expiration_across_modes(make_sim_profile):
    conc_backend, conc_conn = _backend_with(concurrent=True, role_model=RoleModel.ENGINE)
    profile = make_sim_profile(
        ttft_b=0.0002,
        ttft_c=0.04,
        ttft_queue_c=0.01,
        decode_prefill_slowdown=0.6,
        decode_prefill_max_share=0.25,
        decode_max_requests=4,
    )
    slo = SLO(ttft_s=3.5, tpot_s=0.09)

    queued_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            admission="predictive",
            prefill_on_decode=True,
            max_num_seqs=1,
            max_concurrent=2,
            queue_capacity=2,
            queue_timeout_s=0.20,
            request_timeout_s=0.45,
            handoff_base_s=0.02,
        )
    )
    burst = [
        TraceArrival(at_s=0.00, input_tokens=1024, output_tokens=20, request_id=f"q{i}")
        for i in range(6)
    ]
    q_res = queued_pool.run(burst)
    assert q_res.offered == 6
    assert q_res.completed >= 1
    assert q_res.refused + q_res.expired >= 1

    agg_pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=1,
            mode="aggregated",
            admission="none",
            max_num_seqs=1,
            request_timeout_s=5.0,
        )
    )
    agg_res = agg_pool.run(
        [
            TraceArrival(at_s=0.00, input_tokens=1024, output_tokens=12, request_id="a0"),
            TraceArrival(at_s=0.01, input_tokens=2048, output_tokens=8, request_id="a1"),
        ]
    )
    assert agg_res.completed == 2

    conc_tight = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=2,
            mode="fixed",
            fixed_prefill=1,
            admission="none",
            backend=conc_backend,
            connector=conc_conn,
            max_num_seqs=1,
            first_token_timeout_s=0.0,
            handoff_base_s=0.01,
        )
    )
    c_res = conc_tight.run(
        [
            TraceArrival(at_s=0.00, input_tokens=512, output_tokens=10, request_id="c0"),
            TraceArrival(at_s=0.01, input_tokens=512, output_tokens=10, request_id="c1"),
        ]
    )
    assert c_res.completed == 2


def test_adaptive_cached_multiturn_and_lite_monitor_queries(make_sim_profile):
    profile = make_sim_profile(
        ttft_a=0.0,
        ttft_b=0.00025,
        ttft_c=0.02,
        ttft_queue_b=0.00001,
        ttft_queue_c=0.005,
        cached_ttft_a=0.0,
        cached_ttft_b=0.00003,
        cached_ttft_c=0.005,
        cached_ttft_d=0.0,
        tpot_slope=1e-7,
        tpot_request_slope=1e-4,
        tpot_intercept=0.018,
        decode_max_requests=24,
    )
    slo = SLO(ttft_s=1.2, tpot_s=0.045, router_overhead_s=0.02)
    thresholds = Thresholds(cooldown_s=0.0, sustained_intervals=1)
    pool = VirtualEnginePool(
        SimulationConfig(
            profile=profile,
            slo=slo,
            num_engines=4,
            mode="adaptive",
            opening_prefill=1,
            handoff_base_s=0.015,
            max_num_seqs=8,
            block_size=64,
            thresholds=thresholds,
            reactive_step_s=1.0,
            reactive_confirmations=1,
            reactive_min_arrivals=3,
            reactive_evidence_span_s=3.0,
            reactive_evidence_min_arrivals=3,
        )
    )
    shared = tuple(range(1, 25))
    arrivals = [
        *(
            TraceArrival(
                at_s=i * 0.12,
                input_tokens=2048,
                output_tokens=40,
                hash_ids=shared if i % 2 == 0 else (),
                request_id=f"m{i}",
            )
            for i in range(36)
        ),
        *(
            TraceArrival(
                at_s=5.0 + i * 0.06,
                input_tokens=3200,
                output_tokens=24,
                hash_ids=shared,
                request_id=f"w{i}",
            )
            for i in range(45)
        ),
    ]
    for idx, arr in enumerate(arrivals):
        pool.submit(arr, index=idx)
    pool.loop.run_until(1.25)

    for iid in list(pool.monitor.instances):
        assert pool.monitor.awaiting_first_token(iid) >= 0
        assert pool.monitor.pending_handoffs(iid) >= 0
        assert pool.monitor.pending_handoff_tokens(iid) >= 0
        assert pool.monitor.first_token_slack(iid) >= 0.0
        assert not pool.monitor.decode_stalled(iid)
        assert pool.monitor.stalled_gap(iid) >= 0.0
        assert isinstance(pool.monitor.decode_profile_eligible(iid), bool)
        assert isinstance(pool.monitor.seat_legs(iid), tuple)
        for rid in pool.monitor.instances[iid].decode:
            assert pool.monitor.remaining_handoff_s(iid, rid, 0.015) >= 0.0
            assert pool.monitor.remaining_handoff_s(iid, rid, 0.0) == 0.0

    pool.loop.run()
    res = pool.result()
    assert res.offered == len(arrivals)
    assert res.completed > 0
    assert res.cache_hits > 0
    assert res.split_timeline

    fast_pool = VirtualEnginePool(pool.config)
    fast_pool.submit(
        TraceArrival(at_s=10.0, input_tokens=512, output_tokens=8, request_id="sparse"),
        index=6000,
    )
    fast_res = fast_pool.run(arrivals)
    assert fast_res.completed == res.completed + 1
    assert fast_res.outcomes[-1].index == 6000
    assert fast_res.cache_hits == res.cache_hits
    fast_pool.controller.demand.arrivals.clear()
    assert fast_pool.controller.demand.arrivals.count() == 0
    fast_pool.monitor.remove("e3")
    assert "e3" not in fast_pool.monitor.instances

    recycled_pool = VirtualEnginePool(replace(pool.config, retain_outcomes=False))
    recycled_res = recycled_pool.run(arrivals)
    assert recycled_res.outcomes == ()
    assert recycled_res.completed == res.completed
    assert recycled_res.within_slo == res.within_slo
    assert recycled_res.goodput_output_tokens == res.goodput_output_tokens
    assert recycled_res.cache_hits == res.cache_hits
    assert recycled_pool._ctx_pool
    for pooled_ctx in recycled_pool._ctx_pool:
        assert pooled_ctx.last_token_at_s == 0.0
        assert pooled_ctx.served_prefill_s == 0.0
        assert pooled_ctx.prefill_priced_s == 0.0
        assert pooled_ctx.decode_placed_iid == ""
        assert pooled_ctx.decode_placed_at_s == 0.0
        assert pooled_ctx.decode_seated_at_s == -1.0
        assert pooled_ctx.leg_began_iid == ""
        assert pooled_ctx.leg_began_at_s == -1.0
        assert pooled_ctx.decode_started_on == ""
        assert pooled_ctx.join_cursor == 0
        assert pooled_ctx.finish_cursor == -1
        assert pooled_ctx.base_output_len == 0
        assert pooled_ctx.request.cache_placement is None
        assert not pooled_ctx.request.borrowed
        assert not pooled_ctx.request.single_leg


def test_overloaded_unbounded_concurrent_handoff_expires_waiting_seats_on_deadline(
    make_sim_profile,
):
    conc_backend, conc_conn = _backend_with(concurrent=True, role_model=RoleModel.ENGINE)
    profile = make_sim_profile(
        ttft_a=0.0,
        ttft_b=0.0002,
        ttft_c=0.03,
        tpot_slope=1e-8,
        tpot_request_slope=1e-5,
        tpot_intercept=0.025,
        decode_max_requests=4,
    )
    slo = SLO(ttft_s=2.5, tpot_s=0.07)
    arrivals = [
        TraceArrival(at_s=i * 0.005, input_tokens=512, output_tokens=80, request_id=f"ov-{i}")
        for i in range(600)
    ]

    for fixed_prefill in (1, 3):
        pool = VirtualEnginePool(
            SimulationConfig(
                profile=profile,
                slo=slo,
                num_engines=4,
                mode="fixed",
                fixed_prefill=fixed_prefill,
                admission="none",
                backend=conc_backend,
                connector=conc_conn,
                max_num_seqs=4,
                request_timeout_s=0.60,
                first_token_timeout_s=0.0,
                handoff_base_s=0.01,
            )
        )
        res = pool.run(arrivals)
        assert res.offered == 600
        assert res.expired > 0
        assert res.completed + res.expired + res.refused == 600
        exact_seat_expiries = 0
        for outcome in res.outcomes:
            if outcome.status_code == 504:
                assert outcome.arrived_at_s + 0.60 <= outcome.finished_at_s + 1e-9
                if abs(outcome.finished_at_s - (outcome.arrived_at_s + 0.60)) < 1e-6:
                    exact_seat_expiries += 1
        assert exact_seat_expiries > 400
