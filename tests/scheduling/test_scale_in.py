"""Tests for post-join role assignment and prefill-first scale-in victim selection."""

from __future__ import annotations

import dataclasses

from narwhal.config import SLO, EngineSpec
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import Thresholds
from narwhal.scheduling.controller import ReactiveController
from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.scale_in import select_scale_in_victim
from narwhal.scheduling.scheduler.placement import GlobalScheduler
from narwhal.types import Instance, Phase, Request, Role


class _Clock:
    """Manual monotonic clock for deterministic scheduling tests."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _profile(iid: str, **overrides) -> Profile:
    """Build a measured profile with predictable prefill and decode curves."""
    defaults = {
        "ttft_a": 0.0,
        "ttft_b": 2e-4,
        "ttft_c": 0.02,
        "tpot_slope": 5e-6,
        "tpot_intercept": 0.015,
        "kv_capacity_tokens": 65536,
        "decode_min_requests": 1,
        "decode_max_requests": 32,
        "decode_min_kv_tokens": 1,
        "decode_max_kv_tokens": 65536,
        "decode_fit_mape": 0.03,
        "decode_cv_mape": 0.04,
        "prefill_min_tokens": 64,
        "prefill_max_tokens": 8192,
        "decode_min_output_tokens": 16,
        "decode_max_output_tokens": 2048,
    }
    defaults.update(overrides)
    return Profile(iid=iid, **defaults)


def _setup(
    tmp_path,
    fleet: tuple[tuple[str, Role], ...],
    *,
    pinned: frozenset[str] = frozenset(),
    min_prefill: int = 1,
    min_decode: int = 1,
    advisory: bool = False,
    dwell_s: float = 60.0,
):
    """Create a monitor, profile store, scheduler, controller, and clock for `fleet`."""
    clock = _Clock()
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid, _ in fleet:
        store.put(_profile(iid))
    monitor = InstanceMonitor(clock=clock, profiles=store)
    for iid, role in fleet:
        monitor.add(Instance(iid=iid, url=f"http://{iid}:8000", role=role))
    scheduler = GlobalScheduler(
        monitor,
        store,
        SLO(ttft_s=1.0, tpot_s=0.05),
        Thresholds(dwell_s=dwell_s),
        clock=clock,
        pinned=pinned,
        min_prefill=min_prefill,
        min_decode=min_decode,
        advisory=advisory,
    )
    controller = ReactiveController(
        monitor,
        scheduler,
        clock=clock,
        window_s=60.0,
        confirmations=2,
        utilization=0.85,
        min_arrivals=5,
        demand_floor=0.2,
        step_s=5.0,
    )
    scheduler.output_estimator = controller.demand.output_estimator
    return clock, monitor, store, scheduler, controller


def test_choose_join_role_assigns_decode_when_demand_shifted_to_decode(tmp_path):
    clock, monitor, _, _, controller = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    )
    # Early prefill-heavy arrivals before boot, then recent decode-heavy shift during boot.
    for _ in range(12):
        controller.saw_arrival(4096, wanted_len=32, at=clock.now)
    clock.advance(40.0)
    for _ in range(25):
        controller.saw_arrival(256, wanted_len=1024, at=clock.now)
    for idx in range(12):
        req = Request(f"r{idx}", input_len=2048, phase=Phase.DECODE, wanted_len=512)
        monitor.dispatched("d0" if idx % 2 == 0 else "d1", req)
    controller.sample()

    spec = EngineSpec("e3", "http://e3:8000", role=Role.PREFILL)
    role, reason = controller.choose_join_role(spec, _profile("e3"))

    assert role is Role.DECODE
    assert reason == "decode_bottleneck"


def test_choose_join_role_assigns_prefill_when_prefill_bottlenecked(tmp_path):
    clock, monitor, _, _, controller = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    )
    for idx in range(4):
        monitor.dispatched("p0", Request(f"p{idx}", input_len=4096, phase=Phase.PREFILL))
    for _ in range(20):
        controller.saw_arrival(4096, wanted_len=16, at=clock.now)

    spec = EngineSpec("e3", "http://e3:8000", role=Role.DECODE)
    role, reason = controller.choose_join_role(spec, _profile("e3"))

    assert role is Role.PREFILL
    assert reason == "prefill_bottleneck"


def test_choose_join_role_respects_pin_backfill_advisory_roles_bound_and_floors(tmp_path):
    _, monitor, _, scheduler, controller = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE))
    )
    prof = _profile("e2")

    assert controller.choose_join_role(EngineSpec("e2", "http://e2:8000", Role.PREFILL), prof) == (
        Role.PREFILL,
        "requested_role",
    )
    assert controller.choose_join_role(
        EngineSpec("e2", "http://e2:8000", Role.PREFILL, pin=True), prof
    ) == (Role.PREFILL, "pinned")
    assert controller.choose_join_role(
        EngineSpec("e2", "http://e2:8000", Role.PREFILL, backfill=True), prof
    ) == (Role.PREFILL, "backfill")

    scheduler.advisory = True
    assert controller.choose_join_role(EngineSpec("e2", "http://e2:8000", Role.PREFILL), prof) == (
        Role.PREFILL,
        "advisory",
    )
    scheduler.advisory = False

    scheduler.availability.roles_bound = True
    assert controller.choose_join_role(EngineSpec("e2", "http://e2:8000", Role.PREFILL), prof) == (
        Role.PREFILL,
        "roles_bound",
    )
    scheduler.availability.roles_bound = False

    scheduler.min_prefill = 2
    assert controller.choose_join_role(EngineSpec("e2", "http://e2:8000", Role.DECODE), prof) == (
        Role.PREFILL,
        "min_prefill_floor",
    )
    scheduler.min_prefill = 1
    scheduler.min_decode = 2
    assert controller.choose_join_role(EngineSpec("e2", "http://e2:8000", Role.PREFILL), prof) == (
        Role.DECODE,
        "min_decode_floor",
    )
    assert monitor.instances


def test_select_scale_in_victim_drains_prefill_directly_and_breaks_ties_by_eviction_cost(tmp_path):
    _, monitor, _, scheduler, _ = _setup(
        tmp_path,
        (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL), ("d0", Role.DECODE)),
    )
    monitor.dispatched("p0", Request("r1", input_len=2048, phase=Phase.PREFILL))
    costs = {"p0": 0, "p1": 400, "p2": 15, "d0": 0}

    plan = select_scale_in_victim(scheduler, eviction_cost=costs.__getitem__)

    assert plan is not None
    assert plan.victim_iid == "p2"
    assert plan.victim_role is Role.PREFILL
    assert plan.replacement_flip_iid is None
    assert plan.drain_horizon_s == 0.0
    assert plan.eviction_cost_blocks == 15
    assert plan.reason == "prefill_direct_drain"


def test_select_scale_in_victim_plans_decode_to_prefill_replacement_at_min_prefill(tmp_path):
    _, monitor, _, scheduler, _ = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    )
    monitor.dispatched("d0", Request("d-heavy", input_len=2048, phase=Phase.DECODE, wanted_len=400))
    monitor.dispatched("d1", Request("d-light", input_len=512, phase=Phase.DECODE, wanted_len=50))
    costs = {"p0": 10, "d0": 5, "d1": 20}

    plan = select_scale_in_victim(scheduler, eviction_cost=costs.__getitem__)

    assert plan is not None
    assert plan.victim_iid == "p0"
    assert plan.victim_role is Role.PREFILL
    assert plan.replacement_flip_iid == "d1"
    assert plan.reason == "prefill_with_decode_replacement"


def test_select_scale_in_victim_falls_back_to_decode_when_prefill_pinned_or_fixed(tmp_path):
    _, monitor, _, scheduler, _ = _setup(
        tmp_path,
        (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)),
        pinned=frozenset({"p0"}),
    )
    monitor.dispatched("d0", Request("long", input_len=2048, phase=Phase.DECODE, wanted_len=500))
    monitor.dispatched("d1", Request("short", input_len=512, phase=Phase.DECODE, wanted_len=20))

    plan = select_scale_in_victim(scheduler)

    assert plan is not None
    assert plan.victim_iid == "d1"
    assert plan.victim_role is Role.DECODE
    assert plan.replacement_flip_iid is None
    assert plan.reason == "decode_fallback_drain"

    scheduler.pinned = frozenset()
    scheduler.availability.roles_bound = True
    fixed_plan = select_scale_in_victim(scheduler)
    assert fixed_plan is not None
    assert fixed_plan.victim_iid == "d1"
    assert fixed_plan.victim_role is Role.DECODE
    assert fixed_plan.reason == "decode_fallback_drain"


def test_select_scale_in_victim_protects_floors_pins_exclusions_and_engine_role_model(tmp_path):
    _, _, _, scheduler, _ = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE)), min_prefill=1, min_decode=1
    )
    assert select_scale_in_victim(scheduler) is None

    _, monitor2, _, scheduler2, _ = _setup(
        tmp_path, (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    )
    scheduler2.switch_requires_idle = True
    scheduler2.availability.roles_bound = True
    monitor2.dispatched("d0", Request("r0", input_len=512, phase=Phase.DECODE, wanted_len=300))
    monitor2.dispatched("d1", Request("r1", input_len=512, phase=Phase.DECODE, wanted_len=50))

    busy_plan = select_scale_in_victim(scheduler2)
    assert busy_plan is not None
    assert busy_plan.victim_iid == "d1"
    assert busy_plan.victim_role is Role.DECODE

    monitor2.finished("d1", "r1")
    idle_donor_plan = select_scale_in_victim(scheduler2)
    assert idle_donor_plan is not None
    assert idle_donor_plan.victim_iid == "p0"
    assert idle_donor_plan.replacement_flip_iid == "d1"

    scheduler2.eject("d1", "liveness")
    assert select_scale_in_victim(scheduler2) is None
    assert select_scale_in_victim(scheduler, excluded=("p0", "d0")) is None
    assert dataclasses.is_dataclass(idle_donor_plan)
