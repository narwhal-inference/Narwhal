"""Profile capacity signatures and normalized per-engine weights for mixed-size fleets."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import fields

from ..profiling.model import Profile
from .prefill import batched_prefill_seconds

# Request shape for sizing splits and weights when profiles lack measured ranges.
REFERENCE_INPUT_TOKENS = 1024
REFERENCE_OUTPUT_TOKENS = 256

_SHAPE_FIELDS = tuple(f.name for f in fields(Profile) if f.name not in ("iid", "generation_digest"))
_CACHE_LIMIT = 64
_SHAPE_CACHE: dict[int, tuple[Profile, tuple[object, ...]]] = {}
_WEIGHT_CACHE: dict[
    tuple[str, tuple[int, ...], float, float],
    tuple[tuple[Profile, ...], dict[str, float]],
] = {}


def profile_shape(profile: Profile) -> tuple[object, ...]:
    """Return a hashable signature of `profile`'s latency model and capacity limits."""
    pid = id(profile)
    cached = _SHAPE_CACHE.get(pid)
    if cached is not None and cached[0] is profile:
        return cached[1]
    if len(_SHAPE_CACHE) >= _CACHE_LIMIT:
        _SHAPE_CACHE.clear()
    shape = tuple(getattr(profile, name) for name in _SHAPE_FIELDS)
    _SHAPE_CACHE[pid] = (profile, shape)
    return shape


def profiles_homogeneous(profiles: Sequence[Profile]) -> bool:
    """Return True when every profile in `profiles` shares one capacity signature."""
    if len(profiles) <= 1:
        return True
    first = profile_shape(profiles[0])
    return all(profile_shape(profile) == first for profile in profiles[1:])


def reference_prompts(profiles: Sequence[Profile]) -> tuple[int, ...] | None:
    """Return prompt lengths for sizing splits and weights, or None for disjoint ranges."""
    shortest = [p.prefill_min_tokens for p in profiles]
    longest = [p.prefill_max_tokens for p in profiles]
    if None in shortest or None in longest:
        return (REFERENCE_INPUT_TOKENS,)
    low = max(n for n in shortest if n is not None)
    high = min(n for n in longest if n is not None)
    if low > high:
        return None
    return tuple(sorted({low, round(math.sqrt(low * high)), high}))


def reference_output(profiles: Sequence[Profile]) -> int:
    """Return a covered reference output length in tokens across `profiles`."""
    lows = [p.decode_min_output_tokens for p in profiles if p.decode_min_output_tokens is not None]
    highs = [p.decode_max_output_tokens for p in profiles if p.decode_max_output_tokens is not None]
    output = max(REFERENCE_OUTPUT_TOKENS, max(lows, default=REFERENCE_OUTPUT_TOKENS))
    if highs:
        ceiling = min(highs)
        if ceiling < output:
            return max(1, ceiling)
    return output


def _cached_weights(
    kind: str,
    profiles: tuple[Profile, ...],
    tpot_s: float,
    correction: float,
) -> dict[str, float] | None:
    key = (kind, tuple(id(p) for p in profiles), tpot_s, correction)
    cached = _WEIGHT_CACHE.get(key)
    if cached is not None and cached[0] == profiles:
        return cached[1]
    return None


def _store_weights(
    kind: str,
    profiles: tuple[Profile, ...],
    tpot_s: float,
    correction: float,
    weights: dict[str, float],
) -> dict[str, float]:
    key = (kind, tuple(id(p) for p in profiles), tpot_s, correction)
    if key not in _WEIGHT_CACHE and len(_WEIGHT_CACHE) >= _CACHE_LIMIT:
        _WEIGHT_CACHE.clear()
    _WEIGHT_CACHE[key] = (profiles, weights)
    return weights


def prefill_weights(profiles: Sequence[Profile]) -> dict[str, float]:
    """Return normalized prefill capacity weights summing to `len(profiles)`."""
    if not profiles:
        return {}
    if len(profiles) == 1 or profiles_homogeneous(profiles):
        return {profile.iid: 1.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("prefill", tup, 0.0, 1.0)
    if cached is not None:
        return cached
    prompts = reference_prompts(tup) or (REFERENCE_INPUT_TOKENS,)
    totals = [0.0] * len(tup)
    valid = 0
    for prompt in prompts:
        times = [batched_prefill_seconds(p, prompt) for p in tup]
        if any(t <= 0.0 for t in times):
            continue
        rates = [1.0 / t for t in times]
        rate_sum = math.fsum(rates)
        if rate_sum <= 0.0:
            continue
        scale = len(tup) / rate_sum
        for idx, rate in enumerate(rates):
            totals[idx] += rate * scale
        valid += 1
    if not valid:
        weights = {p.iid: 1.0 for p in tup}
    else:
        weights = {p.iid: totals[idx] / valid for idx, p in enumerate(tup)}
    return _store_weights("prefill", tup, 0.0, 1.0, weights)


def decode_token_weights(
    profiles: Sequence[Profile], tpot_s: float, *, correction: float = 1.0
) -> dict[str, float]:
    """Return normalized decode KV token capacity weights summing to `len(profiles)`."""
    if not profiles:
        return {}
    if len(profiles) == 1 or profiles_homogeneous(profiles):
        return {profile.iid: 1.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("decode_tokens", tup, tpot_s, correction)
    if cached is not None:
        return cached
    budget = tpot_s / correction if correction > 0.0 else tpot_s
    caps = [p.max_tokens(budget, 1) for p in tup]
    if all(0.0 < cap < math.inf for cap in caps):
        cap_sum = math.fsum(caps)
        scale = len(tup) / cap_sum
        weights = {p.iid: cap * scale for p, cap in zip(tup, caps, strict=True)}
    else:
        weights = {p.iid: 1.0 for p in tup}
    return _store_weights("decode_tokens", tup, tpot_s, correction, weights)


def decode_weights(
    profiles: Sequence[Profile], tpot_s: float, *, correction: float = 1.0
) -> dict[str, float]:
    """Return normalized decode throughput capacity weights summing to `len(profiles)`."""
    if not profiles:
        return {}
    if len(profiles) == 1 or profiles_homogeneous(profiles):
        return {profile.iid: 1.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("decode", tup, tpot_s, correction)
    if cached is not None:
        return cached
    prompts = reference_prompts(tup) or (REFERENCE_INPUT_TOKENS,)
    output_len = reference_output(tup)
    totals = [0.0] * len(tup)
    valid = 0
    for prompt in prompts:
        context = prompt + output_len / 2.0
        rates = [p.decode_rps(tpot_s, context, output_len, correction=correction) for p in tup]
        if any(rate <= 0.0 for rate in rates):
            continue
        rate_sum = math.fsum(rates)
        if rate_sum <= 0.0:
            continue
        scale = len(tup) / rate_sum
        for idx, rate in enumerate(rates):
            totals[idx] += rate * scale
        valid += 1
    if not valid:
        weights = decode_token_weights(tup, tpot_s, correction=correction)
    else:
        weights = {p.iid: totals[idx] / valid for idx, p in enumerate(tup)}
    return _store_weights("decode", tup, tpot_s, correction, weights)
