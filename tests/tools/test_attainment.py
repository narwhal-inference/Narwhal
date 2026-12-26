"""Tests for the SLO attainment of a benchmark point from its AIPerf records."""

from __future__ import annotations

import json

import pytest

from tools.measurement.attainment import score


def _record(
    rid: str,
    *,
    ttft_ms: float | None = 100.0,
    tpot_ms: float | None = 20.0,
    tokens: int | None = 10,
    error: dict | None = None,
    phase: str = "profiling",
    cancelled: bool = False,
) -> dict:
    metrics: dict = {}
    if ttft_ms is not None:
        metrics["time_to_first_token"] = {"value": ttft_ms, "unit": "ms"}
    if tpot_ms is not None:
        metrics["inter_token_latency"] = {"value": tpot_ms, "unit": "ms"}
    if tokens is not None:
        metrics["output_sequence_length"] = {"value": tokens, "unit": "tokens"}
    return {
        "metadata": {
            "x_request_id": rid,
            "benchmark_phase": phase,
            **({"was_cancelled": True} if cancelled else {}),
        },
        "metrics": metrics,
        "error": error,
    }


def test_score_names_unreadable_record_line(tmp_path):
    path = tmp_path / "records.jsonl"
    row = {
        "metadata": {"x_request_id": "r", "benchmark_phase": "profiling"},
        "metrics": {"time_to_first_token": {"value": 1.0, "unit": "h"}},
        "error": None,
    }
    path.write_text(json.dumps(row) + "\n")

    with pytest.raises(ValueError, match=r"records\.jsonl:1: time_to_first_token has unit"):
        score(path, 1, 0.5, 0.1, 0.9)


def test_score_breaks_down_misses_and_computes_percentiles(tmp_path):
    path = tmp_path / "records.jsonl"
    rows = [
        _record("warmup", ttft_ms=5000.0, tpot_ms=500.0, phase="warmup"),
        _record("ok-1", ttft_ms=100.0, tpot_ms=10.0, tokens=8),
        _record("ok-1tok", ttft_ms=200.0, tpot_ms=None, tokens=1),
        _record("slow-ttft", ttft_ms=600.0, tpot_ms=20.0, tokens=8),
        _record("slow-tpot", ttft_ms=300.0, tpot_ms=120.0, tokens=8),
        _record("slow-both", ttft_ms=800.0, tpot_ms=150.0, tokens=8),
        _record("shed", ttft_ms=None, tpot_ms=None, error={"code": 429, "message": "busy"}),
        _record("timeout", ttft_ms=None, tpot_ms=None, error={"code": 504, "message": "late"}),
        _record("cancelled", ttft_ms=None, tpot_ms=None, cancelled=True),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    result = score(path, offered=10, ttft_s=0.5, tpot_s=0.05, share=0.2)

    assert result["offered"] == 10
    assert result["recorded"] == 8
    assert result["within_slo"] == 2
    assert result["attainment"] == pytest.approx(0.2)
    assert result["met"] is True
    assert result["misses"] == {
        "ttft_exceeded": 1,
        "tpot_exceeded": 1,
        "both_exceeded": 1,
        "http_429": 1,
        "http_504": 1,
        "cancelled": 1,
        "unrecorded": 2,
    }
    assert sum(result["misses"].values()) == result["offered"] - result["within_slo"]
    assert result["ttft_s"] == {
        "p50": pytest.approx(0.3),
        "p95": pytest.approx(0.8),
        "p99": pytest.approx(0.8),
    }
    assert result["tpot_s"] == {
        "p50": pytest.approx(0.02),
        "p95": pytest.approx(0.15),
        "p99": pytest.approx(0.15),
    }


def test_score_returns_none_percentiles_when_no_request_completes(tmp_path):
    path = tmp_path / "records.jsonl"
    rows = [
        _record("r1", ttft_ms=None, tpot_ms=None, error={"code": 429}),
        _record("r2", ttft_ms=None, tpot_ms=None, error={"code": 503}),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    result = score(path, offered=3, ttft_s=2.1, tpot_s=0.045, share=0.9)

    assert result["within_slo"] == 0
    assert result["met"] is False
    assert result["misses"] == {
        "ttft_exceeded": 0,
        "tpot_exceeded": 0,
        "both_exceeded": 0,
        "http_429": 1,
        "http_503": 1,
        "unrecorded": 1,
    }
    assert result["ttft_s"] == {"p50": None, "p95": None, "p99": None}
    assert result["tpot_s"] == {"p50": None, "p95": None, "p99": None}
