"""Tests for live Rich progress rendering of `ToolActivity` in a headless console."""

from __future__ import annotations

import io
import re

import pytest
from rich.console import Console

from narwhal.observability.tools import ToolActivity
from narwhal.terminal.activity_view import live_activity, render_activity_frame

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _render_text(
    activity: ToolActivity, *, title: str, width: int = 120, no_color: bool = False
) -> str:
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        width=width,
        force_terminal=True,
        no_color=no_color,
        color_system=None if no_color else "standard",
    )
    frame = render_activity_frame(
        activity.snapshot(),
        title=title,
        width=width,
        no_color=no_color,
        ascii_only=False,
    )
    console.print(frame)
    return buffer.getvalue()


@pytest.mark.parametrize("count", [2, 4, 8])
def test_calibration_renders_directed_kv_matrix(count):
    activity = ToolActivity("calibration")
    engines = [f"e{i}" for i in range(1, count + 1)]
    activity.set_engines_order(engines)
    activity.plan(count * (count - 1))
    activity.record_gate("reach", "ok")
    activity.record_gate("consume", "running")
    for src in engines:
        for dst in engines:
            if src == dst:
                continue
            status = "ok" if src == engines[0] else "active" if dst == engines[0] else "wait"
            activity.record_pair(
                src,
                dst,
                status,
                latency_ms=42.0 if status == "ok" else None,
                done=3 if status == "active" else 0,
                total=10,
            )
    activity.advance(count - 1)

    text = ANSI.sub("", _render_text(activity, title="narwhal check calibrate", width=130))
    assert "src \\ dst" in text
    assert "42ms" in text
    assert "3/10" in text
    assert "reach" in text


def test_narrow_and_large_fleet_fall_back_to_producer_summary():
    activity = ToolActivity("calibration")
    engines = [f"e{i}" for i in range(1, 13)]
    activity.set_engines_order(engines)
    activity.plan(12)
    for src in engines:
        for dst in engines:
            if src != dst:
                activity.record_pair(src, dst, "ok", latency_ms=25.0)
    text = ANSI.sub("", _render_text(activity, title="narwhal check calibrate", width=80))
    assert "Producer" in text
    assert "Median ms" in text
    assert "src \\ dst" not in text

    small = ToolActivity("calibration")
    small.set_engines_order(["e1", "e2", "e3", "e4", "e5", "e6"])
    small.record_pair("e1", "e2", "ok", latency_ms=15.0)
    narrow = ANSI.sub("", _render_text(small, title="narrow", width=70))
    assert "Producer" in narrow
    assert "src \\ dst" not in narrow


def test_profile_sweep_renders_r2_and_mape_columns():
    activity = ToolActivity("profiling")
    activity.set_engines_order(["e1", "e2"])
    activity.plan(2)
    activity.record_engine_sweep(
        "e1", stage="done", completed=1, total=1, prefill_r2=0.998, decode_mape=0.021
    )
    activity.record_engine_sweep(
        "e2", stage="sweeping", completed=0, total=1, prefill_r2=None, decode_mape=None
    )
    activity.advance(1)
    text = ANSI.sub("", _render_text(activity, title="narwhal profile sweep"))
    assert "Prefill R2" in text
    assert "Decode MAPE" in text
    assert "0.998" in text
    assert "2.1%" in text


def test_trial_view_and_no_color_and_pipe_noop():
    activity = ToolActivity("trial")
    activity.record_trial(
        10,
        20,
        completed=9,
        within_slo=8,
        refused=1,
        failed=0,
        required_attainment=0.95,
        ttft_p50=0.45,
        ttft_p95=1.2,
        tpot_p50=0.02,
        tpot_p95=0.03,
    )
    raw = _render_text(activity, title="narwhal trial run", no_color=True)
    assert "\x1b[" not in raw
    assert "attainment 80.0%" in raw
    assert "TTFT" in raw
    assert "TPOT" in raw

    pipe = io.StringIO()
    with live_activity(activity, title="noop"):
        pipe.write("ok")
    assert pipe.getvalue() == "ok"


def test_prefill_r2_reads_probe_prefill_tuples():
    from types import SimpleNamespace

    from narwhal.profiling.probe import fleet as probe_fleet

    profile = SimpleNamespace(prefill_time=lambda tokens: 0.01 + 0.0002 * tokens)
    evidence = {
        "prefill": [
            (100.0, 0.03),
            (500.0, 0.11),
            (1000.0, 0.21),
        ]
    }
    r2 = probe_fleet._prefill_r2(profile, evidence)
    assert r2 is not None
    assert r2 == 1.0


def test_calibrate_pair_samples_record_completed_status_and_first_token_seconds():
    from narwhal.profiling.probe import calibrate as probe_calibrate

    activity = ToolActivity("calibrate")
    pair = ("e1", "e2")
    rows = {(pair[0], pair[1], 128, 1): {"status": "completed", "first_token_seconds": 0.042}}
    pair_done = {pair: 0}
    pair_totals = {pair: 1}
    pair_times: dict[tuple[str, str], list[float]] = {pair: []}
    pair_failed: set[tuple[str, str]] = set()

    probe_calibrate._record_pair_samples(
        activity, rows, pair_done, pair_totals, pair_times, pair_failed, [pair], 128, 1
    )
    snap = activity.snapshot()
    cell = snap["pairs"][0]
    assert cell["producer"] == "e1"
    assert cell["consumer"] == "e2"
    assert cell["status"] == "ok"
    assert cell["latency_ms"] == 42.0
    assert not pair_failed
