"""Multi-series line charts rendered with 2x4 Unicode Braille cells for Rich."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from rich.console import Console, ConsoleOptions, RenderResult
from rich.measure import Measurement
from rich.style import Style
from rich.text import Text

from .console import active_theme, no_color_active

_BRAILLE_BASE = 0x2800
_DOT_BITS: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] = (
    (0x01, 0x02, 0x04, 0x40),
    (0x08, 0x10, 0x20, 0x80),
)
_CURSOR_COL_BITS: tuple[int, int] = (0x47, 0xB8)
_NO_COLOR_GLYPHS = ("*", "+", "~", "#")


@dataclass(frozen=True)
class BrailleSeries:
    """Labeled `(x, y)` point series for a `BraillePlot`."""

    label: str
    points: Sequence[tuple[float, float]]
    style: str = "cyan"


@dataclass(frozen=True)
class ReferenceLine:
    """Horizontal reference line drawn across a `BraillePlot`."""

    value: float
    label: str = ""
    style: str = "yellow"


@dataclass(frozen=True)
class PlotMarker:
    """Vertical event marker drawn on the time axis of a `BraillePlot`."""

    x: float
    label: str = ""
    style: str = "magenta"


def _format_tick(value: float) -> str:
    """Format an axis tick value concisely across orders of magnitude."""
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


def _style_rgb(style: str) -> tuple[int, int, int] | None:
    """Extract an `(r, g, b)` foreground triplet from a Rich style string, or return None."""
    if not style:
        return None
    try:
        parsed = Style.parse(style)
    except Exception:
        return None
    if parsed.color is None:
        return None
    triplet = parsed.color.get_truecolor()
    return (triplet.red, triplet.green, triplet.blue)


def _format_blended_rgb(red: float, green: float, blue: float, *, light: bool) -> str:
    """Normalize a blended RGB color for contrast against the active terminal background."""
    r, g, b = red, green, blue
    if light:
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        if lum > 165.0 and lum > 0.0:
            scale = 165.0 / lum
            r, g, b = r * scale, g * scale, b * scale
    else:
        peak = max(r, g, b)
        if 0.0 < peak < 208.0:
            scale = 208.0 / peak
            r, g, b = r * scale, g * scale, b * scale
        r, g, b = r + 24.0, g + 24.0, b + 24.0
    ri = max(0, min(255, round(r)))
    gi = max(0, min(255, round(g)))
    bi = max(0, min(255, round(b)))
    return f"bold #{ri:02x}{gi:02x}{bi:02x}"


def blend_cell_style(
    series_styles: Sequence[str],
    *,
    reference_styles: Sequence[str] = (),
    collision_style: str | None = None,
    no_color: bool = False,
) -> str:
    """Resolve a deterministic Rich style when series or reference lines share a cell."""
    if no_color:
        return ""
    s_count = len(series_styles)
    r_count = len(reference_styles)
    if s_count == 0 and r_count == 0:
        return ""
    if s_count == 1 and r_count == 0:
        return series_styles[0]
    if s_count == 0 and r_count == 1:
        return reference_styles[0]
    if s_count >= 2 and collision_style is not None:
        return collision_style

    light = active_theme().kind == "light"
    weighted: list[tuple[tuple[int, int, int], float]] = []
    for st in series_styles:
        rgb = _style_rgb(st)
        if rgb is not None:
            weighted.append((rgb, 1.0))
    ref_weight = 0.55 if s_count > 0 else 1.0
    for st in reference_styles:
        rgb = _style_rgb(st)
        if rgb is not None:
            weighted.append((rgb, ref_weight))

    participating = {st for st in (*series_styles, *reference_styles) if st}
    if not weighted:
        fallback = collision_style or ("bold #0f172a" if light else "bold bright_white")
        return f"underline {fallback}" if fallback in participating else fallback

    total_w = sum(weight for _, weight in weighted)
    avg_r = sum(rgb[0] * weight for rgb, weight in weighted) / total_w
    avg_g = sum(rgb[1] * weight for rgb, weight in weighted) / total_w
    avg_b = sum(rgb[2] * weight for rgb, weight in weighted) / total_w
    blended = _format_blended_rgb(avg_r, avg_g, avg_b, light=light)
    if blended in participating:
        return f"underline {blended}"
    return blended


def _record_layer(
    bucket: list[tuple[int, str]],
    layer_id: int,
    style: str,
) -> None:
    """Append `(layer_id, style)` to a cell's hit list once per distinct layer."""
    if all(existing_id != layer_id for existing_id, _ in bucket):
        bucket.append((layer_id, style))


def _draw_line(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    sub_w: int,
    sub_h: int,
    masks: list[list[int]],
    hits: list[list[list[tuple[int, str]]]],
    layer_id: int,
    style: str,
) -> None:
    """Rasterize one subpixel line segment into 2x4 Braille masks and per-cell layer hit lists."""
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
            _record_layer(hits[cell_row][cell_col], layer_id, style)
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
    """Multi-series line plot in 2x4 Unicode Braille that scales to the console width."""

    def __init__(
        self,
        series: Sequence[BrailleSeries],
        *,
        references: Sequence[ReferenceLine] = (),
        markers: Sequence[PlotMarker] = (),
        height: int = 8,
        title: str = "",
        x_label: str = "",
        y_min: float | None = None,
        y_max: float | None = None,
        collision_style: str | None = None,
        cursor_x: float | None = None,
        cursor_style: str = "bold bright_white",
        ascii_only: bool | None = None,
        compact: bool = False,
    ) -> None:
        """Initialize a Braille line chart with optional reference lines and event markers."""
        if height < 2:
            raise ValueError("BraillePlot height must be at least 2 character rows")
        self.series = tuple(series)
        self.references = tuple(references)
        self.markers = tuple(markers)
        self.height = height
        self.title = title
        self.x_label = x_label
        self.y_min = y_min
        self.y_max = y_max
        self.collision_style = collision_style
        self.cursor_x = cursor_x
        self.cursor_style = cursor_style
        self.ascii_only = ascii_only
        self.compact = compact

    def _no_color(self, console: Console) -> bool:
        """Return True when ANSI colors are disabled on `console` or the active environment."""
        return bool(console.no_color or no_color_active())

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report minimum and maximum horizontal cell widths for Rich layout."""
        _ = console
        return Measurement(min(20, options.max_width), options.max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render the Braille plot grid, axes, optional vertical cursor, and series legend."""
        max_w = max(16, options.max_width)
        no_color = self._no_color(console)
        plain_ascii = (
            bool(console.options.ascii_only) if self.ascii_only is None else self.ascii_only
        )

        xs: list[float] = []
        ys: list[float] = []
        for item in self.series:
            for px, py in item.points:
                if math.isfinite(px) and math.isfinite(py):
                    xs.append(float(px))
                    ys.append(float(py))
        ys.extend(float(ref.value) for ref in self.references if math.isfinite(ref.value))
        xs.extend(float(mark.x) for mark in self.markers if math.isfinite(mark.x))
        if self.cursor_x is not None and math.isfinite(self.cursor_x):
            xs.append(float(self.cursor_x))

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
        series_hits: list[list[list[tuple[int, str]]]] = [
            [[] for _ in range(plot_cols)] for _ in range(plot_rows)
        ]
        ref_hits: list[list[list[tuple[int, str]]]] = [
            [[] for _ in range(plot_cols)] for _ in range(plot_rows)
        ]

        def to_sub(px: float, py: float) -> tuple[int, int]:
            """Map data coordinates `(px, py)` onto 2x4 Braille subpixel indices."""
            nx = (max(x_lo, min(x_hi, px)) - x_lo) / (x_hi - x_lo)
            ny = (max(y_lo, min(y_hi, py)) - y_lo) / (y_hi - y_lo)
            sx_i = round(nx * (sub_w - 1))
            sy_i = (sub_h - 1) - round(ny * (sub_h - 1))
            return sx_i, sy_i

        for ref_idx, ref in enumerate(self.references):
            if not (y_lo <= ref.value <= y_hi):
                continue
            _, ry = to_sub(x_lo, ref.value)
            cell_r = ry >> 2
            bit_l = _DOT_BITS[0][ry & 3]
            ref_style = "" if no_color else ref.style
            for col in range(0, plot_cols, 2):
                masks[cell_r][col] |= bit_l
                _record_layer(ref_hits[cell_r][col], ref_idx, ref_style)

        for ser_idx, item in enumerate(self.series):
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
                hits=series_hits,
                layer_id=ser_idx,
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
                    hits=series_hits,
                    layer_id=ser_idx,
                    style=s_style,
                )
                prev_x, prev_y = cur_x, cur_y

        cursor_col: int | None = None
        if self.cursor_x is not None and math.isfinite(self.cursor_x):
            c_sx, _ = to_sub(float(self.cursor_x), y_lo)
            cursor_col = max(0, min(plot_cols - 1, c_sx >> 1))
            if not plain_ascii:
                cursor_bits = _CURSOR_COL_BITS[c_sx & 1]
                for r_idx in range(plot_rows):
                    masks[r_idx][cursor_col] |= cursor_bits

        marker_cols: dict[int, PlotMarker] = {}
        for mark in self.markers:
            if math.isfinite(mark.x) and x_lo <= mark.x <= x_hi:
                m_sx, _ = to_sub(float(mark.x), y_lo)
                marker_cols[max(0, min(plot_cols - 1, m_sx >> 1))] = mark

        ascii_cells = [[" "] * plot_cols for _ in range(plot_rows)]
        if plain_ascii:
            for ref in self.references:
                if not (y_lo <= ref.value <= y_hi):
                    continue
                _, ry = to_sub(x_lo, ref.value)
                cell_r = max(0, min(plot_rows - 1, ry >> 2))
                for col in range(0, plot_cols, 2):
                    ascii_cells[cell_r][col] = "-"
            for ser_idx in range(plot_rows):
                for c_idx in range(plot_cols):
                    if series_hits[ser_idx][c_idx]:
                        first_layer = series_hits[ser_idx][c_idx][0][0]
                        glyph = _NO_COLOR_GLYPHS[first_layer % len(_NO_COLOR_GLYPHS)]
                        ascii_cells[ser_idx][c_idx] = glyph
            if cursor_col is not None:
                for r_idx in range(plot_rows):
                    ascii_cells[r_idx][cursor_col] = "|"

        if self.title:
            yield Text(
                self.title[:max_w],
                style="" if no_color else "bold",
                no_wrap=True,
                overflow="crop",
            )

        bar_glyph = "|" if plain_ascii else "│"
        mid_row = plot_rows // 2
        for r_idx in range(plot_rows):
            if r_idx == 0:
                lbl = top_tick.rjust(axis_w)
            elif r_idx == plot_rows - 1:
                lbl = bot_tick.rjust(axis_w)
            elif r_idx == mid_row and (plot_rows >= 4 or (self.compact and plot_rows >= 3)):
                lbl = mid_tick.rjust(axis_w)
            else:
                lbl = " " * axis_w

            line = Text(no_wrap=True, overflow="crop")
            line.append(f"{lbl} {bar_glyph}", style="" if no_color else "dim")
            row_masks = masks[r_idx]
            row_s_hits = series_hits[r_idx]
            row_r_hits = ref_hits[r_idx]
            for c_idx in range(plot_cols):
                ch = (
                    ascii_cells[r_idx][c_idx]
                    if plain_ascii
                    else chr(_BRAILLE_BASE + row_masks[c_idx])
                )
                if cursor_col is not None and c_idx == cursor_col:
                    st = "" if no_color else self.cursor_style
                else:
                    st = blend_cell_style(
                        [s_st for _, s_st in row_s_hits[c_idx]],
                        reference_styles=[r_st for _, r_st in row_r_hits[c_idx]],
                        collision_style=self.collision_style,
                        no_color=no_color,
                    )
                line.append(ch, style=st)
            yield line

        x_lo_s = _format_tick(x_lo)
        x_hi_s = _format_tick(x_hi)
        rule_glyph = "-" if plain_ascii else "─"
        corner_glyph = "+" if plain_ascii else "└"
        cross_glyph = "+" if plain_ascii else "┼"
        mark_glyph = "^" if plain_ascii else "▲"
        axis_chars = [rule_glyph] * plot_cols
        for m_col in marker_cols:
            axis_chars[m_col] = mark_glyph
        if cursor_col is not None and 0 <= cursor_col < plot_cols:
            axis_chars[cursor_col] = cross_glyph
        axis_line = Text(no_wrap=True, overflow="crop")
        axis_line.append(" " * axis_w + f" {corner_glyph}", style="" if no_color else "dim")
        for c_idx, ch in enumerate(axis_chars):
            if c_idx in marker_cols and not no_color:
                axis_line.append(ch, style=marker_cols[c_idx].style)
            else:
                axis_line.append(ch, style="" if no_color else "dim")
        if len(axis_line.plain) > max_w:
            axis_line.truncate(max_w)
        yield axis_line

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

        if self.compact:
            return

        legend = Text(no_wrap=True, overflow="crop")
        legend.append(" " * gutter_w)
        for idx, item in enumerate(self.series):
            if idx:
                legend.append("  ")
            marker = (
                _NO_COLOR_GLYPHS[idx % len(_NO_COLOR_GLYPHS)] if (no_color or plain_ascii) else "━"
            )
            legend.append(f"{marker} {item.label}", style="" if no_color else item.style)
        ref_glyph = "-" if plain_ascii else "┈"
        for ref in self.references:
            if ref.label:
                if self.series or len(legend.plain) > gutter_w:
                    legend.append("  ")
                legend.append(
                    f"{ref_glyph} {ref.label}",
                    style="" if no_color else ref.style,
                )
        labeled_marks = [mark for mark in self.markers if mark.label]
        if labeled_marks:
            if len(legend.plain) > gutter_w:
                legend.append("  ")
            first_mark = labeled_marks[0]
            legend.append(
                f"{mark_glyph} {first_mark.label}",
                style="" if no_color else first_mark.style,
            )
        if len(legend.plain) > max_w:
            legend.truncate(max_w)
        yield legend
