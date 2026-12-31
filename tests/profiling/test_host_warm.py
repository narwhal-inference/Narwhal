"""Tests for host-RAM warm prefill profile validation, fitting, and probing."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.profiling.fitting import fit_host_cached_prefill
from narwhal.profiling.model import (
    HOST_CACHED_PROFILE_FIELDS,
    Profile,
    host_cached_evidence_problems,
    profile_row,
)
from narwhal.profiling.probe.offline import refit_saved_prefill
from narwhal.profiling.probe.sweep import Sweep
from narwhal.profiling.probe.warm import (
    apply_host_cached_fit,
    has_host_kv_tier,
    probe_host_cached_prefill,
)
from narwhal.profiling.store import ProfileStore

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
    model = "m"
    tokenizer = "fp-1"
    block_size = 4
    host_identities: set[str] = set()
    gpu_identities: set[str] = set()
    last_primer_salt: str | None = None
    sidecar_auth_headers: list[str | None] = []

    def tok_ids(text: str) -> list[int]:
        return [hash(word) & 0x7FFF_FFFF for word in text.split()]

    def engine_handler(request: httpx.Request) -> httpx.Response:
        nonlocal last_primer_salt
        path = request.url.path
        if path == "/tokenize":
            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            return httpx.Response(200, json={"tokens": ids, "count": len(ids)})
        if path == "/v1/completions":
            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            salt = payload.get("cache_salt")
            # OffloadingConnector omits cache_salt from CPU BlockStored events, so host
            # identities always index under salt=None while GPU identities include salt.
            gpu_ns = CacheNamespace(model, tokenizer, None, salt)
            host_ns = CacheNamespace(model, tokenizer, None, None)
            gpu_blocks = [b.hex() for b in block_identities(gpu_ns, ids[:-1], block_size)]
            host_blocks = [b.hex() for b in block_identities(host_ns, ids[:-1], block_size)]
            if len(ids) <= 40:
                last_primer_salt = salt
                gpu_identities.update(gpu_blocks)
                host_identities.update(host_blocks)
            return httpx.Response(
                200,
                json={
                    "choices": [{"text": "ok"}],
                    "usage": {"prompt_tokens": len(ids), "completion_tokens": 1},
                },
            )
        return httpx.Response(404)

    def sidecar_handler(request: httpx.Request) -> httpx.Response:
        sidecar_auth_headers.append(request.headers.get("authorization"))
        if request.url.path == "/v1/residency":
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
        gpu_identities.clear()

    sweep = Sweep(cached_prefix_lens=(8, 16), cached_suffix_lens=(8, 16), cached_repeats=1)
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(engine_handler),
            headers={"authorization": "Bearer secret-engine-key"},
        ) as engine_client,
        httpx.AsyncClient(transport=httpx.MockTransport(sidecar_handler)) as residency_client,
    ):
        samples, reason = await probe_host_cached_prefill(
            engine_client,
            "http://engine:8000",
            "http://sidecar:8010/v1/residency",
            model,
            tokenizer,
            sweep,
            dialect,
            residency_client=residency_client,
            block_tokens=block_size,
            evict_gpu=evict_to_host,
        )

    assert reason is None
    assert last_primer_salt is None
    assert sidecar_auth_headers
    assert all(h is None for h in sidecar_auth_headers)
    host_samples = [s for s in samples if s["state"] == "host_warm"]
    assert len(host_samples) == 4
    assert all(
        s["prefix_tokens"] > 0 and s["cache_evidence"] == "residency_host" for s in host_samples
    )


@pytest.mark.anyio
async def test_probe_host_cached_prefill_default_evict_flushes_gpu_lru_without_cache_salt():
    dialect = VllmDialect()
    model = "m"
    tokenizer = "fp-1"
    block_size = 4
    gpu_lru: list[str] = []
    host_identities: set[str] = set()
    gpu_cap_blocks = 16

    def tok_ids(text: str) -> list[int]:
        return [hash(word) & 0x7FFF_FFFF for word in text.split()]

    def engine_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/tokenize":
            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            return httpx.Response(200, json={"tokens": ids, "count": len(ids)})
        if path == "/v1/completions":
            payload = json.loads(request.content)
            assert "cache_salt" not in payload
            ids = tok_ids(payload["prompt"])
            ns = CacheNamespace(model, tokenizer, None, None)
            for blk in (b.hex() for b in block_identities(ns, ids[:-1], block_size)):
                if blk in gpu_lru:
                    gpu_lru.remove(blk)
                gpu_lru.append(blk)
                host_identities.add(blk)
                while len(gpu_lru) > gpu_cap_blocks:
                    gpu_lru.pop(0)
            return httpx.Response(
                200,
                json={
                    "choices": [{"text": "ok"}],
                    "usage": {"prompt_tokens": len(ids), "completion_tokens": 1},
                },
            )
        return httpx.Response(404)

    def sidecar_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/residency":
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
                            "identities": list(gpu_lru),
                        }
                    ],
                    "host_known": True,
                    "host_reason": "complete",
                    "host_block_size": block_size,
                    "host_groups": [
                        {
                            "group": 0,
                            "kind": "full_attention",
                            "block_size": block_size,
                            "identities": sorted(host_identities),
                        }
                    ],
                },
            )
        return httpx.Response(404)

    sweep = Sweep(cached_prefix_lens=(8,), cached_suffix_lens=(8,), cached_repeats=2)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(engine_handler)) as engine_client,
        httpx.AsyncClient(transport=httpx.MockTransport(sidecar_handler)) as residency_client,
    ):
        samples, reason = await probe_host_cached_prefill(
            engine_client,
            "http://engine:8000",
            "http://sidecar:8010/v1/residency",
            model,
            tokenizer,
            sweep,
            dialect,
            residency_client=residency_client,
            block_tokens=block_size,
            max_model_len=96,
            kv_capacity_tokens=gpu_cap_blocks * block_size,
        )

    assert reason is None
    assert len([s for s in samples if s["state"] == "host_warm"]) == 2


@pytest.mark.anyio
async def test_probe_host_cached_prefill_bounds_filler_and_controls_to_max_model_len():
    dialect = VllmDialect()
    model = "m"
    tokenizer = "fp-1"
    block_size = 4
    max_model_len = 64
    gpu_lru: list[str] = []
    host_identities: set[str] = set()
    gpu_cap_blocks = 8

    def tok_ids(text: str) -> list[int]:
        out: list[int] = []
        for idx, word in enumerate(text.split()):
            base = (hash(word) & 0x7FFF_0000) + 1
            if word.startswith(("he-", "hc-")):
                out.extend(base + i for i in range(15))
            elif idx == len(text.split()) - 1 and word != "benchmark":
                out.extend((base, base + 1, base + 2))
            else:
                out.append(base)
        return out

    def engine_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/tokenize":
            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            return httpx.Response(200, json={"tokens": ids, "count": len(ids)})
        if path == "/v1/completions":
            payload = json.loads(request.content)
            ids = tok_ids(payload["prompt"])
            if len(ids) + int(payload.get("max_tokens", 1)) > max_model_len:
                return httpx.Response(400, json={"error": "exceeds max_model_len"})
            ns = CacheNamespace(model, tokenizer, None, None)
            for blk in (b.hex() for b in block_identities(ns, ids[:-1], block_size)):
                if blk in gpu_lru:
                    gpu_lru.remove(blk)
                gpu_lru.append(blk)
                host_identities.add(blk)
                while len(gpu_lru) > gpu_cap_blocks:
                    gpu_lru.pop(0)
            return httpx.Response(
                200,
                json={
                    "choices": [{"text": "ok"}],
                    "usage": {"prompt_tokens": len(ids), "completion_tokens": 1},
                },
            )
        return httpx.Response(404)

    def sidecar_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/residency":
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
                            "identities": list(gpu_lru),
                        }
                    ],
                    "host_known": True,
                    "host_reason": "complete",
                    "host_block_size": block_size,
                    "host_groups": [
                        {
                            "group": 0,
                            "kind": "full_attention",
                            "block_size": block_size,
                            "identities": sorted(host_identities),
                        }
                    ],
                },
            )
        return httpx.Response(404)

    sweep = Sweep(cached_prefix_lens=(8,), cached_suffix_lens=(8, 44), cached_repeats=1)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(engine_handler)) as engine_client,
        httpx.AsyncClient(transport=httpx.MockTransport(sidecar_handler)) as residency_client,
    ):
        samples, reason = await probe_host_cached_prefill(
            engine_client,
            "http://engine:8000",
            "http://sidecar:8010/v1/residency",
            model,
            tokenizer,
            sweep,
            dialect,
            residency_client=residency_client,
            block_tokens=block_size,
            max_model_len=max_model_len,
            kv_capacity_tokens=gpu_cap_blocks * block_size,
        )

    assert reason is None
    host_samples = [s for s in samples if s["state"] == "host_warm"]
    assert len(host_samples) == 1
    assert host_samples[0]["target_suffix"] == 8


def test_apply_host_cached_fit_rejects_monotonicity_violations_and_overlap_check():
    profile = Profile(**measured("e0", **CACHED))
    faster_than_gpu: list[dict[str, object]] = [
        {
            "target_prefix": p,
            "target_suffix": s,
            "repeat": 0,
            "state": "host_warm",
            "prefix_tokens": p,
            "suffix_tokens": s,
            "seconds": 0.001 + 1e-7 * s,
        }
        for p in (500, 2000, 5000)
        for s in (100, 500, 1000)
    ]
    with pytest.raises(ValueError, match="faster than GPU-cached"):
        apply_host_cached_fit(profile, faster_than_gpu)

    disjoint_upper = Profile(
        **measured(
            "e0",
            **CACHED,
            host_cached_ttft_a=1e-10,
            host_cached_ttft_b=1e-6,
            host_cached_ttft_c=0.001,
            host_cached_ttft_d=1e-7,
            host_cached_cv_mape=0.02,
            host_cached_min_prefix_tokens=500,
            host_cached_max_prefix_tokens=6000,
            host_cached_min_suffix_tokens=20,
            host_cached_max_suffix_tokens=1000,
        )
    )
    problems = host_cached_evidence_problems(disjoint_upper)
    assert any("faster than GPU-cached" in line for line in problems)


def test_refit_saved_prefill_refits_host_cached_samples(tmp_path):
    profile = Profile(**measured("e0", **CACHED))
    records: list[dict[str, object]] = []
    for p in (500, 2000, 4000):
        for s in (100, 500, 1000):
            sec = 1e-9 * (2 * p * s + s * s) + 2e-5 * s + 2.5e-5 * p + 0.015
            records.append(
                {
                    "target_prefix": p,
                    "target_suffix": s,
                    "repeat": 0,
                    "state": "host_warm",
                    "prefix_tokens": p,
                    "suffix_tokens": s,
                    "seconds": sec,
                }
            )
    source = tmp_path / "src.samples.json"
    source.write_text(
        json.dumps(
            {
                "method_version": 3,
                "engines": {
                    "e0": {
                        "profile": profile_row(profile),
                        "generation_evidence": {"process_digest": "sha256:" + "0" * 64},
                        "prefill": [[500, 0.12], [1000, 0.22], [2000, 0.44], [4000, 0.96]],
                        "host_cached_prefill": {"samples": records},
                    }
                },
            }
        )
    )
    out_store = tmp_path / "out.profiles.json"
    assert refit_saved_prefill(source, out_store, {"e0"}) == 0
    reloaded = ProfileStore(out_store).get("e0")
    assert reloaded is not None
    assert reloaded.host_cached_ttft_d is not None
    assert host_cached_evidence_problems(reloaded) == []
