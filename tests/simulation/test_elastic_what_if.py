"""Tests for elastic fleet simulation, active GPU-hour billing, and CLI integration."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from narwhal import contracts
from narwhal.profiling.card import CardEnvironment, CardHandoff, ProfileCard
from narwhal.scheduling.autoscaling import AutoscalingConfig
from narwhal.simulation import cli
from narwhal.simulation.cards import bundled_card_paths
from narwhal.simulation.engine import SimulationConfig, VirtualEnginePool
from narwhal.simulation.report import (
    build_fleet_document,
    render_html_report,
    render_markdown_summary,
)
from narwhal.simulation.runner import run_counterfactual, summarize_strategy
from narwhal.simulation.traces import TraceArrival, generate_shape, parse_shape


def _make_card(profile, *, tp_size: int = 1) -> ProfileCard:
    return ProfileCard(
        profile=profile,
        environment=CardEnvironment(
            model="test-model",
            gpu_model="TestGPU",
            gpu_memory_gib=80.0,
            tp_size=tp_size,
            backend="vllm",
            backend_version="0.8.0",
            connector="nixl",
            dtype="bfloat16",
            kv_cache_dtype="auto",
            block_size=64,
            max_num_seqs=16,
            attention_backend="flashinfer",
            graph_mode="piecewise",
            driver_version="570.124",
            kv_bytes_per_token=65_536,
        ),
        handoff=CardHandoff(transport="ucx_rdma", fixed_s=0.002, per_token_s=1.0e-6),
        samples={},
    )


def _burst_then_idle_arrivals() -> tuple[TraceArrival, ...]:
    arrivals: list[TraceArrival] = []
    idx = 0
    # Heavy burst: 0..60s at 12 req/s of 4096-token prompts.
    t = 0.0
    while t < 60.0:
        arrivals.append(
            TraceArrival(
                at_s=t,
                input_tokens=4096,
                output_tokens=128,
                request_id=f"r-{idx}",
                phase="burst",
            )
        )
        idx += 1
        t += 1.0 / 12.0
    # Quiet tail: 60..220s at 0.25 req/s of 256-token prompts to allow scale-down.
    t = 60.0
    while t < 220.0:
        arrivals.append(
            TraceArrival(
                at_s=t,
                input_tokens=256,
                output_tokens=32,
                request_id=f"r-{idx}",
                phase="quiet",
            )
        )
        idx += 1
        t += 4.0
    return tuple(arrivals)


def test_elastic_pool_scales_out_with_boot_latency_and_scales_in_prefill_first(
    make_sim_profile, default_slo
):
    profile = make_sim_profile(decode_max_requests=16)
    arrivals = _burst_then_idle_arrivals()
    auto_cfg = AutoscalingConfig(
        advisory=False,
        min_engines=2,
        max_engines=6,
        target_utilization=0.70,
        scale_up_cooldown_s=10.0,
        scale_down_cooldown_s=20.0,
        scale_up_confirmations=1,
        scale_down_confirmations=2,
        hysteresis_margin=0.10,
    )
    cfg = SimulationConfig(
        profile=profile,
        slo=default_slo,
        num_engines=2,
        mode="elastic",
        admission="predictive",
        min_engines=2,
        max_engines=6,
        boot_latency_s=10.0,
        tp_size=2,
        reactive_window_s=30.0,
        reactive_step_s=5.0,
        reactive_evidence_span_s=10.0,
        reactive_evidence_max_span_s=20.0,
        reactive_evidence_min_arrivals=2,
        autoscaling=auto_cfg,
    )
    res = VirtualEnginePool(cfg).run(arrivals)

    assert res.scale_up_events >= 1
    assert res.scale_down_events >= 1
    assert res.peak_active_engines > 2
    assert res.mean_active_engines > 2.0
    assert res.mean_active_engines < float(res.peak_active_engines)
    peak_gpu_hours = res.peak_active_engines * 2 * (res.duration_s / 3600.0)
    assert 0.0 < res.active_gpu_hours < peak_gpu_hours
    assert res.active_gpu_hours == pytest.approx(
        res.mean_active_engines * 2 * (res.duration_s / 3600.0), rel=1e-4
    )

    # First 9s must stay at initial 2 engines because boot_latency_s == 10.0.
    early = [s for s in res.split_timeline if s.at_s < 10.0]
    assert early
    assert all(s.prefill_engines + s.decode_engines == 2 for s in early)


def test_run_counterfactual_elastic_billing_and_reports(make_sim_profile, default_slo):
    profile = make_sim_profile(decode_max_requests=16)
    card = _make_card(profile, tp_size=2)
    shape = parse_shape(
        "name=surge,duration=40s,rps=10,in=4096,out=128,arrival=uniform;"
        "name=low,duration=80s,rps=0.5,in=256,out=32,arrival=uniform"
    )
    arrivals = tuple(generate_shape(shape, block_size=64))
    auto_cfg = AutoscalingConfig(
        advisory=False,
        min_engines=2,
        max_engines=6,
        scale_up_cooldown_s=5.0,
        scale_down_cooldown_s=15.0,
        scale_up_confirmations=1,
        scale_down_confirmations=2,
    )
    report = run_counterfactual(
        card,
        arrivals,
        slo=default_slo,
        num_engines=2,
        fixed_splits=(1,),
        fixed_admissions=("predictive",),
        include_aggregated=False,
        include_elastic=True,
        min_engines=2,
        max_engines=6,
        boot_latency_s=5.0,
        autoscaling=auto_cfg,
        gpu_hour_usd=4.50,
        reactive_window_s=30.0,
        reactive_step_s=5.0,
        reactive_evidence_span_s=10.0,
        reactive_evidence_max_span_s=20.0,
        reactive_evidence_min_arrivals=2,
    )

    assert report.elastic is not None
    assert report.elastic.mode == "elastic"
    assert report.elastic.label == "Narwhal Elastic"
    assert report.elastic.fleet_cost_usd is not None
    assert report.elastic.fleet_cost_usd == pytest.approx(
        report.elastic.active_gpu_hours * 4.50, rel=1e-4
    )

    doc = report.to_document(include_timelines=False)
    assert "elastic" in doc
    assert doc["elastic"]["active_gpu_hours"] > 0.0

    md = render_markdown_summary(report)
    assert "Narwhal Elastic" in md
    assert "Active GPU-h" in md
    assert "Mean Eng" in md
    assert "Scale +/-" in md

    html = render_html_report(report, card=card)
    assert "Narwhal Elastic" in html
    assert "Active GPU-h" in html

    fleet_doc = build_fleet_document(report.elastic, card=card, slo=default_slo)
    assert fleet_doc["spec"]["controller"]["advisory"] is False


def test_what_if_cli_elastic_json_and_validation(capsys):
    card_path = bundled_card_paths()[0]

    rc = cli.main(
        [
            "--format",
            "json",
            "--card",
            str(card_path),
            "--shape",
            "name=burst,duration=30s,rps=6,in=2048,out=64,arrival=uniform",
            "--strategy",
            "elastic",
            "--engines",
            "2",
            "--min-engines",
            "2",
            "--max-engines",
            "4",
            "--boot-latency-s",
            "5",
            "--gpu-hour-usd",
            "4.0",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert contracts.validate_document(payload, contracts.COMMAND_RESULT) == 1
    assert contracts.validate_document(payload["data"], contracts.SIMULATION_REPORT) == 1
    assert payload["status"] == "success"
    assert "elastic" in payload["data"]
    assert payload["data"]["elastic"]["mode"] == "elastic"

    # Reject invalid elastic flag combinations.
    for bad_args in (
        ["--strategy", "elastic", "--engines", "4", "--min-engines", "6", "--max-engines", "8"],
        ["--strategy", "elastic", "--engines", "4", "--max-engines", "2"],
        ["--strategy", "elastic", "--boot-latency-s", "-1"],
        ["--strategy", "elastic", "--cliff"],
    ):
        rc_bad = cli.main(["--card", str(card_path), "--no-interactive", *bad_args])
        assert rc_bad == 2
        capsys.readouterr()


def test_elastic_simulation_excludes_p2_load_from_scale_out(make_sim_profile, default_slo):
    profile = make_sim_profile(decode_max_requests=16)
    arrivals = tuple(
        TraceArrival(
            at_s=idx * 0.1,
            input_tokens=4096,
            output_tokens=256,
            request_id=f"p2-{idx}",
            phase="p2_flood",
            priority="P2",
        )
        for idx in range(250)
    )
    cfg = SimulationConfig(
        profile=profile,
        slo=default_slo,
        num_engines=2,
        mode="elastic",
        admission="predictive",
        min_engines=2,
        max_engines=6,
        boot_latency_s=5.0,
        reactive_window_s=20.0,
        reactive_step_s=5.0,
        autoscaling=AutoscalingConfig(
            advisory=False,
            min_engines=2,
            max_engines=6,
            scale_up_confirmations=1,
            refusal_count_trigger=1,
        ),
    )
    res = VirtualEnginePool(cfg).run(arrivals)
    assert res.scale_up_events == 0
    assert res.peak_active_engines == 2


def test_simulation_config_elastic_bounds_validation(make_sim_profile, default_slo):
    profile = make_sim_profile()
    base = SimulationConfig(
        profile=profile,
        slo=default_slo,
        num_engines=4,
        mode="elastic",
        min_engines=2,
        max_engines=8,
        boot_latency_s=30.0,
    )
    assert base.boot_latency_s == 30.0

    with pytest.raises(ValueError, match="min_engines"):
        replace(base, min_engines=1)
    with pytest.raises(ValueError, match="num_engines must be at least min_engines"):
        replace(base, num_engines=2, min_engines=3)
    with pytest.raises(ValueError, match="num_engines must not exceed max_engines"):
        replace(base, num_engines=6, max_engines=4)
    with pytest.raises(ValueError, match="boot_latency_s"):
        replace(base, boot_latency_s=-5.0)


def test_elastic_simulation_p2_only_with_prefill_on_decode_and_idle_scale_down(
    make_sim_profile, default_slo
):
    # With prefill_on_decode=True (_lite_monitor is False), P2 cohort tokens must stay excluded.
    profile = make_sim_profile(decode_max_requests=16)
    p2_arrivals = tuple(
        TraceArrival(
            at_s=idx * 0.1,
            input_tokens=4096,
            output_tokens=256,
            request_id=f"p2-pod-{idx}",
            phase="p2_flood",
            priority="P2",
        )
        for idx in range(200)
    )
    p2_cfg = SimulationConfig(
        profile=profile,
        slo=default_slo,
        num_engines=2,
        mode="elastic",
        admission="predictive",
        prefill_on_decode=True,
        min_engines=2,
        max_engines=6,
        boot_latency_s=5.0,
        reactive_window_s=20.0,
        reactive_step_s=5.0,
        autoscaling=AutoscalingConfig(
            advisory=False,
            min_engines=2,
            max_engines=6,
            scale_up_confirmations=1,
            refusal_count_trigger=1,
        ),
    )
    p2_res = VirtualEnginePool(p2_cfg).run(p2_arrivals)
    assert p2_res.scale_up_events == 0
    assert p2_res.peak_active_engines == 2

    # summarize_strategy must scale active_gpu_hours and cost by explicit tp_size override.
    summary_tp1 = summarize_strategy(
        strategy_id="elastic",
        label="Narwhal Elastic",
        config=p2_cfg,
        result=p2_res,
        tp_size=1,
        gpu_hour_usd=4.0,
    )
    summary_tp4 = summarize_strategy(
        strategy_id="elastic",
        label="Narwhal Elastic",
        config=p2_cfg,
        result=p2_res,
        tp_size=4,
        gpu_hour_usd=4.0,
    )
    assert summary_tp4.active_gpu_hours == pytest.approx(summary_tp1.active_gpu_hours * 4.0)
    assert summary_tp4.fleet_cost_usd == pytest.approx(summary_tp1.fleet_cost_usd * 4.0)

    # Burst followed by completely idle tail must scale back down to min_engines.
    burst_then_idle = (
        *tuple(
            TraceArrival(
                at_s=idx * 0.08,
                input_tokens=4096,
                output_tokens=128,
                request_id=f"burst-{idx}",
                phase="burst",
                priority="P0",
            )
            for idx in range(250)
        ),
        TraceArrival(
            at_s=260.0,
            input_tokens=256,
            output_tokens=16,
            request_id="sentinel-end",
            phase="idle",
            priority="P0",
        ),
    )
    idle_cfg = SimulationConfig(
        profile=profile,
        slo=default_slo,
        num_engines=2,
        mode="elastic",
        admission="predictive",
        min_engines=2,
        max_engines=6,
        boot_latency_s=5.0,
        reactive_window_s=60.0,
        reactive_step_s=5.0,
        reactive_evidence_span_s=30.0,
        reactive_evidence_max_span_s=60.0,
        reactive_evidence_min_arrivals=10,
        autoscaling=AutoscalingConfig(
            advisory=False,
            min_engines=2,
            max_engines=6,
            scale_up_cooldown_s=15.0,
            scale_down_cooldown_s=30.0,
            scale_up_confirmations=1,
            scale_down_confirmations=1,
        ),
    )
    idle_res = VirtualEnginePool(idle_cfg).run(burst_then_idle)
    assert idle_res.scale_up_events >= 1
    assert idle_res.scale_down_events >= 1
