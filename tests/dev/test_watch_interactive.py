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


def test_slo_sparkline_colors_budget_warning_and_breach_with_outlier_resilience():
    from narwhal.terminal.console import DARK_THEME, LIGHT_THEME

    values = [0.10, 0.25, 0.44, 0.62, 25.0]
    glyphs = watch.trend(values, slo=0.50)
    assert glyphs[0] != glyphs[2]
    assert glyphs[1] != "▁"
    assert glyphs[2] in ("▆", "▇")
    assert glyphs[4] == "█"

    for theme in (DARK_THEME, LIGHT_THEME):
        cells = watch.sparkline_cells(values, slo=0.50, theme=theme)
        styles = [style for _, style in cells]
        assert styles == [theme.ok, theme.ok, theme.warn, theme.bad, theme.bad]

    muted_cells = watch.sparkline_cells(values, slo=0.50, no_color=True)
    assert all(style == "" for _, style in muted_cells)

    slo_state = {**RICH_STATE, "slo": {"ttft_s": 0.50, "tpot_s": 0.05}}
    base_frame = watch.view(None, watch.parse(0.0, slo_state, metrics(served=10), "http://r"))
    history = [
        {**base_frame, "ttft_s": {"p50": 0.12, "p95": 0.18}, "requests_per_second": 4.0},
        {**base_frame, "ttft_s": {"p50": 0.30, "p95": 0.45}, "requests_per_second": 6.0},
        {**base_frame, "ttft_s": {"p50": 0.40, "p95": 9.50}, "requests_per_second": 8.0},
    ]
    current = {
        **base_frame,
        "ttft_s": {"p50": 0.35, "p95": 0.70},
        "tpot_s": {"p50": 0.02, "p95": 0.03},
        "requests_per_second": 10.0,
        "output_tokens_per_second": 120.0,
    }
    context = watch.Context(None, "http://r", "model", 4)
    con = Console(width=100, force_terminal=True, color_system="truecolor")
    rendered_lines = con.render_lines(
        watch.panel(current, context, history, theme=DARK_THEME),
        pad=False,
    )
    seg_styles = {
        str(seg.style)
        for row in rendered_lines
        for seg in row
        if seg.style is not None and any(ch in watch.TICKS for ch in seg.text)
    }
    assert DARK_THEME.ok in seg_styles
    assert DARK_THEME.warn in seg_styles
    assert DARK_THEME.bad in seg_styles
    assert DARK_THEME.prefill in seg_styles
    assert DARK_THEME.decode in seg_styles


def test_no_color_renders_distinct_p_d_history_glyphs_and_bracketed_badges(monkeypatch):
    cells = watch.history_cells(
        ["prefill", "prefill", "decode", "decode", None],
        states=["live", "draining", "live", "ejected", None],
        no_color=True,
    )
    assert cells == [("P", ""), (".", ""), ("|", ""), ("-", ""), (" ", "")]

    live_cells = watch.history_cells(["prefill", "prefill", "decode", "decode"], no_color=True)
    assert [ch for ch, _ in live_cells] == ["P", "P", "|", "D"]

    monkeypatch.setenv("NO_COLOR", "1")
    frame1 = watch.view(None, watch.parse(0.0, RICH_STATE, metrics(served=5), "http://r"))
    flipped_state = {
        **RICH_STATE,
        "pools": {"prefill": ["n1"], "decode": ["n2", "n3", "n4"]},
        "draining": ["n4"],
    }
    frame2 = watch.view(None, watch.parse(1.0, flipped_state, metrics(served=10), "http://r"))
    context = watch.Context(None, "http://r", "model", 4)
    buf = io.StringIO()
    con = Console(file=buf, width=100, no_color=True, color_system=None)
    con.print(watch.panel(frame2, context, [frame1], paused=True, interactive=True))
    out = buf.getvalue()

    assert "\x1b[" not in out
    assert "[1 prefill][3 decode]" in out
    assert "[PAUSED]" in out
    assert "[prefill]" in out
    assert "[decode]" in out
    assert "█" not in out
    assert "P|" in out
    assert "DD" in out


def test_32_engine_viewport_scrolling_filtering_help_and_resize(monkeypatch):
    prefill_ids = [f"eng-{idx:02d}" for idx in range(1, 17)]
    decode_ids = [f"eng-{idx:02d}" for idx in range(17, 33)]
    large_state = {
        "pools": {"prefill": prefill_ids, "decode": decode_ids},
        "resident": {iid: {"prefill": 1, "decode": 0} for iid in prefill_ids}
        | {iid: {"prefill": 0, "decode": 2} for iid in decode_ids},
        "served": 100,
        "slo_met": 98,
    }
    shown = watch.view(None, watch.parse(0.0, large_state, metrics(served=100), "http://r"))
    context = watch.Context(None, "http://r", "model", 4)

    buf = io.StringIO()
    con = Console(file=buf, width=80, height=24, no_color=True, color_system=None)
    con.print(watch.panel(shown, context, [], interactive=True, show_help=True, max_height=24))
    text_24 = buf.getvalue()
    lines_24 = text_24.splitlines()
    assert len(lines_24) <= 24
    assert max(len(line) for line in lines_24) <= 80
    assert text_24.count("╭") == 1
    assert text_24.count("╰") == 1
    assert "engines 1-" in text_24
    assert "of 32" in text_24
    assert "↑/↓ PgUp/PgDn" in text_24

    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "24")
    monkeypatch.setenv("NO_COLOR", "1")
    live_out = Terminal()
    script = KeyStream(
        [
            "DOWN",
            "PAGE_DOWN",
            "END",
            "HOME",
            "?",
            "?",
            "/",
            *"decx",
            "BACKSPACE",
            "o",
            "d",
            "e",
            "ENTER",
            "ESC",
            "/",
            *"eng-02",
            "ESC",
            "RESIZE",
            "q",
        ]
    )
    final = watch.follow(
        "http://r",
        context,
        fetch=lambda _url: (large_state, metrics(served=100)),
        out=live_out,
        clock=clock(1.0),
        sleep=lambda _s: None,
        keys=script,
    )
    stream_txt = live_out.getvalue()
    assert final["served"] == 100
    assert "of 32" in stream_txt
    assert "eng-32" in stream_txt
    assert "filter: decode" in stream_txt
    assert "(filtered from 32)" in stream_txt
    assert "↑/↓ PgUp/PgDn" in stream_txt


def test_recent_switches_bounds_overflow_with_plus_n_more_without_mid_word_clipping():
    many_flips = [
        {"iid": f"engine-alpha-{idx:02d}", "to": "prefill" if idx % 2 else "decode"}
        for idx in range(1, 9)
    ]
    switch_state = {
        "pools": {"prefill": ["engine-alpha-01"], "decode": ["engine-alpha-02"]},
        "flips": many_flips,
    }
    shown = watch.view(None, watch.parse(0.0, switch_state, metrics(served=10), "http://r"))
    context = watch.Context(None, "http://r", "model", 4)
    ages = [12.0, 9.0, 6.0, 3.0, 1.0]

    for width in (80, 120):
        buf = io.StringIO()
        con = Console(file=buf, width=width, no_color=True, color_system=None)
        con.print(watch.panel(shown, context, [], ages=ages))
        rendered = buf.getvalue()
        switch_rows = [line for line in rendered.splitlines() if "role switches" in line]
        assert len(switch_rows) == 1
        row = switch_rows[0]
        assert len(row) <= width
        assert "…" not in row
        assert "+" in row
        assert "more" in row
        assert "engine-alpha-08 → [decode] 1 s ago" in row


def test_right_hand_time_spine_aligns_role_history_above_trend():
    shown = {
        **watch.view(None, watch.parse(0.0, RICH_STATE, metrics(served=10), "http://r")),
        "ttft_s": {"p50": 0.20, "p95": 0.20},
    }
    history = [shown, shown, shown]
    context = watch.Context(None, "http://r", "model", 4)
    buf = io.StringIO()
    con = Console(file=buf, width=80, no_color=True, color_system=None)
    con.print(watch.panel(shown, context, history))
    lines = buf.getvalue().splitlines()

    n1_line = next(line for line in lines if "n1" in line and "[prefill]" in line)
    ttft_line = next(line for line in lines if "time to first token" in line)
    assert n1_line.rindex("P") == ttft_line.rindex("▄")


def test_watch_exits_cleanly_on_key_stream_eof_while_filter_is_active():
    out = Terminal()
    context = watch.Context(None, "http://r", "model", 4)
    shown = watch.follow(
        "http://r",
        context,
        fetch=lambda url: (RICH_STATE, metrics(served=5)),
        out=out,
        clock=clock(),
        sleep=lambda s: None,
        keys=KeyStream(["/", "n", "1"]),
    )
    assert shown["served"] == 5
