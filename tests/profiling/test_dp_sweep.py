"""Tests for multi-DP profiling sweep concurrency scaling and aggregate capacity fits."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal.backends import load
from narwhal.config import EngineContract, EngineSpec, FleetConfig, HardwareSpec
from narwhal.profiling.probe.fleet import engine_data_parallel, pool_size
from narwhal.profiling.probe.instance import profile_instance
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep, decode_concurrency, queue_lengths
from narwhal.scheduling.control import SLO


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


@pytest.mark.anyio
async def test_profile_instance_measures_aggregate_multi_dp_decode_capacity():
    backend = load("vllm")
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
