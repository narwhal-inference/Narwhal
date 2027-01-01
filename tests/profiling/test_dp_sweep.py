"""Tests for multi-DP profiling sweep concurrency scaling and aggregate capacity fits."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal.backends import load
from narwhal.config import EngineContract, EngineSpec, FleetConfig, HardwareSpec
from narwhal.diagnostics.check.engines import gate_pace
from narwhal.diagnostics.check.profiles import gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.profiling.model import decode_evidence_problems
from narwhal.profiling.probe import fleet as probe_fleet
from narwhal.profiling.probe.fleet import (
    _lane_peers,
    _profile_lanes,
    engine_data_parallel,
    pool_size,
)
from narwhal.profiling.probe.instance import profile_instance
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep, decode_concurrency, queue_lengths
from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import SLO
from narwhal.scheduling.opening import _select_mixed_counts
from narwhal.types import Role


def test_decode_concurrency_scales_across_dp_ranks_and_preserves_dp1():
    sweep = Sweep(decode_concurrency=(1, 4, 16, 48))

    assert decode_concurrency(sweep, None, data_parallel=1) == (1, 4, 16, 48)
    assert decode_concurrency(sweep, 32, data_parallel=1) == (1, 4, 16, 32)
    assert decode_concurrency(sweep, None, data_parallel=2) == (2, 8, 32, 96)
    assert decode_concurrency(sweep, 128, data_parallel=2) == (2, 8, 32, 96, 128)
    assert decode_concurrency(sweep, 128, data_parallel=4) == (4, 16, 64, 128)
    assert decode_concurrency(sweep, 4, data_parallel=4) == (1, 4)


def test_bounded_sweep_and_queue_lengths_scale_for_multi_dp():
    sweep = Sweep(
        prefill_lens=(1024, 2048, 4096),
        decode_input_lens=(512, 2048),
        decode_concurrency=(1, 4, 16),
    )

    scaled = bounded_sweep(sweep, max_model_len=8192, max_num_seqs=64, data_parallel=4)

    assert scaled.decode_concurrency == (4, 16, 64)
    assert queue_lengths(scaled, kv_tokens=65536, block_tokens=16, data_parallel=1) == (1024, 2048)
    assert queue_lengths(scaled, kv_tokens=65536, block_tokens=16, data_parallel=4) == ()
    assert queue_lengths(scaled, kv_tokens=262144, block_tokens=16, data_parallel=4) == (
        1024,
        2048,
    )


def test_pool_size_and_engine_data_parallel_account_for_dp_ranks():
    hw = HardwareSpec("B200", 8, tensor_parallel=2, data_parallel=4, expert_parallel=True)
    spec = EngineSpec("n1", "http://127.0.0.1:8000", hardware=hw)
    cfg = FleetConfig(model="m", engines=[spec], slo=SLO(ttft_s=1.0, tpot_s=0.05))
    identity = load("vllm").identity

    assert engine_data_parallel(cfg, spec, identity=identity) == 4
    assert (
        engine_data_parallel(
            cfg,
            spec,
            launch={"args": ["--tensor-parallel-size", "2", "--data-parallel-size", "2"]},
            identity=identity,
        )
        == 2
    )

    sweep = Sweep(decode_concurrency=(1, 4, 16, 48))
    dp1_pool = pool_size(sweep, 1, 1, paired=False, targets=[spec], dp_sizes={"n1": 1})
    dp4_pool = pool_size(sweep, 1, 1, paired=False, targets=[spec], dp_sizes={"n1": 4})

    assert dp4_pool >= 192 + 1
    assert dp4_pool > dp1_pool

    # Fallback to engine_contract.dp_size when per-engine hardware is omitted.
    no_hw = EngineSpec("n2", "http://127.0.0.1:8001")
    contract_cfg = FleetConfig(
        model="m",
        engines=[no_hw],
        slo=SLO(ttft_s=1.0, tpot_s=0.05),
        engine_contract=EngineContract(dp_size=4),
    )
    assert engine_data_parallel(contract_cfg, no_hw) == 4
    sglang_identity = load("sglang").identity
    assert (
        engine_data_parallel(
            cfg,
            spec,
            launch={"args": ["--tp-size", "4", "--attn-dp-size", "4", "--ep-size", "4"]},
            identity=sglang_identity,
        )
        == 4
    )


@pytest.mark.anyio
async def test_profile_instance_measures_aggregate_multi_dp_decode_capacity(monkeypatch):
    backend = load("vllm")
    now = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    per_rank_kv = 20000
    line = 'vllm:cache_config_info{{block_size="16",engine="{r}",kv_cache_size_tokens="{kv}"}} 1\n'
    prom = (
        line.format(r=0, kv=per_rank_kv)
        + line.format(r=1, kv=per_rank_kv)
        + 'vllm:prefix_cache_hits_total{engine="0"} 0\n'
        + 'vllm:prefix_cache_hits_total{engine="1"} 0\n'
    )

    class _Yield:
        def __await__(self):
            yield

    class YieldingSse(httpx.AsyncByteStream):
        def __init__(self, tokens: int) -> None:
            self._tokens = tokens

        async def __aiter__(self):
            for idx in range(self._tokens):
                finish = "length" if idx == self._tokens - 1 else None
                payload = {"choices": [{"token_ids": [idx + 1], "finish_reason": finish}]}
                now[0] += 0.01
                await _Yield()
                yield f"data: {json.dumps(payload)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, text=prom)
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            count = max(1, len(body["prompt"].split()))
            return httpx.Response(200, json={"count": count, "max_model_len": 8192})
        if body.get("stream"):
            return httpx.Response(
                200,
                stream=YieldingSse(int(body["max_tokens"])),
                headers={"content-type": "text/event-stream"},
            )
        n = max(1, len(body["prompt"].split()))
        now[0] += 0.01 + 1e-4 * n
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": n, "completion_tokens": 1},
                "choices": [{"finish_reason": "length"}],
            },
        )

    base_sweep = Sweep(
        prefill_lens=(32, 64, 128),
        decode_input_lens=(1024, 2048),
        decode_concurrency=(1, 4, 8),
        decode_tokens=4,
        prefill_repeats=3,
        decode_repeats=1,
        cached_prefix_lens=(64, 128),
        cached_suffix_lens=(32, 64),
    )
    scaled = bounded_sweep(base_sweep, max_model_len=8192, max_num_seqs=16, data_parallel=2)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        profile, _ = await profile_instance(
            client,
            "n1",
            "http://e0:8000",
            "m",
            backend.dialect,
            scaled,
            metrics=backend.metrics,
            max_model_len=8192,
            max_num_seqs=16,
            data_parallel=2,
        )

    assert profile.kv_capacity_tokens == 40000
    assert profile.decode_max_requests == 16
    assert profile.decode_max_kv_tokens is not None
    assert profile.decode_max_kv_tokens > per_rank_kv


@pytest.mark.anyio
async def test_profile_instance_fixed_decode_and_fixed_prefill_roles(monkeypatch):
    backend = load("sglang")
    now = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    prom = (
        'sglang:max_total_num_tokens{dp_rank="0",tp_rank="0"} 16384\n'
        'sglang:max_total_num_tokens{dp_rank="1",tp_rank="0"} 16384\n'
        'sglang:max_total_num_tokens{dp_rank="2",tp_rank="0"} 16384\n'
        'sglang:max_total_num_tokens{dp_rank="3",tp_rank="0"} 16384\n'
        'sglang:num_cached_tokens_total{dp_rank="0"} 0\n'
    )

    class _Yield:
        def __await__(self):
            yield

    class YieldingSse(httpx.AsyncByteStream):
        def __init__(self, tokens: int) -> None:
            self._tokens = tokens

        async def __aiter__(self):
            for idx in range(self._tokens):
                finish = "length" if idx == self._tokens - 1 else None
                payload = {"choices": [{"token_ids": [idx + 1], "finish_reason": finish}]}
                now[0] += 0.01
                await _Yield()
                yield f"data: {json.dumps(payload)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, text=prom)
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            count = max(1, len(body["prompt"].split()))
            return httpx.Response(200, json={"count": count})
        if body.get("stream"):
            return httpx.Response(
                200,
                stream=YieldingSse(int(body["max_tokens"])),
                headers={"content-type": "text/event-stream"},
            )
        n = max(1, len(body["prompt"].split()))
        now[0] += 0.01 + 1e-4 * n
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": n, "completion_tokens": 1},
                "choices": [{"text": "a", "finish_reason": "length"}],
            },
        )

    sweep = Sweep(
        prefill_lens=(32, 64, 128),
        decode_input_lens=(128, 256),
        decode_concurrency=(1, 2),
        decode_tokens=4,
        prefill_repeats=3,
        decode_repeats=1,
        warmup_requests=1,
    )
    decode_roles_seen: list[Role] = []
    prefill_roles_seen: list[Role] = []

    async def record_decode_role(role: Role) -> None:
        decode_roles_seen.append(role)

    async def record_prefill_role(role: Role) -> None:
        prefill_roles_seen.append(role)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        decode_profile, _ = await profile_instance(
            client,
            "n1",
            "http://e1:8001",
            "m",
            backend.dialect,
            sweep,
            metrics=backend.metrics,
            max_model_len=8192,
            roles=record_decode_role,
            data_parallel=4,
            fixed_role=Role.DECODE,
        )
        prefill_profile, _ = await profile_instance(
            client,
            "n2",
            "http://e2:8002",
            "m",
            backend.dialect,
            sweep,
            metrics=backend.metrics,
            max_model_len=8192,
            roles=record_prefill_role,
            fixed_role=Role.PREFILL,
        )
        swing_profile, _ = await profile_instance(
            client,
            "n3",
            "http://e3:8003",
            "m",
            backend.dialect,
            sweep,
            metrics=backend.metrics,
            max_model_len=8192,
        )

    assert decode_roles_seen == [Role.DECODE, Role.DECODE]
    assert (decode_profile.ttft_a, decode_profile.ttft_b, decode_profile.ttft_c) == (0.0, 0.0, 0.0)
    assert decode_profile.prefill_min_tokens is None
    assert decode_profile.prefill_max_tokens is None
    assert decode_profile.kv_capacity_tokens == 65536
    assert decode_evidence_problems(decode_profile, max_fit_mape=1.0, max_cv_mape=1.0) == []

    assert set(prefill_roles_seen) == {Role.PREFILL}
    assert prefill_profile.prefill_min_tokens is not None
    assert prefill_profile.prefill_max_tokens is not None
    assert decode_evidence_problems(prefill_profile, max_fit_mape=1.0, max_cv_mape=1.0) == []

    # Downstream opening split and SLO gates accept decode-only fixed-role profiles cleanly.
    selected = _select_mixed_counts(
        (),
        (decode_profile,),
        (swing_profile, swing_profile),
        tpot_s=1.0,
        low=1,
        high=2,
    )
    assert selected is not None


@pytest.mark.anyio
async def test_fleet_profiling_and_preflight_respect_fixed_decode_sglang_ep(tmp_path):
    hw_dep4 = HardwareSpec("NVIDIA B200", 4, 1, data_parallel=4, expert_parallel=True)
    hw_tp2 = HardwareSpec("NVIDIA B200", 2, 2)
    n1 = EngineSpec(
        "n1",
        "http://e1:8001",
        Role.DECODE,
        pin=True,
        attestation_url="http://e1:9001/v1/attestation",
        hardware=hw_dep4,
    )
    n2 = EngineSpec(
        "n2",
        "http://e2:8002",
        Role.PREFILL,
        attestation_url="http://e2:9002/v1/attestation",
        hardware=hw_tp2,
    )
    n3 = EngineSpec(
        "n3",
        "http://e3:8003",
        Role.DECODE,
        attestation_url="http://e3:9003/v1/attestation",
        hardware=hw_tp2,
    )
    engines = [n1, n2, n3]
    launches = {
        "n1": {
            "bootstrap": {"bootstrap_host": "10.0.0.1", "bootstrap_port": 8998},
            "role_switch": False,
            "launch_role": "decode",
            "args": ["--tp-size", "4", "--attn-dp-size", "4", "--ep-size", "4"],
        },
        "n2": {
            "bootstrap": {"bootstrap_host": "10.0.0.2", "bootstrap_port": 8998},
            "role_switch": True,
            "args": ["--tp-size", "2"],
        },
        "n3": {
            "bootstrap": {"bootstrap_host": "10.0.0.3", "bootstrap_port": 8998},
            "role_switch": True,
            "args": ["--tp-size", "2"],
        },
    }

    assert _profile_lanes(engines, colocated=False, paired=True) == [engines]
    assert _lane_peers(n1, engines, engines, launches) == {Role.DECODE: n2}
    assert _lane_peers(n2, engines, engines, launches) == {Role.PREFILL: n3, Role.DECODE: n3}
    assert _lane_peers(n3, engines, engines, launches) == {Role.PREFILL: n2, Role.DECODE: n2}

    # Verify gate_pace skips n1 (fixed decode) without ever calling /pd_role_switch on n1.
    roles_state = {"e1": "decode", "e2": "prefill", "e3": "decode"}
    switched_hosts: list[str] = []

    def pace_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path == "/v1/attestation":
            iid = {"e1": "n1", "e2": "n2", "e3": "n3"}[host]
            return httpx.Response(200, json={"launch": launches[iid]})
        if request.url.path == "/server_info":
            return httpx.Response(
                200, json={"internal_states": [{"disaggregation_mode": roles_state[host]}]}
            )
        if request.url.path == "/pd_role_switch":
            switched_hosts.append(host)
            roles_state[host] = json.loads(request.content)["new_role"]
            return httpx.Response(200, json={"success": True})
        if request.url.path == "/v1/completions":
            return httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": 128, "completion_tokens": 1},
                    "choices": [{"text": "ok", "finish_reason": "length"}],
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    cfg = FleetConfig(
        model="m",
        engines=engines,
        slo=SLO(ttft_s=5.0, tpot_s=0.1),
        backend="sglang",
        connector="mooncake",
        profiles_path=tmp_path / "profiles.json",
    )
    store = ProfileStore(cfg.profiles_path)
    from narwhal.profiling.model import Profile

    store.put(
        Profile(
            iid="n1",
            ttft_a=0.0,
            ttft_b=0.0,
            ttft_c=0.0,
            tpot_slope=1e-6,
            tpot_intercept=0.01,
            kv_capacity_tokens=65536,
            decode_min_requests=4,
            decode_max_requests=64,
            decode_min_kv_tokens=512,
            decode_max_kv_tokens=16384,
            decode_fit_mape=0.01,
            decode_cv_mape=0.02,
        )
    )
    for iid in ("n2", "n3"):
        store.put(
            Profile(
                iid=iid,
                ttft_a=0.0,
                ttft_b=1e-4,
                ttft_c=0.02,
                tpot_slope=1e-6,
                tpot_intercept=0.015,
                kv_capacity_tokens=32768,
                decode_min_requests=1,
                decode_max_requests=32,
                decode_min_kv_tokens=128,
                decode_max_kv_tokens=8192,
                decode_fit_mape=0.01,
                decode_cv_mape=0.02,
                prefill_min_tokens=128,
                prefill_max_tokens=8192,
            )
        )

    rep = Report()
    slow = await gate_pace(
        cfg,
        {"n1", "n2", "n3"},
        rep,
        store=store,
        transport=httpx.MockTransport(pace_handler),
    )
    assert slow == set()
    assert "e1" not in switched_hosts
    assert rep.failed == []
    assert rep.skipped == []

    # Verify gate_slo accepts n1's decode-only profile alongside swing profiles.
    slo_rep = Report()
    gate_slo(cfg, store, slo_rep)
    assert slo_rep.failed == []
    assert probe_fleet._fixed_role(n1, launches["n1"]) is Role.DECODE
    assert probe_fleet._fixed_role(n2, launches["n2"]) is None


def test_two_engine_asymmetric_pinned_sglang_fleet_profiles_each_engine_in_pinned_role():
    hw_tp2 = HardwareSpec("NVIDIA B200", 2, 2)
    hw_dep4 = HardwareSpec("NVIDIA B200", 4, 1, data_parallel=4, expert_parallel=True)
    n1 = EngineSpec(
        "n1",
        "http://e1:8001",
        Role.PREFILL,
        pin=True,
        attestation_url="http://e1:9001/v1/attestation",
        hardware=hw_tp2,
    )
    n2 = EngineSpec(
        "n2",
        "http://e2:8002",
        Role.DECODE,
        pin=True,
        attestation_url="http://e2:9002/v1/attestation",
        hardware=hw_dep4,
    )
    engines = [n1, n2]
    launches = {
        "n1": {
            "bootstrap": {"bootstrap_host": "10.0.0.1", "bootstrap_port": 8998},
            "role_switch": True,
            "args": ["--tp-size", "2"],
        },
        "n2": {
            "bootstrap": {"bootstrap_host": "10.0.0.2", "bootstrap_port": 8998},
            "role_switch": False,
            "launch_role": "decode",
            "args": ["--tp-size", "4", "--attn-dp-size", "4", "--ep-size", "4"],
        },
    }

    assert probe_fleet._fixed_role(n1, launches["n1"], engines=engines, launches=launches) is (
        Role.PREFILL
    )
    assert probe_fleet._fixed_role(n2, launches["n2"], engines=engines, launches=launches) is (
        Role.DECODE
    )
    assert _lane_peers(n1, engines, engines, launches) == {Role.PREFILL: n2}
    assert _lane_peers(n2, engines, engines, launches) == {Role.DECODE: n1}
    # Pre-launch discovery in _used_engines also pairs cleanly without launches.
    assert _lane_peers(n1, engines, engines) == {Role.PREFILL: n2}
    assert _lane_peers(n2, engines, engines) == {Role.DECODE: n1}
    cfg = FleetConfig(
        model="m",
        engines=engines,
        slo=SLO(ttft_s=5.0, tpot_s=0.1),
        backend="sglang",
        connector="mooncake",
    )
    lanes = _profile_lanes(engines, colocated=False, paired=True)
    assert probe_fleet._used_engines(cfg, engines, lanes, colocated=False, paired=True) == {
        "n1",
        "n2",
    }

    # Adding a third unpinned swing peer lets n1 be paired in both roles again.
    n3 = EngineSpec("n3", "http://e3:8003", Role.DECODE, hardware=hw_tp2)
    three = [n1, n2, n3]
    launches_three = {
        **launches,
        "n3": {
            "bootstrap": {"bootstrap_host": "10.0.0.3", "bootstrap_port": 8998},
            "role_switch": True,
            "args": ["--tp-size", "2"],
        },
    }
    assert probe_fleet._fixed_role(n1, launches["n1"], engines=three, launches=launches_three) is (
        None
    )
    assert _lane_peers(n1, three, three, launches_three) == {Role.PREFILL: n3, Role.DECODE: n3}
