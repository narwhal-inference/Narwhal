"""Single-engine profiling sweep across prefill, decode, and prefix-cache phases."""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

from ...engines.dialect import EngineDialect
from ...engines.metrics import EngineMetrics
from ...types import Role
from ..fitting import (
    CACHED_FIT_MIN_CASES,
    cached_fit_possible,
    decode_cross_validation_mape,
    decode_mape,
    fit_decode_plane,
    fit_prefill_queue,
    fit_prefill_samples,
    fit_prefill_slowdown,
)
from ..model import Profile
from .decode import probe_decode, probe_prefill_share
from .engine import cache_block_tokens, kv_capacity, prefix_cache_hits
from .prefill import probe_prefill, probe_prefill_queue
from .prime import prime_engine
from .sweep import PREFILL_QUEUE_PROMPTS, Sweep, queue_lengths, warm_cases
from .warm import (
    apply_cached_fit,
    apply_host_cached_fit,
    probe_cached_prefill,
    probe_host_cached_prefill,
)


def prefill_fields(
    coefficients: tuple[float, float, float, float | None], block_tokens: int | None
) -> dict[str, Any]:
    """Map cold-prefill `coefficients` and `block_tokens` to `Profile` fields."""
    a, b, c, split = coefficients
    return {
        "ttft_a": a,
        "ttft_b": b,
        "ttft_c": c,
        "ttft_block_tokens": None if split is None else block_tokens,
        "ttft_split": split,
    }


async def _require_cold(
    client: httpx.AsyncClient,
    iid: str,
    url: str,
    metrics: EngineMetrics,
    before: int | None,
    timeout_s: float | None,
    evidence: dict[str, object] | None,
) -> None:
    """Raise RuntimeError when the engine served prefix-cache hits during cold profiling."""
    after = await prefix_cache_hits(client, url, metrics, timeout_s or 30.0)
    hit_tokens = None if before is None or after is None or after < before else after - before
    if evidence is not None:
        evidence["prefix_cache_hit_tokens"] = hit_tokens
    if hit_tokens:
        raise RuntimeError(
            f"{iid} served {hit_tokens} prompt tokens from its prefix cache during cold "
            "profiling; reserve the engine for profiling and repeat the sweep"
        )


@dataclass(frozen=True)
class KeptPrefill:
    """Cold and cached prefill samples retained across a decode remeasurement."""

    prefill: list[tuple[float, float]]
    block_tokens: int | None
    cached: list[dict[str, Any]]
    cached_reason: str | None
    queue: list[tuple[float, float, float]] | None = None
    host_cached: list[dict[str, Any]] = field(default_factory=list)
    host_cached_reason: str | None = None


def covered_decode_requests(decode: list[tuple[float, float, float]]) -> float:
    """Return the request count from the decode sample with the largest KV batch."""
    return max(decode, key=lambda row: (row[1], row[0]))[0]


async def queue_samples(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    sweep: Sweep,
    chars_per_token: float,
    observation_timeout_s: float | None,
    cold: Callable[[], Awaitable[int | None]],
    lengths: tuple[int, ...],
    *,
    count: int = PREFILL_QUEUE_PROMPTS,
) -> list[tuple[float, float, float]] | None:
    """Measure concurrent prefill bursts, or return None on failure or prefix-cache hits."""
    if not lengths:
        print("    prefill queue left unmeasured: a burst does not fit the KV cache")
        return None
    failure: BaseException | None = None
    try:
        samples = await probe_prefill_queue(
            client,
            url,
            model,
            dialect,
            lengths,
            count=count,
            repeats=sweep.prefill_repeats,
            chars_per_token=chars_per_token,
            observation_timeout_s=observation_timeout_s,
        )
    except* (RuntimeError, httpx.HTTPError) as group:
        failure = group.exceptions[0]
    if failure is not None:
        print(f"    prefill queue left unmeasured: {failure}")
        return None
    hits = await cold()
    if hits:
        print(f"    prefill queue left unmeasured: {hits} prompt tokens came from the prefix cache")
        return None
    return samples


def queue_terms(
    profile: Profile,
    samples: list[tuple[float, float, float]] | None,
    evidence: dict[str, object] | None = None,
    note: dict[str, object] | None = None,
) -> Profile:
    """Attach fitted burst queue overhead terms to `profile` when `samples` fit."""
    unfitted = replace(profile, ttft_queue_b=None, ttft_queue_c=None)
    record: dict[str, object]
    fitted: Profile
    if samples is None:
        record = {"samples": [], "reason": "no burst was measured"}
        fitted = unfitted
    else:
        try:
            per_token, per_prompt = fit_prefill_queue(samples, profile.prefill_time, profile.ttft_c)
        except ValueError as exc:
            print(f"    prefill queue left unfitted: {exc}")
            record = {"samples": samples, "reason": str(exc)}
            fitted = unfitted
        else:
            record = {"samples": samples, "queue_b": per_token, "queue_c": per_prompt}
            print(
                f"    prefill queue adds {per_prompt * 1000:.1f} ms and {per_token * 1e6:.2f} us "
                "per token for each queued prompt"
            )
            fitted = replace(profile, ttft_queue_b=per_token, ttft_queue_c=per_prompt)
    if evidence is not None:
        evidence["prefill_queue"] = {**record, **(note or {})}
    return fitted


async def profile_instance(
    client: httpx.AsyncClient,
    iid: str,
    url: str,
    model: str,
    dialect: EngineDialect,
    sweep: Sweep | None = None,
    chars_per_token: float = 3.8,
    *,
    metrics: EngineMetrics,
    evidence: dict[str, object] | None = None,
    max_model_len: int | None = None,
    observation_timeout_s: float | None = None,
    roles: Callable[[Role], Awaitable[None]] | None = None,
    prefill_on_decode: bool = False,
    kept: KeptPrefill | None = None,
    max_num_seqs: int | None = None,
    data_parallel: int = 1,
    host_residency_url: str | None = None,
    host_residency_client: httpx.AsyncClient | None = None,
    host_tokenizer: str | None = None,
    host_tier_enabled: bool = False,
    fixed_role: Role | None = None,
) -> tuple[Profile, KeptPrefill]:
    """Run cold-prefill, decode, and warm-prefill sweeps on `url` and fit a `Profile`."""
    dp = max(1, data_parallel)
    seconds: dict[str, float] = {}
    if evidence is not None:
        evidence["seconds"] = seconds
        if fixed_role is not None:
            evidence["fixed_role"] = fixed_role.value
    started = time.monotonic()

    def lap(phase: str) -> None:
        nonlocal started
        now = time.monotonic()
        seconds[phase] = round(seconds.get(phase, 0.0) + now - started, 3)
        started = now

    async def serve_as(role: Role) -> None:
        nonlocal started
        if roles is not None:
            switching = time.monotonic()
            await roles(role)
            spent = time.monotonic() - switching
            seconds["role_switch"] = round(seconds.get("role_switch", 0.0) + spent, 3)
            started += spent

    s = sweep or Sweep()
    print(f"  {iid}")
    measure_prefill = fixed_role is not Role.DECODE
    measure_decode = fixed_role is not Role.PREFILL
    if s.warmup_requests and kept is None:
        warm_input = min(s.prefill_lens)
        if max_model_len is not None:
            warm_input = max(1, min(warm_input, max_model_len - s.decode_tokens - 1))
        warmup_roles = (fixed_role,) if fixed_role is not None else (Role.PREFILL, Role.DECODE)
        for role in warmup_roles:
            await serve_as(role)
            await prime_engine(
                client,
                url,
                model,
                dialect,
                s.warmup_requests,
                warm_input,
                s.decode_tokens,
                chars_per_token,
                observation_timeout_s,
            )
        print(f"    warm-up: {len(warmup_roles) * s.warmup_requests} discarded requests")
        lap("warmup")
    hits_before = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
    prefill: list[tuple[float, float]] = []
    queue: list[tuple[float, float, float]] | None = None
    burst_note: dict[str, object] | None = None
    prefill_fit: tuple[float, float, float, float | None] = (0.0, 0.0, 0.0, None)
    if not measure_prefill:
        block_tokens = await cache_block_tokens(client, url, metrics, observation_timeout_s or 30.0)
        if evidence is not None:
            evidence["prefill"] = []
        print("    prefill skipped: engine role is fixed to decode")
    elif kept is None:
        block_tokens = await cache_block_tokens(client, url, metrics, observation_timeout_s or 30.0)
        await serve_as(Role.PREFILL)
        prefill = await probe_prefill(
            client,
            url,
            model,
            dialect,
            s.prefill_lens,
            s.prefill_repeats,
            chars_per_token,
            max_model_len,
            observation_timeout_s,
        )
        if evidence is not None:
            evidence["prefill"] = prefill
        await _require_cold(client, iid, url, metrics, hits_before, observation_timeout_s, evidence)
        burst_hits = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)

        async def burst_cache_hits() -> int | None:
            after = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
            if burst_hits is None or after is None or after < burst_hits:
                return None
            return after - burst_hits

        burst_kv = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
        lengths = queue_lengths(s, burst_kv, block_tokens, data_parallel=dp)
        burst_note = {
            "lengths": list(lengths),
            "kv_capacity_tokens": burst_kv,
        }
        queue = await queue_samples(
            client,
            url,
            model,
            dialect,
            s,
            chars_per_token,
            observation_timeout_s,
            burst_cache_hits,
            lengths,
            count=PREFILL_QUEUE_PROMPTS * dp,
        )
        hits_before = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
        lap("prefill")
    else:
        block_tokens, prefill, queue = kept.block_tokens, kept.prefill, kept.queue
        burst_note = None
        print("    prefill and cached prefill kept from the rejected measurement")
        if evidence is not None:
            evidence.update(prefill=prefill, kept_prefill=True)
    if measure_prefill:
        prefill_fit, representatives, prefill_fit_mape = fit_prefill_samples(prefill, block_tokens)
        split = prefill_fit[3]
        split_note = (
            f"; split step {split * 1000:.1f} ms past {block_tokens}" if split is not None else ""
        )
        print(f"    prefill median fit MAPE {prefill_fit_mape:.1%}{split_note}")
        if evidence is not None:
            evidence.update(
                prefill_fit_points=representatives,
                prefill_fit_mape=prefill_fit_mape,
                prefill_block_tokens=block_tokens,
            )
    decode_intervals: list[dict[str, object]] = []
    decode_skipped: list[dict[str, object]] = []
    decode: list[tuple[float, float, float]] = []
    capacity: int | None = None
    if measure_decode:
        await serve_as(Role.DECODE)
        capacity = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
        decode = await probe_decode(
            client,
            url,
            model,
            dialect,
            s.decode_concurrency,
            s.decode_tokens,
            chars_per_token,
            s.decode_input_lens,
            evidence=decode_intervals,
            max_model_len=max_model_len,
            repeats=s.decode_repeats,
            observation_timeout_s=observation_timeout_s,
            kv_capacity_tokens=capacity,
            block_tokens=block_tokens,
            skipped=decode_skipped,
            max_num_seqs=max_num_seqs,
            data_parallel=dp,
        )
        lap("decode")
        if evidence is not None:
            evidence.update(decode=decode, decode_intervals=decode_intervals)
            if decode_skipped:
                evidence["decode_skipped"] = decode_skipped
        await _require_cold(client, iid, url, metrics, hits_before, observation_timeout_s, evidence)
    else:
        capacity = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
        if evidence is not None:
            evidence["decode"] = []
        print("    decode skipped: engine role is fixed to prefill")
    decode_tokens_used = [
        used for row in decode_intervals if isinstance(used := row.get("tokens"), int)
    ]
    cached: list[dict[str, Any]] = []
    reason: str | None
    cases = warm_cases(s, max_model_len)
    if not measure_prefill:
        reason = "engine role is fixed to decode"
    elif kept is not None:
        cached, reason = kept.cached, kept.cached_reason
    elif hits_before is None:
        reason = "engine exports no prefix-cache hit counter"
    elif not cached_fit_possible(cases):
        reason = (
            f"the warm sweep has {len(cases)} cases within the engine context; a warm fit needs "
            f"two prefix lengths, two suffix lengths and {CACHED_FIT_MIN_CASES} cases"
        )
    else:
        await serve_as(Role.PREFILL)
        cached, reason = await probe_cached_prefill(
            client,
            url,
            model,
            s,
            dialect,
            metrics=metrics,
            observation_timeout_s=observation_timeout_s,
            max_model_len=max_model_len,
            block_tokens=block_tokens,
        )
        lap("cached_prefill")
    host_cached: list[dict[str, Any]] = []
    host_reason: str | None = None
    if not measure_prefill:
        pass
    elif kept is not None:
        host_cached, host_reason = list(kept.host_cached), kept.host_cached_reason
    elif host_tier_enabled and host_residency_url and host_tokenizer:
        if not cached_fit_possible(cases):
            host_reason = (
                f"the host-warm sweep has {len(cases)} cases within the engine context; a host "
                f"warm fit needs two prefix lengths, two suffix lengths and "
                f"{CACHED_FIT_MIN_CASES} cases"
            )
        else:
            await serve_as(Role.PREFILL)
            host_cached, host_reason = await probe_host_cached_prefill(
                client,
                url,
                host_residency_url,
                model,
                host_tokenizer,
                s,
                dialect,
                residency_client=host_residency_client,
                observation_timeout_s=observation_timeout_s,
                max_model_len=max_model_len,
                block_tokens=block_tokens,
                kv_capacity_tokens=capacity,
            )
            lap("host_cached_prefill")
    if capacity is None:
        capacity = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
    prefill_min = math.floor(min(row[0] for row in prefill)) if prefill else None
    longest_prefill = math.ceil(max(row[0] for row in prefill)) if prefill else None
    if measure_decode:
        slope, request_slope, intercept = fit_decode_plane(decode)
        coefficients = (slope, request_slope, intercept)
        decode_min_requests = max(1, math.ceil(min(row[0] for row in decode)))
        decode_max_requests = max(1, math.floor(covered_decode_requests(decode)))
        decode_min_kv_tokens = max(1, math.ceil(min(row[1] for row in decode)))
        decode_max_kv_tokens = max(1, math.floor(max(row[1] for row in decode)))
        fit_mape = decode_mape(decode, coefficients)
        cv_mape = decode_cross_validation_mape(decode)
    else:
        slope, request_slope, intercept = 0.0, 0.0, 0.0
        decode_min_requests = 1
        decode_max_requests = max(2, max_num_seqs or 2)
        decode_min_kv_tokens = 1
        decode_max_kv_tokens = (
            capacity if capacity is not None and capacity >= 2 else (capacity or 2)
        )
        fit_mape = 0.0
        cv_mape = 0.0
    profile = Profile(
        iid=iid,
        **prefill_fields(prefill_fit, block_tokens),
        tpot_slope=slope,
        tpot_intercept=intercept,
        kv_capacity_tokens=capacity,
        tpot_request_slope=request_slope,
        decode_min_requests=decode_min_requests,
        decode_max_requests=decode_max_requests,
        decode_min_kv_tokens=decode_min_kv_tokens,
        decode_max_kv_tokens=decode_max_kv_tokens,
        decode_fit_mape=fit_mape,
        decode_cv_mape=cv_mape,
        prefill_min_tokens=prefill_min,
        prefill_max_tokens=longest_prefill,
        decode_min_output_tokens=1,
        decode_max_output_tokens=max(decode_tokens_used, default=s.decode_tokens),
    )
    if measure_prefill:
        profile = queue_terms(profile, queue, evidence, burst_note)
    lap("fits")
    if prefill_on_decode and fixed_role is None and longest_prefill is not None:
        await serve_as(Role.DECODE)
        share_samples: list[dict[str, object]] = []
        try:
            runs = await probe_prefill_share(
                client,
                url,
                model,
                dialect,
                profile,
                longest_prefill,
                chars_per_token=chars_per_token,
                max_model_len=max_model_len,
                observation_timeout_s=observation_timeout_s,
                evidence=share_samples,
            )
            slowdown, max_share = fit_prefill_slowdown(runs)
        except (ValueError, RuntimeError, httpx.HTTPError) as exc:
            print(f"    prefill share left unfitted: {exc}")
            if evidence is not None:
                evidence["prefill_share"] = {"samples": share_samples, "reason": str(exc)}
        else:
            if evidence is not None:
                evidence["prefill_share"] = {
                    "samples": share_samples,
                    "slowdown": slowdown,
                    "max_share": max_share,
                }
            print(f"    prefill share slowdown {slowdown:.2f} up to share {max_share:.2f}")
            profile = replace(
                profile, decode_prefill_slowdown=slowdown, decode_prefill_max_share=max_share
            )
        lap("prefill_share")
    print("    seconds: " + ", ".join(f"{phase} {value:.1f}" for phase, value in seconds.items()))
    measured = KeptPrefill(prefill, block_tokens, cached, reason, queue, host_cached, host_reason)
    try:
        if reason is not None:
            raise ValueError(reason)
        profile, fit = apply_cached_fit(profile, cached)
    except ValueError as exc:
        print(f"    cached prefill kept cold: {exc}")
        if evidence is not None:
            evidence["cached_prefill"] = {"samples": cached, "reason": str(exc)}
    else:
        if evidence is not None:
            evidence["cached_prefill"] = {"samples": cached, **fit}
        print(
            f"    cached prefill held-out MAPE {fit['cv_mape']:.1%}; "
            f"suffix-on-cold-curve MAPE {fit['suffix_on_cold_curve_mape']:.1%}"
        )
    if host_tier_enabled or host_cached or host_reason is not None:
        try:
            if host_reason is not None:
                raise ValueError(host_reason)
            profile, host_fit = apply_host_cached_fit(profile, host_cached)
        except ValueError as exc:
            print(f"    host-cached prefill omitted: {exc}")
            if evidence is not None:
                evidence["host_cached_prefill"] = {"samples": host_cached, "reason": str(exc)}
        else:
            if evidence is not None:
                evidence["host_cached_prefill"] = {"samples": host_cached, **host_fit}
            print(f"    host-cached prefill held-out MAPE {host_fit['cv_mape']:.1%}")
    return profile, measured
