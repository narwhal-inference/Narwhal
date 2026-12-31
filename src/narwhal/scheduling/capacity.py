"""Profile capacity signatures and normalized per-engine weights for mixed-size fleets."""

from __future__ import annotations

import math
from collections.abc import Sequence

from ..profiling.model import Profile
from ..profiling.model import has_decode_model as has_decode_model
from ..profiling.model import has_prefill_model as has_prefill_model
from ..profiling.model import profile_shape as profile_shape
from ..profiling.model import profiles_homogeneous as profiles_homogeneous
from .prefill import batched_prefill_seconds

# Request shape for sizing splits and weights when profiles lack measured ranges.
REFERENCE_INPUT_TOKENS = 1024
REFERENCE_OUTPUT_TOKENS = 256

_CACHE_LIMIT = 64
_WEIGHT_CACHE: dict[
    tuple[str, tuple[int, ...], float, float],
    tuple[tuple[Profile, ...], dict[str, float]],
] = {}


def reference_prompts(profiles: Sequence[Profile]) -> tuple[int, ...] | None:
    """Return prompt lengths for sizing splits and weights, or None for disjoint ranges."""
    prefill = [p for p in profiles if has_prefill_model(p)]
    source = prefill or profiles
    if not source:
        return (REFERENCE_INPUT_TOKENS,)
    shortest = [p.prefill_min_tokens for p in source]
    longest = [p.prefill_max_tokens for p in source]
    if None in shortest or None in longest:
        return (REFERENCE_INPUT_TOKENS,)
    low = max(n for n in shortest if n is not None)
    high = min(n for n in longest if n is not None)
    if low > high:
        return None
    return tuple(sorted({low, round(math.sqrt(low * high)), high}))


def reference_output(profiles: Sequence[Profile]) -> int:
    """Return a covered reference output length in tokens across `profiles`."""
    decode = [p for p in profiles if has_decode_model(p)]
    source = decode or profiles
    lows = [p.decode_min_output_tokens for p in source if p.decode_min_output_tokens is not None]
    highs = [p.decode_max_output_tokens for p in source if p.decode_max_output_tokens is not None]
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
    """Return normalized prefill capacity weights summing to the prefill-capable count."""
    if not profiles:
        return {}
    capable = tuple(p for p in profiles if has_prefill_model(p))
    if not capable:
        return {profile.iid: 0.0 for profile in profiles}
    if len(capable) == 1 or profiles_homogeneous(capable):
        return {profile.iid: 1.0 if has_prefill_model(profile) else 0.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("prefill", tup, 0.0, 1.0)
    if cached is not None:
        return cached
    prompts = reference_prompts(capable) or (REFERENCE_INPUT_TOKENS,)
    totals = [0.0] * len(capable)
    valid = 0
    for prompt in prompts:
        times = [batched_prefill_seconds(p, prompt) for p in capable]
        if any(t <= 0.0 for t in times):
            continue
        rates = [1.0 / t for t in times]
        rate_sum = math.fsum(rates)
        if rate_sum <= 0.0:
            continue
        scale = len(capable) / rate_sum
        for idx, rate in enumerate(rates):
            totals[idx] += rate * scale
        valid += 1
    if not valid:
        capable_weights = {p.iid: 1.0 for p in capable}
    else:
        capable_weights = {p.iid: totals[idx] / valid for idx, p in enumerate(capable)}
    weights = {p.iid: capable_weights.get(p.iid, 0.0) for p in tup}
    return _store_weights("prefill", tup, 0.0, 1.0, weights)


def decode_token_weights(
    profiles: Sequence[Profile], tpot_s: float, *, correction: float = 1.0
) -> dict[str, float]:
    """Return normalized decode KV token weights summing to the decode-capable count."""
    if not profiles:
        return {}
    capable = tuple(p for p in profiles if has_decode_model(p))
    if not capable:
        return {profile.iid: 0.0 for profile in profiles}
    if len(capable) == 1 or profiles_homogeneous(capable):
        return {profile.iid: 1.0 if has_decode_model(profile) else 0.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("decode_tokens", tup, tpot_s, correction)
    if cached is not None:
        return cached
    budget = tpot_s / correction if correction > 0.0 else tpot_s
    caps = [p.max_tokens(budget, 1) for p in capable]
    if all(0.0 < cap < math.inf for cap in caps):
        cap_sum = math.fsum(caps)
        scale = len(capable) / cap_sum
        capable_weights = {p.iid: cap * scale for p, cap in zip(capable, caps, strict=True)}
    else:
        capable_weights = {p.iid: 1.0 for p in capable}
    weights = {p.iid: capable_weights.get(p.iid, 0.0) for p in tup}
    return _store_weights("decode_tokens", tup, tpot_s, correction, weights)


def decode_weights(
    profiles: Sequence[Profile], tpot_s: float, *, correction: float = 1.0
) -> dict[str, float]:
    """Return normalized decode throughput weights summing to the decode-capable count."""
    if not profiles:
        return {}
    capable = tuple(p for p in profiles if has_decode_model(p))
    if not capable:
        return {profile.iid: 0.0 for profile in profiles}
    if len(capable) == 1 or profiles_homogeneous(capable):
        return {profile.iid: 1.0 if has_decode_model(profile) else 0.0 for profile in profiles}
    tup = tuple(profiles)
    cached = _cached_weights("decode", tup, tpot_s, correction)
    if cached is not None:
        return cached
    prompts = reference_prompts(tup) or (REFERENCE_INPUT_TOKENS,)
    output_len = reference_output(capable)
    totals = [0.0] * len(capable)
    valid = 0
    for prompt in prompts:
        context = prompt + output_len / 2.0
        rates = [p.decode_rps(tpot_s, context, output_len, correction=correction) for p in capable]
        if any(rate <= 0.0 for rate in rates):
            continue
        rate_sum = math.fsum(rates)
        if rate_sum <= 0.0:
            continue
        scale = len(capable) / rate_sum
        for idx, rate in enumerate(rates):
            totals[idx] += rate * scale
        valid += 1
    if not valid:
        weights = decode_token_weights(tup, tpot_s, correction=correction)
    else:
        capable_weights = {p.iid: totals[idx] / valid for idx, p in enumerate(capable)}
        weights = {p.iid: capable_weights.get(p.iid, 0.0) for p in tup}
    return _store_weights("decode", tup, tpot_s, correction, weights)
