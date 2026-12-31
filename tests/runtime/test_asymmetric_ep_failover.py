"""Tests for router wakeup, PeerRelease, and leave safety on pinned wide-EP decode failover."""

from __future__ import annotations

import pytest

from narwhal.config import EngineContract, EngineSpec, HardwareSpec
from narwhal.runtime.lifecycle.leave import leave_refusal
from narwhal.runtime.monitoring import run_controller, urgent_control_once
from narwhal.runtime.release import PeerRelease, release_round, released_engines
from narwhal.scheduling.control import Thresholds
from narwhal.types import Request, Role


def _asymmetric_specs() -> list[EngineSpec]:
    hw_swing = HardwareSpec("NVIDIA B200", 2, 2)
    hw_dep4 = HardwareSpec("NVIDIA B200", 4, 1, data_parallel=4, expert_parallel=True)
    return [
        EngineSpec("s0", "http://s0:8001", Role.PREFILL, pin=False, hardware=hw_swing),
        EngineSpec("s1", "http://s1:8002", Role.PREFILL, pin=False, hardware=hw_swing),
        EngineSpec("d_ep", "http://d-ep:8003", Role.DECODE, pin=True, hardware=hw_dep4),
    ]


@pytest.mark.anyio
async def test_draining_or_ejecting_pinned_decode_wakes_controller_and_fails_over_immediately(
    make_router,
):
    router = make_router(
        engines=_asymmetric_specs(),
        thresholds=Thresholds(cooldown_s=30.0, dwell_s=60.0),
    )
    router.scheduler.roles.joined("s0")
    router.scheduler.roles.joined("s1")
    router.control_wakeup.clear()

    router.lifecycle.begin(["d_ep"], wave=False, deadline_s=30.0)

    assert router.control_wakeup.is_set() is True
    assert router.scheduler.roles.below_decode_floor() is True

    flipped = await urgent_control_once(router)
    assert flipped is not None
    assert flipped.iid in {"s0", "s1"}
    assert flipped.role is Role.DECODE
    assert router.scheduler.decode_live() == 1
    assert router.scheduler.prefill_live() == 1
    assert router.scheduler.roles.below_decode_floor() is False


@pytest.mark.anyio
async def test_idle_switch_backend_holds_swing_donor_and_wakes_on_completion(make_router):
    router = make_router(
        engines=_asymmetric_specs(),
        thresholds=Thresholds(cooldown_s=30.0, dwell_s=60.0),
    )
    router.scheduler.switch_requires_idle = True
    router.monitor.dispatched("s0", Request("r0", 500))
    router.monitor.dispatched("s1", Request("r1", 100))

    router.scheduler.eject("d_ep", "liveness")
    assert router.control_wakeup.is_set() is True

    router.control_wakeup.clear()
    assert run_controller(router, urgent=True, scheduled=False) is None
    assert router.scheduler.roles.held_donor == "s1"
    assert router.control_wakeup.is_set() is False

    router.monitor.first_token("s1", "r1")
    assert router.control_wakeup.is_set() is True

    moved = run_controller(router, urgent=True, scheduled=False)
    assert moved is not None
    assert moved.iid == "s1"
    assert moved.role is Role.DECODE


@pytest.mark.anyio
async def test_peer_release_probes_surviving_swing_engines_after_pinned_decode_drain_or_eject(
    make_router, monkeypatch, clock
):
    router = make_router(engines=_asymmetric_specs())
    router.scheduler.eject("d_ep", "liveness")
    assert router.scheduler.roles.restore_decode_floor() is not None

    released = released_engines(router)
    assert released == {"d_ep": "ejected"}

    peer_release = PeerRelease(clock, router.backend.fabric)
    peer_release.track(released)
    clock.advance(router.backend.fabric.release_after_s[0])
    assert peer_release.due() == ["d_ep"]

    probes: dict[str, str | None] = {}

    async def probe_inference(url, *, prefill_url=None, **options):
        probes[url] = prefill_url

    monkeypatch.setattr(router.engines, "probe_inference", probe_inference)

    outcomes = await release_round(router, ["d_ep"])

    assert set(outcomes) == {"s0", "s1"}
    assert "no producer" not in outcomes.values()
    assert probes["http://s0:8001"] == "http://s1:8002"
    assert probes["http://s1:8002"] == "http://s0:8001"


def test_leave_refusal_enforces_surviving_decode_capability_for_pinned_decode(make_router):
    contract = EngineContract(
        engine_version="0.34.0",
        image_digest="sha256:" + "1" * 64,
        transfer_version="0.7.0",
        connector_version=2,
        model_architecture="DeepseekV3ForCausalLM",
        model_dtype="bfloat16",
        kv_heads=1,
        head_size=576,
        hidden_layers=61,
        attention_backend="FLASHINFER_MLA",
        kv_cache_dtype="auto",
        cross_layers_blocks=False,
        hybrid_kv_cache_manager=False,
        connector="NixlConnector",
        kv_role="kv_both",
        transfer_mode="pull",
        speculative_config="disabled",
        speculative_cache_compatible=True,
        enforce_handshake_compat=True,
    )
    asymmetric = make_router(engines=_asymmetric_specs(), engine_contract=contract)
    assert leave_refusal(asymmetric, "d_ep") == ""

    all_pinned_prefill = [
        EngineSpec("p0", "http://p0:8001", Role.PREFILL, pin=True),
        EngineSpec("p1", "http://p1:8002", Role.PREFILL, pin=True),
        EngineSpec("d_ep", "http://d-ep:8003", Role.DECODE, pin=True),
    ]
    no_decode_survivor = make_router(engines=all_pinned_prefill, engine_contract=contract)
    refusal = leave_refusal(no_decode_survivor, "d_ep")
    assert "min_decode" in refusal
