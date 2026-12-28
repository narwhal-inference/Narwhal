"""Tests for interactive key controls and additive panels in watch."""

from __future__ import annotations

import io
import json

from rich.console import Console

from narwhal.dev import watch
from narwhal.terminal.keys import KeyStream

from .conftest import Terminal, clock, metrics

RICH_STATE = {
    "pools": {"prefill": ["n1", "n2"], "decode": ["n3", "n4"]},
    "resident": {
        "n1": {"prefill": 2, "decode": 0},
        "n2": {"prefill": 1, "decode": 0},
        "n3": {"prefill": 0, "decode": 3},
        "n4": {"prefill": 0, "decode": 1},
    },
    "load": {"n1": 0.6, "n2": 0.3, "n3": 0.75, "n4": 0.25},
    "residency": {"n1": {"a": 1, "b": 2}, "n3": {"c": 1}},
    "served": 20,
    "slo_met": 18,
    "ha": {"role": "primary", "epoch": 7, "holder": "r0", "blocked": False},
    "min_prefill": 1,
    "min_decode": 1,
    "flips": [{"iid": "n2", "to": "prefill"}],
    "control": {
        "advisory": False,
        "decisions": 4,
        "flips": {"n2": 1},
        "flips_refused": 1,
        "flip_inflight": False,
        "last_decision": {
            "result": "held",
            "by": "controller",
            "prefill": 3,
            "decode": 1,
            "current_prefill": 2,
            "current_decode": 2,
            "reason": "decode_capacity_guard",
            "projected_ttft_s": 0.42,
            "candidate_projected_ttft_s": 0.21,
            "current_decode_ratio": 0.62,
            "candidate_decode_ratio": 0.94,
            "evidence_arrivals": 42,
            "evidence_span_s": 18.5,
            "decode_capacity_safe": False,
            "role_floors_safe": True,
            "source_pressure_safe": True,
            "evidence_blocked_gate": None,
        },
    },
}


def test_view_adds_slo_ha_engine_detail_and_controller_detail():
    old = watch.parse(
        0.0,
        RICH_STATE,
        metrics(served=10) + "narwhal_slo_met_total 8\n",
        "http://r",
    )
    new = watch.parse(
        5.0,
        RICH_STATE,
        metrics(served=20) + "narwhal_slo_met_total 17\n",
        "http://r",
    )

    shown = watch.view(old, new)

    assert shown["slo_attainment"] == 0.9
    assert shown["ha"] == {
        "role": "primary",
        "epoch": 7,
        "holder": "r0",
        "standby_healthy": True,
    }
    assert shown["engine_detail"]["n1"] == {
        "prefill_requests": 2,
        "decode_requests": 0,
        "load": 0.6,
        "cached_entries": 2,
    }
    assert shown["controller_detail"]["last_decision"]["decode_capacity_safe"] is False


def test_interactive_keys_toggle_window_controller_engines_pause_and_quit():
    calls = 0

    def fetch(url: str):
        nonlocal calls
        calls += 1
        return RICH_STATE, metrics(served=calls * 5) + f"narwhal_slo_met_total {calls * 4}\n"

    out = Terminal()
    stream = KeyStream(["w", "w", "c", "e", "p", "p", "q"])
    context = watch.Context(None, "http://r", "model", 4, interval=1.0)

    shown = watch.follow(
        "http://r",
        context,
        fetch=fetch,
        out=out,
        clock=clock(10.0),
        sleep=lambda s: None,
        keys=stream,
    )

    text = out.getvalue()
    # 7 iterations before 'q' exits, with one paused frame skipping fetch.
    assert calls == 6
    assert shown["status"] == "observed"
    assert "Controller & Split Scoring" in text
    assert "P/D" in text
    assert "PAUSED" in text
    assert "[w] win 5m" in text
    assert "[w] win 10s" in text


def test_ctrl_c_key_exits_interactive_watch_cleanly():
    out = Terminal()
    context = watch.Context(None, "http://r", "model", 4)

    shown = watch.follow(
        "http://r",
        context,
        fetch=lambda url: (RICH_STATE, metrics(served=3)),
        out=out,
        clock=clock(),
        sleep=lambda s: None,
        keys=KeyStream(["\x03"]),
    )

    assert shown["served"] == 3


def test_panel_fits_within_80_columns_and_respects_no_color(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    shown = watch.view(None, watch.parse(0.0, RICH_STATE, metrics(served=10), "http://r"))
    context = watch.Context(None, "http://r", "model", 4)
    buf = io.StringIO()
    console = Console(file=buf, width=80, no_color=True, color_system=None)

    console.print(
        watch.panel(
            shown,
            context,
            [],
            emblem=False,
            show_controller=True,
            show_engine_detail=True,
            paused=False,
            active_window_s=30.0,
            interactive=True,
        )
    )

    rendered = buf.getvalue()
    assert "\x1b[" not in rendered
    assert "Controller & Split Scoring" in rendered
    assert "[w] win 30s" in rendered
    assert max(len(line) for line in rendered.splitlines()) <= 80


def test_watch_json_serializes_additive_fields():
    shown = watch.view(None, watch.parse(0.0, RICH_STATE, metrics(served=10), "http://r"))
    encoded = json.loads(json.dumps(shown))
    assert encoded["ha"]["epoch"] == 7
    assert encoded["controller_detail"]["last_decision"]["result"] == "held"


def test_dev_watch_once_renders_rich_panel_with_color_always(launched, monkeypatch, capsys):
    from narwhal.command import main

    monkeypatch.setenv("TERM", "xterm-256color")
    root = launched()
    monkeypatch.setattr(
        "narwhal.dev.watch.run",
        lambda *args, **kwargs: {
            "status": "observed",
            "engines": [{"iid": "n1", "role": "prefill", "requests": 1, "state": "live"}],
            "ttft_s": {"p50": 0.05, "p95": 0.09},
            "tpot_s": {"p50": 0.01, "p95": 0.02},
            "requests_per_second": 2.0,
            "output_tokens_per_second": 20.0,
            "served": 5,
            "failed": 0,
            "unserved": 0,
            "role_switches": 0,
            "recent_switches": [],
            "controller": None,
            "window_s": 1.0,
        },
    )

    status = main(["--color", "always", "dev", "watch", "--once", "--run", str(root)])
    rich_out = capsys.readouterr().out
    assert status == 0
    assert "╭" in rich_out
    assert "1 prefill" in rich_out
    assert "0 decode" in rich_out
    assert "Ctrl+C to exit" not in rich_out

    status_plain = main(["dev", "watch", "--once", "--run", str(root)])
    plain_out = capsys.readouterr().out
    assert status_plain == 0
    assert "╭" not in plain_out
    assert "narwhal dev watch" in plain_out
