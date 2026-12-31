"""Warm prefill probe and fit for prompts with a cached prefix."""

from __future__ import annotations

import asyncio
import math
import statistics
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx

from ...engines.dialect import EngineDialect
from ...engines.metrics import EngineMetrics
from ...engines.prefix import CacheNamespace, block_identities
from ...engines.residency import cached_prefix_tokens
from ..fitting import (
    MAX_HOST_CACHED_CV_MAPE,
    fit_cached_prefill,
    fit_host_cached_prefill,
    relative_error,
)
from ..model import Profile, host_cached_evidence_problems
from .engine import completion_body, count_tokens, make_prompt, prefix_cache_hits, tokenize_prompt
from .sweep import Sweep

PRIMER_PAD_WORDS = 8
HOST_TIER_ARGS = (
    "--kv-offloading-size",
    "--enable-hierarchical-cache",
    "--hicache-ratio",
    "--hicache-size",
)
HOST_TIER_MARKERS = ("OffloadingConnector", "cpu_bytes_to_use", "hicache")
HOST_EVICT_MAX_FILLERS = 64
HOST_EVICT_MAX_FILLER_TOKENS = 32768
HOST_EVICT_CONCURRENCY = 8
HOST_RESIDENCY_POLLS = 10
HOST_RESIDENCY_POLL_S = 0.25


@dataclass(frozen=True, slots=True)
class _HostProbeCase:
    """Prepared unsalted host-warm and cold control prompts for one probe sample."""

    prefix_target: int
    suffix_target: int
    primer: str
    full: str
    cold_full: str
    token_ids: list[int]


async def _complete(
    client: httpx.AsyncClient,
    url: str,
    body: dict[str, Any],
    timeout_s: float | None,
) -> tuple[int, float]:
    """Run a one-token completion on `url` and return `(prompt_tokens, elapsed_s)`."""
    start = time.monotonic()
    r = await client.post(f"{url}/v1/completions", json=body, timeout=timeout_s or 300.0)
    elapsed = time.monotonic() - start
    if r.status_code != 200:
        raise RuntimeError(
            f"cached prefill probe failed on {url} ({r.status_code}): {r.text[:200]}"
        )
    try:
        response = r.json()
    except ValueError as exc:
        raise RuntimeError(f"cached prefill probe returned no JSON on {url}") from exc
    if (
        not isinstance(response, dict)
        or response.get("error") is not None
        or not isinstance(response.get("choices"), list)
        or not response["choices"]
        or not isinstance(response.get("usage"), dict)
    ):
        raise RuntimeError(f"cached prefill probe returned an invalid completion on {url}")
    usage = response["usage"]
    if type(usage.get("prompt_tokens")) is not int or usage.get("completion_tokens") != 1:
        raise RuntimeError("cached prefill probe lacks exact token usage")
    return usage["prompt_tokens"], elapsed


async def probe_cached_prefill(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    sweep: Sweep,
    dialect: EngineDialect,
    *,
    metrics: EngineMetrics,
    observation_timeout_s: float | None = None,
    max_model_len: int | None = None,
    block_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Measure warm and cold prefill samples across prefix-suffix cases on `url`."""
    timeout = observation_timeout_s or 30.0
    exact = dialect.tokenize_path is not None
    samples: list[dict[str, Any]] = []
    for prefix_target in sweep.cached_prefix_lens:
        prefix, _ = await make_prompt(client, url, model, prefix_target, dialect, timeout_s=timeout)
        primer = prefix + " context"
        if exact and block_tokens is not None:
            boundary = prefix_target // block_tokens * block_tokens
            for _ in range(PRIMER_PAD_WORDS):
                count = await count_tokens(client, url, model, primer, dialect, timeout)
                if count > boundary and (block_tokens == 1 or count % block_tokens):
                    break
                primer += " context"
            else:
                return samples, (
                    f"the primer for prefix~{prefix_target} ends on a {block_tokens}-token "
                    f"block boundary after {PRIMER_PAD_WORDS} padding words"
                )
        for suffix_target in sweep.cached_suffix_lens:
            full = prefix + " " + "context " * suffix_target
            if max_model_len is not None and exact:
                length = await count_tokens(client, url, model, full, dialect, timeout)
                if length + 1 > max_model_len:
                    print(
                        f"    cached  prefix~{prefix_target:<6} suffix~{suffix_target:<6} "
                        f"skipped: {length} tokens exceed max_model_len {max_model_len}"
                    )
                    continue
            for repeat in range(sweep.cached_repeats):
                salt = dialect.cold_probe_extras()
                await _complete(
                    client,
                    url,
                    completion_body(model, primer, 1, dialect, salt),
                    observation_timeout_s,
                )
                before = await prefix_cache_hits(client, url, metrics, timeout)
                tokens, elapsed = await _complete(
                    client,
                    url,
                    completion_body(model, full, 1, dialect, salt),
                    observation_timeout_s,
                )
                after = await prefix_cache_hits(client, url, metrics, timeout)
                if before is None or after is None:
                    return samples, "the prefix-cache hit counter became unreadable"
                cold_before = after
                cold_tokens, cold_elapsed = await _complete(
                    client,
                    url,
                    completion_body(model, full, 1, dialect, dialect.cold_probe_extras()),
                    observation_timeout_s,
                )
                cold_after = await prefix_cache_hits(client, url, metrics, timeout)
                cached = after - before
                if cached <= 0:
                    return (
                        samples,
                        f"case prefix~{prefix_target} suffix~{suffix_target} "
                        "reused no cached prefix",
                    )
                if cold_after is None:
                    return samples, "the prefix-cache hit counter became unreadable"
                if cold_after != cold_before:
                    raise RuntimeError("a cold control reused a cached prefix; reserve the engine")
                case = {"target_prefix": prefix_target, "target_suffix": suffix_target}
                samples.append(
                    {
                        **case,
                        "repeat": repeat,
                        "state": "warm",
                        "cache_evidence": "prefix_cache_hits",
                        "prefix_tokens": cached,
                        "suffix_tokens": tokens - cached,
                        "seconds": elapsed,
                    }
                )
                samples.append(
                    {
                        **case,
                        "repeat": repeat,
                        "state": "cold",
                        "cache_evidence": "prefix_cache_hits",
                        "prefix_tokens": 0,
                        "suffix_tokens": cold_tokens,
                        "seconds": cold_elapsed,
                    }
                )
            warm = [s["seconds"] for s in samples[-2 * sweep.cached_repeats :: 2]]
            print(
                f"    cached  prefix~{prefix_target:<6} suffix~{suffix_target:<6} "
                f"-> {statistics.median(warm) * 1000:7.1f} ms median"
            )
    return samples, None if samples else "every warm case exceeds the engine context"


def apply_cached_fit(
    profile: Profile, samples: list[dict[str, Any]]
) -> tuple[Profile, dict[str, Any]]:
    """Fit warm-prefill coefficients from `samples` and return `(profile, fit_evidence)`."""
    cases: dict[tuple[Any, Any], dict[str, list[float]]] = {}
    for sample in samples:
        case = cases.setdefault(
            (sample["target_prefix"], sample["target_suffix"]),
            {"prefix": [], "suffix": [], "warm": [], "cold": [], "cold_tokens": []},
        )
        if sample["state"] == "warm":
            case["prefix"].append(float(sample["prefix_tokens"]))
            case["suffix"].append(float(sample["suffix_tokens"]))
            case["warm"].append(float(sample["seconds"]))
        elif sample["state"] == "cold":
            case["cold"].append(float(sample["seconds"]))
            case["cold_tokens"].append(float(sample["suffix_tokens"]))
        else:
            raise ValueError(f"cached prefill sample state {sample['state']!r} is unknown")
    warm = [
        (
            statistics.median(c["prefix"]),
            statistics.median(c["suffix"]),
            statistics.median(c["warm"]),
        )
        for c in cases.values()
        if c["warm"]
    ]
    (a, b, c, d), groups, cv_mape = fit_cached_prefill(
        warm, profile.ttft_split, profile.ttft_block_tokens
    )
    fitted = replace(
        profile,
        cached_ttft_a=a,
        cached_ttft_b=b,
        cached_ttft_c=c,
        cached_ttft_d=d,
        cached_cv_mape=cv_mape,
        cached_min_prefix_tokens=math.floor(min(p for p, _, _ in warm)),
        cached_max_prefix_tokens=math.ceil(max(p for p, _, _ in warm)),
        cached_min_suffix_tokens=math.floor(min(s for _, s, _ in warm)),
        cached_max_suffix_tokens=math.ceil(max(s for _, s, _ in warm)),
    )

    def error(predict: Callable[[float, float], float]) -> float:
        return statistics.mean(relative_error(predict(p, s), y) for p, s, y in groups)

    controls = [
        (statistics.median(c["cold_tokens"]), statistics.median(c["cold"]))
        for c in cases.values()
        if c["cold"]
    ]
    return fitted, {
        "fit_points": groups,
        "cv_mape": cv_mape,
        "suffix_on_cold_curve_mape": error(lambda p, s: profile.prefill_time(int(s))),
        "full_prompt_cold_mape": error(lambda p, s: profile.prefill_time(int(p + s))),
        "cold_control_curve_mape": statistics.mean(
            relative_error(profile.prefill_time(int(n)), y) for n, y in controls
        )
        if controls
        else None,
    }


def has_host_kv_tier(
    attestation: Mapping[str, Any] | None, residency_snapshot: Mapping[str, Any] | None
) -> bool:
    """Return True when launch arguments or sidecar residency indicate host-RAM KV tiering."""
    if isinstance(residency_snapshot, Mapping):
        if residency_snapshot.get("host_pool"):
            return True
        host_groups = residency_snapshot.get("host_groups")
        if isinstance(host_groups, list) and any(
            isinstance(g, Mapping) and g.get("identities") for g in host_groups
        ):
            return True
    if isinstance(attestation, Mapping):
        launch = attestation.get("launch")
        args = launch.get("args") if isinstance(launch, Mapping) else None
        if isinstance(args, list):
            text_args = [str(arg) for arg in args]
            for arg in text_args:
                if any(arg == flag or arg.startswith(f"{flag}=") for flag in HOST_TIER_ARGS):
                    return True
                if any(marker in arg for marker in HOST_TIER_MARKERS):
                    return True
    return False


def _snapshot_tier_tokens(
    snapshot: Mapping[str, Any],
    namespace: CacheNamespace,
    token_ids: list[int],
) -> tuple[int, int]:
    """Count GPU-resident and host-resident prefix tokens from a sidecar residency snapshot."""
    if not snapshot.get("known") or len(token_ids) < 2:
        return 0, 0
    prefix_tokens = token_ids[:-1]

    def parse(
        raw_groups: Any, fallback_size: int | None
    ) -> tuple[list[tuple[str | None, int | None, int | None, set[bytes]]], set[int]]:
        parsed: list[tuple[str | None, int | None, int | None, set[bytes]]] = []
        sizes: set[int] = set()
        if not isinstance(raw_groups, list):
            return parsed, sizes
        for row in raw_groups:
            if not isinstance(row, Mapping):
                continue
            size = row.get("block_size") or fallback_size
            if type(size) is not int or size < 1:
                continue
            ids = {
                bytes.fromhex(item)
                for item in (row.get("identities") or [])
                if isinstance(item, str)
            }
            parsed.append((row.get("kind"), row.get("sliding_window"), size, ids))
            sizes.add(size)
        return parsed, sizes

    gpu_groups, gpu_sizes = parse(snapshot.get("groups"), snapshot.get("block_size"))
    host_groups, host_sizes = (
        parse(snapshot.get("host_groups"), snapshot.get("host_block_size"))
        if snapshot.get("host_known")
        else ([], set())
    )
    all_sizes = gpu_sizes | host_sizes
    if not all_sizes:
        return 0, 0
    by_size = {size: block_identities(namespace, prefix_tokens, size) for size in all_sizes}
    gpu_tokens = cached_prefix_tokens(gpu_groups, by_size) if gpu_groups else 0
    host_tokens = cached_prefix_tokens(host_groups, by_size) if host_groups else 0
    return gpu_tokens, host_tokens


async def _wait_host_resident(
    client: httpx.AsyncClient,
    residency_url: str,
    namespace: CacheNamespace,
    token_ids: list[int],
    timeout_s: float,
) -> tuple[int, int, bool]:
    """Poll sidecar residency until the prefix is evicted from GPU and resident in host RAM."""
    gpu_tokens, host_tokens, host_known = 0, 0, False
    for attempt in range(HOST_RESIDENCY_POLLS):
        response = await client.get(residency_url, timeout=timeout_s)
        response.raise_for_status()
        snapshot = response.json()
        host_known = bool(snapshot.get("host_known"))
        gpu_tokens, host_tokens = _snapshot_tier_tokens(snapshot, namespace, token_ids)
        if host_known and gpu_tokens == 0 and host_tokens > 0:
            return gpu_tokens, host_tokens, True
        if attempt + 1 < HOST_RESIDENCY_POLLS:
            await asyncio.sleep(HOST_RESIDENCY_POLL_S)
    return gpu_tokens, host_tokens, host_known


async def probe_host_cached_prefill(
    client: httpx.AsyncClient,
    url: str,
    residency_url: str,
    model: str,
    tokenizer: str,
    sweep: Sweep,
    dialect: EngineDialect,
    *,
    residency_client: httpx.AsyncClient | None = None,
    observation_timeout_s: float | None = None,
    max_model_len: int | None = None,
    block_tokens: int | None = None,
    kv_capacity_tokens: int | None = None,
    evict_gpu: Callable[[], Awaitable[None]] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Prime prefixes into host RAM, verify host residency, and measure host-warm prefill times."""
    timeout = observation_timeout_s or 30.0
    if dialect.tokenize_path is None:
        return [], "host-cached prefill probe requires a tokenizer endpoint"
    sidecar_client = client if residency_client is None else residency_client
    samples: list[dict[str, Any]] = []
    if max_model_len is not None and max_model_len <= 32:
        return samples, "every host-warm case exceeds the engine context"
    filler_prompt: str | None = None
    filler_tokens: int = 0
    filler_cap = (
        min(HOST_EVICT_MAX_FILLER_TOKENS, max_model_len - 32) if max_model_len is not None else None
    )
    max_filler = filler_cap if filler_cap is not None else 16384
    target_filler = (
        4096
        if kv_capacity_tokens is None or kv_capacity_tokens <= 0
        else max(4096, -(-kv_capacity_tokens // HOST_EVICT_MAX_FILLERS))
    )
    filler_len = min(max_filler, max(64, target_filler))
    namespace = CacheNamespace(model, tokenizer, None, None)

    async def build_primer(case_prefix: str, prefix_target: int) -> tuple[str | None, str | None]:
        primer = case_prefix + " context"
        if block_tokens is None:
            return primer, None
        prefix_count = await count_tokens(client, url, model, case_prefix, dialect, timeout)
        boundary = prefix_count // block_tokens * block_tokens
        for _ in range(PRIMER_PAD_WORDS):
            count = await count_tokens(client, url, model, primer, dialect, timeout)
            if count > boundary and (block_tokens == 1 or count % block_tokens):
                return primer, None
            primer += " context"
        return None, (
            f"the primer for prefix~{prefix_target} ends on a {block_tokens}-token "
            f"block boundary after {PRIMER_PAD_WORDS} padding words"
        )

    async def default_evict(targets: Sequence[list[int]]) -> None:
        nonlocal filler_prompt, filler_tokens
        if kv_capacity_tokens is None or kv_capacity_tokens <= 0 or not targets:
            return
        if filler_prompt is None:
            filler_prompt, filler_tokens = await make_prompt(
                client,
                url,
                model,
                filler_len,
                dialect,
                timeout_s=timeout,
                max_input_tokens=filler_cap,
            )
        chunk = max(1, filler_tokens or filler_len)
        needed = -(-kv_capacity_tokens // chunk)
        rounds = min(HOST_EVICT_MAX_FILLERS * 8, max(2, needed + 4))
        batch_width = min(HOST_EVICT_CONCURRENCY, max(1, needed // 4))
        sent = 0
        while sent < rounds:
            step = min(batch_width, rounds - sent)
            await asyncio.gather(
                *(
                    _complete(
                        client,
                        url,
                        completion_body(
                            model,
                            f"he-{uuid.uuid4().hex[:12]} {filler_prompt}",
                            1,
                            dialect,
                            {},
                        ),
                        observation_timeout_s,
                    )
                    for _ in range(step)
                )
            )
            sent += step
            response = await sidecar_client.get(residency_url, timeout=timeout)
            response.raise_for_status()
            snapshot = response.json()
            if all(
                gpu_toks == 0 and host_toks > 0
                for gpu_toks, host_toks in (
                    _snapshot_tier_tokens(snapshot, namespace, ids) for ids in targets
                )
            ):
                return

    base_prefixes: list[tuple[int, str]] = []
    for prefix_target in sweep.cached_prefix_lens:
        base_prefix, _ = await make_prompt(
            client, url, model, prefix_target, dialect, timeout_s=timeout
        )
        base_prefixes.append((prefix_target, base_prefix))

    valid_pairs: list[tuple[int, str, int]] = []
    for prefix_target, base_prefix in base_prefixes:
        for suffix_target in sweep.cached_suffix_lens:
            probe_full = f"hp-{'0' * 12} {base_prefix} " + "context " * suffix_target
            probe_ids = await tokenize_prompt(client, url, model, probe_full, dialect, timeout)
            if not probe_ids:
                return samples, "tokenizer returned no token IDs for host-cached prefill probe"
            if max_model_len is not None and len(probe_ids) + 1 > max_model_len:
                continue
            valid_pairs.append((prefix_target, base_prefix, suffix_target))

    if not valid_pairs:
        return samples, "every host-warm case exceeds the engine context"

    for repeat in range(sweep.cached_repeats):
        repeat_cases: list[_HostProbeCase] = []
        for prefix_target, base_prefix, suffix_target in valid_pairs:
            case_prefix = f"hp-{uuid.uuid4().hex[:12]} {base_prefix}"
            primer, problem = await build_primer(case_prefix, prefix_target)
            if primer is None:
                return samples, problem
            if max_model_len is not None:
                primer_count = await count_tokens(client, url, model, primer, dialect, timeout)
                if primer_count + 1 > max_model_len:
                    continue
            full = case_prefix + " " + "context " * suffix_target
            token_ids = await tokenize_prompt(client, url, model, full, dialect, timeout)
            if not token_ids:
                return samples, "tokenizer returned no token IDs for host-cached prefill probe"
            if max_model_len is not None and len(token_ids) + 1 > max_model_len:
                continue
            cold_full = f"hc-{uuid.uuid4().hex[:12]} {base_prefix} " + "context " * suffix_target
            if max_model_len is not None:
                cold_count = await count_tokens(client, url, model, cold_full, dialect, timeout)
                if cold_count + 1 > max_model_len:
                    continue
            repeat_cases.append(
                _HostProbeCase(prefix_target, suffix_target, primer, full, cold_full, token_ids)
            )
        if not repeat_cases:
            return samples, "every host-warm case exceeds the engine context"

        for item in repeat_cases:
            await _complete(
                client,
                url,
                completion_body(model, item.primer, 1, dialect, {}),
                observation_timeout_s,
            )
        if evict_gpu is not None:
            await evict_gpu()
        else:
            await default_evict([item.token_ids for item in repeat_cases])

        for item in repeat_cases:
            gpu_tokens, host_tokens, host_known = await _wait_host_resident(
                sidecar_client, residency_url, namespace, item.token_ids, timeout
            )
            if not host_known:
                return samples, "sidecar host-RAM residency is unknown"
            if gpu_tokens > 0 or host_tokens <= 0:
                await _complete(
                    client,
                    url,
                    completion_body(model, item.primer, 1, dialect, {}),
                    observation_timeout_s,
                )
                if evict_gpu is not None:
                    await evict_gpu()
                else:
                    await default_evict([item.token_ids])
                gpu_tokens, host_tokens, host_known = await _wait_host_resident(
                    sidecar_client, residency_url, namespace, item.token_ids, timeout
                )
                if not host_known:
                    return samples, "sidecar host-RAM residency is unknown"
            if gpu_tokens > 0 or host_tokens <= 0:
                return (
                    samples,
                    f"case prefix~{item.prefix_target} suffix~{item.suffix_target} was not "
                    f"verified resident in host RAM (gpu={gpu_tokens}, host={host_tokens})",
                )
            tokens, elapsed = await _complete(
                client,
                url,
                completion_body(model, item.full, 1, dialect, {}),
                observation_timeout_s,
            )
            cold_tokens, cold_elapsed = await _complete(
                client,
                url,
                completion_body(model, item.cold_full, 1, dialect, {}),
                observation_timeout_s,
            )
            case = {"target_prefix": item.prefix_target, "target_suffix": item.suffix_target}
            samples.append(
                {
                    **case,
                    "repeat": repeat,
                    "state": "host_warm",
                    "cache_evidence": "residency_host",
                    "prefix_tokens": host_tokens,
                    "suffix_tokens": tokens - host_tokens,
                    "seconds": elapsed,
                }
            )
            samples.append(
                {
                    **case,
                    "repeat": repeat,
                    "state": "cold",
                    "cache_evidence": "residency_host",
                    "prefix_tokens": 0,
                    "suffix_tokens": cold_tokens,
                    "seconds": cold_elapsed,
                }
            )

    for prefix_target, _, suffix_target in valid_pairs:
        warm = [
            s["seconds"]
            for s in samples
            if s["state"] == "host_warm"
            and s["target_prefix"] == prefix_target
            and s["target_suffix"] == suffix_target
        ]
        if warm:
            print(
                f"    host-cached prefix~{prefix_target:<6} suffix~{suffix_target:<6} "
                f"-> {statistics.median(warm) * 1000:7.1f} ms median"
            )
    return samples, None


def apply_host_cached_fit(
    profile: Profile, samples: list[dict[str, Any]]
) -> tuple[Profile, dict[str, Any]]:
    """Fit host-RAM warm-prefill coefficients from `samples` and return `(profile, evidence)`."""
    cases: dict[tuple[Any, Any], dict[str, list[float]]] = {}
    for sample in samples:
        case = cases.setdefault(
            (sample["target_prefix"], sample["target_suffix"]),
            {"prefix": [], "suffix": [], "warm": [], "cold": [], "cold_tokens": []},
        )
        if sample["state"] == "host_warm":
            case["prefix"].append(float(sample["prefix_tokens"]))
            case["suffix"].append(float(sample["suffix_tokens"]))
            case["warm"].append(float(sample["seconds"]))
        elif sample["state"] == "cold":
            case["cold"].append(float(sample["seconds"]))
            case["cold_tokens"].append(float(sample["suffix_tokens"]))
        else:
            raise ValueError(f"host cached prefill sample state {sample['state']!r} is unknown")
    warm = [
        (
            statistics.median(c["prefix"]),
            statistics.median(c["suffix"]),
            statistics.median(c["warm"]),
        )
        for c in cases.values()
        if c["warm"]
    ]
    (a, b, c, d), groups, cv_mape = fit_host_cached_prefill(
        warm, profile.ttft_split, profile.ttft_block_tokens
    )
    fitted = replace(
        profile,
        host_cached_ttft_a=a,
        host_cached_ttft_b=b,
        host_cached_ttft_c=c,
        host_cached_ttft_d=d,
        host_cached_cv_mape=cv_mape,
        host_cached_min_prefix_tokens=math.floor(min(p for p, _, _ in warm)),
        host_cached_max_prefix_tokens=math.ceil(max(p for p, _, _ in warm)),
        host_cached_min_suffix_tokens=math.floor(min(s for _, s, _ in warm)),
        host_cached_max_suffix_tokens=math.ceil(max(s for _, s, _ in warm)),
    )
    problems = host_cached_evidence_problems(fitted, max_cv_mape=MAX_HOST_CACHED_CV_MAPE)
    if problems:
        raise ValueError("; ".join(problems))

    def error(predict: Callable[[float, float], float]) -> float:
        return statistics.mean(relative_error(predict(p, s), y) for p, s, y in groups)

    controls = [
        (statistics.median(c["cold_tokens"]), statistics.median(c["cold"]))
        for c in cases.values()
        if c["cold"]
    ]
    return fitted, {
        "fit_points": groups,
        "cv_mape": cv_mape,
        "suffix_on_cold_curve_mape": error(lambda p, s: profile.prefill_time(int(s))),
        "full_prompt_cold_mape": error(lambda p, s: profile.prefill_time(int(p + s))),
        "cold_control_curve_mape": statistics.mean(
            relative_error(profile.prefill_time(int(n)), y) for n, y in controls
        )
        if controls
        else None,
    }
