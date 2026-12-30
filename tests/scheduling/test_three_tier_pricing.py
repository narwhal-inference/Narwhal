"""Tests for three-tier GPU-warm, host-warm, and cold prefill pricing and donor selection."""

from __future__ import annotations

import httpx
import pytest

from narwhal.config import EngineSpec, FleetConfig
from narwhal.config.model import EngineContract
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.residency import ResidencySubscriptions
from narwhal.scheduling.control import SLO, Thresholds
from narwhal.scheduling.costs import cost, meets_slo
from narwhal.scheduling.demand import DemandModel
from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.prefill import (
    batched_prefill_seconds,
    prefill_seconds,
    prefill_terms,
    queue_seconds,
    warm_prefill_time,
)
from narwhal.scheduling.scheduler.placement import GlobalScheduler
from narwhal.types import Instance, Phase, Request, Role

PROFILE_KWARGS = {
    "ttft_a": 1e-8,
    "ttft_b": 2e-4,
    "ttft_c": 0.02,
    "tpot_slope": 1e-6,
    "tpot_intercept": 0.01,
    "kv_capacity_tokens": 100_000,
    "decode_min_requests": 1,
    "decode_max_requests": 32,
    "decode_min_kv_tokens": 512,
    "decode_max_kv_tokens": 50_000,
    "decode_fit_mape": 0.01,
    "decode_cv_mape": 0.02,
    "prefill_min_tokens": 100,
    "prefill_max_tokens": 16_000,
    "ttft_queue_b": 1e-5,
    "ttft_queue_c": 0.005,
    "cached_ttft_a": 1e-9,
    "cached_ttft_b": 2e-5,
    "cached_ttft_c": 0.01,
    "cached_ttft_d": 2e-6,
    "cached_cv_mape": 0.03,
    "cached_min_prefix_tokens": 100,
    "cached_max_prefix_tokens": 8000,
    "cached_min_suffix_tokens": 50,
    "cached_max_suffix_tokens": 4000,
    "host_cached_ttft_a": 1e-9,
    "host_cached_ttft_b": 2e-5,
    "host_cached_ttft_c": 0.015,
    "host_cached_ttft_d": 3e-5,
    "host_cached_cv_mape": 0.04,
    "host_cached_min_prefix_tokens": 100,
    "host_cached_max_prefix_tokens": 8000,
    "host_cached_min_suffix_tokens": 50,
    "host_cached_max_suffix_tokens": 4000,
}


def make_scheduler(tmp_path, iids: tuple[str, ...], roles: dict[str, Role], slo: SLO | None = None):
    now = [100.0]
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid in iids:
        store.put(Profile(iid=iid, **PROFILE_KWARGS))
    monitor = InstanceMonitor(clock=lambda: now[0], profiles=store)
    for iid in iids:
        monitor.add(Instance(iid=iid, url=f"http://{iid}:8000", role=roles[iid]))
    scheduler = GlobalScheduler(
        monitor,
        store,
        slo or SLO(ttft_s=1.0, tpot_s=0.05),
        Thresholds(cooldown_s=0.0, dwell_s=0.0),
        clock=lambda: now[0],
    )
    return scheduler, monitor, store, now


def test_three_tier_prefill_costs_rank_gpu_warm_before_host_warm_before_cold(tmp_path):
    scheduler, _monitor, store, _ = make_scheduler(
        tmp_path,
        ("p_gpu", "p_host", "p_cold", "d0"),
        {"p_gpu": Role.PREFILL, "p_host": Role.PREFILL, "p_cold": Role.PREFILL, "d0": Role.DECODE},
    )
    profile = store.get("p_gpu")
    assert profile is not None

    req = Request(
        rid="r1",
        input_len=4200,
        phase=Phase.PREFILL,
        cached_tokens={"p_gpu": 4000},
        host_cached_tokens={"p_host": 4000},
    )
    t_gpu = prefill_seconds(store.get("p_gpu"), req)
    t_host = prefill_seconds(store.get("p_host"), req)
    t_cold = prefill_seconds(store.get("p_cold"), req)

    assert t_gpu < t_host < t_cold
    assert warm_prefill_time(profile, 4200, 0, 4000) == pytest.approx(t_host)
    assert (
        batched_prefill_seconds(profile, 4200, 4000, 0)
        < batched_prefill_seconds(profile, 4200, 0, 4000)
        < batched_prefill_seconds(profile, 4200, 0, 0)
    )
    assert queue_seconds(store.get("p_host"), req) < queue_seconds(store.get("p_cold"), req)
    _, host_const = prefill_terms(store.get("p_host"), req)
    assert host_const == pytest.approx(profile.host_cached_ttft_c)

    # Placement prefers GPU-warm, then host-warm when GPU-warm is excluded, over cold.
    assert scheduler.place(req).iid == "p_gpu"
    chosen = scheduler.place(req, exclude={"p_gpu"})
    assert chosen.iid == "p_host"
    assert req.cache_placement is not None
    assert req.cache_placement["placed_host_cached_tokens"] == 4000
    assert req.cache_placement["cold_choice_iid"] in ("p_cold", "p_host", "p_gpu")


def test_host_warm_prefill_passes_ttft_admission_when_cold_exceeds_slo(tmp_path):
    # Cold prefill (8200 tokens) is ~2.33s (> 0.6s SLO), vs ~0.26s for 8000 host + 200 suffix.
    scheduler, monitor, store, _ = make_scheduler(
        tmp_path,
        ("p_host", "p_cold", "d0"),
        {"p_host": Role.PREFILL, "p_cold": Role.PREFILL, "d0": Role.DECODE},
        slo=SLO(ttft_s=0.6, tpot_s=0.05),
    )
    req = Request(
        rid="r-admit",
        input_len=8200,
        phase=Phase.PREFILL,
        host_cached_tokens={"p_host": 8000},
    )
    host_cost = cost(
        req,
        monitor.instances["p_host"],
        monitor=monitor,
        profiles=store,
        slo=scheduler.slo,
        health=None,
    )
    cold_cost = cost(
        req,
        monitor.instances["p_cold"],
        monitor=monitor,
        profiles=store,
        slo=scheduler.slo,
        health=None,
    )

    assert meets_slo(req, host_cost, slo=scheduler.slo) is True
    assert meets_slo(req, cold_cost, slo=scheduler.slo) is False
    assert scheduler.place(req).iid == "p_host"


def test_demand_model_prices_host_cached_arrivals_and_reprices_on_eviction(tmp_path):
    scheduler, monitor, _store, now = make_scheduler(
        tmp_path,
        ("p0", "d0"),
        {"p0": Role.PREFILL, "d0": Role.DECODE},
    )
    demand = DemandModel(monitor, scheduler, lambda: now[0], window_s=60.0, bucket_s=1.0)
    obs = demand.saw_arrival(4200, wanted_len=64, at=now[0])
    req = Request(
        rid="r-demand",
        input_len=4200,
        wanted_len=64,
        arrived_at=now[0],
        host_cached_tokens={"p0": 4000},
    )
    req.demand_arrival = demand.resize_arrival(
        obs,
        req.input_len,
        req.wanted_len,
        at=now[0],
        cached_tokens=req.cached_tokens,
        host_cached_tokens=req.host_cached_tokens,
    )
    warm_prefill, _ = demand.estimate(now[0] + 1.0, window_s=60.0, step_s=1.0)

    req.host_cached_tokens.clear()
    demand.reprice_arrival(req)
    cold_prefill, _ = demand.estimate(now[0] + 1.0, window_s=60.0, step_s=1.0)

    assert warm_prefill < cold_prefill


def test_donor_selection_breaks_equal_load_ties_to_preserve_unbacked_gpu_locality(tmp_path):
    scheduler, monitor, _, _ = make_scheduler(
        tmp_path,
        ("p0", "p1", "d0"),
        {"p0": Role.PREFILL, "p1": Role.PREFILL, "d0": Role.DECODE},
    )
    locality = {"p0": 500, "p1": 0}
    scheduler.unbacked_gpu_locality = lambda iid: locality.get(iid, 0)

    donor, reason = scheduler.roles.planned_donor(Role.DECODE)
    assert reason == ""
    assert donor is not None
    assert donor.iid == "p1"

    # Busy load still dominates: if p1 has active prefill work, idle p0 is chosen instead.
    monitor.instances["p1"].prefill["busy"] = Request(rid="busy", input_len=2000)
    donor_busy, _ = scheduler.roles.planned_donor(Role.DECODE)
    assert donor_busy is not None
    assert donor_busy.iid == "p0"


@pytest.mark.anyio
async def test_unbacked_gpu_blocks_excludes_shared_pool_and_replicated_blocks():
    A, B, C = bytes([1]) * 4, bytes([2]) * 4, bytes([3]) * 4
    specs = [
        EngineSpec("p0", "http://p0:8000", attestation_url="http://p0:8010/v1/attestation"),
        EngineSpec("p1", "http://p1:8000", attestation_url="http://p1:8010/v1/attestation"),
    ]
    snaps = {
        "p0": {
            "epoch": "e0",
            "process_start_time_seconds": 1.0,
            "sequence": 1,
            "block_size": 16,
            "known": True,
            "reason": "ok",
            "groups": [
                {
                    "group": 0,
                    "kind": "full_attention",
                    "block_size": 16,
                    "identities": [A.hex(), B.hex(), C.hex()],
                }
            ],
            "host_known": True,
            "host_reason": "ok",
            "host_block_size": 16,
            "host_pool": "rack-0",
            "host_groups": [
                {
                    "group": 0,
                    "kind": "full_attention",
                    "block_size": 16,
                    "pool": "rack-0",
                    "identities": [A.hex()],
                }
            ],
        },
        "p1": {
            "epoch": "e1",
            "process_start_time_seconds": 1.0,
            "sequence": 1,
            "block_size": 16,
            "known": True,
            "reason": "ok",
            "groups": [
                {
                    "group": 0,
                    "kind": "full_attention",
                    "block_size": 16,
                    "identities": [B.hex()],
                }
            ],
            "host_known": True,
            "host_reason": "ok",
            "host_block_size": 16,
            "host_pool": "rack-0",
            "host_groups": [],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=snaps[request.url.host])

    views = ResidencySubscriptions(specs)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await views.refresh(client)

    # On p0: A is backed in shared pool rack-0, B is replicated on p1, only C is unbacked!
    assert views.unbacked_gpu_blocks("p0") == 1
    # On p1: B is replicated on p0, so 0 unbacked blocks.
    assert views.unbacked_gpu_blocks("p1") == 0


@pytest.mark.anyio
async def test_request_sizer_tracks_and_rechecks_host_cached_tokens(tmp_path):
    from narwhal.observability.journal import RunJournal
    from narwhal.serving.router.routing import NarwhalRouter

    contract = EngineContract(
        engine_version="1.0.0",
        connector="NixlConnector",
        speculative_config="disabled",
    )
    tokens = list(range(1, 35))
    ns = CacheNamespace("m", contract.fingerprint(), None, None)
    ids = block_identities(ns, tokens[:-1], 16)
    profiles_path = tmp_path / "profiles.json"
    store = ProfileStore(profiles_path, load=False)
    for iid in ("p0", "d0"):
        store.put(Profile(iid=iid, **PROFILE_KWARGS))
    cfg = FleetConfig(
        model="m",
        engines=[
            EngineSpec(
                "p0",
                "http://p0:8000",
                role=Role.PREFILL,
                attestation_url="http://p0:8010/v1/attestation",
            ),
            EngineSpec(
                "d0",
                "http://d0:8000",
                role=Role.DECODE,
                attestation_url="http://d0:8010/v1/attestation",
            ),
        ],
        slo=SLO(ttft_s=1.0, tpot_s=0.05),
        profiles_path=profiles_path,
        engine_contract=contract,
    )
    router = NarwhalRouter(cfg, RunJournal(tmp_path / "journal.jsonl"))
    p0_view = router.residency.view("p0")
    p0_view.known = True
    p0_view.host_known = True
    p0_view.host_pool = "rack-c2c"
    p0_view.block_size = 16
    p0_view.host_block_size = 16
    p0_view.sequence = 3

    d0_view = router.residency.view("d0")
    d0_view.known = True
    d0_view.host_known = True
    d0_view.host_pool = "rack-c2c"
    d0_view.block_size = 16
    d0_view.host_block_size = 16
    d0_view.sequence = 4
    d0_view.host_groups = {"0": ("full_attention", None, {ids[0], ids[1]})}
    d0_view.host_group_pools = {"0": "rack-c2c"}

    length, cached, host_cached, seqs, identities, source = await router.sizer.size_tiered(
        {"prompt": tokens}
    )
    assert (length, source) == (len(tokens), "prompt")
    assert cached == {}
    assert host_cached["p0"] == 32
    assert seqs["p0"] == 3

    req = Request(
        rid="r-recheck",
        input_len=length,
        cached_tokens=cached,
        host_cached_tokens=host_cached,
        cache_sequences=seqs,
        cache_identities=identities,
        arrived_at=router._clock(),
    )
    # Evict second block from d0's shared pool; recheck shrinks p0's host_cached_tokens.
    d0_view.host_groups["0"][2].remove(ids[1])
    router.sizer.recheck_cache_evidence(req, fresh_s=0.0)
    assert req.host_cached_tokens["p0"] == 16
