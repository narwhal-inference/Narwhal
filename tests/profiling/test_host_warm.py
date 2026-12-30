"""Tests for host-RAM warm prefill profile validation, fitting, and probing."""

from __future__ import annotations

import httpx
import pytest

from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.backends.vllm.metrics import VllmMetrics
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.profiling.fitting import fit_host_cached_prefill
from narwhal.profiling.model import (
    HOST_CACHED_PROFILE_FIELDS,
    Profile,
    host_cached_evidence_problems,
    profile_row,
)
from narwhal.profiling.probe.sweep import Sweep
from narwhal.profiling.probe.warm import (
    apply_host_cached_fit,
    has_host_kv_tier,
    probe_host_cached_prefill,
)

from .conftest import measured

CACHED = {
    "cached_ttft_a": 1e-9,
    "cached_ttft_b": 2e-5,
    "cached_ttft_c": 0.01,
    "cached_ttft_d": 2e-6,
    "cached_cv_mape": 0.03,
    "cached_min_prefix_tokens": 100,
    "cached_max_prefix_tokens": 4000,
    "cached_min_suffix_tokens": 50,
    "cached_max_suffix_tokens": 1000,
}

HOST_CACHED = {
    "host_cached_ttft_a": 1e-9,
    "host_cached_ttft_b": 2e-5,
    "host_cached_ttft_c": 0.015,
    "host_cached_ttft_d": 2e-5,
    "host_cached_cv_mape": 0.04,
    "host_cached_min_prefix_tokens": 100,
    "host_cached_max_prefix_tokens": 4000,
    "host_cached_min_suffix_tokens": 50,
    "host_cached_max_suffix_tokens": 1000,
}


def test_profile_row_omits_host_cached_fields_when_unset_and_keeps_when_set():
    untiered = Profile(**measured())
    row = profile_row(untiered)
    for name in HOST_CACHED_PROFILE_FIELDS:
        assert name not in row
    assert Profile(**row) == untiered

    tiered = Profile(**measured(**CACHED, **HOST_CACHED))
    tiered_row = profile_row(tiered)
    for name in HOST_CACHED_PROFILE_FIELDS:
        assert name in tiered_row
    assert Profile(**tiered_row) == tiered


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"host_cached_ttft_a": 1e-9}, "host_cached_ttft_b"),
        (
            HOST_CACHED | {"host_cached_min_prefix_tokens": 5000},
            "host_cached_min_prefix_tokens",
        ),
        (
            HOST_CACHED | {"host_cached_min_suffix_tokens": 2000},
            "host_cached_min_suffix_tokens",
        ),
        (HOST_CACHED | {"host_cached_ttft_d": -1e-6}, "host_cached_ttft_d"),
    ],
)
def test_profile_rejects_invalid_host_cached_fields(changes, field):
    with pytest.raises(ValueError, match=rf"profile \S+: .*\b{field}\b"):
        Profile(**measured(**changes))


def test_host_cached_prefill_time_is_monotonic_between_gpu_warm_and_cold():
    profile = Profile(**measured(**CACHED, **HOST_CACHED))
    gpu_warm = profile.cached_prefill_time(1000, 200)
    mixed = profile.host_cached_prefill_time(500, 500, 200)
    host_only = profile.host_cached_prefill_time(1000, 0, 200)
    cold = profile.prefill_time(1200)

    assert gpu_warm is not None
    assert mixed is not None
    assert host_only is not None
    assert gpu_warm < mixed < host_only < cold
    assert profile.host_cached_prefill_time(0, 1000, 200) == pytest.approx(gpu_warm)
    assert profile.host_cached_prefill_time(0, 0, 200) == pytest.approx(profile.prefill_time(200))
    assert profile.host_cached_prefill_time(5000, 0, 200) is None
    assert profile.host_cached_prefill_time(1000, 0, 2000) is None
    assert Profile(**measured()).host_cached_prefill_time(1000, 0, 200) is None


def test_fit_and_apply_host_cached_prefill_recovers_coefficients():
    cases = [(200, 100), (200, 400), (1000, 100), (1000, 400), (2000, 200)]
    samples_raw = [
        (float(p), float(s), 1e-9 * (2 * p * s + s * s) + 2e-5 * s + 3e-5 * p + 0.02)
        for p, s in cases
    ]
    (_, _, _, d), _, cv_mape = fit_host_cached_prefill(samples_raw)
    assert cv_mape < 1e-4
    assert d == pytest.approx(3e-5, rel=1e-3)

    profile = Profile(**measured(**CACHED))
    records = [
        {
            "target_prefix": p,
            "target_suffix": s,
            "repeat": 0,
            "state": "host_warm",
            "prefix_tokens": p,
            "suffix_tokens": s,
            "seconds": y,
        }
        for (p, s), (_, _, y) in zip(cases, samples_raw, strict=True)
    ]
    fitted, evidence = apply_host_cached_fit(profile, records)
    assert fitted.host_cached_ttft_d == pytest.approx(3e-5, rel=1e-3)
    assert fitted.host_cached_min_prefix_tokens == 200
    assert fitted.host_cached_max_prefix_tokens == 2000
    assert evidence["cv_mape"] < 1e-4
    assert host_cached_evidence_problems(fitted) == []


def test_has_host_kv_tier_detects_offloading_flags_and_sidecar_state():
    assert has_host_kv_tier(None, None) is False
    assert has_host_kv_tier({"launch": {"args": ["--tensor-parallel-size", "1"]}}, None) is False
    assert has_host_kv_tier({"launch": {"args": ["--kv-offloading-size", "64"]}}, None) is True
    assert has_host_kv_tier({"launch": {"args": ["--enable-hierarchical-cache"]}}, None) is True
    assert has_host_kv_tier(None, {"host_known": True, "host_pool": "rack-a"}) is True
    assert (
        has_host_kv_tier(
            None,
            {"host_known": True, "host_groups": [{"group": 0, "identities": ["aa"]}]},
        )
        is True
    )


@pytest.mark.anyio
async def test_probe_host_cached_prefill_verifies_host_residency_before_probing():
    dialect = VllmDialect()
    metrics = VllmMetrics()
    model = "m"
    tokenizer = "fp-1"
    block_size = 4
    host_identities: set[str] = set()
    gpu_identities: set[str] = set()
    last_primer_salt: str | None = None

    def tok_ids(text: str) -> list[int]:
        return [idx + 1 for idx, _ in enumerate(text.split())]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal last_primer_salt
        path = request.url.path
        if path == "/tokenize":
            body = httpx.Response(200).json if False else None
            _ = body
            import json

            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            return httpx.Response(200, json={"tokens": ids, "count": len(ids)})
        if path == "/v1/completions":
            import json

            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            salt = payload.get("cache_salt")
            ns = CacheNamespace(model, tokenizer, None, salt)
            blocks = [b.hex() for b in block_identities(ns, ids[:-1], block_size)]
            if len(ids) <= 40:
                last_primer_salt = salt
                gpu_identities.update(blocks)
            return httpx.Response(
                200,
                json={
                    "choices": [{"text": "ok"}],
                    "usage": {"prompt_tokens": len(ids), "completion_tokens": 1},
                },
            )
        if path == "/v1/residency":
            return httpx.Response(
                200,
                json={
                    "known": True,
                    "reason": "complete",
                    "sequence": 1,
                    "block_size": block_size,
                    "groups": [
                        {
                            "group": 0,
                            "kind": "full_attention",
                            "block_size": block_size,
                            "identities": sorted(gpu_identities),
                        }
                    ],
                    "host_known": True,
                    "host_reason": "complete",
                    "host_block_size": block_size,
                    "host_pool": "local-ram",
                    "host_groups": [
                        {
                            "group": 0,
                            "kind": "full_attention",
                            "block_size": block_size,
                            "pool": "local-ram",
                            "identities": sorted(host_identities),
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async def evict_to_host() -> None:
        host_identities.update(gpu_identities)
        gpu_identities.clear()

    sweep = Sweep(cached_prefix_lens=(8, 16), cached_suffix_lens=(8, 16), cached_repeats=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        samples, reason = await probe_host_cached_prefill(
            client,
            "http://engine:8000",
            "http://sidecar:8010/v1/residency",
            model,
            tokenizer,
            sweep,
            dialect,
            metrics=metrics,
            block_tokens=block_size,
            evict_gpu=evict_to_host,
        )

    assert reason is None
    assert last_primer_salt is not None
    host_samples = [s for s in samples if s["state"] == "host_warm"]
    assert len(host_samples) == 4
    assert all(
        s["prefix_tokens"] > 0 and s["cache_evidence"] == "residency_host" for s in host_samples
    )
