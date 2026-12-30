"""Tests for time-weighted active GPU-hours in phase_trace score and sweep-slo."""

from __future__ import annotations

import json

import pytest

from tools.measurement import phase_trace

GPU_A = "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
GPU_B = "GPU-11111111-2222-3333-4444-555555555555"


def _spec() -> dict:
    return {
        "schema": 1,
        "slo": {"ttft_s": 2.0, "tpot_s": 0.05, "share": 0.95},
        "phases": [
            {
                "name": "elastic_phase",
                "duration_s": 100.0,
                "rate_rps": 0.04,
                "input_tokens": 256,
                "output_tokens": 1000,
                "arrival": "uniform",
            }
        ],
    }


def _rows() -> list[dict]:
    # Request span is [100.0, 200.0] = 100 s across 4 passing requests (4000 output tokens).
    return [
        {
            "index": idx,
            "phase": "elastic_phase",
            "phase_offset_s": idx * 25.0,
            "started_epoch_s": 100.0 + idx * 25.0,
            "finished_epoch_s": 125.0 + idx * 25.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.5,
            "tpot_s": 0.02,
            "output_tokens": 1000,
        }
        for idx in range(4)
    ]


def test_score_and_sweep_slo_integrate_state_timeline_active_gpu_hours(tmp_path):
    # 2 engines for [100, 150) and 4 engines for [150, 200) -> mean 3 engines * 2 GPUs/eng = 6 GPUs.
    timeline = [
        {"epoch_s": 100.0, "autoscaling": {"active_total": 2}},
        {"epoch_s": 150.0, "autoscaling": {"active_total": 4}},
        {"epoch_s": 200.0, "autoscaling": {"active_total": 4}},
    ]
    dcgm_text = (
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU_A}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU_A}"}} 500.0\n'
    )
    gpu_samples = [
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 95.0}},
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 205.0}},
    ]
    exporters = {"e0": {"url": "http://127.0.0.1:9400/metrics", "gpus": [GPU_A]}}

    phases_path = tmp_path / "phases.json"
    rows_path = tmp_path / "requests.jsonl"
    timeline_path = tmp_path / "timeline.jsonl"
    samples_path = tmp_path / "gpu-samples.json"
    exporters_path = tmp_path / "exporters.json"
    out_path = tmp_path / "grid.json"

    phases_path.write_text(json.dumps(_spec()))
    rows_path.write_text("".join(json.dumps(r) + "\n" for r in _rows()))
    timeline_path.write_text("".join(json.dumps(s) + "\n" for s in timeline))
    samples_path.write_text(json.dumps(gpu_samples))
    exporters_path.write_text(json.dumps(exporters))

    rc = phase_trace.main(
        [
            "sweep-slo",
            "--phases",
            str(phases_path),
            "--requests",
            str(rows_path),
            "--state-timeline",
            str(timeline_path),
            "--gpus-per-engine",
            "2",
            "--gpu-samples",
            str(samples_path),
            "--gpu-exporters",
            str(exporters_path),
            "--ttft-grid",
            "2.0",
            "--tpot-grid",
            "0.05",
            "--gpu-hour-usd",
            "4.0",
            "--kwh-usd",
            "0.10",
            "--pue",
            "1.25",
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    grid = json.loads(out_path.read_text())
    agg = grid["cells"][0]["aggregate"]

    assert agg["mean_active_gpus"] == pytest.approx(6.0)
    expected_gpu_h = 6.0 * (100.0 / 3600.0)
    assert agg["active_gpu_hours"] == pytest.approx(expected_gpu_h)
    assert agg["goodput_tok_per_s_per_gpu"] == pytest.approx(40.0 / 6.0)
    # 500 W * 100 s = 50,000 J.
    assert agg["energy_j"] == pytest.approx(50_000.0)
    expected_cost = expected_gpu_h * 4.0 + (50_000.0 / 3_600_000.0) * 1.25 * 0.10
    assert agg["tco_per_1m_goodput_tokens"] == pytest.approx((expected_cost / 4000.0) * 1_000_000.0)


def test_score_phases_derives_time_weighted_gpus_from_variable_dcgm_samples():
    # GPU_A runs full [100, 200] (100 s); GPU_B runs only [150, 200] (50 s) -> mean 1.5 GPUs.
    dcgm_a = (
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU_A}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU_A}"}} 400.0\n'
    )
    dcgm_ab = (
        dcgm_a + f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU_B}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU_B}"}} 400.0\n'
    )
    samples = [
        {"gpu:0": dcgm_a, "read_at": {"gpu:0": 100.0}},
        {"gpu:0": dcgm_ab, "read_at": {"gpu:0": 150.0}},
        {"gpu:0": dcgm_ab, "read_at": {"gpu:0": 200.0}},
    ]
    exporters = {"e0": {"url": "http://127.0.0.1:9400/metrics", "gpus": [GPU_A, GPU_B]}}
    scored = phase_trace.score_phases(
        _spec(),
        _rows(),
        gpu_samples=samples,
        gpu_exporters=exporters,
        gpu_hour_usd=4.0,
        kwh_usd=0.0,
    )
    agg = scored["aggregate"]
    assert agg["mean_active_gpus"] == pytest.approx(1.5)
    assert agg["active_gpu_hours"] == pytest.approx(1.5 * (100.0 / 3600.0))
    expected_cost = 1.5 * (100.0 / 3600.0) * 4.0
    assert agg["tco_per_1m_goodput_tokens"] == pytest.approx((expected_cost / 4000.0) * 1_000_000.0)


def test_score_phases_falls_back_to_static_gpus_without_timeline_or_dcgm():
    scored = phase_trace.score_phases(
        _spec(),
        _rows(),
        gpus=4,
        gpu_hour_usd=4.0,
        kwh_usd=0.0,
    )
    agg = scored["aggregate"]
    assert agg["mean_active_gpus"] == pytest.approx(4.0)
    assert agg["active_gpu_hours"] == pytest.approx(4.0 * (100.0 / 3600.0))
