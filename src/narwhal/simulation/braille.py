"""Unicode 2x4 subpixel Braille multi-series line charts for Rich terminal views."""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from dataclasses import dataclass

from rich.console import Console, ConsoleOptions, RenderResult
from rich.measure import Measurement
from rich.text import Text

_BRAILLE_BASE = 0x2800
_DOT_BITS: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] = (
    (0x01, 0x02, 0x04, 0x40),
    (0x08, 0x10, 0x20, 0x80),
)
_NO_COLOR_GLYPHS = ("*", "+", "~", "#")


@dataclass(frozen=True)
class BrailleSeries:
    """One `(x, y)` data series rendered onto a `BraillePlot`."""

    label: str
    points: Sequence[tuple[float, float]]
    style: str = "cyan"


@dataclass(frozen=True)
class ReferenceLine:
    """Horizontal threshold or SLO reference line rendered across a `BraillePlot`."""

    value: float
    label: str = ""
    style: str = "yellow"


def _format_tick(value: float) -> str:
    abs_v = abs(value)
    if abs_v >= 1000.0:
        return f"{value:,.0f}"
    if abs_v >= 10.0:
        return f"{value:.1f}"
    if abs_v >= 1.0:
        return f"{value:.2f}"
    if abs_v == 0.0:
        return "0"
    return f"{value:.3f}"


def _draw_line(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    sub_w: int,
    sub_h: int,
    masks: list[list[int]],
    styles: list[list[str]],
    style: str,
) -> None:
    dx = abs(x1 - x0)
    sx = 1 if x0 < x1 else -1
    dy = -abs(y1 - y0)
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    cx, cy = x0, y0
    while True:
        if 0 <= cx < sub_w and 0 <= cy < sub_h:
            cell_col = cx >> 1
            cell_row = cy >> 2
            bit = _DOT_BITS[cx & 1][cy & 3]
            masks[cell_row][cell_col] |= bit
            if style:
                styles[cell_row][cell_col] = style
        if cx == x1 and cy == y1:
            break
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            cx += sx
        if e2 <= dx:
            err += dx
            cy += sy


class BraillePlot:
    """Multi-series `2x4` subpixel Unicode Braille line plot adaptable to console width."""

    def __init__(
        self,
        series: Sequence[BrailleSeries],
        *,
        references: Sequence[ReferenceLine] = (),
        height: int = 8,
        title: str = "",
        x_label: str = "",
        y_min: float | None = None,
        y_max: float | None = None,
    ) -> None:
        if height < 2:
            raise ValueError("BraillePlot height must be at least 2 character rows")
        self.series = tuple(series)
        self.references = tuple(references)
        self.height = height
        self.title = title
        self.x_label = x_label
        self.y_min = y_min
        self.y_max = y_max

    def _no_color(self, console: Console) -> bool:
        return bool(console.no_color or os.environ.get("NO_COLOR"))

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        _ = console
        return Measurement(min(20, options.max_width), options.max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        max_w = max(16, options.max_width)
        no_color = self._no_color(console)

        xs: list[float] = []
        ys: list[float] = []
        for item in self.series:
            for px, py in item.points:
                if math.isfinite(px) and math.isfinite(py):
                    xs.append(float(px))
                    ys.append(float(py))
        ys.extend(float(ref.value) for ref in self.references if math.isfinite(ref.value))

        x_lo = min(xs) if xs else 0.0
        x_hi = max(xs) if xs else 1.0
        if x_hi <= x_lo:
            x_hi = x_lo + 1.0

        y_lo = self.y_min if self.y_min is not None else (min(ys) if ys else 0.0)
        raw_hi = max(ys) if ys else 1.0
        y_hi = self.y_max if self.y_max is not None else max(y_lo + 1e-6, raw_hi * 1.05)
        if y_hi <= y_lo:
            y_hi = y_lo + 1.0

        top_tick = _format_tick(y_hi)
        mid_tick = _format_tick(0.5 * (y_lo + y_hi))
        bot_tick = _format_tick(y_lo)
        axis_w = max(len(top_tick), len(mid_tick), len(bot_tick), 3)
        gutter_w = axis_w + 2
        plot_cols = max(6, max_w - gutter_w)
        plot_rows = self.height
        sub_w = plot_cols * 2
        sub_h = plot_rows * 4

        masks = [[0] * plot_cols for _ in range(plot_rows)]
        styles = [[""] * plot_cols for _ in range(plot_rows)]

        def to_sub(px: float, py: float) -> tuple[int, int]:
            nx = (max(x_lo, min(x_hi, px)) - x_lo) / (x_hi - x_lo)
            ny = (max(y_lo, min(y_hi, py)) - y_lo) / (y_hi - y_lo)
            sx_i = round(nx * (sub_w - 1))
            sy_i = (sub_h - 1) - round(ny * (sub_h - 1))
            return sx_i, sy_i

        # Draw horizontal SLO/threshold reference lines first so data curves sit on top.
        for ref in self.references:
            if not (y_lo <= ref.value <= y_hi):
                continue
            _, ry = to_sub(x_lo, ref.value)
            cell_r = ry >> 2
            bit_l = _DOT_BITS[0][ry & 3]
            ref_style = "" if no_color else ref.style
            for col in range(0, plot_cols, 2):
                masks[cell_r][col] |= bit_l
                if not styles[cell_r][col] and ref_style:
                    styles[cell_r][col] = ref_style

        # Draw each series using subpixel Bresenham interpolation.
        for item in self.series:
            pts = [
                (float(px), float(py))
                for px, py in item.points
                if math.isfinite(px) and math.isfinite(py)
            ]
            if not pts:
                continue
            s_style = "" if no_color else item.style
            prev_x, prev_y = to_sub(pts[0][0], pts[0][1])
            _draw_line(
                prev_x,
                prev_y,
                prev_x,
                prev_y,
                sub_w=sub_w,
                sub_h=sub_h,
                masks=masks,
                styles=styles,
                style=s_style,
            )
            for px, py in pts[1:]:
                cur_x, cur_y = to_sub(px, py)
                _draw_line(
                    prev_x,
                    prev_y,
                    cur_x,
                    cur_y,
                    sub_w=sub_w,
                    sub_h=sub_h,
                    masks=masks,
                    styles=styles,
                    style=s_style,
                )
                prev_x, prev_y = cur_x, cur_y

        if self.title:
            yield Text(
                self.title[:max_w],
                style="" if no_color else "bold",
                no_wrap=True,
                overflow="crop",
            )

        mid_row = plot_rows // 2
        for r_idx in range(plot_rows):
            if r_idx == 0:
                lbl = top_tick.rjust(axis_w)
            elif r_idx == plot_rows - 1:
                lbl = bot_tick.rjust(axis_w)
            elif r_idx == mid_row and plot_rows >= 4:
                lbl = mid_tick.rjust(axis_w)
            else:
                lbl = " " * axis_w

            line = Text(no_wrap=True, overflow="crop")
            line.append(f"{lbl} │", style="" if no_color else "dim")
            row_masks = masks[r_idx]
            row_styles = styles[r_idx]
            for c_idx in range(plot_cols):
                ch = chr(_BRAILLE_BASE + row_masks[c_idx])
                st = row_styles[c_idx]
                line.append(ch, style=st)
            yield line

        x_lo_s = _format_tick(x_lo)
        x_hi_s = _format_tick(x_hi)
        axis_line = " " * axis_w + " └" + "─" * plot_cols
        yield Text(
            axis_line[:max_w],
            style="" if no_color else "dim",
            no_wrap=True,
            overflow="crop",
        )

        footer_space = max(1, plot_cols - len(x_lo_s) - len(x_hi_s))
        mid_caption = self.x_label[: max(0, footer_space - 2)]
        left_gap = max(1, (footer_space - len(mid_caption)) // 2)
        right_gap = max(1, footer_space - len(mid_caption) - left_gap)
        x_footer = (
            " " * gutter_w + x_lo_s + (" " * left_gap) + mid_caption + (" " * right_gap) + x_hi_s
        )
        yield Text(
            x_footer[:max_w],
            style="" if no_color else "dim",
            no_wrap=True,
            overflow="crop",
        )

        legend = Text(no_wrap=True, overflow="crop")
        legend.append(" " * gutter_w)
        for idx, item in enumerate(self.series):
            if idx:
                legend.append("  ")
            marker = _NO_COLOR_GLYPHS[idx % len(_NO_COLOR_GLYPHS)] if no_color else "━"
            legend.append(f"{marker} {item.label}", style="" if no_color else item.style)
        for ref in self.references:
            if ref.label:
                if self.series:
                    legend.append("  ")
                legend.append(
                    f"┈ {ref.label}",
                    style="" if no_color else ref.style,
                )
        if len(legend.plain) > max_w:
            legend.truncate(max_w)
        yield legend
