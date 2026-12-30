"""Counterfactual fleet runner, rate-cliff sweeps, engine sizing, and card comparisons."""

from __future__ import annotations

import math
import multiprocessing as mp
import os
import sys
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

from .. import contracts
from ..profiling.card import ProfileCard
from ..scheduling.autoscaling import AutoscalingConfig
from ..scheduling.control import SLO, Flip
from .cards import BundledCard
from .engine import (
    AdmissionMode,
    SimulationConfig,
    SimulationMode,
    SimulationResult,
    SplitSample,
    VirtualEnginePool,
)
from .traces import TraceArrival, WorkloadShape, generate_shape, transform_arrivals

BOTTLENECKS: tuple[str, ...] = (
    "none",
    "prefill_saturation",
    "decode_tpot_saturation",
    "kv_capacity_eviction",
    "handoff_bandwidth",
    "slot_wait",
    "out_of_domain",
)


@dataclass(frozen=True)
class SimulationJob:
    """Virtual engine pool configuration and arrival stream for one simulation job."""

    job_id: str
    config: SimulationConfig
    arrivals: tuple[TraceArrival, ...]
    retain_outcomes: bool = True


@dataclass(frozen=True)
class JobEvaluation:
    """Completed virtual engine pool run paired with single-core CPU and wall timings."""

    job_id: str
    result: SimulationResult
    cpu_s: float
    wall_s: float


def _coverage_active() -> bool:
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None and any(
        monitoring.get_tool(tool_id) is not None for tool_id in range(6)
    ):
        return True
    return "COV_CORE_SOURCE" in os.environ


def _run_one_job(job: SimulationJob) -> JobEvaluation:
    cfg = (
        replace(job.config, retain_outcomes=False)
        if not job.retain_outcomes and job.config.retain_outcomes
        else job.config
    )
    cpu_t0 = time.process_time()
    wall_t0 = time.perf_counter()
    result = VirtualEnginePool(cfg).run(job.arrivals)
    cpu_s = max(0.0, time.process_time() - cpu_t0)
    wall_s = max(0.0, time.perf_counter() - wall_t0)
    if not job.retain_outcomes and result.outcomes:
        result = replace(result, outcomes=())
    return JobEvaluation(job_id=job.job_id, result=result, cpu_s=cpu_s, wall_s=wall_s)


def evaluate_jobs(
    jobs: Sequence[SimulationJob],
    *,
    workers: int = 1,
) -> tuple[JobEvaluation, ...]:
    """Run simulation jobs sequentially or across `workers` spawned worker processes."""
    if not jobs:
        return ()
    if isinstance(workers, bool) or workers < 1:
        raise ValueError("workers must be a positive integer")
    job_tuple = tuple(jobs)
    if workers == 1 or len(job_tuple) == 1 or _coverage_active():
        return tuple(_run_one_job(job) for job in job_tuple)

    pool_size = min(workers, len(job_tuple))
    ctx = mp.get_context("spawn")
    with ProcessPoolExecutor(max_workers=pool_size, mp_context=ctx) as pool:
        return tuple(pool.map(_run_one_job, job_tuple))


def _require_gpu_hour_usd(gpu_hour_usd: float | None) -> float | None:
    if gpu_hour_usd is None:
        return None
    if isinstance(gpu_hour_usd, bool) or not math.isfinite(gpu_hour_usd) or gpu_hour_usd <= 0.0:
        raise ValueError("gpu_hour_usd must be a finite positive number")
    return float(gpu_hour_usd)


def _percentile(sorted_values: Sequence[float], quantile: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = max(0.0, min(1.0, quantile)) * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _flip_to_dict(flip: Flip) -> dict[str, Any]:
    to_role = flip.to.value
    from_role = "decode" if to_role == "prefill" else "prefill"
    return {
        "at_s": round(float(flip.at), 6),
        "engine": flip.iid,
        "from_role": from_role,
        "to_role": to_role,
        "by": flip.by,
        "prefill_inflight": flip.prefill_inflight,
        "decode_inflight": flip.decode_inflight,
    }


def _sample_to_dict(sample: SplitSample) -> dict[str, Any]:
    return {
        "at_s": round(float(sample.at_s), 3),
        "prefill_engines": sample.prefill_engines,
        "decode_engines": sample.decode_engines,
        "prefill_load": round(float(sample.prefill_load), 4),
        "decode_load": round(float(sample.decode_load), 4),
        "active_prefill": sample.active_prefill,
        "active_decode": sample.active_decode,
        "cache_evictions": sample.cache_evictions,
    }


def _card_summary_dict(card: ProfileCard, slug: str | None = None) -> dict[str, Any]:
    env = card.environment
    prof = card.profile
    return {
        "slug": slug,
        "model": env.model,
        "gpu_model": env.gpu_model,
        "gpu_memory_gib": env.gpu_memory_gib,
        "tp_size": env.tp_size,
        "backend": env.backend,
        "backend_version": env.backend_version,
        "connector": env.connector,
        "dtype": env.dtype,
        "kv_cache_dtype": env.kv_cache_dtype,
        "block_size": env.block_size,
        "max_num_seqs": env.max_num_seqs,
        "kv_capacity_tokens": prof.kv_capacity_tokens,
        "prefill_max_tokens": prof.prefill_max_tokens,
        "decode_max_requests": prof.decode_max_requests,
        "decode_max_kv_tokens": prof.decode_max_kv_tokens,
        "handoff_transport": None if card.handoff is None else card.handoff.transport,
    }


def _slo_dict(slo: SLO) -> dict[str, float]:
    return {
        "ttft_s": float(slo.ttft_s),
        "tpot_s": float(slo.tpot_s),
        "router_overhead_s": float(slo.router_overhead_s),
    }


def classify_bottleneck(result: SimulationResult, config: SimulationConfig) -> str:
    """Identify the dominant refusal or SLO-miss bottleneck for a simulation run."""
    if result.offered <= 0:
        return "none"
    missed_total = result.offered - result.within_slo
    if (
        result.attainment >= 0.99
        and result.refused == 0
        and result.expired == 0
        and result.out_of_domain_requests == 0
    ) or missed_total <= 0:
        return "none"

    refusals = result.refusal_reasons
    eff_slo = config.effective_slo
    ttft_budget = max(1e-6, eff_slo.ttft_s - eff_slo.router_overhead_s)

    ood_count = result.out_of_domain_requests
    slot_count = refusals.get("slot_wait", 0) + refusals.get("inflight_limit", 0)
    kv_count = refusals.get("kv_capacity", 0)
    decode_count = refusals.get("tpot", 0)
    prefill_refusals = (
        refusals.get("prompt", 0)
        + refusals.get("queue", 0)
        + refusals.get("aggregate_unpriced", 0)
        + refusals.get("no_schedulable_engines", 0)
    )
    handoff_count = 0
    prefill_count = result.expired

    for outcome in result.outcomes:
        if outcome.terminal == "completed":
            if not outcome.tpot_ok:
                decode_count += 1
            if not outcome.ttft_ok:
                if (
                    config.mode != "aggregated"
                    and config.handoff_seconds(outcome.input_tokens) >= 0.35 * ttft_budget
                ):
                    handoff_count += 1
                else:
                    prefill_count += 1
        elif (
            outcome.terminal == "refused"
            and outcome.reason in ("prompt", "queue")
            and config.mode != "aggregated"
            and config.handoff_seconds(outcome.input_tokens) >= 0.35 * ttft_budget
        ):
            handoff_count += 1

    remaining_prefill_refusals = max(0, prefill_refusals - handoff_count)
    prefill_count += remaining_prefill_refusals

    if (
        kv_count == 0
        and result.cache_evictions >= max(16, int(0.1 * result.offered))
        and prefill_count > decode_count
    ):
        kv_count += min(prefill_count, result.cache_evictions)

    candidates: tuple[tuple[str, int], ...] = (
        ("out_of_domain", ood_count),
        ("handoff_bandwidth", handoff_count),
        ("kv_capacity_eviction", kv_count),
        ("slot_wait", slot_count),
        ("decode_tpot_saturation", decode_count),
        ("prefill_saturation", prefill_count),
    )
    best_name, best_score = max(candidates, key=lambda item: item[1])
    if best_score <= 0:
        return "prefill_saturation"
    return best_name


@dataclass(frozen=True)
class StrategySummary:
    """Throughput, latency, attainment, cache, and cost metrics for one fleet strategy."""

    strategy_id: str
    label: str
    mode: SimulationMode
    admission: AdmissionMode
    num_engines: int
    tp_size: int
    total_gpus: int
    fixed_prefill: int | None
    opening_split: tuple[int, int]
    offered: int
    completed: int
    refused: int
    expired: int
    out_of_domain_requests: int
    out_of_domain_reasons: dict[str, int]
    refusal_reasons: dict[str, int]
    above_measured_requests: int
    above_measured_prefill_share: int
    within_slo: int
    attainment: float
    completed_output_tokens: int
    goodput_output_tokens: int
    duration_s: float
    goodput_rps: float
    goodput_tokens_per_s: float
    goodput_tokens_per_gpu_s: float
    ttft_p50_s: float | None
    ttft_p95_s: float | None
    ttft_p99_s: float | None
    tpot_p50_s: float | None
    tpot_p95_s: float | None
    tpot_p99_s: float | None
    role_switches: int
    flips: tuple[dict[str, Any], ...]
    split_timeline: tuple[SplitSample, ...]
    cache_hits: int
    cached_prefix_tokens: int
    cache_hit_rate: float
    cache_evictions: int
    dominant_bottleneck: str
    fleet_cost_usd: float | None = None
    usd_per_1m_goodput_tokens: float | None = None
    active_gpu_hours: float = 0.0
    mean_active_engines: float = 0.0
    peak_active_engines: int = 0
    scale_up_events: int = 0
    scale_down_events: int = 0

    def to_dict(self, *, include_timeline: bool = True) -> dict[str, Any]:
        """Return a JSON-serializable dictionary for this strategy scorecard."""
        row: dict[str, Any] = {
            "strategy_id": self.strategy_id,
            "label": self.label,
            "mode": self.mode,
            "admission": self.admission,
            "num_engines": self.num_engines,
            "tp_size": self.tp_size,
            "total_gpus": self.total_gpus,
            "fixed_prefill": self.fixed_prefill,
            "opening_split": [self.opening_split[0], self.opening_split[1]],
            "offered": self.offered,
            "completed": self.completed,
            "refused": self.refused,
            "expired": self.expired,
            "out_of_domain_requests": self.out_of_domain_requests,
            "out_of_domain_reasons": dict(self.out_of_domain_reasons),
            "refusal_reasons": dict(self.refusal_reasons),
            "above_measured_requests": self.above_measured_requests,
            "above_measured_prefill_share": self.above_measured_prefill_share,
            "within_slo": self.within_slo,
            "attainment": round(self.attainment, 6),
            "completed_output_tokens": self.completed_output_tokens,
            "goodput_output_tokens": self.goodput_output_tokens,
            "duration_s": round(self.duration_s, 4),
            "goodput_rps": round(self.goodput_rps, 4),
            "goodput_tokens_per_s": round(self.goodput_tokens_per_s, 3),
            "goodput_tokens_per_gpu_s": round(self.goodput_tokens_per_gpu_s, 3),
            "ttft_p50_s": None if self.ttft_p50_s is None else round(self.ttft_p50_s, 5),
            "ttft_p95_s": None if self.ttft_p95_s is None else round(self.ttft_p95_s, 5),
            "ttft_p99_s": None if self.ttft_p99_s is None else round(self.ttft_p99_s, 5),
            "tpot_p50_s": None if self.tpot_p50_s is None else round(self.tpot_p50_s, 6),
            "tpot_p95_s": None if self.tpot_p95_s is None else round(self.tpot_p95_s, 6),
            "tpot_p99_s": None if self.tpot_p99_s is None else round(self.tpot_p99_s, 6),
            "role_switches": self.role_switches,
            "flips": list(self.flips),
            "cache_hits": self.cache_hits,
            "cached_prefix_tokens": self.cached_prefix_tokens,
            "cache_hit_rate": round(self.cache_hit_rate, 6),
            "cache_evictions": self.cache_evictions,
            "dominant_bottleneck": self.dominant_bottleneck,
            "fleet_cost_usd": (
                None if self.fleet_cost_usd is None else round(self.fleet_cost_usd, 4)
            ),
            "usd_per_1m_goodput_tokens": (
                None
                if self.usd_per_1m_goodput_tokens is None
                else round(self.usd_per_1m_goodput_tokens, 4)
            ),
            "active_gpu_hours": round(self.active_gpu_hours, 6),
            "mean_active_engines": round(self.mean_active_engines, 4),
            "peak_active_engines": self.peak_active_engines,
            "scale_up_events": self.scale_up_events,
            "scale_down_events": self.scale_down_events,
        }
        if include_timeline:
            row["split_timeline"] = [_sample_to_dict(s) for s in self.split_timeline]
        return row


def summarize_strategy(
    *,
    strategy_id: str,
    label: str,
    config: SimulationConfig,
    result: SimulationResult,
    tp_size: int = 1,
    gpu_hour_usd: float | None = None,
) -> StrategySummary:
    """Build a `StrategySummary` from a finished `SimulationResult`."""
    checked_usd = _require_gpu_hour_usd(gpu_hour_usd)
    resolved_tp = max(1, tp_size)
    total_gpus = config.num_engines * resolved_tp

    ttfts: list[float] = []
    tpots: list[float] = []
    for outcome in result.outcomes:
        if outcome.terminal != "completed":
            continue
        if outcome.ttft_s is not None:
            ttfts.append(float(outcome.ttft_s))
        tok_s = outcome.router_tpot_s if outcome.router_tpot_s is not None else outcome.tpot_s
        if tok_s is not None:
            tpots.append(float(tok_s))
    ttfts.sort()
    tpots.sort()

    dur = result.duration_s
    if result.active_gpu_hours > 0.0 or config.mode == "elastic":
        tp_scale = resolved_tp / max(1, config.tp_size)
        active_gpu_hours = result.active_gpu_hours * tp_scale
        mean_active_engines = (
            result.mean_active_engines
            if result.mean_active_engines > 0.0
            else float(config.num_engines)
        )
        peak_active_engines = result.peak_active_engines or config.num_engines
    else:
        active_gpu_hours = total_gpus * (dur / 3600.0)
        mean_active_engines = float(config.num_engines)
        peak_active_engines = config.num_engines

    effective_gpus = mean_active_engines * resolved_tp if config.mode == "elastic" else total_gpus
    goodput_rps = result.within_slo / dur if dur > 0.0 else 0.0
    goodput_tok_s = result.goodput_output_tokens / dur if dur > 0.0 else 0.0
    goodput_tok_gpu_s = goodput_tok_s / effective_gpus if effective_gpus > 0.0 else 0.0
    cache_hit_rate = result.cache_hits / result.completed if result.completed > 0 else 0.0

    fleet_cost_usd: float | None = None
    usd_per_1m: float | None = None
    if checked_usd is not None and dur > 0.0:
        fleet_cost_usd = active_gpu_hours * checked_usd
        if result.goodput_output_tokens > 0:
            usd_per_1m = fleet_cost_usd / (result.goodput_output_tokens / 1_000_000.0)

    return StrategySummary(
        strategy_id=strategy_id,
        label=label,
        mode=config.mode,
        admission=config.admission,
        num_engines=config.num_engines,
        tp_size=resolved_tp,
        total_gpus=total_gpus,
        fixed_prefill=config.fixed_prefill if config.mode == "fixed" else None,
        opening_split=result.opening_split,
        offered=result.offered,
        completed=result.completed,
        refused=result.refused,
        expired=result.expired,
        out_of_domain_requests=result.out_of_domain_requests,
        out_of_domain_reasons=dict(result.out_of_domain_reasons),
        refusal_reasons=dict(result.refusal_reasons),
        above_measured_requests=result.above_measured_requests,
        above_measured_prefill_share=result.above_measured_prefill_share,
        within_slo=result.within_slo,
        attainment=result.attainment,
        completed_output_tokens=result.completed_output_tokens,
        goodput_output_tokens=result.goodput_output_tokens,
        duration_s=dur,
        goodput_rps=goodput_rps,
        goodput_tokens_per_s=goodput_tok_s,
        goodput_tokens_per_gpu_s=goodput_tok_gpu_s,
        ttft_p50_s=_percentile(ttfts, 0.50),
        ttft_p95_s=_percentile(ttfts, 0.95),
        ttft_p99_s=_percentile(ttfts, 0.99),
        tpot_p50_s=_percentile(tpots, 0.50),
        tpot_p95_s=_percentile(tpots, 0.95),
        tpot_p99_s=_percentile(tpots, 0.99),
        role_switches=len(result.role_switches),
        flips=tuple(_flip_to_dict(flip) for flip in result.role_switches),
        split_timeline=result.split_timeline,
        cache_hits=result.cache_hits,
        cached_prefix_tokens=result.cached_prefix_tokens,
        cache_hit_rate=cache_hit_rate,
        cache_evictions=result.cache_evictions,
        dominant_bottleneck=classify_bottleneck(result, config),
        fleet_cost_usd=fleet_cost_usd,
        usd_per_1m_goodput_tokens=usd_per_1m,
        active_gpu_hours=active_gpu_hours,
        mean_active_engines=mean_active_engines,
        peak_active_engines=peak_active_engines,
        scale_up_events=result.scale_up_events,
        scale_down_events=result.scale_down_events,
    )


def _strategy_rank_key(summary: StrategySummary) -> tuple[float, float, int, int, float]:
    ttft_tail = summary.ttft_p95_s if summary.ttft_p95_s is not None else float("inf")
    return (
        round(summary.attainment, 6),
        round(summary.goodput_tokens_per_gpu_s, 3),
        1 if summary.mode in ("adaptive", "elastic") else 0,
        1 if summary.admission == "predictive" else 0,
        -ttft_tail,
    )


def select_winner(strategies: Sequence[StrategySummary]) -> StrategySummary:
    """Return the top strategy ranked by SLO attainment, GPU goodput, and p95 TTFT."""
    if not strategies:
        raise ValueError("cannot select winner from empty strategy list")
    return max(strategies, key=_strategy_rank_key)


@dataclass(frozen=True)
class CounterfactualReport:
    """Counterfactual comparison across adaptive, fixed-split, and aggregated strategies."""

    card: dict[str, Any]
    slo: SLO
    num_engines: int
    total_gpus: int
    trace_label: str | None
    offered_requests: int
    trace_span_s: float
    gpu_hour_usd: float | None
    aggregated_status: str
    strategies: tuple[StrategySummary, ...]
    adaptive: StrategySummary
    best_fixed_predictive: StrategySummary | None
    best_fixed_unbounded: StrategySummary | None
    aggregated: StrategySummary | None
    winner: StrategySummary
    adaptive_gain_pp: float | None
    elastic: StrategySummary | None = None

    def to_document(self, *, include_timelines: bool = True) -> dict[str, Any]:
        """Return a versioned `narwhal.simulation-report` counterfactual document."""
        best_fixed = self.best_fixed_predictive or self.best_fixed_unbounded
        body: dict[str, Any] = {
            "kind": "counterfactual",
            "trace_label": self.trace_label,
            "offered_requests": self.offered_requests,
            "trace_span_s": round(self.trace_span_s, 4),
            "num_engines": self.num_engines,
            "total_gpus": self.total_gpus,
            "gpu_hour_usd": self.gpu_hour_usd,
            "slo": _slo_dict(self.slo),
            "card": dict(self.card),
            "aggregated_status": self.aggregated_status,
            "adaptive_gain_pp": (
                None if self.adaptive_gain_pp is None else round(self.adaptive_gain_pp, 3)
            ),
            "winner": self.winner.to_dict(include_timeline=include_timelines),
            "best_fixed": (
                None if best_fixed is None else best_fixed.to_dict(include_timeline=False)
            ),
            "domain": {
                "out_of_domain_requests": self.adaptive.out_of_domain_requests,
                "out_of_domain_reasons": dict(self.adaptive.out_of_domain_reasons),
                "above_measured_requests": max(s.above_measured_requests for s in self.strategies),
                "above_measured_prefill_share": max(
                    s.above_measured_prefill_share for s in self.strategies
                ),
            },
            "strategies": [s.to_dict(include_timeline=include_timelines) for s in self.strategies],
        }
        if self.elastic is not None:
            body["elastic"] = self.elastic.to_dict(include_timeline=include_timelines)
        return contracts.versioned(contracts.SIMULATION_REPORT, body)


def run_counterfactual(
    card: ProfileCard,
    arrivals: Iterable[TraceArrival],
    *,
    slo: SLO,
    num_engines: int = 8,
    fixed_splits: Sequence[int] | None = None,
    fixed_admissions: Sequence[AdmissionMode] = ("predictive", "none"),
    include_aggregated: bool = True,
    aggregated_admission: AdmissionMode = "predictive",
    include_elastic: bool = False,
    min_engines: int | None = None,
    max_engines: int | None = None,
    boot_latency_s: float = 60.0,
    autoscaling: AutoscalingConfig | None = None,
    gpu_hour_usd: float | None = None,
    card_slug: str | None = None,
    trace_label: str | None = None,
    workers: int = 1,
    **config_overrides: Any,
) -> CounterfactualReport:
    """Compare adaptive, elastic, fixed-split, and optional aggregated strategies on `arrivals`."""
    if isinstance(num_engines, bool) or num_engines < 2:
        raise ValueError("counterfactual comparison requires num_engines >= 2")
    checked_usd = _require_gpu_hour_usd(gpu_hour_usd)
    materialized = tuple(arrivals)
    tp_size = card.environment.tp_size

    splits = (
        tuple(range(1, num_engines))
        if fixed_splits is None
        else tuple(dict.fromkeys(int(p) for p in fixed_splits))
    )
    for prefill_count in splits:
        if not (1 <= prefill_count < num_engines):
            raise ValueError(
                f"fixed_splits entry {prefill_count} must satisfy 1 <= p < {num_engines}"
            )

    specs: list[tuple[str, str, SimulationConfig]] = []
    adaptive_cfg = SimulationConfig.from_card(
        card,
        slo=slo,
        num_engines=num_engines,
        mode="adaptive",
        admission="predictive",
        **config_overrides,
    )
    specs.append(("adaptive", "Narwhal Adaptive", adaptive_cfg))

    if include_elastic:
        elastic_cfg = SimulationConfig.from_card(
            card,
            slo=slo,
            num_engines=num_engines,
            mode="elastic",
            admission="predictive",
            min_engines=min_engines,
            max_engines=max_engines,
            boot_latency_s=boot_latency_s,
            autoscaling=autoscaling,
            **config_overrides,
        )
        specs.append(("elastic", "Narwhal Elastic", elastic_cfg))

    for prefill_count in splits:
        decode_count = num_engines - prefill_count
        for adm in fixed_admissions:
            adm_tag = "predictive" if adm == "predictive" else "unbounded"
            sid = f"fixed-{prefill_count}p-{decode_count}d-{adm}"
            lbl = f"Fixed {prefill_count}P/{decode_count}D ({adm_tag})"
            cfg = SimulationConfig.from_card(
                card,
                slo=slo,
                num_engines=num_engines,
                mode="fixed",
                fixed_prefill=prefill_count,
                admission=adm,
                **config_overrides,
            )
            specs.append((sid, lbl, cfg))

    has_slowdown = (
        card.profile.decode_prefill_slowdown is not None
        and card.profile.decode_prefill_max_share is not None
    )
    if not include_aggregated:
        aggregated_status = "disabled"
    elif has_slowdown:
        aggregated_status = "simulated"
        agg_cfg = SimulationConfig.from_card(
            card,
            slo=slo,
            num_engines=num_engines,
            mode="aggregated",
            admission=aggregated_admission,
            **config_overrides,
        )
        specs.append(("aggregated", f"Aggregated {num_engines}E", agg_cfg))
    else:
        aggregated_status = "not_profiled"

    jobs = tuple(SimulationJob(sid, cfg, materialized) for sid, _, cfg in specs)
    evaluated = evaluate_jobs(jobs, workers=workers)

    summaries: list[StrategySummary] = []
    for (sid, lbl, cfg), ev in zip(specs, evaluated, strict=True):
        summaries.append(
            summarize_strategy(
                strategy_id=sid,
                label=lbl,
                config=cfg,
                result=ev.result,
                tp_size=tp_size,
                gpu_hour_usd=checked_usd,
            )
        )

    adaptive_summary = summaries[0]
    elastic_list = [s for s in summaries if s.mode == "elastic"]
    elastic_summary = elastic_list[0] if elastic_list else None
    fixed_pred = [s for s in summaries if s.mode == "fixed" and s.admission == "predictive"]
    fixed_unb = [s for s in summaries if s.mode == "fixed" and s.admission == "none"]
    agg_list = [s for s in summaries if s.mode == "aggregated"]

    best_pred = select_winner(fixed_pred) if fixed_pred else None
    best_unb = select_winner(fixed_unb) if fixed_unb else None
    agg_summary = agg_list[0] if agg_list else None
    winner = select_winner(summaries)

    reference_fixed = best_pred or best_unb
    gain_pp = (
        (adaptive_summary.attainment - reference_fixed.attainment) * 100.0
        if reference_fixed is not None
        else None
    )
    span_s = (
        max(0.0, materialized[-1].at_s - materialized[0].at_s) if len(materialized) >= 2 else 0.0
    )

    return CounterfactualReport(
        card=_card_summary_dict(card, slug=card_slug),
        slo=slo,
        num_engines=num_engines,
        total_gpus=num_engines * tp_size,
        trace_label=trace_label,
        offered_requests=len(materialized),
        trace_span_s=span_s,
        gpu_hour_usd=checked_usd,
        aggregated_status=aggregated_status,
        strategies=tuple(summaries),
        adaptive=adaptive_summary,
        best_fixed_predictive=best_pred,
        best_fixed_unbounded=best_unb,
        aggregated=agg_summary,
        winner=winner,
        adaptive_gain_pp=gain_pp,
        elastic=elastic_summary,
    )


@dataclass(frozen=True)
class EngineSizingTrial:
    """One engine-count sizing trial evaluated by `find_min_engines`."""

    num_engines: int
    total_gpus: int
    meets_target: bool
    summary: StrategySummary


@dataclass(frozen=True)
class MinEnginesResult:
    """Minimum engine count search outcome and per-size trial summaries."""

    card: dict[str, Any]
    slo: SLO
    target_attainment: float
    min_engines: int
    max_engines: int
    recommended_engines: int | None
    recommended_gpus: int | None
    recommended: StrategySummary | None
    trials: tuple[EngineSizingTrial, ...]

    def to_document(self) -> dict[str, Any]:
        """Return a versioned `narwhal.simulation-report` document for engine sizing."""
        body: dict[str, Any] = {
            "kind": "min_engines",
            "card": dict(self.card),
            "slo": _slo_dict(self.slo),
            "target_attainment": round(self.target_attainment, 6),
            "min_engines": self.min_engines,
            "max_engines": self.max_engines,
            "recommended_engines": self.recommended_engines,
            "recommended_gpus": self.recommended_gpus,
            "recommended": (
                None
                if self.recommended is None
                else self.recommended.to_dict(include_timeline=False)
            ),
            "trials": [
                {
                    "num_engines": t.num_engines,
                    "total_gpus": t.total_gpus,
                    "meets_target": t.meets_target,
                    "attainment": round(t.summary.attainment, 6),
                    "goodput_tokens_per_s": round(t.summary.goodput_tokens_per_s, 3),
                    "dominant_bottleneck": t.summary.dominant_bottleneck,
                    "usd_per_1m_goodput_tokens": (
                        None
                        if t.summary.usd_per_1m_goodput_tokens is None
                        else round(t.summary.usd_per_1m_goodput_tokens, 4)
                    ),
                }
                for t in self.trials
            ],
        }
        return contracts.versioned(contracts.SIMULATION_REPORT, body)


def find_min_engines(
    card: ProfileCard,
    arrivals: Iterable[TraceArrival],
    *,
    slo: SLO,
    target_attainment: float = 0.95,
    min_engines: int = 2,
    max_engines: int = 16,
    gpu_hour_usd: float | None = None,
    card_slug: str | None = None,
    **config_overrides: Any,
) -> MinEnginesResult:
    """Find the smallest engine count in `[min_engines, max_engines]` that meets the target."""
    if (
        isinstance(target_attainment, bool)
        or not math.isfinite(target_attainment)
        or not (0.0 < target_attainment <= 1.0)
    ):
        raise ValueError("target_attainment must lie in (0.0, 1.0]")
    if (
        isinstance(min_engines, bool)
        or isinstance(max_engines, bool)
        or min_engines < 2
        or max_engines < min_engines
        or max_engines > 64
    ):
        raise ValueError("engine bounds must satisfy 2 <= min_engines <= max_engines <= 64")
    checked_usd = _require_gpu_hour_usd(gpu_hour_usd)
    materialized = tuple(arrivals)
    tp_size = card.environment.tp_size
    cache: dict[int, EngineSizingTrial] = {}

    def probe(count: int) -> EngineSizingTrial:
        if count in cache:
            return cache[count]
        cfg = SimulationConfig.from_card(
            card,
            slo=slo,
            num_engines=count,
            mode="adaptive",
            admission="predictive",
            **config_overrides,
        )
        ev = _run_one_job(SimulationJob(f"engines-{count}", cfg, materialized))
        summary = summarize_strategy(
            strategy_id=f"adaptive-{count}e",
            label=f"Narwhal Adaptive ({count} engines)",
            config=cfg,
            result=ev.result,
            tp_size=tp_size,
            gpu_hour_usd=checked_usd,
        )
        trial = EngineSizingTrial(
            num_engines=count,
            total_gpus=count * tp_size,
            meets_target=summary.attainment >= target_attainment,
            summary=summary,
        )
        cache[count] = trial
        return trial

    # Bracket the passing count exponentially, then binary-search the exact boundary.
    lo_fail = min_engines - 1
    step = 0
    cursor = min_engines
    hi_pass: int | None = None
    while cursor <= max_engines:
        trial = probe(cursor)
        if trial.meets_target:
            hi_pass = cursor
            break
        lo_fail = cursor
        if cursor == max_engines:
            break
        step = 1 if step == 0 else step * 2
        cursor = min(max_engines, cursor + step)

    if hi_pass is not None:
        left = lo_fail + 1
        right = hi_pass
        while left < right:
            mid = (left + right) // 2
            if probe(mid).meets_target:
                right = mid
            else:
                left = mid + 1
        # Step downward while left - 1 also meets the target to handle non-monotonic attainment.
        while left > min_engines and probe(left - 1).meets_target:
            left -= 1
        recommended_trial: EngineSizingTrial | None = probe(left)
    else:
        recommended_trial = None

    ordered_trials = tuple(cache[k] for k in sorted(cache))
    return MinEnginesResult(
        card=_card_summary_dict(card, slug=card_slug),
        slo=slo,
        target_attainment=target_attainment,
        min_engines=min_engines,
        max_engines=max_engines,
        recommended_engines=(None if recommended_trial is None else recommended_trial.num_engines),
        recommended_gpus=None if recommended_trial is None else recommended_trial.total_gpus,
        recommended=None if recommended_trial is None else recommended_trial.summary,
        trials=ordered_trials,
    )


@dataclass(frozen=True)
class RateCliffPoint:
    """Strategy summaries evaluated at one arrival-rate multiplier."""

    rate_scale: float
    offered_rps: float
    strategies: tuple[StrategySummary, ...]


@dataclass(frozen=True)
class RateCliffResult:
    """Attainment and latency rate-cliff curves across scaled arrival rates."""

    card: dict[str, Any]
    slo: SLO
    num_engines: int
    total_gpus: int
    target_attainment: float
    points: tuple[RateCliffPoint, ...]
    cliff_rps: dict[str, float | None]

    def to_document(self) -> dict[str, Any]:
        """Return a versioned `narwhal.simulation-report` document for the rate-cliff sweep."""
        body: dict[str, Any] = {
            "kind": "rate_cliff",
            "card": dict(self.card),
            "slo": _slo_dict(self.slo),
            "num_engines": self.num_engines,
            "total_gpus": self.total_gpus,
            "target_attainment": round(self.target_attainment, 6),
            "cliff_rps": {k: None if v is None else round(v, 4) for k, v in self.cliff_rps.items()},
            "points": [
                {
                    "rate_scale": round(pt.rate_scale, 4),
                    "offered_rps": round(pt.offered_rps, 4),
                    "strategies": [s.to_dict(include_timeline=False) for s in pt.strategies],
                }
                for pt in self.points
            ],
        }
        return contracts.versioned(contracts.SIMULATION_REPORT, body)


def sweep_rate_cliff(
    card: ProfileCard,
    workload: Iterable[TraceArrival] | WorkloadShape,
    *,
    slo: SLO,
    num_engines: int = 8,
    rate_scales: Sequence[float] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0),
    target_attainment: float = 0.95,
    fixed_splits: Sequence[int] | None = None,
    include_aggregated: bool = True,
    gpu_hour_usd: float | None = None,
    card_slug: str | None = None,
    workers: int = 1,
    **config_overrides: Any,
) -> RateCliffResult:
    """Sweep arrival-rate multipliers and report the highest passing `req/s` per strategy."""
    if isinstance(num_engines, bool) or num_engines < 2:
        raise ValueError("num_engines must be at least 2")
    if not rate_scales:
        raise ValueError("rate_scales must be nonempty")
    scales = tuple(sorted(float(s) for s in rate_scales))
    if any(not math.isfinite(s) or s <= 0.0 for s in scales):
        raise ValueError("rate_scales entries must be finite positive numbers")
    if not (0.0 < target_attainment <= 1.0):
        raise ValueError("target_attainment must lie in (0.0, 1.0]")
    checked_usd = _require_gpu_hour_usd(gpu_hour_usd)

    base_cfg = SimulationConfig.from_card(
        card, slo=slo, num_engines=num_engines, **config_overrides
    )
    default_splits = tuple(dict.fromkeys((1, num_engines // 2, num_engines - 1)))
    chosen_splits = (
        tuple(p for p in default_splits if 1 <= p < num_engines)
        if fixed_splits is None
        else tuple(dict.fromkeys(int(p) for p in fixed_splits))
    )

    base_arrivals: tuple[TraceArrival, ...] = (
        () if isinstance(workload, WorkloadShape) else tuple(workload)
    )

    points: list[RateCliffPoint] = []
    cliff_rps: dict[str, float | None] = {}

    for scale in scales:
        if isinstance(workload, WorkloadShape):
            scaled = tuple(
                generate_shape(
                    workload,
                    block_size=base_cfg.block_size,
                    rate_scale=scale,
                )
            )
        else:
            scaled = tuple(transform_arrivals(base_arrivals, rate_scale=scale))

        span_s = max(1e-6, scaled[-1].at_s - scaled[0].at_s) if len(scaled) >= 2 else 1.0
        offered_rps = len(scaled) / span_s if scaled else 0.0

        rep = run_counterfactual(
            card,
            scaled,
            slo=slo,
            num_engines=num_engines,
            fixed_splits=chosen_splits,
            fixed_admissions=("predictive",),
            include_aggregated=include_aggregated,
            gpu_hour_usd=checked_usd,
            card_slug=card_slug,
            workers=workers,
            **config_overrides,
        )
        points.append(
            RateCliffPoint(
                rate_scale=scale,
                offered_rps=offered_rps,
                strategies=rep.strategies,
            )
        )
        for summary in rep.strategies:
            cliff_rps.setdefault(summary.strategy_id, None)
            if summary.attainment >= target_attainment:
                prev = cliff_rps[summary.strategy_id]
                if prev is None or offered_rps > prev:
                    cliff_rps[summary.strategy_id] = offered_rps

    return RateCliffResult(
        card=_card_summary_dict(card, slug=card_slug),
        slo=slo,
        num_engines=num_engines,
        total_gpus=num_engines * card.environment.tp_size,
        target_attainment=target_attainment,
        points=tuple(points),
        cliff_rps=cliff_rps,
    )


@dataclass(frozen=True)
class CardComparisonEntry:
    """Equal-GPU evaluation of one profile card inside `compare_cards`."""

    slug: str
    card: dict[str, Any]
    num_engines: int
    tp_size: int
    total_gpus: int
    adaptive: StrategySummary
    best_fixed: StrategySummary | None
    winner: StrategySummary


@dataclass(frozen=True)
class CardComparisonResult:
    """Equal-GPU comparison across multiple profile cards on one workload and SLO."""

    slo: SLO
    total_gpus: int
    gpu_hour_usd: float | None
    entries: tuple[CardComparisonEntry, ...]
    winner: CardComparisonEntry
    skipped: tuple[dict[str, Any], ...] = ()

    def to_document(self) -> dict[str, Any]:
        """Return a versioned `narwhal.simulation-report` document for card comparisons."""
        body: dict[str, Any] = {
            "kind": "compare_cards",
            "total_gpus": self.total_gpus,
            "gpu_hour_usd": self.gpu_hour_usd,
            "slo": _slo_dict(self.slo),
            "winner_slug": self.winner.slug,
            "entries": [
                {
                    "slug": entry.slug,
                    "card": dict(entry.card),
                    "num_engines": entry.num_engines,
                    "tp_size": entry.tp_size,
                    "total_gpus": entry.total_gpus,
                    "winner": entry.winner.to_dict(include_timeline=False),
                    "adaptive": entry.adaptive.to_dict(include_timeline=False),
                    "best_fixed": (
                        None
                        if entry.best_fixed is None
                        else entry.best_fixed.to_dict(include_timeline=False)
                    ),
                }
                for entry in self.entries
            ],
            "skipped": list(self.skipped),
        }
        return contracts.versioned(contracts.SIMULATION_REPORT, body)


def _normalize_card_item(
    item: ProfileCard | BundledCard | tuple[str, ProfileCard],
    index: int,
) -> tuple[str, ProfileCard]:
    if isinstance(item, BundledCard):
        return item.slug, item.card
    if isinstance(item, ProfileCard):
        env = item.environment
        slug = f"card-{index + 1}-{env.backend}-tp{env.tp_size}"
        return slug, item
    if (
        isinstance(item, tuple)
        and len(item) == 2
        and isinstance(item[0], str)
        and isinstance(item[1], ProfileCard)
    ):
        return item[0], item[1]
    raise ValueError("cards entries must be ProfileCard, BundledCard, or (slug, ProfileCard)")


def compare_cards(
    cards: Sequence[ProfileCard | BundledCard | tuple[str, ProfileCard]],
    arrivals: Iterable[TraceArrival],
    *,
    slo: SLO,
    total_gpus: int = 8,
    fixed_splits: Sequence[int] | None = None,
    gpu_hour_usd: float | None = None,
    skip_incompatible: bool = False,
    workers: int = 1,
    **config_overrides: Any,
) -> CardComparisonResult:
    """Compare multiple profile cards normalized to an equal total GPU budget."""
    if not cards:
        raise ValueError("cards must be nonempty")
    if isinstance(total_gpus, bool) or total_gpus < 2:
        raise ValueError("total_gpus must be an integer >= 2")
    checked_usd = _require_gpu_hour_usd(gpu_hour_usd)
    materialized = tuple(arrivals)

    entries: list[CardComparisonEntry] = []
    skipped: list[dict[str, Any]] = []

    for idx, raw_item in enumerate(cards):
        slug, card = _normalize_card_item(raw_item, idx)
        tp_size = card.environment.tp_size
        if total_gpus % tp_size != 0 or (total_gpus // tp_size) < 2:
            reason = (
                f"total_gpus={total_gpus} cannot form at least 2 engines of tp_size={tp_size} "
                f"for {slug!r}"
            )
            if not skip_incompatible:
                raise ValueError(reason)
            skipped.append({"slug": slug, "tp_size": tp_size, "reason": reason})
            continue

        num_engines = total_gpus // tp_size
        valid_splits = (
            None
            if fixed_splits is None
            else tuple(p for p in fixed_splits if 1 <= int(p) < num_engines)
        )
        rep = run_counterfactual(
            card,
            materialized,
            slo=slo,
            num_engines=num_engines,
            fixed_splits=valid_splits,
            fixed_admissions=("predictive",),
            gpu_hour_usd=checked_usd,
            card_slug=slug,
            workers=workers,
            **config_overrides,
        )
        entries.append(
            CardComparisonEntry(
                slug=slug,
                card=rep.card,
                num_engines=num_engines,
                tp_size=tp_size,
                total_gpus=total_gpus,
                adaptive=rep.adaptive,
                best_fixed=rep.best_fixed_predictive,
                winner=rep.winner,
            )
        )

    if not entries:
        raise ValueError(f"no compatible profile cards for total_gpus={total_gpus}")

    entries.sort(key=lambda e: _strategy_rank_key(e.winner), reverse=True)
    return CardComparisonResult(
        slo=slo,
        total_gpus=total_gpus,
        gpu_hour_usd=checked_usd,
        entries=tuple(entries),
        winner=entries[0],
        skipped=tuple(skipped),
    )
