"""Tests for BraillePlot shared-cell collision blending, vertical cursors, and NO_COLOR output."""

from __future__ import annotations

import io
import re

import pytest
from rich.console import Console
from rich.style import Style

from narwhal.terminal.braille import (
    BraillePlot,
    BrailleSeries,
    PlotMarker,
    ReferenceLine,
    blend_cell_style,
)
from narwhal.terminal.console import reset_theme_mode, set_theme_mode

ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@pytest.mark.parametrize("theme_name", ["dark", "light"])
def test_blend_cell_style_distinguishes_collisions_across_themes(theme_name: str) -> None:
    token = set_theme_mode(theme_name)  # type: ignore[arg-type]
    try:
        assert blend_cell_style(()) == ""
        assert blend_cell_style(("cyan",)) == "cyan"
        assert blend_cell_style((), reference_styles=("yellow",)) == "yellow"
        assert blend_cell_style(("cyan", "magenta"), no_color=True) == ""

        two_series = blend_cell_style(("cyan", "magenta"))
        assert two_series not in ("", "cyan", "magenta")
        assert two_series == blend_cell_style(("cyan", "magenta"))

        same_style_series = blend_cell_style(("cyan", "cyan"))
        assert same_style_series not in ("", "cyan")

        series_and_ref = blend_cell_style(("cyan",), reference_styles=("yellow",))
        assert series_and_ref not in ("", "cyan", "yellow", two_series)

        explicit = blend_cell_style(
            ("cyan", "magenta"),
            collision_style="bold bright_yellow",
        )
        assert explicit == "bold bright_yellow"
    finally:
        reset_theme_mode(token)


def test_braille_plot_blends_shared_series_and_reference_cells() -> None:
    plot = BraillePlot(
        series=(
            BrailleSeries("Prefill", ((0.0, 0.0), (10.0, 10.0)), style="cyan"),
            BrailleSeries("Decode", ((0.0, 10.0), (10.0, 0.0)), style="magenta"),
        ),
        references=(ReferenceLine(5.0, label="SLO", style="yellow"),),
        height=6,
        y_min=0.0,
        y_max=10.0,
    )
    console = Console(width=60, force_terminal=True, color_system="truecolor")
    lines = console.render_lines(plot, pad=False)
    plot_lines = lines[:6]

    cyan_style = Style.parse("cyan")
    magenta_style = Style.parse("magenta")
    yellow_style = Style.parse("yellow")
    expected_collision = Style.parse(blend_cell_style(("cyan", "magenta")))

    seen_cyan = False
    seen_magenta = False
    seen_collision = False
    for row in plot_lines:
        for seg in row:
            for ch in seg.text:
                if not (0x2800 < ord(ch) <= 0x28FF):
                    continue
                if seg.style == cyan_style:
                    seen_cyan = True
                elif seg.style == magenta_style:
                    seen_magenta = True
                elif seg.style == expected_collision or (
                    seg.style is not None
                    and seg.style not in (cyan_style, magenta_style, yellow_style)
                    and seg.style.bold
                ):
                    seen_collision = True

    assert seen_cyan
    assert seen_magenta
    assert seen_collision

    custom_plot = BraillePlot(
        series=(
            BrailleSeries("A", ((0.0, 5.0), (10.0, 5.0)), style="cyan"),
            BrailleSeries("B", ((0.0, 5.0), (10.0, 5.0)), style="magenta"),
        ),
        height=4,
        y_min=0.0,
        y_max=10.0,
        collision_style="bold bright_yellow",
    )
    custom_lines = console.render_lines(custom_plot, pad=False)
    override_style = Style.parse("bold bright_yellow")
    assert any(
        seg.style == override_style
        for row in custom_lines[:4]
        for seg in row
        if any(0x2800 < ord(ch) <= 0x28FF for ch in seg.text)
    )


def test_braille_plot_renders_vertical_cursor_and_honors_no_color(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plot = BraillePlot(
        series=(BrailleSeries("Load", ((0.0, 0.2), (10.0, 0.8), (20.0, 0.5)), style="cyan"),),
        references=(ReferenceLine(1.0, label="SLO 1.0", style="yellow"),),
        height=5,
        x_label="time (s)",
        y_min=0.0,
        y_max=1.2,
        cursor_x=10.0,
        cursor_style="bold bright_white",
    )

    color_buf = io.StringIO()
    color_con = Console(file=color_buf, width=72, force_terminal=True, color_system="truecolor")
    color_con.print(plot)
    color_plain = ANSI_CSI_RE.sub("", color_buf.getvalue())
    assert "┼" in color_plain
    assert all(len(line) <= 72 for line in color_plain.splitlines())
    cursor_segs = [
        seg
        for row in color_con.render_lines(plot, pad=False)[:5]
        for seg in row
        if seg.style == Style.parse("bold bright_white")
    ]
    assert len(cursor_segs) == 5

    monkeypatch.setenv("NO_COLOR", "1")
    plain_buf = io.StringIO()
    plain_con = Console(file=plain_buf, width=72, no_color=True, color_system=None)
    plain_con.print(plot)
    raw_plain = plain_buf.getvalue()
    assert "\x1b[" not in raw_plain
    assert "┼" in raw_plain
    assert "* Load" in raw_plain
    assert all(len(line) <= 72 for line in raw_plain.splitlines())


@pytest.mark.parametrize("width", [80, 120, 200])
@pytest.mark.parametrize("mode", ["dark", "light", "no_color", "ascii"])
def test_braille_plot_renders_markers_slo_and_ascii_across_widths(
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    mode: str,
) -> None:
    token = set_theme_mode("light" if mode == "light" else "dark")
    try:
        if mode in ("no_color", "ascii"):
            monkeypatch.setenv("NO_COLOR", "1")
        else:
            monkeypatch.delenv("NO_COLOR", raising=False)
        plot = BraillePlot(
            series=(
                BrailleSeries("p95", ((0.0, 0.15), (15.0, 0.35), (30.0, 0.55)), style="cyan"),
                BrailleSeries("p50", ((0.0, 0.08), (15.0, 0.12), (30.0, 0.18)), style="green"),
            ),
            references=(ReferenceLine(0.5, label="SLO 500ms", style="yellow"),),
            markers=(PlotMarker(15.0, label="role switch", style="magenta"),),
            height=3 if width == 80 else 6,
            title="TTFT",
            x_label="window",
            y_min=0.0,
            y_max=0.6,
            ascii_only=(mode == "ascii"),
            compact=(width == 80),
        )
        buf = io.StringIO()
        con = Console(
            file=buf,
            width=width,
            no_color=(mode in ("no_color", "ascii")),
            color_system=None if mode in ("no_color", "ascii") else "truecolor",
            force_terminal=(mode in ("dark", "light")),
        )
        con.print(plot)
        rendered = ANSI_CSI_RE.sub("", buf.getvalue())
        lines = rendered.splitlines()
        assert all(len(line) <= width for line in lines)
        assert "TTFT" in rendered
        assert ("^" if mode == "ascii" else "▲") in rendered
        if mode == "ascii":
            assert all(ord(ch) < 128 for ch in rendered)
            assert "*" in rendered
            assert "+" in rendered
            assert "-" in rendered
        elif width > 80:
            assert "SLO 500ms" in rendered
            assert "role switch" in rendered
    finally:
        reset_theme_mode(token)
