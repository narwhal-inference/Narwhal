"""Live Rich progress panels for `ToolActivity` snapshots."""

from __future__ import annotations

import os
import statistics
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..observability.tools import ToolActivity
from .console import interactive_console, no_color_active

MAX_MATRIX_ENGINES = 8
MIN_COLUMN_WIDTH = 10
NOTIFY_ENV = "NARWHAL_NOTIFY"
_OSC9_TERMS = frozenset({"iterm.app", "ghostty", "wezterm", "hyper", "mintty"})


def _sanitize_osc(text: str) -> str:
    """Strip ASCII and C1 control characters and semicolons from an OSC notification payload."""
    return "".join(
        " " if ch == ";" else ch for ch in text if ord(ch) >= 0x20 and not (0x7F <= ord(ch) <= 0x9F)
    ).strip()


def _supports_osc9(environ: Mapping[str, str]) -> bool:
    """Return True when environment variables indicate an OSC-9 capable terminal."""
    program = environ.get("TERM_PROGRAM", "").strip().lower()
    if program in _OSC9_TERMS:
        return True
    if environ.get("LC_TERMINAL", "").strip().lower() == "iterm2":
        return True
    return bool(environ.get("WT_SESSION") or environ.get("KITTY_WINDOW_ID"))


def notify_completion(
    stream: Any | None = None,
    *,
    title: str,
    status: str = "done",
    enabled: str | bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Emit an opt-in BEL or OSC-9 completion notification on an interactive terminal."""
    out = sys.stdout if stream is None else stream
    env = os.environ if environ is None else environ
    if enabled is False:
        return False
    if enabled is None:
        mode = env.get(NOTIFY_ENV, "").strip().lower()
    elif enabled is True:
        mode = env.get(NOTIFY_ENV, "").strip().lower() or "auto"
    else:
        mode = str(enabled).strip().lower()
    if mode not in {"bell", "osc9", "1", "true", "yes", "on", "auto"}:
        return False
    isatty = getattr(out, "isatty", None)
    if not callable(isatty) or not isatty():
        return False
    if env.get("TERM", "").strip().lower() == "dumb":
        return False
    if no_color_active(environ=env):
        return False
    use_osc9 = mode == "osc9" or (mode != "bell" and _supports_osc9(env))
    if use_osc9:
        clean_title = _sanitize_osc(title) or "narwhal"
        clean_status = _sanitize_osc(status)
        body = f"{clean_title}: {clean_status}" if clean_status else clean_title
        payload = f"\x1b]9;{body}\x07"
    else:
        payload = "\a"
    try:
        out.write(payload)
        flush = getattr(out, "flush", None)
        if callable(flush):
            flush()
    except OSError:
        return False
    return True


def _clock(seconds: float) -> str:
    """Format `seconds` as `mm:ss` or `h:mm:ss`."""
    minutes, rest = divmod(max(int(seconds), 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes}:{rest:02d}"


def _progress_footer(snapshot: Mapping[str, Any], *, no_color: bool) -> Table:
    """Build the footer grid with progress bar, step counts, elapsed time, and ETA."""
    completed = int(snapshot.get("completed") or 0)
    total = int(snapshot.get("total") or 0)
    elapsed_s = float(snapshot.get("elapsed_s") or 0.0)
    eta = ""
    if 0 < completed < total and elapsed_s > 0:
        remaining = elapsed_s * (total - completed) / completed
        eta = f"  ETA {_clock(remaining)}"
    bar = ProgressBar(
        total=max(total, 1),
        completed=min(completed, max(total, 1)),
        width=28,
        complete_style="" if no_color else "cyan",
        finished_style="" if no_color else "green",
    )
    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(no_wrap=True)
    grid.add_column(ratio=1, no_wrap=True)
    grid.add_column(no_wrap=True, justify="right")
    label = f"{completed}/{total}" if total else str(completed)
    grid.add_row(
        bar,
        Text(label, style="" if no_color else "bold"),
        Text(f"elapsed {_clock(elapsed_s)}{eta}", style="" if no_color else "dim"),
    )
    return grid


def _gate_strip(gates: list[Mapping[str, Any]], *, no_color: bool, ascii_only: bool) -> Text | None:
    """Build an inline status strip for preflight `gates`, or return None if empty."""
    if not gates:
        return None
    marks = {
        "ok": ("+" if ascii_only else "✓", "green"),
        "warn": ("!" if ascii_only else "⚠", "yellow"),
        "skip": ("-" if ascii_only else "·", "dim"),
        "fail": ("x" if ascii_only else "✗", "red"),
        "running": (">" if ascii_only else "●", "cyan"),
        "pending": ("." if ascii_only else "·", "dim"),
    }
    text = Text()
    for index, gate in enumerate(gates):
        if index:
            text.append("   ")
        symbol, color = marks.get(str(gate.get("status") or "pending"), (".", "dim"))
        text.append(f"{symbol} {gate['name']}", style="" if no_color else color)
    return text


def _pair_cell(row: Mapping[str, Any] | None, *, no_color: bool, ascii_only: bool) -> Text:
    """Format the status cell for one `(producer, consumer)` pair in the KV-handoff matrix."""
    if row is None:
        return Text("." if ascii_only else "· wait", style="" if no_color else "dim")
    status = str(row.get("status") or "wait")
    if status == "ok":
        latency = row.get("latency_ms")
        mark = "+" if ascii_only else "✓"
        label = f"{mark} {float(latency):.0f}ms" if latency is not None else f"{mark} ok"
        return Text(label, style="" if no_color else "green")
    if status == "active":
        done = int(row.get("done") or 0)
        total = int(row.get("total") or 0)
        mark = ">" if ascii_only else "●"
        label = f"{mark} {done}/{total}" if total else f"{mark} run"
        return Text(label, style="" if no_color else "cyan")
    if status == "fail":
        mark = "x" if ascii_only else "✗"
        return Text(f"{mark} fail", style="" if no_color else "red")
    return Text("." if ascii_only else "· wait", style="" if no_color else "dim")


def _kv_matrix(
    engines: list[str],
    pairs: list[Mapping[str, Any]],
    *,
    width: int,
    no_color: bool,
    ascii_only: bool,
) -> Table | None:
    """Build a directed KV-handoff matrix, or a per-producer summary on narrow terminals."""
    if not engines or not pairs:
        return None
    by_pair = {(str(row["producer"]), str(row["consumer"])): row for row in pairs}
    needed_width = 14 + MIN_COLUMN_WIDTH * len(engines)
    if len(engines) > MAX_MATRIX_ENGINES or width < needed_width:
        summary = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
        summary.add_column("Producer", no_wrap=True)
        summary.add_column("Passed", justify="right", no_wrap=True)
        summary.add_column("Active", justify="right", no_wrap=True)
        summary.add_column("Waiting", justify="right", no_wrap=True)
        summary.add_column("Failed", justify="right", no_wrap=True)
        summary.add_column("Median ms", justify="right", no_wrap=True)
        for src in engines:
            rows = [by_pair[(src, dst)] for dst in engines if dst != src and (src, dst) in by_pair]
            if not rows:
                continue
            passed = sum(row.get("status") == "ok" for row in rows)
            active = sum(row.get("status") == "active" for row in rows)
            waiting = sum(row.get("status") in ("wait", "pending") for row in rows)
            failed = sum(row.get("status") == "fail" for row in rows)
            latencies = [
                float(row["latency_ms"])
                for row in rows
                if row.get("status") == "ok" and row.get("latency_ms") is not None
            ]
            median = f"{statistics.median(latencies):.0f}" if latencies else "-"
            summary.add_row(
                src,
                Text(str(passed), style="" if no_color else "green"),
                Text(str(active), style="" if no_color else "cyan"),
                str(waiting),
                Text(str(failed), style="" if no_color else ("red" if failed else "dim")),
                median,
            )
        return summary

    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("src \\ dst", no_wrap=True, style="" if no_color else "dim")
    for dst in engines:
        table.add_column(dst, no_wrap=True, justify="right")
    dash = "-" if ascii_only else "—"
    for src in engines:
        cells: list[str | Text] = [Text(src, style="" if no_color else "bold")]
        for dst in engines:
            if src == dst:
                cells.append(Text(dash, style="" if no_color else "dim"))
            else:
                cells.append(
                    _pair_cell(by_pair.get((src, dst)), no_color=no_color, ascii_only=ascii_only)
                )
        table.add_row(*cells)
    return table


def _sweep_table(
    engines: list[str],
    sweeps: Mapping[str, Mapping[str, Any]],
    *,
    no_color: bool,
) -> Table:
    """Build a table of per-engine profiling sweep stages, progress bars, and fit metrics."""
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
    table.add_column("Engine", no_wrap=True)
    table.add_column("Stage", no_wrap=True)
    table.add_column("Progress", no_wrap=True)
    table.add_column("Prefill R2", justify="right", no_wrap=True)
    table.add_column("Decode MAPE", justify="right", no_wrap=True)
    ordered = engines or sorted(sweeps)
    for iid in ordered:
        row = sweeps.get(iid) or {}
        stage = str(row.get("stage") or "queued")
        done = int(row.get("completed") or 0)
        total = max(int(row.get("total") or 1), 1)
        bar = ProgressBar(
            total=total,
            completed=min(done, total),
            width=12,
            complete_style="" if no_color else ("green" if stage == "done" else "cyan"),
            finished_style="" if no_color else "green",
        )
        r2 = row.get("prefill_r2")
        mape = row.get("decode_mape")
        table.add_row(
            iid,
            Text(stage, style="" if no_color else ("green" if stage == "done" else "cyan")),
            bar,
            "-" if r2 is None else f"{float(r2):.3f}",
            "-" if mape is None else f"{float(mape) * 100:.1f}%",
        )
    return table


def _trial_view(trial: Mapping[str, Any], *, no_color: bool) -> list[Any]:
    """Build trial summary renderables for request counts, latency, and SLO attainment."""
    offered = int(trial.get("offered") or 0)
    total = max(int(trial.get("total") or 1), 1)
    completed = int(trial.get("completed") or 0)
    within = int(trial.get("within_slo") or 0)
    refused = int(trial.get("refused") or 0)
    failed = int(trial.get("failed") or 0)
    target = float(trial.get("required_attainment") or 0.95)
    attainment = within / offered if offered > 0 else 0.0
    counts = Text.assemble(
        "offered ",
        (f"{offered}/{total}", "" if no_color else "bold"),
        "   completed ",
        (str(completed), "" if no_color else "green"),
        "   refused ",
        (str(refused), "" if no_color else ("yellow" if refused else "dim")),
        "   failed ",
        (str(failed), "" if no_color else ("red" if failed else "dim")),
    )
    lat = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    lat.add_column("Metric", no_wrap=True)
    lat.add_column("p50", justify="right", no_wrap=True)
    lat.add_column("p95", justify="right", no_wrap=True)
    for label, key, scale, unit in (
        ("TTFT", "ttft", 1.0, "s"),
        ("TPOT", "tpot", 1000.0, "ms"),
    ):
        p50 = trial.get(f"{key}_p50")
        p95 = trial.get(f"{key}_p95")
        lat.add_row(
            label,
            "-" if p50 is None else f"{float(p50) * scale:.2f}{unit}",
            "-" if p95 is None else f"{float(p95) * scale:.2f}{unit}",
        )
    ok = attainment >= target
    bar = ProgressBar(
        total=100,
        completed=min(100, attainment * 100),
        width=28,
        complete_style="" if no_color else ("green" if ok else "yellow"),
        finished_style="" if no_color else "green",
    )
    att_row = Table.grid(padding=(0, 2))
    att_row.add_column(no_wrap=True)
    att_row.add_column(no_wrap=True)
    att_row.add_row(
        bar,
        Text(
            f"attainment {attainment * 100:.1f}%  (target {target * 100:.1f}%)",
            style="" if no_color else ("green" if ok else "yellow"),
        ),
    )
    return [counts, lat, att_row]


def render_activity_frame(
    snapshot: Mapping[str, Any],
    *,
    title: str,
    width: int = 100,
    no_color: bool = False,
    ascii_only: bool = False,
) -> Panel:
    """Render one `ToolActivity` snapshot as a Rich `Panel`."""
    operation = str(snapshot.get("operation") or "")
    engines = [str(iid) for iid in snapshot.get("engine_order") or []]
    parts: list[Any] = []
    if operation == "trial" and snapshot.get("trial") is not None:
        parts.extend(_trial_view(snapshot["trial"], no_color=no_color))
    elif operation == "profiling":
        sweeps = snapshot.get("engine_sweeps") or {}
        parts.append(_sweep_table(engines, sweeps, no_color=no_color))
    else:
        gates = list(snapshot.get("gates") or [])
        strip = _gate_strip(gates, no_color=no_color, ascii_only=ascii_only)
        if strip is not None:
            parts.append(strip)
        matrix = _kv_matrix(
            engines,
            list(snapshot.get("pairs") or []),
            width=width,
            no_color=no_color,
            ascii_only=ascii_only,
        )
        if matrix is not None:
            parts.append(matrix)
        active_detail = next(
            (
                str(gate.get("detail") or "").strip()
                for gate in gates
                if gate.get("status") == "running" and str(gate.get("detail") or "").strip()
            ),
            "",
        )
        if active_detail:
            lead = "> " if ascii_only else "▸ "
            parts.append(
                Text.assemble(
                    (lead, "" if no_color else "cyan"),
                    (active_detail, "" if no_color else "dim"),
                    no_wrap=True,
                    overflow="crop" if ascii_only else "ellipsis",
                )
            )
    parts.append(_progress_footer(snapshot, no_color=no_color))
    return Panel(
        Group(*parts),
        title=title,
        title_align="left",
        border_style="" if no_color else "cyan",
        padding=(0, 2),
    )


@contextmanager
def live_activity(
    activity: ToolActivity,
    *,
    title: str,
    console: Console | None = None,
    refresh_per_second: float = 8.0,
) -> Iterator[None]:
    """Display a live Rich panel for `activity` on an interactive terminal."""
    active = console if console is not None else interactive_console(json=results.json_mode())
    if active is None:
        yield
        return

    def render() -> Panel:
        return render_activity_frame(
            activity.snapshot(),
            title=title,
            width=active.width,
            no_color=bool(active.no_color),
            ascii_only=active.options.ascii_only,
        )

    outcome = "done"
    try:
        with Live(
            console=active,
            get_renderable=render,
            auto_refresh=refresh_per_second > 0,
            refresh_per_second=max(refresh_per_second, 0.1),
            transient=True,
            redirect_stdout=True,
            redirect_stderr=False,
        ):
            yield
    except BaseException:
        outcome = "failed"
        raise
    finally:
        if outcome == "done":
            snap = activity.snapshot()
            gates = snap.get("gates") or ()
            pairs = snap.get("pairs") or ()
            if any(g.get("status") == "fail" for g in gates) or any(
                p.get("status") == "fail" for p in pairs
            ):
                outcome = "failed"
        notify_completion(active.file, title=title, status=outcome)
