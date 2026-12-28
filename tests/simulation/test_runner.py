"""Tests for the counterfactual runner, sizing sweeps, and 8x B200 multi-phase trace accuracy."""

from __future__ import annotations

import contextlib
import functools
import os
import statistics
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from narwhal import contracts
from narwhal.profiling.card import CardEnvironment, CardHandoff, ProfileCard
from narwhal.profiling.model import Profile
from narwhal.scheduling.control import SLO
from narwhal.simulation.cards import list_bundled_cards, load_bundled_card
from narwhal.simulation.engine import SimulationConfig, SplitSample
from narwhal.simulation.runner import (
    BOTTLENECKS,
    SimulationJob,
    classify_bottleneck,
    compare_cards,
    evaluate_jobs,
    find_min_engines,
    run_counterfactual,
    select_winner,
    sweep_rate_cliff,
)
from narwhal.simulation.traces import PhaseSpec, TraceArrival, WorkloadShape, generate_shape


def _make_card(
    make_sim_profile: Callable[..., Profile],
    *,
    model: str = "org/sim-model",
    tp_size: int = 1,
    slowdown: bool = False,
    handoff_fixed_s: float = 0.002,
    handoff_per_token_s: float = 2.0e-6,
    **profile_overrides: object,
) -> ProfileCard:
    profile = make_sim_profile("card", warm=True, slowdown=slowdown, **profile_overrides)
    env = CardEnvironment(
        gpu_model="NVIDIA B200",
        gpu_memory_gib=180.0,
        tp_size=tp_size,
        backend="vllm",
        backend_version="0.19.0",
        connector="nixl",
        model=model,
        dtype="fp8",
        kv_cache_dtype="fp8",
        max_num_seqs=128,
        block_size=64,
        attention_backend="flashinfer",
        graph_mode="piecewise",
        driver_version="570.124",
        kv_bytes_per_token=65_536,
    )
    handoff = CardHandoff(
        transport="ucx_rdma",
        fixed_s=handoff_fixed_s,
        per_token_s=handoff_per_token_s,
        bytes_per_s=2.5e10,
        calibrated_max_tokens=16_384,
    )
    return ProfileCard(
        environment=env,
        profile=profile,
        samples={"prefill_block_tokens": 64, "max_model_len": 16_384},
        handoff=handoff,
    )


def _tracing_active() -> bool:
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    return bool(
        monitoring is not None
        and any(monitoring.get_tool(tool_id) is not None for tool_id in range(6))
    )


def _coverage_or_contended() -> bool:
    if _tracing_active() or "COV_CORE_SOURCE" in os.environ:
        return True
    try:
        load_1m = os.getloadavg()[0]
    except OSError:
        return False
    cores = os.cpu_count() or 1
    return load_1m > max(1.5, cores * 0.25)


@contextlib.contextmanager
def _pause_coverage() -> Iterator[None]:
    cov_mod = sys.modules.get("coverage")
    active = cov_mod.Coverage.current() if cov_mod is not None else None
    running = bool(active is not None and _tracing_active())
    saved_env = {
        key: os.environ.pop(key)
        for key in tuple(os.environ)
        if key.startswith(("COV_CORE_", "COVERAGE_PROCESS_START"))
    }
    if running and active is not None:
        active.stop()
    try:
        yield
    finally:
        os.environ.update(saved_env)
        if running and active is not None:
            active.start()


def _steady_prefill_engines(
    timeline: tuple[SplitSample, ...],
    start_s: float,
    end_s: float,
) -> int:
    window = [sample.prefill_engines for sample in timeline if start_s <= sample.at_s <= end_s]
    assert window, f"no split samples in [{start_s}, {end_s}]"
    return round(statistics.median(window))


@functools.cache
def _b200_falsification_data() -> dict[str, Any]:
    with _pause_coverage():
        card = load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8")
        slo = SLO(ttft_s=2.1, tpot_s=0.045, router_overhead_s=0.05)
        fwd_phases = (
            PhaseSpec("p8k_1k", 660.0, 31.0, 8069, 1024, arrival="poisson"),
            PhaseSpec("d1k_8k", 720.0, 5.5, 1020, 8192, arrival="poisson"),
            PhaseSpec(
                "agentic",
                660.0,
                37.0,
                12266,
                512,
                prefix_tokens=9216,
                sessions=64,
                arrival="poisson",
            ),
            PhaseSpec("burst", 660.0, 34.0, 15648, 256, arrival="poisson"),
        )
        fwd = tuple(generate_shape(WorkloadShape(fwd_phases, seed=42), block_size=1152))
        rev = tuple(
            generate_shape(WorkloadShape(tuple(reversed(fwd_phases)), seed=42), block_size=1152)
        )
        base_cfg = SimulationConfig.from_card(
            card,
            slo=slo,
            num_engines=8,
            mode="adaptive",
            admission="predictive",
            request_timeout_s=420.0,
            retain_outcomes=False,
        )
        jobs = (
            SimulationJob("adaptive_fwd", base_cfg, fwd, retain_outcomes=False),
            SimulationJob(
                "fixed_4_4_fwd",
                replace(base_cfg, mode="fixed", fixed_prefill=4),
                fwd,
                retain_outcomes=False,
            ),
            SimulationJob(
                "fixed_1_7_fwd",
                replace(base_cfg, mode="fixed", fixed_prefill=1),
                fwd,
                retain_outcomes=False,
            ),
            SimulationJob("adaptive_rev", base_cfg, rev, retain_outcomes=False),
        )
        uncontended = not _coverage_or_contended()
        workers = min(4, os.cpu_count() or 1)
        evaluations = {ev.job_id: ev for ev in evaluate_jobs(jobs, workers=workers)}
    return {
        "fwd_len": len(fwd),
        "rev_len": len(rev),
        "uncontended": uncontended,
        "evaluations": evaluations,
    }


def test_run_counterfactual_evaluates_strategies_and_validates_contract(
    make_sim_profile: Callable[..., Profile],
) -> None:
    card_no_agg = _make_card(make_sim_profile, slowdown=False)
    slo = SLO(ttft_s=1.2, tpot_s=0.03, router_overhead_s=0.02)
    shape = WorkloadShape(
        phases=(
            PhaseSpec("prefill_wave", 6.0, 6.0, 4096, 64, arrival="uniform"),
            PhaseSpec("decode_wave", 6.0, 4.0, 512, 128, arrival="uniform"),
        ),
        seed=7,
    )
    arrivals = tuple(generate_shape(shape, block_size=64))

    report = run_counterfactual(
        card_no_agg,
        arrivals,
        slo=slo,
        num_engines=4,
        gpu_hour_usd=6.50,
        card_slug="synthetic-tp1",
        trace_label="two-phase",
    )

    assert report.aggregated_status == "not_profiled"
    assert report.aggregated is None
    assert len(report.strategies) == 7
    assert report.adaptive.mode == "adaptive"
    assert report.winner in report.strategies
    assert report.best_fixed_predictive is not None
    assert report.best_fixed_unbounded is not None
    assert report.adaptive.usd_per_1m_goodput_tokens is not None
    assert report.adaptive.usd_per_1m_goodput_tokens > 0.0
    assert report.adaptive.dominant_bottleneck in BOTTLENECKS

    doc = report.to_document()
    assert contracts.validate_document(doc, contracts.SIMULATION_REPORT) == 1
    assert doc["card"]["slug"] == "synthetic-tp1"
    assert doc["aggregated_status"] == "not_profiled"
    assert doc["winner"]["strategy_id"] == report.winner.strategy_id

    card_with_agg = _make_card(make_sim_profile, slowdown=True)
    report_agg = run_counterfactual(
        card_with_agg,
        arrivals[:16],
        slo=slo,
        num_engines=4,
        fixed_splits=(2,),
    )
    assert report_agg.aggregated_status == "simulated"
    assert report_agg.aggregated is not None
    assert report_agg.aggregated.mode == "aggregated"

    report_disabled = run_counterfactual(
        card_with_agg,
        arrivals[:8],
        slo=slo,
        num_engines=4,
        fixed_splits=(),
        include_aggregated=False,
    )
    assert report_disabled.aggregated_status == "disabled"


def test_bottleneck_classification_and_input_validation(
    make_sim_profile: Callable[..., Profile],
) -> None:
    slo = SLO(ttft_s=0.4, tpot_s=0.02, router_overhead_s=0.02)

    ood_card = _make_card(make_sim_profile)
    ood_arrivals = tuple(
        TraceArrival(at_s=i * 0.1, input_tokens=20_000, output_tokens=64) for i in range(8)
    )
    ood_report = run_counterfactual(ood_card, ood_arrivals, slo=slo, num_engines=2, fixed_splits=())
    assert ood_report.adaptive.out_of_domain_requests == 8
    assert ood_report.adaptive.dominant_bottleneck == "out_of_domain"

    empty_report = run_counterfactual(ood_card, (), slo=slo, num_engines=2, fixed_splits=())
    assert empty_report.adaptive.dominant_bottleneck == "none"

    slow_handoff_card = _make_card(
        make_sim_profile,
        handoff_fixed_s=0.05,
        handoff_per_token_s=1.2e-4,
    )
    handoff_arrivals = tuple(
        TraceArrival(at_s=i * 0.5, input_tokens=4096, output_tokens=32) for i in range(8)
    )
    handoff_report = run_counterfactual(
        slow_handoff_card,
        handoff_arrivals,
        slo=slo,
        num_engines=2,
        fixed_splits=(),
    )
    assert handoff_report.adaptive.dominant_bottleneck == "handoff_bandwidth"

    slow_decode_card = _make_card(make_sim_profile, tpot_intercept=0.035)
    dec_cfg = SimulationConfig.from_card(
        slow_decode_card,
        slo=slo,
        num_engines=2,
        mode="fixed",
        fixed_prefill=1,
        admission="none",
    )
    dec_jobs = evaluate_jobs((SimulationJob("dec", dec_cfg, handoff_arrivals),), workers=1)
    assert classify_bottleneck(dec_jobs[0].result, dec_cfg) == "decode_tpot_saturation"

    assert evaluate_jobs(()) == ()
    with pytest.raises(ValueError, match="workers"):
        evaluate_jobs(
            (SimulationJob("dec", dec_cfg, handoff_arrivals, retain_outcomes=False),),
            workers=0,
        )
    dropped = evaluate_jobs(
        (SimulationJob("dec", dec_cfg, handoff_arrivals, retain_outcomes=False),),
        workers=1,
    )
    assert dropped[0].result.outcomes == ()

    with pytest.raises(ValueError, match="empty"):
        select_winner(())
    with pytest.raises(ValueError, match="num_engines"):
        run_counterfactual(ood_card, (), slo=slo, num_engines=1)
    with pytest.raises(ValueError, match="fixed_splits"):
        run_counterfactual(ood_card, (), slo=slo, num_engines=4, fixed_splits=(4,))
    with pytest.raises(ValueError, match="gpu_hour_usd"):
        run_counterfactual(ood_card, (), slo=slo, num_engines=4, gpu_hour_usd=-1.0)


def test_find_min_engines_and_rate_cliff(
    make_sim_profile: Callable[..., Profile],
) -> None:
    slo = SLO(ttft_s=0.45, tpot_s=0.03, router_overhead_s=0.02)
    card_tp1 = _make_card(
        make_sim_profile,
        model="org/fast-tp1",
        tp_size=1,
        ttft_b=7.5e-5,
    )
    shape = WorkloadShape(
        phases=(PhaseSpec("steady", 25.0, 8.0, 4096, 32, arrival="uniform"),),
        seed=11,
    )
    arrivals = tuple(generate_shape(shape, block_size=64))

    sizing = find_min_engines(
        card_tp1,
        arrivals,
        slo=slo,
        target_attainment=0.95,
        min_engines=2,
        max_engines=8,
        gpu_hour_usd=5.0,
    )
    assert sizing.recommended_engines is not None
    assert 2 <= sizing.recommended_engines <= 8
    assert sizing.recommended is not None
    assert sizing.recommended.attainment >= 0.95
    below = [t for t in sizing.trials if t.num_engines == sizing.recommended_engines - 1]
    if sizing.recommended_engines > 2:
        assert below
        assert below[0].summary.attainment < 0.95
    assert contracts.validate_document(sizing.to_document(), contracts.SIMULATION_REPORT) == 1

    impossible = find_min_engines(
        _make_card(make_sim_profile, tpot_intercept=0.10),
        arrivals[:8],
        slo=slo,
        target_attainment=0.95,
        min_engines=2,
        max_engines=3,
    )
    assert impossible.recommended_engines is None

    cliff = sweep_rate_cliff(
        card_tp1,
        shape,
        slo=slo,
        num_engines=4,
        rate_scales=(0.5, 1.0, 2.0),
        target_attainment=0.95,
        fixed_splits=(2,),
    )
    assert len(cliff.points) == 3
    assert cliff.points[0].offered_rps < cliff.points[-1].offered_rps
    assert "adaptive" in cliff.cliff_rps
    assert contracts.validate_document(cliff.to_document(), contracts.SIMULATION_REPORT) == 1


def test_equal_gpu_compare_cards(
    make_sim_profile: Callable[..., Profile],
) -> None:
    slo = SLO(ttft_s=0.45, tpot_s=0.03, router_overhead_s=0.02)
    card_tp1 = _make_card(make_sim_profile, model="org/fast-tp1", tp_size=1)
    card_tp2 = _make_card(make_sim_profile, model="org/large-tp2", tp_size=2)
    arrivals = tuple(
        generate_shape(
            WorkloadShape((PhaseSpec("short", 4.0, 5.0, 1024, 32, arrival="uniform"),)),
            block_size=64,
        )
    )

    comparison = compare_cards(
        (card_tp1, ("tp2-slug", card_tp2)),
        arrivals,
        slo=slo,
        total_gpus=8,
        fixed_splits=(1,),
        gpu_hour_usd=6.0,
    )
    by_tp = {entry.tp_size: entry for entry in comparison.entries}
    assert by_tp[1].num_engines == 8
    assert by_tp[2].num_engines == 4
    assert comparison.winner.total_gpus == 8
    assert contracts.validate_document(comparison.to_document(), contracts.SIMULATION_REPORT) == 1

    with pytest.raises(ValueError, match="tp_size"):
        compare_cards((("tp2-slug", card_tp2),), arrivals, slo=slo, total_gpus=3)

    skipped_cmp = compare_cards(
        (card_tp1, ("tp2-slug", card_tp2)),
        arrivals[:10],
        slo=slo,
        total_gpus=3,
        fixed_splits=(),
        skip_incompatible=True,
    )
    assert len(skipped_cmp.entries) == 1
    assert len(skipped_cmp.skipped) == 1

    bundled_cmp = compare_cards(
        list_bundled_cards(),
        arrivals[:8],
        slo=SLO(ttft_s=2.5, tpot_s=0.06, router_overhead_s=0.05),
        total_gpus=8,
        fixed_splits=(),
    )
    assert len(bundled_cmp.entries) == 10
    assert {entry.total_gpus for entry in bundled_cmp.entries} == {8}


@pytest.mark.no_cover
@pytest.mark.timeout(45)
@pytest.mark.parametrize(
    ("case_id", "hw_attainment", "expected_splits"),
    [
        (
            "adaptive_fwd",
            0.9582,
            (
                ((480.0, 650.0), 4),
                ((1150.0, 1360.0), 1),
                ((1850.0, 2020.0), 5),
                ((2500.0, 2680.0), 6),
            ),
        ),
        ("fixed_4_4_fwd", 0.8903, ()),
        ("fixed_1_7_fwd", 0.5081, ()),
        (
            "adaptive_rev",
            0.9409,
            (
                ((480.0, 650.0), 6),
                ((1140.0, 1300.0), 5),
                ((1850.0, 2020.0), 1),
                ((2500.0, 2680.0), 3),
            ),
        ),
    ],
)
def test_b200_45m_workload_shifts_falsification(
    case_id: str,
    hw_attainment: float,
    expected_splits: tuple[tuple[tuple[float, float], int], ...],
) -> None:
    data = _b200_falsification_data()
    assert data["fwd_len"] == 71_565
    assert data["rev_len"] == 71_623
    uncontended: bool = data["uncontended"]
    evaluation = data["evaluations"][case_id]

    diff_pp = abs(evaluation.result.attainment - hw_attainment) * 100.0
    assert diff_pp <= 5.0, (
        f"{case_id}: simulated {evaluation.result.attainment:.4f} vs hardware {hw_attainment:.4f} "
        f"({diff_pp:.2f} pp > 5.0 pp)"
    )

    for (start_s, end_s), expected_prefill in expected_splits:
        observed_p = _steady_prefill_engines(evaluation.result.split_timeline, start_s, end_s)
        assert abs(observed_p - expected_prefill) <= 1, (
            f"{case_id} [{start_s}, {end_s}] prefill={observed_p}, expected {expected_prefill}"
        )

    if case_id == "adaptive_fwd" and uncontended:
        assert evaluation.cpu_s < 3.0, f"{case_id} took {evaluation.cpu_s:.3f}s CPU (>= 3.0s)"
        assert evaluation.wall_s < 5.0
    elif uncontended:
        assert evaluation.cpu_s < 3.5, f"{case_id} took {evaluation.cpu_s:.3f}s CPU (>= 3.5s)"
        assert evaluation.wall_s < 5.0
    else:
        assert evaluation.cpu_s < 40.0
