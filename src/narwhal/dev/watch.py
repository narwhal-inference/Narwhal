"""Live terminal view of engine roles, request load, and latency (`narwhal dev watch`)."""

from __future__ import annotations

import dataclasses
import math
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import httpx
from rich import box
from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.live import Live
from rich.measure import Measurement
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from narwhal.observability.metrics import families
from narwhal.runtime import control_token

from ..logo import SMALL, art
from ..terminal.console import interactive_console, no_color_active
from ..terminal.keys import KeyReader, PosixKeyReader, RawTerminal
from . import lifecycle
from .ask import PHASES

FETCH_TIMEOUT_S = 5.0
WINDOW_S = 30.0
WINDOW_CHOICES = (10.0, 30.0, 300.0)
MAX_WINDOW_S = max(WINDOW_CHOICES)
KEY_POLL_S = 0.1
RECENT_SWITCHES = 5
SERVED, TOKENS, FAILED, SLO_MET, OFFERED = (
    "narwhal_served_total",
    "narwhal_output_tokens_total",
    "narwhal_failed_total",
    "narwhal_slo_met_total",
    "narwhal_offered_total",
)
UNSERVED = ("narwhal_refused_total", "narwhal_rejected_total", "narwhal_expired_total")
COUNTERS = (SERVED, TOKENS, FAILED, SLO_MET, OFFERED, *UNSERVED)
TREND_FRAMES = 240
TICKS = "▁▂▃▄▅▆▇█"
ROLE_STYLES = {"prefill": "cyan", "decode": "magenta"}
STATE_STYLES = {"live": "green", "draining": "yellow", "ejected": "red", "quarantined": "red"}
Fetch = Callable[[str], tuple[dict[str, Any], str]]


@dataclass(frozen=True)
class Sample:
    """Snapshot of router state, histogram buckets, and metric counters at one timestamp."""

    at: float
    state: dict[str, Any]
    buckets: dict[str, dict[float, float]]
    counters: dict[str, float]
    router: str = ""


def parse(at: float, state: dict[str, Any], metrics: str, router: str = "") -> Sample:
    """Parsed `Sample` from a router state payload and Prometheus metrics text."""
    buckets: dict[str, dict[float, float]] = {"ttft": {}, "tpot": {}}
    counters: dict[str, float] = {}
    for found in families.samples(metrics):
        name, labels, number = found.name, found.labels, found.value
        for key in buckets:
            if name == f"narwhal_{key}_seconds_bucket" and "le" in labels:
                bound = math.inf if labels["le"] == "+Inf" else float(labels["le"])
                buckets[key][bound] = buckets[key].get(bound, 0.0) + number
        if name in COUNTERS:
            counters[name] = counters.get(name, 0.0) + number
    return Sample(at, state, buckets, counters, router)


def quantile(counts: dict[float, float], fraction: float) -> float | None:
    """Estimated quantile from cumulative histogram buckets, or None when total count is zero."""
    bounds = sorted(counts)
    total = counts[bounds[-1]] if bounds else 0.0
    if total <= 0:
        return None
    rank = fraction * total
    lower, below = 0.0, 0.0
    for bound in bounds:
        if counts[bound] >= rank:
            if math.isinf(bound):
                return lower
            inside = counts[bound] - below
            return bound if inside <= 0 else lower + (bound - lower) * (rank - below) / inside
        lower, below = bound, counts[bound]
    return lower


def restarted(old: Sample, new: Sample) -> bool:
    """Whether the router changed or its counters fell between two samples."""
    return (
        old.router != new.router
        or any(new.counters.get(name, 0.0) < count for name, count in old.counters.items())
        or any(
            set(new.buckets[key]) != set(counts)
            or any(new.buckets[key][bound] < count for bound, count in counts.items())
            for key, counts in old.buckets.items()
        )
    )


def _spread(old: Sample | None, new: Sample, key: str) -> dict[str, float | None]:
    """Median and 95th percentile of a latency histogram between two samples."""
    counts = {
        bound: count - (old.buckets[key].get(bound, 0.0) if old else 0.0)
        for bound, count in new.buckets[key].items()
    }
    return {"p50": quantile(counts, 0.5), "p95": quantile(counts, 0.95)}


def _rate(old: Sample | None, new: Sample, name: str) -> float | None:
    """Per-second rate of counter `name` between two samples, or None."""
    if old is None or new.at <= old.at:
        return None
    return max(0.0, new.counters.get(name, 0.0) - old.counters.get(name, 0.0)) / (new.at - old.at)


def _slo_attainment(old: Sample | None, new: Sample) -> float | None:
    """Fraction of served requests that met the SLO over the window or router lifetime."""
    if old is not None:
        delta_served = new.counters.get(SERVED, 0.0) - old.counters.get(SERVED, 0.0)
        if delta_served > 0 and (SLO_MET in new.counters or SLO_MET in old.counters):
            delta_met = max(0.0, new.counters.get(SLO_MET, 0.0) - old.counters.get(SLO_MET, 0.0))
            return min(1.0, delta_met / delta_served)
    served = new.state.get("served")
    slo_met = new.state.get("slo_met")
    if isinstance(served, int | float) and served > 0 and isinstance(slo_met, int | float):
        return min(1.0, max(0.0, float(slo_met) / float(served)))
    return None


def _cached_entries(value: Any) -> int | None:
    """Number of prefix-cache entries for one engine, or None when absent."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, dict | list | tuple | set):
        return len(value)
    return None


def _window_label(seconds: float) -> str:
    """Short duration label (such as `30s` or `5m`) for a rolling window."""
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    return f"{int(seconds)}s"


def _baseline(window: deque[Sample], current: Sample, active_window_s: float) -> Sample | None:
    """Oldest sample in `window` within `active_window_s` before `current`, or None."""
    if len(window) < 2:
        return None
    for candidate in window:
        if candidate is current:
            break
        if current.at - candidate.at <= active_window_s:
            return candidate
    return window[-2]


def view(old: Sample | None, new: Sample) -> dict[str, Any]:
    """Metrics dictionary for one watch frame: engines, latency, throughput, and role switches."""
    state = new.state
    pools = state.get("pools") or {}
    roles = {iid: role for role, members in pools.items() for iid in members}
    resident = state.get("resident") or {}
    load = state.get("load") or {}
    residency = state.get("residency") or {}
    ejected, draining = set(state.get("ejected") or []), set(state.get("draining") or [])
    quarantined = set(state.get("quarantined") or [])
    engine_ids = sorted(set(roles) | set(resident))
    engines = [
        {
            "iid": iid,
            "role": roles.get(iid),
            "requests": sum((resident.get(iid) or {}).values()),
            "state": "ejected"
            if iid in ejected
            else "quarantined"
            if iid in quarantined
            else "draining"
            if iid in draining
            else "live",
        }
        for iid in engine_ids
    ]
    engine_detail = {
        iid: {
            "prefill_requests": int((resident.get(iid) or {}).get("prefill", 0)),
            "decode_requests": int((resident.get(iid) or {}).get("decode", 0)),
            "load": load.get(iid) if isinstance(load, dict) else None,
            "cached_entries": _cached_entries(
                residency.get(iid) if isinstance(residency, dict) else None
            ),
        }
        for iid in engine_ids
    }
    flips = state.get("flips") or []
    control = state.get("control")
    counted = control.get("flips") if isinstance(control, dict) else None
    switches = sum(counted.values()) if isinstance(counted, dict) else len(flips)
    ha_raw = state.get("ha")
    ha = (
        {
            "role": ha_raw.get("role"),
            "epoch": ha_raw.get("epoch"),
            "holder": ha_raw.get("holder"),
            "standby_healthy": not bool(ha_raw.get("blocked")),
        }
        if isinstance(ha_raw, dict)
        else None
    )
    last_raw = control.get("last_decision") if isinstance(control, dict) else None
    controller_detail = (
        {
            "advisory": control.get("advisory"),
            "decisions": control.get("decisions"),
            "flips_refused": control.get("flips_refused"),
            "flip_inflight": control.get("flip_inflight"),
            "min_prefill": state.get("min_prefill"),
            "min_decode": state.get("min_decode"),
            "demand_evidence": state.get("demand_evidence"),
            "last_decision": dict(last_raw) if isinstance(last_raw, dict) else None,
        }
        if isinstance(control, dict)
        else None
    )
    return {
        "status": "observed",
        "engines": engines,
        "engine_detail": engine_detail,
        "ttft_s": _spread(old, new, "ttft"),
        "tpot_s": _spread(old, new, "tpot"),
        "requests_per_second": _rate(old, new, SERVED),
        "output_tokens_per_second": _rate(old, new, TOKENS),
        "served": int(new.counters.get(SERVED, 0)),
        "failed": int(new.counters.get(FAILED, 0)),
        "unserved": int(sum(new.counters.get(name, 0) for name in UNSERVED)),
        "slo_attainment": _slo_attainment(old, new),
        "ha": ha,
        "role_switches": switches,
        "recent_switches": [
            {"iid": flip.get("iid"), "to": flip.get("to")} for flip in flips[-RECENT_SWITCHES:]
        ],
        "controller": _decision(state),
        "controller_detail": controller_detail,
        "window_s": None if old is None else new.at - old.at,
    }


def _decision(state: dict[str, Any]) -> dict[str, Any] | None:
    """Summary fields from the latest controller decision, or None when absent."""
    decision = (state.get("control") or {}).get("last_decision")
    if not isinstance(decision, dict):
        return None
    return {
        key: decision.get(key)
        for key in ("result", "prefill", "decode", "current_prefill", "current_decode", "reason")
    }


def _split(prefill: Any, decode: Any) -> str:
    return f"{prefill}P:{decode}D"


def decision_text(decision: dict[str, Any] | None) -> str | None:
    """Formatted one-line summary of a controller decision, or None when absent."""
    if not decision or not decision.get("result"):
        return None
    target = _split(decision.get("prefill"), decision.get("decode"))
    current = (
        None
        if decision.get("current_prefill") is None or decision.get("current_decode") is None
        else _split(decision["current_prefill"], decision["current_decode"])
    )
    result = decision["result"]
    if result == "applied":
        line = f"moved to {target}"
    elif current is not None and current != target:
        line = f"{result} at {current} instead of {target}"
    else:
        line = f"{result} at {target}"
    reason = decision.get("reason")
    return f"{line}: {reason}" if reason else line


def _seconds(value: float | None) -> str:
    return (
        "     -" if value is None else f"{value * 1000:5.0f}ms" if value < 1 else f"{value:5.2f}s "
    )


def _per_second(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def render(shown: dict[str, Any], router: str, title: str = "narwhal dev watch") -> str:
    """Plain-text rendering of one watch frame for non-TTY output."""
    counts = {
        role: sum(e["role"] == role for e in shown["engines"]) for role in ("prefill", "decode")
    }
    window = shown["window_s"]
    lines = [
        f"{title}  {router}",
        f"{counts['prefill']} prefill, {counts['decode']} decode"
        + ("" if window is None else f"   figures cover the last {window:.0f} s"),
        "",
        "engine  role     requests  state",
        *(
            f"{e['iid']:<7} {e['role'] or '-':<8} {e['requests']:>8}  {e['state']}"
            for e in shown["engines"]
        ),
        "",
        "                       median    95th percentile",
        *(
            f"{label:<22} {_seconds(shown[key]['p50'])}    {_seconds(shown[key]['p95'])}"
            for label, key in (
                ("time to first token", "ttft_s"),
                ("time per output token", "tpot_s"),
            )
        ),
        "",
        f"throughput  {_per_second(shown['requests_per_second'])} requests/s   "
        f"{_per_second(shown['output_tokens_per_second'])} output tokens/s",
        f"served {shown['served']}   failed {shown['failed']}   "
        f"refused, rejected or expired {shown['unserved']}",
        f"role switches {shown['role_switches']}"
        + "".join(f"   {flip['iid']} to {flip['to']}" for flip in shown["recent_switches"]),
        *(
            [f"controller  {line}"]
            if (line := decision_text(shown.get("controller"))) is not None
            else []
        ),
    ]
    return "\n".join(lines) + "\n"


def trend(values: list[float | None]) -> str:
    """Sparkline of the values, with a space for each missing value."""
    read = [value for value in values if value is not None]
    low, high = (min(read), max(read)) if read else (0.0, 0.0)
    middle = TICKS[len(TICKS) // 2 - 1]
    return "".join(
        " "
        if value is None
        else middle
        if high <= low
        else TICKS[int((value - low) / (high - low) * (len(TICKS) - 1) + 0.5)]
        for value in values
    )


@dataclass(frozen=True)
class Context:
    """Fleet metadata for the heading of the live watch view."""

    instance: Path | None
    router: str
    model: str | None
    slots: int | None
    interval: float = 1.0


class Tail:
    """Rich renderable that right-aligns the newest cells within the available width."""

    def __init__(self, cells: list[tuple[str, str]], empty: tuple[str, str]) -> None:
        self.cells = cells
        self.empty = empty

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        width = max(0, options.max_width)
        shown = self.cells[-width:] if width else []
        track = [self.empty] * (width - len(shown))
        yield Text.assemble(*track, *shown, no_wrap=True, overflow="crop")

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        return Measurement(1, options.max_width)


class HistoryHeading:
    """Column heading for role history showing the covered time span in seconds."""

    def __init__(self, interval: float) -> None:
        self.interval = interval

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        seconds = min(options.max_width, TREND_FRAMES) * self.interval
        yield Text(f"role, last {seconds:.0f} s", style="bold", no_wrap=True, overflow="crop")

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        return Measurement(8, options.max_width)


def logo() -> Text:
    """Small logo for the heading of the live view."""
    return art(SMALL)


def history_cells(roles: list[str | None]) -> list[tuple[str, str]]:
    """Styled character cells for one engine's role history, marking each role switch."""
    cells = []
    for at, role in enumerate(roles):
        before = roles[at - 1] if at else None
        if role is None:
            cells.append((" ", ""))
        elif before is not None and before != role:
            cells.append(("┃", "bold white"))
        else:
            cells.append(("█", ROLE_STYLES.get(role, "dim")))
    return cells


def _ago(seconds: float | None) -> str:
    return "" if seconds is None else f" {seconds:.0f} s ago"


def _number(value: float | None, unit: str = "") -> str:
    return "-" if value is None else f"{value:,.1f}{unit}"


def _ratio(value: Any) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{value * 100:.1f}%"
    return "-"


def _metric_s(value: Any) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return _seconds(float(value)).strip()
    return "-"


def _guard(value: Any) -> str:
    if value is True:
        return "ok"
    if value is False:
        return "blocked"
    return "-"


def _controller_drawer(detail: dict[str, Any] | None) -> Table:
    """Rich table of controller split scoring, demand evidence, and safety guards."""
    table = Table(
        title="Controller & Split Scoring",
        title_justify="left",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        expand=True,
    )
    table.add_column("Field", no_wrap=True, style="dim")
    table.add_column("Value", overflow="ellipsis")
    if not detail:
        table.add_row("state", "no controller telemetry")
        return table
    last = detail.get("last_decision")
    if not isinstance(last, dict):
        table.add_row("state", "no decision recorded yet")
        return table
    current = (
        _split(last.get("current_prefill"), last.get("current_decode"))
        if last.get("current_prefill") is not None and last.get("current_decode") is not None
        else "-"
    )
    candidate = (
        _split(last.get("prefill"), last.get("decode"))
        if last.get("prefill") is not None and last.get("decode") is not None
        else "-"
    )
    table.add_row(
        "split",
        f"{current} -> {candidate} ({last.get('result') or '-'}, by {last.get('by') or '-'})",
    )
    if last.get("reason"):
        table.add_row("reason", str(last["reason"]))
    table.add_row(
        "ttft proj",
        f"{_metric_s(last.get('projected_ttft_s'))} -> "
        f"{_metric_s(last.get('candidate_projected_ttft_s'))}",
    )
    table.add_row(
        "decode util",
        f"{_ratio(last.get('current_decode_ratio'))} -> "
        f"{_ratio(last.get('candidate_decode_ratio'))}",
    )
    arrivals = last.get("evidence_arrivals")
    span = last.get("evidence_span_s")
    span_txt = f"{span:.1f}s" if isinstance(span, int | float) else "-"
    arrivals_txt = "-" if arrivals is None else str(arrivals)
    table.add_row("evidence", f"arrivals={arrivals_txt} span={span_txt}")
    guards = (
        f"decode={_guard(last.get('decode_capacity_safe'))} "
        f"floors={_guard(last.get('role_floors_safe'))} "
        f"source={_guard(last.get('source_pressure_safe'))} "
        f"gate={last.get('evidence_blocked_gate') or 'open'}"
    )
    table.add_row("guards", guards)
    return table


def panel(
    shown: dict[str, Any],
    context: Context,
    history: list[dict[str, Any]],
    switched: set[str] | None = None,
    ages: list[float | None] | None = None,
    emblem: bool = False,
    note: str | None = None,
    title: str = "narwhal dev watch",
    *,
    show_controller: bool = False,
    show_engine_detail: bool = False,
    paused: bool = False,
    active_window_s: float = WINDOW_S,
    interactive: bool = False,
    once: bool = False,
) -> Panel:
    """Rich panel for one frame of the live watch view."""
    switched = switched or set()
    counts = {role: sum(e["role"] == role for e in shown["engines"]) for role in ROLE_STYLES}
    window = shown.get("window_s")
    heading = Text.assemble(
        *(((context.model, "bold"), "   ") if context.model else ()),
        (context.router, "blue"),
        *(("   ", (str(context.instance), "dim")) if context.instance else ()),
    )
    split = Text.assemble(
        (f" {counts['prefill']} prefill ", f"bold black on {ROLE_STYLES['prefill']}"),
        (f" {counts['decode']} decode ", f"bold black on {ROLE_STYLES['decode']}"),
        *((" ", (" PAUSED ", "bold black on yellow")) if paused else ()),
        ("" if not context.slots else f"   {context.slots} slots per engine", "dim"),
        ("" if window is None else f"   figures cover the last {window:.0f} s", "dim"),
    )
    for line in (heading, split):
        line.no_wrap, line.overflow = True, "ellipsis"
    frames = [*history, shown]
    scale = max([context.slots or 1, *(engine["requests"] for engine in shown["engines"])])
    details = shown.get("engine_detail") or {}
    engines = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
    for name in ("engine", "role", "requests", "state"):
        engines.add_column(name, no_wrap=True)
    if show_engine_detail:
        engines.add_column("P/D", justify="right", no_wrap=True)
        engines.add_column("cache", justify="right", no_wrap=True)
        engines.add_column("load", justify="right", no_wrap=True)
    engines.add_column(HistoryHeading(context.interval), ratio=1, no_wrap=True)
    for engine in shown["engines"]:
        role = engine["role"] or "-"
        style = ROLE_STYLES.get(role, "dim")
        if engine["iid"] in switched:
            style = f"bold reverse {style}"
        load = Table.grid(padding=(0, 1))
        color = ROLE_STYLES.get(role, "white")
        load.add_row(
            ProgressBar(
                total=scale,
                completed=engine["requests"],
                width=12,
                complete_style=color,
                finished_style=color,
            ),
            Text(str(engine["requests"]), justify="right"),
        )
        roles = [
            next((e["role"] for e in frame["engines"] if e["iid"] == engine["iid"]), None)
            for frame in frames
        ]
        row: list[Any] = [
            engine["iid"],
            Text(role, style=style),
            load,
            Text(engine["state"], style=STATE_STYLES.get(engine["state"], "")),
        ]
        if show_engine_detail:
            info = details.get(engine["iid"]) or {}
            legs = f"{info.get('prefill_requests', 0)}/{info.get('decode_requests', 0)}"
            cached = info.get("cached_entries")
            eng_load = info.get("load")
            load_txt = f"{eng_load:.2f}" if isinstance(eng_load, int | float) else "-"
            row.extend([legs, "-" if cached is None else str(cached), load_txt])
        row.append(Tail(history_cells(roles), ("─", "bright_black")))
        engines.add_row(*row)
    figures = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
    figures.add_column("", no_wrap=True)
    figures.add_column("median", justify="right", no_wrap=True)
    figures.add_column("95th percentile", justify="right", no_wrap=True)
    figures.add_column("trend", ratio=1, no_wrap=True)

    def ticks(values: list[float | None]) -> Tail:
        return Tail([(tick, "green") for tick in trend(values)], ("▁", "bright_black"))

    for label, key in (("time to first token", "ttft_s"), ("time per output token", "tpot_s")):
        figures.add_row(
            label,
            _seconds(shown[key]["p50"]).strip(),
            _seconds(shown[key]["p95"]).strip(),
            ticks([frame[key]["p50"] for frame in frames]),
        )
    for label, key in (
        ("requests per second", "requests_per_second"),
        ("output tokens per second", "output_tokens_per_second"),
    ):
        figures.add_row(label, _number(shown[key]), "", ticks([frame[key] for frame in frames]))
    slo = shown.get("slo_attainment")
    ha = shown.get("ha")
    totals_parts: list[Any] = [
        "served ",
        (f"{shown['served']:,}", "bold green"),
        "   failed ",
        (f"{shown['failed']:,}", "bold red" if shown["failed"] else "bold"),
        "   refused, rejected or expired ",
        (f"{shown['unserved']:,}", "bold yellow" if shown["unserved"] else "bold"),
    ]
    if isinstance(slo, int | float):
        totals_parts.extend(["   SLO ", (f"{slo * 100:.1f}%", "bold cyan")])
    if isinstance(ha, dict) and ha.get("epoch") is not None:
        totals_parts.extend(["   lease ", (f"epoch {ha['epoch']}", "dim")])
    totals = Text.assemble(*totals_parts, no_wrap=True, overflow="ellipsis")
    recent = shown["recent_switches"]
    ages = ages or [None] * len(recent)
    switches = Text.assemble(
        "role switches ", (str(shown["role_switches"]), "bold"), no_wrap=True, overflow="ellipsis"
    )
    for flip, age in reversed(list(zip(recent, ages, strict=False))):
        switches.append("   ")
        switches.append(f"{flip['iid']} → {flip['to']}", style=ROLE_STYLES.get(flip["to"], ""))
        switches.append(_ago(age), style="dim")
    top: Any = Group(heading, split)
    if emblem:
        top = Table.grid(padding=(0, 3))
        top.add_column(no_wrap=True)
        top.add_column(vertical="middle")
        top.add_row(logo(), Group(Text("Narwhal", style="bold bright_cyan"), heading, split))
    lines: list[Any] = [top, engines, figures, totals, switches]
    if show_controller:
        lines.append(_controller_drawer(shown.get("controller_detail")))
    else:
        decision = decision_text(shown.get("controller"))
        if decision is not None:
            lines.append(
                Text.assemble(("controller  ", "dim"), decision, no_wrap=True, overflow="ellipsis")
            )
    if note:
        lines.append(Text.assemble(("load        ", "dim"), (note, "bold yellow"), no_wrap=True))
    subtitle: Any
    if interactive:
        label = _window_label(active_window_s)
        pause_key = "[p] run" if paused else "[p] pause"
        prefix = "PAUSED | " if paused else ""
        subtitle = Text(f"{prefix}[w] win {label}  [c] ctrl  [e] eng  {pause_key}  [q] quit")
    elif once:
        subtitle = None
    else:
        subtitle = Text("Ctrl+C to exit")
    return Panel(
        Group(*lines),
        title=title,
        subtitle=subtitle,
        border_style="yellow" if paused else "blue",
    )


def local_context(root: Path, config: dict[str, Any], interval: float = 1.0) -> Context:
    """Watch heading `Context` built from a local run directory."""
    try:
        spec = lifecycle.read(root / "template.json")
    except (OSError, ValueError):
        spec = {}
    return Context(
        instance=root,
        router=config["router_url"],
        model=(spec.get("model") or {}).get("served_name"),
        slots=(spec.get("runtime") or {}).get("slots"),
        interval=interval,
    )


_context = local_context


def print_once(
    shown: dict[str, Any],
    context: Context,
    title: str = "narwhal dev watch",
    *,
    json: bool = False,
    file: TextIO | None = None,
) -> None:
    """Print one watch frame as a Rich panel on terminals or plain text on pipes."""
    console = interactive_console(json=json, file=file)
    if console is not None:
        emblem = console.width >= 80 and not console.options.ascii_only
        console.print(panel(shown, context, [], emblem=emblem, title=title, once=True))
        return
    stream = sys.stdout if file is None else file
    stream.write(render(shown, context.router, title))


def http_fetch(url: str, token: str) -> tuple[dict[str, Any], str]:
    """Router state dictionary and Prometheus metrics text read over HTTP."""
    with httpx.Client(
        timeout=FETCH_TIMEOUT_S, trust_env=False, headers=control_token.headers(token)
    ) as client:
        state = client.get(url + "/narwhal/state")
        state.raise_for_status()
        metrics = client.get(url + "/metrics")
        metrics.raise_for_status()
        return state.json(), metrics.text


def run(
    root: Path,
    *,
    interval: float = 1.0,
    once: bool = False,
    frames: int | None = None,
    fetch: Fetch | None = None,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    keys: KeyReader | None = None,
    interactive: bool | None = None,
) -> dict:
    """Show the live view of the fleet in a run directory and return the last frame."""
    if not (math.isfinite(interval) and interval > 0):
        raise ValueError("--interval must be a positive number")
    config = lifecycle.instance(root)
    state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
    if state.get("phase") not in PHASES:
        raise ValueError(
            f"dev watch requires a launched instance; this one is {state.get('phase', 'stopped')}"
        )
    return follow(
        config["router_url"],
        _context(root, config, interval),
        once=once,
        frames=frames,
        fetch=fetch or local_fetch(root),
        out=out,
        clock=clock,
        sleep=sleep,
        keys=keys,
        interactive=interactive,
    )


def local_fetch(root: Path) -> Fetch:
    """Router `Fetch` callable authenticated with the control token in `root`."""
    from .launch import router_token

    token = router_token(root)
    return lambda url: http_fetch(url, token)


def follow(
    url: str,
    context: Context,
    *,
    once: bool = False,
    frames: int | None = None,
    fetch: Fetch,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    title: str = "narwhal dev watch",
    source: Callable[[], str] | None = None,
    keys: KeyReader | None = None,
    interactive: bool | None = None,
) -> dict:
    """Poll a router and redraw the watch view until stopped, returning the last frame."""
    interval = context.interval

    def read() -> Sample:
        at = clock()
        state, metrics = fetch(url)
        scraped = getattr(getattr(fetch, "__self__", None), "sample_at", None)
        if scraped is not None:
            at = float(scraped)
        return parse(at, state, metrics, source() if source else url)

    if once:
        first = read()
        sleep(interval)
        second = read()
        return view(None if restarted(first, second) else first, second)
    out = out or sys.stdout
    if out.isatty() or keys is not None:
        return _live(
            url,
            context,
            interval,
            frames,
            fetch,
            out,
            clock,
            sleep,
            title=title,
            source=source,
            keys=keys,
            interactive=interactive,
        )
    window: deque[Sample] = deque()
    shown: dict[str, Any] = {"status": "observed", "engines": []}
    drawn = 0
    try:
        while frames is None or drawn < frames:
            try:
                sample = read()
                if window and restarted(window[-1], sample):
                    window.clear()
                window.append(sample)
                while len(window) > 2 and sample.at - window[0].at > WINDOW_S:
                    window.popleft()
                shown = view(window[0] if len(window) > 1 else None, sample)
                text = render(shown, sample.router, title)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                text = f"{title}  {source() if source else url}\nrouter unreachable: {exc}\n"
            out.write("\n" + text)
            out.flush()
            drawn += 1
            if frames is None or drawn < frames:
                sleep(interval)
    except KeyboardInterrupt:
        pass
    return shown


def _apply_key(
    key: str,
    state: dict[str, Any],
) -> bool:
    """Update UI toggles for one key press, and return True when the user quits."""
    if key in ("q", "\x03"):
        return True
    if key == "w":
        state["window_index"] = (state["window_index"] + 1) % len(WINDOW_CHOICES)
    elif key == "c":
        state["show_controller"] = not state["show_controller"]
    elif key == "e":
        state["show_engine_detail"] = not state["show_engine_detail"]
    elif key in ("p", " "):
        state["paused"] = not state["paused"]
    return False


def _live(
    url: str,
    context: Context,
    interval: float,
    frames: int | None,
    fetch: Fetch,
    out: TextIO,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    *,
    stop: Callable[[], bool] | None = None,
    note: Callable[[], str | None] | None = None,
    title: str | None = None,
    source: Callable[[], str] | None = None,
    keys: KeyReader | None = None,
    interactive: bool | None = None,
) -> dict:
    """Run the full-screen Rich watch loop and return the last observed frame."""
    name = title or "narwhal dev watch"
    title = title or ("narwhal dev demo" if note else "narwhal dev watch")
    use_keys = keys is not None or (
        interactive is not False and note is None and sys.stdin.isatty() and out.isatty()
    )
    retention_s = MAX_WINDOW_S if use_keys else WINDOW_S
    ui: dict[str, Any] = {
        "window_index": WINDOW_CHOICES.index(WINDOW_S),
        "show_controller": False,
        "show_engine_detail": False,
        "paused": False,
    }
    window: deque[Sample] = deque()
    history: deque[dict[str, Any]] = deque(maxlen=TREND_FRAMES - 1)
    shown: dict[str, Any] = {"status": "observed", "engines": []}
    roles: dict[str, str | None] = {}
    seen: deque[float] = deque(maxlen=RECENT_SWITCHES)
    counted: int | None = None
    switched: set[str] = set()
    ages: list[float | None] = []
    current_router = context.router
    drawn = 0
    muted = no_color_active()
    console = Console(
        file=out,
        force_terminal=True,
        no_color=muted,
        color_system=None if muted else "auto",
    )

    def render_current(line: str | None) -> None:
        reached = dataclasses.replace(context, router=current_router)
        active_window_s = WINDOW_CHOICES[ui["window_index"]]
        frame = panel(
            shown,
            reached,
            list(history),
            switched,
            ages,
            True,
            line,
            title,
            show_controller=ui["show_controller"],
            show_engine_detail=ui["show_engine_detail"],
            paused=ui["paused"],
            active_window_s=active_window_s,
            interactive=use_keys,
        )
        if len(console.render_lines(frame, pad=False)) > console.height:
            frame = panel(
                shown,
                reached,
                list(history),
                switched,
                ages,
                False,
                line,
                title,
                show_controller=ui["show_controller"],
                show_engine_detail=ui["show_engine_detail"],
                paused=ui["paused"],
                active_window_s=active_window_s,
                interactive=use_keys,
            )
        live.update(frame, refresh=True)

    raw_ctx = RawTerminal(sys.stdin) if (use_keys and keys is None) else None
    active_keys: KeyReader | None = (
        keys if keys is not None else (PosixKeyReader(sys.stdin) if use_keys else None)
    )
    if raw_ctx is not None:
        raw_ctx.__enter__()
    try:
        with Live(console=console, screen=True, auto_refresh=False) as live:
            try:
                while (frames is None or drawn < frames) and not (stop and stop()):
                    line = note() if note else None
                    active_window_s = WINDOW_CHOICES[ui["window_index"]]
                    if ui["paused"] and window:
                        shown = view(_baseline(window, window[-1], active_window_s), window[-1])
                        render_current(line)
                    else:
                        try:
                            at = clock()
                            state, metrics = fetch(url)
                            scraped = getattr(getattr(fetch, "__self__", None), "sample_at", None)
                            if scraped is not None:
                                at = float(scraped)
                            sample = parse(at, state, metrics, source() if source else url)
                            current_router = sample.router
                            if window and restarted(window[-1], sample):
                                window.clear()
                                history.clear()
                                seen.clear()
                                counted = None
                                shown = {"status": "observed", "engines": []}
                            window.append(sample)
                            while len(window) > 2 and sample.at - window[0].at > retention_s:
                                window.popleft()
                            if shown.get("engines"):
                                history.append(shown)
                            shown = view(_baseline(window, sample, active_window_s), sample)
                            now = {engine["iid"]: engine["role"] for engine in shown["engines"]}
                            switched = {
                                iid for iid, role in now.items() if roles.get(iid, role) != role
                            }
                            roles = now
                            total = shown["role_switches"]
                            if counted is not None and total > counted:
                                seen.extend([sample.at] * min(total - counted, RECENT_SWITCHES))
                            counted = total
                            recent = len(shown["recent_switches"])
                            known = (
                                [sample.at - stamp for stamp in list(seen)[-recent:]]
                                if recent
                                else []
                            )
                            ages = [None] * (recent - len(known)) + list(known)
                            render_current(line)
                        except (
                            httpx.HTTPError,
                            ValueError,
                            KeyError,
                            TypeError,
                            AttributeError,
                        ) as exc:
                            live.update(
                                Panel(
                                    Text(f"router unreachable: {exc}", style="red"),
                                    title=f"{name}  {source() if source else url}",
                                    border_style="red",
                                ),
                                refresh=True,
                            )
                    drawn += 1
                    if frames is not None and drawn >= frames:
                        break
                    if active_keys is None:
                        sleep(interval)
                    elif keys is not None:
                        pressed = active_keys.read_key(0.0)
                        if pressed is not None and _apply_key(pressed, ui):
                            break
                    else:
                        remaining = interval
                        quit_requested = False
                        while remaining > 0:
                            slice_s = min(KEY_POLL_S, remaining)
                            pressed = active_keys.read_key(slice_s)
                            if pressed is not None:
                                if _apply_key(pressed, ui):
                                    quit_requested = True
                                    break
                                if window:
                                    shown = view(
                                        _baseline(
                                            window, window[-1], WINDOW_CHOICES[ui["window_index"]]
                                        ),
                                        window[-1],
                                    )
                                    render_current(line)
                            remaining -= slice_s
                        if quit_requested:
                            break
            except KeyboardInterrupt:
                pass
    finally:
        if raw_ctx is not None:
            raw_ctx.__exit__(None, None, None)
    return shown
