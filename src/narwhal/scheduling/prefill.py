"""Prefill time predictions from engine profiles."""

from __future__ import annotations

from collections.abc import Iterable

from ..profiling.model import Profile
from ..types import Instance, Request

__all__ = [
    "appended_prefill_seconds",
    "batched_prefill_seconds",
    "prefill_seconds",
    "prefill_terms",
    "queue_seconds",
    "queued_prefill_ends",
    "queued_prefill_seconds",
    "resident_prefill_seconds",
    "warm_prefill_time",
]


def _warm_with_constant(
    profile: Profile, input_len: int, cached: int, host_cached: int = 0
) -> tuple[float, float, int] | None:
    """Return `(seconds, fixed_constant_s, cached_tokens)` for a GPU or host-warm prefill hit."""
    if host_cached > 0:
        suffix = input_len - cached - host_cached
        hit = profile.host_cached_prefill_time(host_cached, cached, suffix)
        if hit is not None and profile.host_cached_ttft_c is not None:
            return hit, profile.host_cached_ttft_c, cached + host_cached
    if cached > 0:
        hit = profile.cached_prefill_time(cached, input_len - cached)
        if hit is not None and profile.cached_ttft_c is not None:
            return hit, profile.cached_ttft_c, cached
    return None


def warm_prefill_time(
    profile: Profile, input_len: int, cached: int, host_cached: int = 0
) -> float | None:
    """Predict prefill duration with GPU and host cached tokens, or return None without a hit."""
    if host_cached > 0:
        suffix = input_len - cached - host_cached
        hit = profile.host_cached_prefill_time(host_cached, cached, suffix)
        if hit is not None:
            return hit
    if cached > 0:
        return profile.cached_prefill_time(cached, input_len - cached)
    return None


def prefill_seconds(profile: Profile, request: Request) -> float:
    """Predict standalone prefill duration in seconds for `request` under `profile`."""
    gpu = request.cached_tokens.get(profile.iid, 0) if request.cached_tokens else 0
    host = request.host_cached_tokens.get(profile.iid, 0) if request.host_cached_tokens else 0
    warm = warm_prefill_time(profile, request.input_len, gpu, host)
    if warm is not None:
        return warm
    return profile.prefill_time(request.input_len)


def prefill_terms(profile: Profile, request: Request, *, warm: bool = True) -> tuple[float, float]:
    """Return `(marginal_s, constant_s)` prefill duration terms for `request` under `profile`."""
    gpu = request.cached_tokens.get(profile.iid, 0) if warm and request.cached_tokens else 0
    host = (
        request.host_cached_tokens.get(profile.iid, 0) if warm and request.host_cached_tokens else 0
    )
    hit = _warm_with_constant(profile, request.input_len, gpu, host)
    if hit is not None:
        alone, constant, _ = hit
    else:
        alone, constant = profile.prefill_time(request.input_len), profile.ttft_c
    return max(0.0, alone - constant), min(alone, constant)


def queue_seconds(profile: Profile, request: Request, *, warm: bool = True) -> float:
    """Return queue overhead in seconds added by `request`'s uncached tokens."""
    if profile.ttft_queue_c is None:
        return 0.0
    gpu = request.cached_tokens.get(profile.iid, 0) if warm and request.cached_tokens else 0
    host = (
        request.host_cached_tokens.get(profile.iid, 0) if warm and request.host_cached_tokens else 0
    )
    hit = _warm_with_constant(profile, request.input_len, gpu, host)
    covered = hit[2] if hit is not None else 0
    computed = max(0, request.input_len - covered)
    return profile.ttft_queue_c + (profile.ttft_queue_b or 0.0) * computed


def queued_prefill_ends(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> list[float]:
    """Predict cumulative prefill completion times in seconds for queued `requests`."""
    # Batched prefill passes share the fixed curve constant across queued prompts.
    ends: list[float] = []
    total = constant = 0.0
    for request in requests:
        batched, own = prefill_terms(profile, request, warm=warm)
        total += batched + (queue_seconds(profile, request, warm=warm) if ends else 0.0)
        constant = max(constant, own)
        ends.append(total + constant)
    return ends


def queued_prefill_seconds(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> float:
    """Predict total seconds to prefill `requests` queued together under `profile`."""
    ends = queued_prefill_ends(profile, requests, warm=warm)
    return ends[-1] if ends else 0.0


def resident_prefill_seconds(profile: Profile, inst: Instance, *, warm: bool = True) -> float:
    """Predict seconds to finish all prefill requests currently resident on `inst`."""
    return queued_prefill_seconds(profile, inst.prefill.values(), warm=warm)


def appended_prefill_seconds(
    profile: Profile, inst: Instance, request: Request, *, warm: bool = True
) -> float:
    """Predict seconds until `inst` finishes `request` behind its resident prefills."""
    own = prefill_seconds(profile, request) if warm else profile.prefill_time(request.input_len)
    alone = resident_prefill_seconds(profile, inst, warm=warm) + own
    if profile.ttft_queue_c is None or not inst.prefill:
        return alone
    return max(alone, queued_prefill_seconds(profile, [*inst.prefill.values(), request], warm=warm))


def batched_prefill_seconds(
    profile: Profile, input_len: int, cached: int = 0, host_cached: int = 0
) -> float:
    """Predict marginal seconds a prompt adds to an active prefill queue."""
    queue = profile.ttft_queue_c or 0.0
    hit = _warm_with_constant(profile, input_len, cached, host_cached)
    if hit is not None:
        alone, constant, covered = hit
        queue += (profile.ttft_queue_b or 0.0) * max(0, input_len - covered)
        return max(0.0, alone - constant) + queue
    queue += (profile.ttft_queue_b or 0.0) * input_len
    return max(0.0, profile.prefill_time(input_len) - profile.ttft_c) + queue
