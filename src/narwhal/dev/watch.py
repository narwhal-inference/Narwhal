"""Live terminal view of engine roles, request load, and latency (`narwhal dev watch`)."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import math
import os
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import httpx
from rich import box
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, Group, OverflowMethod, RenderResult
from rich.live import Live
from rich.measure import Measurement
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from narwhal.observability.metrics import families
from narwhal.runtime import control_token

from ..logo import SMALL, art
from ..terminal.console import (
    DARK_THEME,
    NarwhalTheme,
    active_theme,
    chip,
    interactive_console,
    no_color_active,
    split_pills,
)
from ..terminal.keys import (
    RESIZE_KEY,
    KeyReader,
    PosixKeyReader,
    RawTerminal,
    paste_text,
)
from . import lifecycle
from .ask import PHASES

FETCH_TIMEOUT_S = 5.0
WINDOW_S = 30.0
WINDOW_CHOICES = (10.0, 30.0, 300.0)
MAX_WINDOW_S = max(WINDOW_CHOICES)
KEY_POLL_S = 0.1
RECENT_SWITCHES = 5
SLO_WARN_RATIO = 0.85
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
ASCII_TICKS = ".,:-=+*#"
ROLE_STYLES = {"prefill": "cyan", "decode": "magenta"}
STATE_STYLES = {
    "live": "green",
    "draining": "yellow",
    "cordoned": "blue",
    "ejected": "red",
    "quarantined": "red",
}
Fetch = Callable[[str], tuple[dict[str, Any], str]]


def _positive_float(value: Any) -> float | None:
    """Return `float(value)` when `value` is a finite positive number, or None."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        num = float(value)
        if math.isfinite(num) and num > 0.0:
            return num
    return None


@dataclass(frozen=True)
class Sample:
    """Snapshot of router state, histogram buckets, and metric counters at one timestamp."""

    at: float
    state: dict[str, Any]
    buckets: dict[str, dict[float, float]]
    counters: dict[str, float]
    router: str = ""


def parse(at: float, state: dict[str, Any], metrics: str, router: str = "") -> Sample:
    """Parse router state and Prometheus metrics text into a `Sample`."""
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
    """Estimate `fraction` from cumulative histogram buckets, or return None when empty."""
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
    """Return True when the router identity changed or any counter decreased."""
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
    """Compute median and 95th-percentile latency between two samples."""
    counts = {
        bound: count - (old.buckets[key].get(bound, 0.0) if old else 0.0)
        for bound, count in new.buckets[key].items()
    }
    return {"p50": quantile(counts, 0.5), "p95": quantile(counts, 0.95)}


def _rate(old: Sample | None, new: Sample, name: str) -> float | None:
    """Compute the per-second rate of counter `name` between two samples, or None."""
    if old is None or new.at <= old.at:
        return None
    return max(0.0, new.counters.get(name, 0.0) - old.counters.get(name, 0.0)) / (new.at - old.at)


def _slo_attainment(old: Sample | None, new: Sample) -> float | None:
    """Compute the fraction of served requests meeting the SLO, or return None."""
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
    """Extract the prefix-cache entry count for one engine, or return None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, dict | list | tuple | set):
        return len(value)
    return None


def _window_label(seconds: float) -> str:
    """Format `seconds` as a compact window label such as `30s` or `5m`."""
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    return f"{int(seconds)}s"


def _baseline(window: deque[Sample], current: Sample, active_window_s: float) -> Sample | None:
    """Return the oldest sample in `window` within `active_window_s` of `current`."""
    if len(window) < 2:
        return None
    for candidate in window:
        if candidate is current:
            break
        if current.at - candidate.at <= active_window_s:
            return candidate
    return window[-2]


def _extract_slo(state: dict[str, Any], last_raw: Any) -> dict[str, float | None] | None:
    """Extract positive TTFT and TPOT SLO targets in seconds from router state, or return None."""
    slo_raw = state.get("slo")
    ttft_s = _positive_float(slo_raw.get("ttft_s")) if isinstance(slo_raw, dict) else None
    tpot_s = _positive_float(slo_raw.get("tpot_s")) if isinstance(slo_raw, dict) else None
    if ttft_s is None and isinstance(last_raw, dict):
        ttft_s = _positive_float(last_raw.get("ttft_slo_s"))
    if ttft_s is None and tpot_s is None:
        return None
    return {"ttft_s": ttft_s, "tpot_s": tpot_s}


def _extract_cordoned(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized warm-standby cordoned engine records from router or run state."""
    raw = state.get("cordoned")
    if not raw:
        return []
    entries: dict[str, dict[str, Any]] = {}
    items: Sequence[Any]
    if isinstance(raw, Mapping):
        items = [
            {"iid": key, **(val if isinstance(val, Mapping) else {})} for key, val in raw.items()
        ]
    elif isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        items = raw
    else:
        return []
    for item in items:
        if isinstance(item, str) and item.strip():
            iid = item.strip()
            entries[iid] = {
                "iid": iid,
                "node": "",
                "warm_standby": True,
                "warm_standby_path": "",
                "cordoned_at": "",
                "gpu_footprint_mib": 0,
            }
        elif isinstance(item, Mapping):
            iid = str(item.get("iid") or item.get("engine") or "").strip()
            if not iid:
                continue
            ws_path = str(item.get("warm_standby_path") or "")
            raw_ws = item.get("warm_standby")
            warm_flag = bool(raw_ws) if isinstance(raw_ws, bool) else True
            raw_mib = item.get("gpu_footprint_mib")
            gpu_mib = (
                int(raw_mib) if isinstance(raw_mib, int) and not isinstance(raw_mib, bool) else 0
            )
            entries[iid] = {
                "iid": iid,
                "node": str(item.get("node") or ""),
                "warm_standby": warm_flag,
                "warm_standby_path": ws_path,
                "cordoned_at": str(item.get("cordoned_at") or ""),
                "gpu_footprint_mib": gpu_mib,
            }
    return [entries[iid] for iid in sorted(entries)]


def _extract_autoscaling(
    state: Mapping[str, Any],
    *,
    active_total: int,
    cordoned_count: int,
) -> dict[str, Any] | None:
    """Extract normalized autoscaling status from `/narwhal/state`, or return None when idle."""
    raw = state.get("autoscaling")
    if not isinstance(raw, Mapping):
        return None
    enabled = bool(raw.get("enabled"))
    raw_transition = raw.get("transition") or raw.get("in_flight")
    transition: dict[str, Any] | None = None
    if isinstance(raw_transition, Mapping) and (
        raw_transition.get("direction")
        or raw_transition.get("engine")
        or raw_transition.get("phase")
    ):
        transition = {
            "direction": str(raw_transition.get("direction") or ""),
            "engine": str(raw_transition.get("engine") or ""),
            "phase": str(raw_transition.get("phase") or ""),
            "mode": str(raw_transition.get("mode") or ""),
        }
    stab_s = _positive_float(raw.get("stabilization_remaining_s"))
    last = raw.get("last_decision") if isinstance(raw.get("last_decision"), Mapping) else None
    cool_s = _positive_float(
        raw.get("cooldown_remaining_s")
        if raw.get("cooldown_remaining_s") is not None
        else (last.get("cooldown_remaining_s") if last is not None else None)
    )
    if not enabled and transition is None and stab_s is None:
        return None
    raw_min = raw.get("min_engines")
    raw_max = raw.get("max_engines")
    raw_active = raw.get("active_total")
    raw_desired = raw.get("desired_total")
    raw_cordoned = raw.get("cordoned_engines")
    ha = state.get("ha") if isinstance(state.get("ha"), Mapping) else None
    lease_holder = str(raw.get("lease_holder") or (ha.get("holder") if ha else "") or "")
    action = str(raw.get("action") or (last.get("action") if last is not None else "") or "")
    reason = str(raw.get("reason") or (last.get("reason") if last is not None else "") or "")
    return {
        "enabled": enabled,
        "advisory": bool(raw.get("advisory", False)),
        "active_total": (
            int(raw_active)
            if isinstance(raw_active, int) and not isinstance(raw_active, bool)
            else active_total
        ),
        "desired_total": (
            int(raw_desired)
            if isinstance(raw_desired, int) and not isinstance(raw_desired, bool)
            else active_total
        ),
        "min_engines": (
            int(raw_min) if isinstance(raw_min, int) and not isinstance(raw_min, bool) else 0
        ),
        "max_engines": (
            int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 0
        ),
        "cordoned_engines": (
            int(raw_cordoned)
            if isinstance(raw_cordoned, int) and not isinstance(raw_cordoned, bool)
            else cordoned_count
        ),
        "action": action or None,
        "reason": reason or None,
        "transition": transition,
        "stabilization_remaining_s": stab_s,
        "cooldown_remaining_s": cool_s,
        "lease_holder": lease_holder or None,
    }


def cordoned_badge(
    count: int,
    *,
    no_color: bool = False,
    ascii_only: bool = False,
    theme: NarwhalTheme | None = None,
) -> Text:
    """Format a warm-standby cordoned engine count badge with `NO_COLOR` ASCII fallback."""
    _ = theme
    if no_color:
        return Text(f"[~{count} cordoned]", no_wrap=True)
    glyph = "~" if ascii_only else "◇"
    return Text(f" {glyph} {count} cordoned ", style="bold white on blue", no_wrap=True)


def _autoscaling_bounds(autoscaling: Mapping[str, Any]) -> str:
    """Format `min..max` autoscaling engine bounds."""
    min_e = int(autoscaling.get("min_engines") or 0)
    max_e = int(autoscaling.get("max_engines") or 0)
    if max_e > 0:
        return f"{min_e}..{max_e}"
    if min_e > 0:
        return f"min {min_e}"
    return "-"


def autoscaling_text(autoscaling: Mapping[str, Any] | None) -> str | None:
    """Format a plain-text single-line autoscaling status summary, or return None."""
    if not isinstance(autoscaling, Mapping):
        return None
    mode = (
        "advisory"
        if autoscaling.get("enabled") and autoscaling.get("advisory")
        else "enabled"
        if autoscaling.get("enabled")
        else "off"
    )
    active = int(autoscaling.get("active_total") or 0)
    desired = int(autoscaling.get("desired_total") or 0)
    bounds = _autoscaling_bounds(autoscaling)
    parts = [f"{mode}", f"active {active}/{desired} desired ({bounds})"]
    cordoned = int(autoscaling.get("cordoned_engines") or 0)
    if cordoned > 0:
        parts.append(f"cordoned {cordoned}")
    transition = autoscaling.get("transition")
    if isinstance(transition, Mapping):
        t_dir = str(transition.get("direction") or "scaling")
        t_eng = str(transition.get("engine") or "")
        t_phase = str(transition.get("phase") or "")
        desc = " ".join(tok for tok in (t_dir, t_eng) if tok)
        if t_phase:
            desc += f" ({t_phase})"
        if desc:
            parts.append(desc)
    stab = _positive_float(autoscaling.get("stabilization_remaining_s"))
    cool = _positive_float(autoscaling.get("cooldown_remaining_s"))
    if stab is not None:
        parts.append(f"stabilizing {stab:.0f}s")
    elif cool is not None:
        parts.append(f"cooldown {cool:.0f}s")
    action = str(autoscaling.get("action") or "")
    reason = str(autoscaling.get("reason") or "")
    if action and action != "hold" and not transition:
        parts.append(f"{action}: {reason}" if reason else action)
    holder = str(autoscaling.get("lease_holder") or "")
    if holder:
        parts.append(f"lease {holder}")
    return "  ".join(parts)


def autoscaling_line(
    autoscaling: Mapping[str, Any],
    *,
    palette: NarwhalTheme,
    muted: bool,
    ascii_only: bool,
) -> Text:
    """Format a styled, `NO_COLOR`-safe autoscaling status line for watch, console, and status."""
    overflow_mode: OverflowMethod = "crop" if ascii_only else "ellipsis"
    line = Text(no_wrap=True, overflow=overflow_mode)
    if autoscaling.get("enabled") and autoscaling.get("advisory"):
        badge_txt, badge_st = chip("AUTOSCALE ADVISORY", "yellow", no_color=muted)
    elif autoscaling.get("enabled"):
        badge_txt, badge_st = chip("AUTOSCALE ON", "green", no_color=muted)
    else:
        badge_txt, badge_st = chip("AUTOSCALE OFF", "white", no_color=muted)
    line.append(badge_txt, style=badge_st)

    active = int(autoscaling.get("active_total") or 0)
    desired = int(autoscaling.get("desired_total") or 0)
    bounds = _autoscaling_bounds(autoscaling)
    arrow = "->" if ascii_only else "→"
    strong = "" if muted else palette.strong
    dim = "" if muted else palette.muted
    warn = "" if muted else palette.warn
    info = "" if muted else palette.info

    line.append("  active ", style=dim)
    if active != desired:
        line.append(f"{active}{arrow}{desired}", style=warn or strong)
    else:
        line.append(f"{active}/{desired}", style=strong)
    line.append(f" ({bounds})", style=dim)

    transition = autoscaling.get("transition")
    if isinstance(transition, Mapping):
        t_dir = str(transition.get("direction") or "scaling")
        t_eng = str(transition.get("engine") or "")
        t_phase = str(transition.get("phase") or "")
        desc = " ".join(tok for tok in (t_dir, t_eng) if tok)
        if t_phase:
            desc += f" ({t_phase})"
        if desc:
            line.append(f"  {desc}", style=warn)

    stab = _positive_float(autoscaling.get("stabilization_remaining_s"))
    cool = _positive_float(autoscaling.get("cooldown_remaining_s"))
    if stab is not None:
        line.append(f"  stabilizing {stab:.0f}s", style=warn)
    elif cool is not None:
        line.append(f"  cooldown {cool:.0f}s", style=warn)

    action = str(autoscaling.get("action") or "")
    reason = str(autoscaling.get("reason") or "")
    if action and action != "hold" and not transition:
        summary = f"{action}: {reason}" if reason else action
        line.append(f"  {summary}", style=info)

    holder = str(autoscaling.get("lease_holder") or "")
    if holder:
        line.append(f"  lease {holder}", style=dim)
    return line


def view(old: Sample | None, new: Sample) -> dict[str, Any]:
    """Build one watch frame of engine states, latency, throughput, and role switches."""
    state = new.state
    pools = state.get("pools") or {}
    roles = {iid: role for role, members in pools.items() for iid in members}
    resident = state.get("resident") or {}
    load = state.get("load") or {}
    residency = state.get("residency") or {}
    ejected, draining = set(state.get("ejected") or []), set(state.get("draining") or [])
    quarantined = set(state.get("quarantined") or [])
    cordoned_entries = _extract_cordoned(state)
    cordoned_by_id = {entry["iid"]: entry for entry in cordoned_entries}
    live_ids = set(roles) | set(resident)
    engine_ids = sorted(live_ids | set(cordoned_by_id))
    engines: list[dict[str, Any]] = []
    for iid in engine_ids:
        if iid in cordoned_by_id and iid not in live_ids:
            engines.append(
                {
                    "iid": iid,
                    "role": "standby",
                    "requests": 0,
                    "state": "cordoned",
                    "warm_standby": bool(cordoned_by_id[iid].get("warm_standby", True)),
                }
            )
        else:
            row: dict[str, Any] = {
                "iid": iid,
                "role": roles.get(iid),
                "requests": sum((resident.get(iid) or {}).values()),
                "state": "cordoned"
                if iid in cordoned_by_id
                else "ejected"
                if iid in ejected
                else "quarantined"
                if iid in quarantined
                else "draining"
                if iid in draining
                else "live",
            }
            if iid in cordoned_by_id:
                row["warm_standby"] = bool(cordoned_by_id[iid].get("warm_standby", True))
            engines.append(row)
    active_count = sum(1 for eng in engines if eng["state"] == "live")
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
        "cordoned": cordoned_entries,
        "autoscaling": _extract_autoscaling(
            state, active_total=active_count, cordoned_count=len(cordoned_entries)
        ),
        "engine_detail": engine_detail,
        "ttft_s": _spread(old, new, "ttft"),
        "tpot_s": _spread(old, new, "tpot"),
        "slo": _extract_slo(state, last_raw),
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
    """Extract summary fields from the latest controller decision, or return None."""
    decision = (state.get("control") or {}).get("last_decision")
    if not isinstance(decision, dict):
        return None
    return {
        key: decision.get(key)
        for key in ("result", "prefill", "decode", "current_prefill", "current_decode", "reason")
    }


def _split(prefill: Any, decode: Any) -> str:
    """Format prefill and decode engine counts as `NP:MD`."""
    return f"{prefill}P:{decode}D"


def decision_text(decision: dict[str, Any] | None) -> str | None:
    """Format a one-line summary of a controller decision, or return None."""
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
    """Format a latency in seconds as milliseconds below `1s` or seconds at or above `1s`."""
    return (
        "     -" if value is None else f"{value * 1000:5.0f}ms" if value < 1 else f"{value:5.2f}s "
    )


def _per_second(value: float | None) -> str:
    """Format a per-second rate to one decimal place, or `'-'` when absent."""
    return "-" if value is None else f"{value:.1f}"


def render(shown: dict[str, Any], router: str, title: str = "narwhal dev watch") -> str:
    """Render one watch frame as plain text for non-TTY output."""
    counts = {
        role: sum(e["role"] == role for e in shown["engines"]) for role in ("prefill", "decode")
    }
    cordoned_n = sum(1 for e in shown["engines"] if e.get("state") == "cordoned")
    cordoned_part = f", {cordoned_n} cordoned" if cordoned_n else ""
    window = shown["window_s"]

    def _state_label(engine: Mapping[str, Any]) -> str:
        if engine.get("state") == "cordoned":
            return "cordoned (warm-standby)" if engine.get("warm_standby", True) else "cordoned"
        return str(engine["state"])

    lines = [
        f"{title}  {router}",
        f"{counts['prefill']} prefill, {counts['decode']} decode{cordoned_part}"
        + ("" if window is None else f"   figures cover the last {window:.0f} s"),
        "",
        "engine  role     requests  state",
        *(
            f"{e['iid']:<7} {e['role'] or '-':<8} {e['requests']:>8}  {_state_label(e)}"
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
            [f"autoscaling  {auto_line}"]
            if (auto_line := autoscaling_text(shown.get("autoscaling"))) is not None
            else []
        ),
        *(
            [f"controller  {line}"]
            if (line := decision_text(shown.get("controller"))) is not None
            else []
        ),
    ]
    return "\n".join(lines) + "\n"


def _robust_upper(ordered: list[float], *, slo: float | None = None) -> float:
    """Compute an outlier-resistant upper scale bound from sorted finite samples."""
    count = len(ordered)
    if count <= 2:
        return ordered[-1]
    if count == 3:
        median = ordered[1]
        cap = max(median * 3.0, (slo or 0.0) * 2.0)
        if median > 0.0 and ordered[2] > cap:
            return median
        return ordered[-1]
    q25 = ordered[int(0.25 * (count - 1))]
    q75 = ordered[int(0.75 * (count - 1))]
    iqr = max(0.0, q75 - q25)
    fence = q75 + 2.0 * iqr if iqr > 0.0 else (q75 * 2.0 if q75 > 0.0 else ordered[-1])
    inliers = [val for val in ordered if val <= fence]
    p85 = ordered[int(0.85 * (count - 1))]
    return max(p85, inliers[-1] if inliers else p85)


def trend(
    values: list[float | None],
    *,
    slo: float | None = None,
    ascii_only: bool = False,
) -> str:
    """Render `values` as an outlier-resilient sparkline string with spaces for missing entries."""
    read = [float(value) for value in values if value is not None and math.isfinite(value)]
    if not read:
        return "".join(" " for _ in values)
    ordered = sorted(read)
    target = _positive_float(slo)
    if target is not None:
        low = min(0.0, ordered[0])
        high = max(target, _robust_upper(ordered, slo=target))
    else:
        low = ordered[0]
        high = _robust_upper(ordered, slo=None)
        if high <= low and ordered[-1] > ordered[0]:
            if ordered[0] > 0.0:
                low = 0.0
                high = ordered[0] * 2.0
            else:
                high = ordered[-1]
    glyph_set = ASCII_TICKS if ascii_only else TICKS
    middle = glyph_set[len(glyph_set) // 2 - 1]
    out: list[str] = []
    for value in values:
        if value is None or not math.isfinite(value):
            out.append(" ")
        elif high <= low:
            out.append(middle)
        else:
            clamped = max(0.0, min(1.0, (float(value) - low) / (high - low)))
            out.append(glyph_set[int(clamped * (len(glyph_set) - 1) + 0.5)])
    return "".join(out)


def _slo_style(value: float | None, slo: float | None, palette: NarwhalTheme) -> str:
    """Return the semantic `NarwhalTheme` style for `value` relative to `slo`."""
    if palette.no_color or value is None or slo is None or slo <= 0.0:
        return ""
    if value > slo:
        return palette.bad
    if value >= SLO_WARN_RATIO * slo:
        return palette.warn
    return palette.ok


def sparkline_cells(
    values: list[float | None],
    *,
    slo: float | None = None,
    base_style: str = "",
    theme: NarwhalTheme | None = None,
    no_color: bool | None = None,
    ascii_only: bool = False,
) -> list[tuple[str, str]]:
    """Build `(glyph, style)` sparkline cells with SLO breach coloring and outlier resilience."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color if no_color is None else no_color
    palette = DARK_THEME if (resolved.no_color and not muted) else resolved
    target = _positive_float(slo)
    glyphs = trend(values, slo=target, ascii_only=ascii_only)
    fallback = "" if muted else (base_style or palette.ok)
    cells: list[tuple[str, str]] = []
    for value, glyph in zip(values, glyphs, strict=False):
        if value is None or not math.isfinite(value) or muted:
            cells.append((glyph, ""))
        elif target is not None:
            cells.append((glyph, _slo_style(float(value), target, palette)))
        else:
            cells.append((glyph, fallback))
    return cells


@dataclass(frozen=True)
class Context:
    """Fleet metadata and optional SLO targets shown in the live watch heading."""

    instance: Path | None
    router: str
    model: str | None
    slots: int | None
    interval: float = 1.0
    ttft_slo_s: float | None = None
    tpot_slo_s: float | None = None


class Tail:
    """Rich renderable that right-aligns the newest cells within the available width."""

    def __init__(self, cells: list[tuple[str, str]], empty: tuple[str, str]) -> None:
        """Store styled character cells and the empty-track filler tuple."""
        self.cells = cells
        self.empty = empty

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Yield one right-aligned `Text` row cropped to `options.max_width`."""
        _ = console
        width = max(0, options.max_width)
        shown = self.cells[-width:] if width else []
        track = [self.empty] * (width - len(shown))
        yield Text.assemble(*track, *shown, no_wrap=True, overflow="crop")

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report flexible horizontal measurement from 1 cell up to `options.max_width`."""
        _ = console
        return Measurement(1, options.max_width)


class HistoryHeading:
    """Column heading for role history with the covered time span in seconds."""

    def __init__(self, interval: float, *, no_color: bool = False) -> None:
        """Initialize the heading for a polling `interval` in seconds."""
        self.interval = interval
        self.no_color = no_color

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render `role, last N s` scaled to the allocated column width."""
        muted = self.no_color or console.no_color
        seconds = min(options.max_width, TREND_FRAMES) * self.interval
        yield Text(
            f"role, last {seconds:.0f} s",
            style="" if muted else "bold",
            no_wrap=True,
            overflow="crop",
        )

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report minimum and maximum widths for the role-history column."""
        _ = console
        return Measurement(8, options.max_width)


class SwitchLine:
    """Width-aware role-switch summary that bounds overflow with `+N more`."""

    def __init__(
        self,
        total_switches: int,
        recent_switches: Sequence[dict[str, Any]],
        ages: Sequence[float | None],
        *,
        palette: NarwhalTheme,
        no_color: bool,
    ) -> None:
        """Store total role-switch count, recent switch entries, ages, and theme styles."""
        self.total_switches = int(total_switches)
        self.recent_switches = list(recent_switches)
        self.ages = list(ages)
        self.palette = palette
        self.no_color = no_color

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report flexible line width up to `options.max_width`."""
        _ = console
        return Measurement(min(16, options.max_width), options.max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Pack complete switch entries into `options.max_width` with `+N more` on overflow."""
        max_w = max(8, options.max_width)
        muted = self.no_color or console.no_color
        arrow = "->" if console.options.ascii_only else "→"
        role_styles = {
            "prefill": "" if muted else self.palette.prefill,
            "decode": "" if muted else self.palette.decode,
        }
        strong = "" if muted else self.palette.strong
        dim = "" if muted else self.palette.muted

        prefix_plain = f"role switches {self.total_switches}"
        prefix_w = cell_len(prefix_plain)

        entries: list[tuple[str, str, str, int]] = []
        for flip, age in reversed(list(zip(self.recent_switches, self.ages, strict=False))):
            iid = str(flip.get("iid") or "-")
            to_role = str(flip.get("to") or "-")
            role_label = f"[{to_role}]" if (muted and to_role in ROLE_STYLES) else to_role
            body = f"{iid} {arrow} {role_label}"
            age_txt = _ago(age)
            entry_w = 3 + cell_len(body) + cell_len(age_txt)
            entries.append((body, role_styles.get(to_role, ""), age_txt, entry_w))

        total_count = max(len(entries), self.total_switches)
        chosen_k = 0
        chosen_suffix = ""
        for k in range(len(entries), -1, -1):
            hidden = (total_count - k) if entries else 0
            suffix = f"   +{hidden} more" if hidden > 0 else ""
            used = prefix_w + sum(item[3] for item in entries[:k]) + cell_len(suffix)
            if used <= max_w:
                chosen_k = k
                chosen_suffix = suffix
                break
        else:
            if entries and total_count > 0:
                compact = f" +{total_count} more"
                if prefix_w + cell_len(compact) <= max_w:
                    chosen_suffix = compact

        line = Text(no_wrap=True, overflow="crop")
        line.append("role switches ")
        line.append(str(self.total_switches), style=strong)
        for body, st, age_txt, _ in entries[:chosen_k]:
            line.append("   ")
            line.append(body, style=st)
            if age_txt:
                line.append(age_txt, style=dim)
        if chosen_suffix:
            line.append(chosen_suffix, style=dim)
        yield line


class WorkloadLine:
    """Hairline workload phase progress bar and prompt/output token-shape readout for `dev demo`."""

    def __init__(
        self,
        workload: dict[str, Any],
        observed_rps: float | None,
        *,
        palette: NarwhalTheme,
        no_color: bool,
    ) -> None:
        """Store demo phase progress metadata, observed request rate, and theme palette."""
        self.workload = workload
        self.observed_rps = observed_rps
        self.palette = palette
        self.no_color = no_color

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report flexible horizontal measurement up to `options.max_width`."""
        _ = console
        return Measurement(min(24, options.max_width), options.max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render the phase label, hairline progress bar, elapsed time, and token-shape summary."""
        max_w = max(20, options.max_width)
        muted = self.no_color or console.no_color
        ascii_mode = muted or console.options.ascii_only
        dim = "" if muted else self.palette.muted
        done = bool(self.workload.get("done"))
        name = str(self.workload.get("name") or "load")
        phase_num = int(self.workload.get("phase") or 1)
        total_phases = int(self.workload.get("total_phases") or 2)
        elapsed = float(self.workload.get("elapsed_s") or 0.0)
        duration = max(1e-6, float(self.workload.get("duration_s") or 1.0))
        fraction = max(0.0, min(1.0, elapsed / duration))

        if done:
            accent = "" if muted else self.palette.ok
            phase_txt = "load finished"
        else:
            is_prefill = "prompt" in name.lower()
            accent = "" if muted else (self.palette.prefill if is_prefill else self.palette.decode)
            phase_txt = f"phase {phase_num}/{total_phases} {name}"

        prompt_tok = self.workload.get("prompt_tokens")
        output_tok = self.workload.get("output_tokens")
        concurrency = self.workload.get("concurrency")
        rps = (
            self.observed_rps
            if self.observed_rps is not None
            else self.workload.get("requests_per_s")
        )
        dot = "|" if console.options.ascii_only else "·"

        time_txt = f" {elapsed:.0f}/{duration:.0f}s"
        shape_txt = ""
        if not done and prompt_tok is not None and output_tok is not None:
            shape_txt = f" {dot} ~{int(prompt_tok)}x{int(output_tok)} tok"
        rate_txt = ""
        if not done:
            if isinstance(rps, int | float) and rps > 0:
                rate_txt = f" {dot} {float(rps):.1f} req/s"
            elif isinstance(concurrency, int) and concurrency > 0:
                rate_txt = f" {dot} {concurrency} in flight"

        fixed_len = (
            cell_len("load  ")
            + cell_len(phase_txt)
            + 1
            + cell_len(time_txt)
            + cell_len(shape_txt)
            + cell_len(rate_txt)
        )
        avail_bar = max_w - fixed_len
        if avail_bar < 8 and rate_txt:
            rate_txt = ""
            fixed_len = (
                cell_len("load  ")
                + cell_len(phase_txt)
                + 1
                + cell_len(time_txt)
                + cell_len(shape_txt)
            )
            avail_bar = max_w - fixed_len
        if avail_bar < 8 and shape_txt:
            shape_txt = ""
            fixed_len = cell_len("load  ") + cell_len(phase_txt) + 1 + cell_len(time_txt)
            avail_bar = max_w - fixed_len

        bar_cells = max(6, min(18, avail_bar))
        line = Text(no_wrap=True, overflow="crop")
        line.append("load  ", style=dim)
        line.append(phase_txt, style=f"bold {accent}".strip() if accent else "")
        line.append(" ")
        if ascii_mode:
            inner = max(4, bar_cells - 2)
            filled = round(fraction * inner)
            line.append("[" + ("=" * filled) + ("-" * (inner - filled)) + "]")
        else:
            filled = round(fraction * bar_cells)
            if filled:
                line.append("━" * filled, style=accent)
            if bar_cells - filled:
                line.append("─" * (bar_cells - filled), style=self.palette.rule)
        line.append(time_txt, style=dim)
        if shape_txt:
            line.append(shape_txt, style="" if muted else self.palette.strong)
        if rate_txt:
            line.append(rate_txt, style=dim)
        yield line


def logo() -> Text:
    """Return the compact Narwhal logo for the live watch heading."""
    return art(SMALL)


def history_cells(
    roles: list[str | None],
    *,
    states: list[str | None] | None = None,
    no_color: bool = False,
    ascii_only: bool = False,
    theme: NarwhalTheme | None = None,
) -> list[tuple[str, str]]:
    """Build styled character cells for an engine's role history and role switches."""
    palette = DARK_THEME if theme is None else theme
    role_styles = {
        "prefill": palette.prefill or ROLE_STYLES["prefill"],
        "decode": palette.decode or ROLE_STYLES["decode"],
    }
    cells: list[tuple[str, str]] = []
    for at, role in enumerate(roles):
        before = roles[at - 1] if at else None
        eng_state = states[at] if (states is not None and at < len(states)) else None
        if no_color or ascii_only:
            if role is None and eng_state is None:
                cells.append((" ", ""))
            elif eng_state == "cordoned":
                cells.append(("~", ""))
            elif before is not None and role is not None and before != role:
                cells.append(("|", ""))
            elif eng_state == "draining":
                cells.append((".", ""))
            elif eng_state in ("ejected", "quarantined") or role is None:
                cells.append(("-", ""))
            elif role == "prefill":
                cells.append(("P", ""))
            elif role == "decode":
                cells.append(("D", ""))
            else:
                cells.append(("-", ""))
        elif eng_state == "cordoned":
            cells.append(("░", palette.info or "blue"))
        elif role is None:
            cells.append((" ", ""))
        elif before is not None and before != role:
            cells.append(("┃", "bold white" if palette.kind == "dark" else palette.strong))
        else:
            cells.append(("█", role_styles.get(role, palette.muted or "dim")))
    return cells


def _ago(seconds: float | None) -> str:
    """Format an elapsed switch age in seconds, or return an empty string when unknown."""
    return "" if seconds is None else f" {seconds:.0f} s ago"


def _number(value: float | None, unit: str = "") -> str:
    """Format `value` with thousands separators and one decimal place, or `'-'`."""
    return "-" if value is None else f"{value:,.1f}{unit}"


def _ratio(value: Any) -> str:
    """Format a `[0, 1]` utilization ratio as a percentage, or `'-'`."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{value * 100:.1f}%"
    return "-"


def _metric_s(value: Any) -> str:
    """Format a numeric latency in seconds, or `'-'`."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return _seconds(float(value)).strip()
    return "-"


def _guard(value: Any) -> str:
    """Format a boolean controller safety guard state."""
    if value is True:
        return "ok"
    if value is False:
        return "blocked"
    return "-"


def _controller_drawer(
    detail: dict[str, Any] | None,
    *,
    show_edge: bool = True,
    no_color: bool = False,
    palette: NarwhalTheme = DARK_THEME,
    ascii_only: bool = False,
) -> Table:
    """Build a Rich table of controller split scoring, demand evidence, and guards."""
    table = Table(
        title="Controller & Split Scoring",
        title_justify="left",
        box=box.SIMPLE_HEAD,
        show_edge=show_edge,
        pad_edge=False,
        expand=True,
    )
    table.add_column("Field", no_wrap=True, style="" if no_color else palette.muted)
    table.add_column("Value", overflow="crop" if ascii_only else "ellipsis")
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


def _help_section(*, palette: NarwhalTheme, no_color: bool, ascii_only: bool = False) -> Table:
    """Build a borderless `SIMPLE_HEAD` keybinding table inside the single outer panel."""
    key_style = "" if no_color else palette.keycap
    desc_style = "" if no_color else palette.muted
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        pad_edge=False,
        expand=True,
    )
    table.add_column("Key", no_wrap=True, style=key_style)
    table.add_column("Action", no_wrap=True, style=desc_style, ratio=1)
    table.add_column("Key", no_wrap=True, style=key_style)
    table.add_column("Action", no_wrap=True, style=desc_style, ratio=1)
    arrows = "Up/Down PgUp/PgDn" if ascii_only else "↑/↓ PgUp/PgDn"
    table.add_row(arrows, "scroll engines", "/ text", "filter ID/role (Esc clear)")
    table.add_row("w", "window (10s/30s/5m)", "c / e", "controller / engine detail")
    table.add_row("p / Space", "pause or resume", "? / q", "toggle help / quit")
    return table


def _filter_engines(engines: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Filter `engines` by case-insensitive substring match against ID, role, or state."""
    needle = query.strip().lower()
    if not needle:
        return list(engines)
    return [
        engine
        for engine in engines
        if needle in str(engine.get("iid") or "").lower()
        or needle in str(engine.get("role") or "").lower()
        or needle in str(engine.get("state") or "").lower()
    ]


def _resolve_frame_slo(
    frames: list[dict[str, Any]],
    context: Context,
) -> tuple[float | None, float | None]:
    """Resolve TTFT and TPOT SLO targets in seconds from observed frames or `context`."""
    ttft_slo: float | None = None
    tpot_slo: float | None = None
    for frame in reversed(frames):
        raw = frame.get("slo")
        if isinstance(raw, dict):
            if ttft_slo is None:
                ttft_slo = _positive_float(raw.get("ttft_s"))
            if tpot_slo is None:
                tpot_slo = _positive_float(raw.get("tpot_s"))
        if ttft_slo is not None and tpot_slo is not None:
            break
    if ttft_slo is None:
        ttft_slo = _positive_float(context.ttft_slo_s)
    if tpot_slo is None:
        tpot_slo = _positive_float(context.tpot_slo_s)
    return ttft_slo, tpot_slo


def _no_color_load_bar(completed: int, total: int, width: int = 12) -> Text:
    """Render an unstyled ASCII request-load bar `[===-------]` when color is disabled."""
    inner = max(4, width - 2)
    denom = max(1, total)
    filled = max(0, min(inner, round((completed / denom) * inner)))
    return Text("[" + ("=" * filled) + ("-" * (inner - filled)) + "]", no_wrap=True)


class _WatchPanel(Panel):
    """Single-outer-border watch `Panel` that adapts to `console.no_color` and viewport height."""

    def __init__(self, spec: dict[str, Any]) -> None:
        """Initialize the panel from `spec` and store viewport metrics for interactive scrolling."""
        self._spec = spec
        self.visible_engines = 0
        self.filtered_engines = 0
        self.scroll_offset = 0
        body, subtitle, border_style = self._compose(
            muted=spec["default_muted"],
            max_height=spec["max_height"],
            measure_console=None,
        )
        super().__init__(
            body,
            title=spec["title"],
            subtitle=subtitle,
            border_style=border_style,
        )

    def _compose(
        self,
        *,
        muted: bool,
        max_height: int | None,
        measure_console: Console | None,
        ascii_only: bool = False,
    ) -> tuple[Group, Text | None, str]:
        """Compose the inner `Group`, subtitle, and border style within `max_height`."""
        spec = self._spec
        shown: dict[str, Any] = spec["shown"]
        context: Context = spec["context"]
        history: list[dict[str, Any]] = spec["history"]
        switched: set[str] = spec["switched"]
        ages: list[float | None] | None = spec["ages"]
        want_emblem: bool = spec["emblem"]
        note: str | None = spec["note"]
        workload: dict[str, Any] | None = spec["workload"]
        show_controller: bool = spec["show_controller"]
        show_engine_detail: bool = spec["show_engine_detail"]
        show_help: bool = spec["show_help"]
        paused: bool = spec["paused"]
        active_window_s: float = spec["active_window_s"]
        interactive: bool = spec["interactive"]
        once: bool = spec["once"]
        filter_query: str = spec["filter_query"]
        filter_active: bool = spec["filter_active"]
        requested_offset: int = spec["scroll_offset"]
        base_theme: NarwhalTheme = spec["theme"]

        palette = DARK_THEME if (base_theme.no_color and not muted) else base_theme
        role_styles = {
            "prefill": "" if muted else palette.prefill,
            "decode": "" if muted else palette.decode,
        }
        state_styles = {
            "live": "" if muted else palette.ok,
            "draining": "" if muted else palette.warn,
            "cordoned": "" if muted else palette.info,
            "ejected": "" if muted else palette.bad,
            "quarantined": "" if muted else palette.bad,
        }

        all_engines: list[dict[str, Any]] = list(shown["engines"])
        filtered = _filter_engines(all_engines, filter_query)
        self.filtered_engines = len(filtered)
        counts = {role: sum(e["role"] == role for e in all_engines) for role in ROLE_STYLES}
        cordoned_n = sum(1 for e in all_engines if e.get("state") == "cordoned")
        window = shown.get("window_s")

        heading = Text.assemble(
            *(((context.model, "" if muted else palette.strong), "   ") if context.model else ()),
            (context.router, "" if muted else palette.border),
            *(
                ("   ", (str(context.instance), "" if muted else palette.muted))
                if context.instance
                else ()
            ),
        )
        overflow_mode: OverflowMethod = "crop" if ascii_only else "ellipsis"
        pills = split_pills(counts["prefill"], counts["decode"], no_color=muted, theme=palette)
        split = Text(no_wrap=True, overflow=overflow_mode)
        split.append_text(pills)
        if cordoned_n > 0:
            split.append(" ")
            split.append_text(
                cordoned_badge(cordoned_n, no_color=muted, ascii_only=ascii_only, theme=palette)
            )
        if paused:
            split.append(" ")
            p_txt, p_st = chip("PAUSED", "yellow", no_color=muted)
            split.append(p_txt, style=p_st)
        if context.slots:
            split.append(
                f"   {context.slots} slots per engine",
                style="" if muted else palette.muted,
            )
        if window is not None:
            split.append(
                f"   figures cover the last {window:.0f} s",
                style="" if muted else palette.muted,
            )
        heading.no_wrap, heading.overflow = True, overflow_mode

        frames = [*history, shown]
        ttft_slo, tpot_slo = _resolve_frame_slo(frames, context)
        scale = max([context.slots or 1, *(engine["requests"] for engine in all_engines)])
        details = shown.get("engine_detail") or {}

        compact_edges = (
            (max_height is not None and max_height <= 28)
            or len(filtered) > 8
            or show_help
            or (show_controller and max_height is not None)
        )
        table_edges = not compact_edges and not ascii_only

        figures = Table(box=box.SIMPLE_HEAD, show_edge=table_edges, pad_edge=False, expand=True)
        figures.add_column("", no_wrap=True)
        figures.add_column("median", justify="right", no_wrap=True)
        figures.add_column("95th percentile", justify="right", no_wrap=True)
        figures.add_column("trend", ratio=1, no_wrap=True)

        empty_spark = (
            (".", "" if muted else palette.rule)
            if ascii_only
            else (("·", "") if muted else ("▁", palette.rule))
        )
        for label, key, slo_target in (
            ("time to first token", "ttft_s", ttft_slo),
            ("time per output token", "tpot_s", tpot_slo),
        ):
            p50_val = shown[key]["p50"]
            p95_val = shown[key]["p95"]
            series_vals = [
                frame[key].get("p95")
                if frame[key].get("p95") is not None
                else frame[key].get("p50")
                for frame in frames
            ]
            figures.add_row(
                label,
                Text(
                    _seconds(p50_val).strip(),
                    style=_slo_style(p50_val, slo_target, palette) if not muted else "",
                ),
                Text(
                    _seconds(p95_val).strip(),
                    style=_slo_style(p95_val, slo_target, palette) if not muted else "",
                ),
                Tail(
                    sparkline_cells(
                        series_vals,
                        slo=slo_target,
                        theme=palette,
                        no_color=muted,
                        ascii_only=ascii_only,
                    ),
                    empty_spark,
                ),
            )

        rps_style = palette.prefill if counts["prefill"] > 0 else palette.info
        tps_style = palette.decode if counts["decode"] > 0 else palette.info
        for label, key, t_style in (
            ("requests per second", "requests_per_second", rps_style),
            ("output tokens per second", "output_tokens_per_second", tps_style),
        ):
            figures.add_row(
                label,
                _number(shown[key]),
                "",
                Tail(
                    sparkline_cells(
                        [frame.get(key) for frame in frames],
                        base_style=t_style,
                        theme=palette,
                        no_color=muted,
                        ascii_only=ascii_only,
                    ),
                    empty_spark,
                ),
            )

        slo = shown.get("slo_attainment")
        ha = shown.get("ha")
        strong = "" if muted else palette.strong
        ok_bold = "" if muted else f"bold {palette.ok}"
        bad_bold = "" if muted else (f"bold {palette.bad}" if shown["failed"] else strong)
        warn_bold = "" if muted else (f"bold {palette.warn}" if shown["unserved"] else strong)
        totals_parts: list[Any] = [
            "served ",
            (f"{shown['served']:,}", ok_bold),
            "   failed ",
            (f"{shown['failed']:,}", bad_bold),
            "   refused, rejected or expired ",
            (f"{shown['unserved']:,}", warn_bold),
        ]
        if isinstance(slo, int | float):
            slo_st = (
                ""
                if muted
                else (
                    f"bold {palette.ok}"
                    if slo >= 0.95
                    else (f"bold {palette.warn}" if slo >= 0.85 else f"bold {palette.bad}")
                )
            )
            totals_parts.extend(["   SLO ", (f"{slo * 100:.1f}%", slo_st)])
        if isinstance(ha, dict) and ha.get("epoch") is not None:
            totals_parts.extend(
                ["   lease ", (f"epoch {ha['epoch']}", "" if muted else palette.muted)]
            )
        totals = Text.assemble(*totals_parts, no_wrap=True, overflow=overflow_mode)

        recent = list(shown["recent_switches"])
        resolved_ages: list[float | None] = (
            list(ages) if ages is not None else [None for _ in recent]
        )
        switches = SwitchLine(
            shown["role_switches"],
            recent,
            resolved_ages,
            palette=palette,
            no_color=muted,
        )

        tail_blocks: list[Any] = [figures, totals, switches]
        autoscaling_info = shown.get("autoscaling")
        if isinstance(autoscaling_info, Mapping):
            tail_blocks.append(
                autoscaling_line(
                    autoscaling_info,
                    palette=palette,
                    muted=muted,
                    ascii_only=ascii_only,
                )
            )
        if show_controller:
            tail_blocks.append(
                _controller_drawer(
                    shown.get("controller_detail"),
                    show_edge=table_edges,
                    no_color=muted,
                    palette=palette,
                    ascii_only=ascii_only,
                )
            )
        else:
            decision = decision_text(shown.get("controller"))
            if decision is not None:
                tail_blocks.append(
                    Text.assemble(
                        ("controller  ", "" if muted else palette.muted),
                        decision,
                        no_wrap=True,
                        overflow=overflow_mode,
                    )
                )
        if workload is not None:
            tail_blocks.append(
                WorkloadLine(
                    workload,
                    shown.get("requests_per_second"),
                    palette=palette,
                    no_color=muted,
                )
            )
        elif note:
            tail_blocks.append(
                Text.assemble(
                    ("load        ", "" if muted else palette.muted),
                    (note, "" if muted else f"bold {palette.warn}"),
                    no_wrap=True,
                    overflow=overflow_mode,
                )
            )
        if show_help:
            tail_blocks.append(
                _help_section(palette=palette, no_color=muted, ascii_only=ascii_only)
            )

        use_emblem = want_emblem and not ascii_only and (max_height is None or max_height >= 28)

        def build_top(with_emblem: bool) -> Any:
            """Build the heading and split-pill header block with or without the ASCII emblem."""
            if not with_emblem:
                return Group(heading, split)
            top_grid = Table.grid(padding=(0, 3))
            top_grid.add_column(no_wrap=True)
            top_grid.add_column(vertical="middle")
            logo_txt = logo()
            if muted:
                logo_txt = Text(logo_txt.plain, no_wrap=True)
            top_grid.add_row(
                logo_txt,
                Group(Text("Narwhal", style="" if muted else palette.brand), heading, split),
            )
            return top_grid

        def build_engines_block(
            visible_slice: list[dict[str, Any]],
            start_idx: int,
            *,
            edges: bool,
        ) -> list[Any]:
            """Build the optional filter/viewport status bar and the visible `engines` table."""
            blocks: list[Any] = []
            need_bar = (
                filter_active or bool(filter_query.strip()) or len(visible_slice) < len(filtered)
            )
            if need_bar:
                bar = Text(no_wrap=True, overflow=overflow_mode)
                if filtered:
                    end_idx = start_idx + len(visible_slice)
                    bar.append(
                        f"engines {start_idx + 1}-{end_idx} of {len(filtered)}",
                        style="" if muted else palette.strong,
                    )
                    if len(filtered) != len(all_engines):
                        bar.append(
                            f" (filtered from {len(all_engines)})",
                            style="" if muted else palette.muted,
                        )
                else:
                    bar.append(
                        f"engines 0 of {len(all_engines)}",
                        style="" if muted else palette.warn,
                    )
                if filter_active:
                    cursor_mark = "_" if ascii_only else "█"
                    bar.append("   ")
                    bar.append(
                        f"filter: /{filter_query}{cursor_mark}",
                        style="" if muted else f"bold {palette.warn}",
                    )
                    bar.append(
                        " (Enter apply, Esc clear)",
                        style="" if muted else palette.muted,
                    )
                elif filter_query.strip():
                    bar.append("   ")
                    bar.append(
                        f"filter: {filter_query.strip()}",
                        style="" if muted else palette.info,
                    )
                    bar.append(" (Esc clear)", style="" if muted else palette.muted)
                elif len(visible_slice) < len(filtered):
                    scroll_hint = "   Up/Down scroll" if ascii_only else "   ↑/↓ scroll"
                    bar.append(scroll_hint, style="" if muted else palette.muted)
                blocks.append(bar)

            eng_tbl = Table(box=box.SIMPLE_HEAD, show_edge=edges, pad_edge=False, expand=True)
            for col_name in ("engine", "role", "requests", "state"):
                eng_tbl.add_column(col_name, no_wrap=True)
            if show_engine_detail:
                eng_tbl.add_column("P/D", justify="right", no_wrap=True)
                eng_tbl.add_column("cache", justify="right", no_wrap=True)
                eng_tbl.add_column("load", justify="right", no_wrap=True)
            eng_tbl.add_column(
                HistoryHeading(context.interval, no_color=muted), ratio=1, no_wrap=True
            )

            hist_glyph = "-" if ascii_only else "─"
            empty_hist = (hist_glyph, "") if muted else (hist_glyph, palette.rule)
            if not visible_slice and filter_query.strip():
                empty_cells: list[Any] = [
                    Text(
                        f"no engines match '{filter_query.strip()}'",
                        style="" if muted else palette.muted,
                    ),
                    "-",
                    "-",
                    "-",
                ]
                if show_engine_detail:
                    empty_cells.extend(["-", "-", "-"])
                empty_cells.append(Text(""))
                eng_tbl.add_row(*empty_cells)
            for engine in visible_slice:
                raw_role = engine["role"]
                role = raw_role or "-"
                is_cordoned = engine.get("state") == "cordoned"
                cordon_glyph = "~" if (ascii_only or muted) else "◇"
                if is_cordoned:
                    role_cell = (
                        Text("[~standby]")
                        if muted
                        else Text(f"{cordon_glyph} standby", style=palette.info)
                    )
                    warm_label = (
                        "0 (warm RAM)" if engine.get("warm_standby", True) else "0 (stopped)"
                    )
                    load_cell: Any = Text(warm_label, style="" if muted else palette.muted)
                    state_cell = (
                        Text("[~cordoned]")
                        if muted
                        else Text(f"{cordon_glyph} cordoned", style=palette.info)
                    )
                else:
                    if muted:
                        role_label = f"[{role}]" if role in ROLE_STYLES else role
                        role_cell = Text(role_label)
                    else:
                        st = role_styles.get(role, palette.muted)
                        if engine["iid"] in switched:
                            st = f"bold reverse {st}".strip()
                        role_cell = Text(role, style=st)
                    load_grid = Table.grid(padding=(0, 1))
                    bar_color = role_styles.get(role, "white")
                    bar_widget: Any = (
                        _no_color_load_bar(engine["requests"], scale, width=12)
                        if muted
                        else ProgressBar(
                            total=scale,
                            completed=engine["requests"],
                            width=12,
                            complete_style=bar_color,
                            finished_style=bar_color,
                        )
                    )
                    load_grid.add_row(bar_widget, Text(str(engine["requests"]), justify="right"))
                    load_cell = load_grid
                    state_cell = Text(engine["state"], style=state_styles.get(engine["state"], ""))
                frame_roles: list[str | None] = []
                frame_states: list[str | None] = []
                for frame in frames:
                    found_eng = next(
                        (e for e in frame["engines"] if e["iid"] == engine["iid"]),
                        None,
                    )
                    frame_roles.append(None if found_eng is None else found_eng.get("role"))
                    frame_states.append(None if found_eng is None else found_eng.get("state"))
                row: list[Any] = [
                    engine["iid"],
                    role_cell,
                    load_cell,
                    state_cell,
                ]
                if show_engine_detail:
                    info = details.get(engine["iid"]) or {}
                    legs = f"{info.get('prefill_requests', 0)}/{info.get('decode_requests', 0)}"
                    cached = info.get("cached_entries")
                    eng_load = info.get("load")
                    load_txt = f"{eng_load:.2f}" if isinstance(eng_load, int | float) else "-"
                    row.extend([legs, "-" if cached is None else str(cached), load_txt])
                row.append(
                    Tail(
                        history_cells(
                            frame_roles,
                            states=frame_states,
                            no_color=muted,
                            ascii_only=ascii_only,
                            theme=palette,
                        ),
                        empty_hist,
                    )
                )
                eng_tbl.add_row(*row)
            blocks.append(eng_tbl)
            return blocks

        visible_count = len(filtered)
        if max_height is not None and filtered:
            top_lines = 3 if use_emblem else 2
            edge_overhead = 2 if table_edges else 0
            figures_lines = 6 + edge_overhead
            drawer_lines = (
                (8 + edge_overhead)
                if show_controller
                else (1 if decision_text(shown.get("controller")) else 0)
            )
            auto_lines = 1 if isinstance(shown.get("autoscaling"), Mapping) else 0
            load_lines = 1 if (workload is not None or note) else 0
            help_lines = 4 if show_help else 0
            eng_header_lines = 2 + edge_overhead
            fixed_rows = (
                2
                + top_lines
                + eng_header_lines
                + figures_lines
                + 2
                + auto_lines
                + drawer_lines
                + load_lines
                + help_lines
            )
            budget = max_height - fixed_rows
            if len(filtered) > budget or filter_active or bool(filter_query.strip()):
                budget -= 1
            if budget < len(filtered) and use_emblem:
                use_emblem = False
                budget += 1
            visible_count = max(1, min(len(filtered), budget))

        clamped_offset = (
            max(0, min(requested_offset, max(0, len(filtered) - visible_count))) if filtered else 0
        )
        visible_slice = filtered[clamped_offset : clamped_offset + visible_count]

        if measure_console is not None and max_height is not None and len(visible_slice) > 1:
            while len(visible_slice) > 1:
                probe_group = Group(
                    build_top(use_emblem),
                    *build_engines_block(visible_slice, clamped_offset, edges=table_edges),
                    *tail_blocks,
                )
                probe_panel = Panel(probe_group)
                if len(measure_console.render_lines(probe_panel, pad=False)) <= max_height:
                    break
                if use_emblem:
                    use_emblem = False
                    continue
                visible_count -= 1
                clamped_offset = max(
                    0, min(requested_offset, max(0, len(filtered) - visible_count))
                )
                visible_slice = filtered[clamped_offset : clamped_offset + visible_count]

        self.visible_engines = max(1, visible_count) if filtered else 1
        self.scroll_offset = clamped_offset

        subtitle: Text | None
        if interactive:
            label = _window_label(active_window_s)
            pause_key = "[p] run" if paused else "[p] pause"
            prefix = "PAUSED | " if paused else ""
            subtitle = Text(
                f"{prefix}[w] win {label} [c] ctrl [e] eng "
                f"[/] filter {pause_key} [?] help [q] quit",
                no_wrap=True,
                overflow="crop",
            )
        elif once:
            subtitle = None
        else:
            subtitle = Text("Ctrl+C to exit")

        border_st = "" if muted else (palette.warn if paused else palette.border)
        body = Group(
            build_top(use_emblem),
            *build_engines_block(visible_slice, clamped_offset, edges=table_edges),
            *tail_blocks,
        )
        return body, subtitle, border_st

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Rebuild inner renderables when `console.no_color` or terminal height constrains rows."""
        spec = self._spec
        explicit_nc: bool | None = spec["explicit_no_color"]
        effective_muted = (
            bool(explicit_nc)
            if explicit_nc is not None
            else bool(console.no_color or spec["default_muted"])
        )
        effective_height: int | None = spec["max_height"]
        if effective_height is None and not spec["once"] and len(spec["shown"]["engines"]) > 8:
            effective_height = options.max_height or console.size.height
        body, subtitle, border_st = self._compose(
            muted=effective_muted,
            max_height=effective_height,
            measure_console=console if effective_height is not None else None,
            ascii_only=bool(console.options.ascii_only),
        )
        self.renderable = body
        self.subtitle = subtitle
        self.border_style = border_st
        yield from super().__rich_console__(console, options)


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
    show_help: bool = False,
    paused: bool = False,
    active_window_s: float = WINDOW_S,
    interactive: bool = False,
    once: bool = False,
    filter_query: str = "",
    filter_active: bool = False,
    scroll_offset: int = 0,
    max_height: int | None = None,
    workload: dict[str, Any] | None = None,
    no_color: bool | None = None,
    theme: NarwhalTheme | None = None,
) -> Panel:
    """Build the Rich panel for one frame of the live watch view."""
    resolved = active_theme() if theme is None else theme
    default_muted = resolved.no_color if no_color is None else bool(no_color)
    return _WatchPanel(
        {
            "shown": shown,
            "context": context,
            "history": list(history),
            "switched": set(switched or ()),
            "ages": ages,
            "emblem": emblem,
            "note": note,
            "title": title,
            "show_controller": show_controller,
            "show_engine_detail": show_engine_detail,
            "show_help": show_help,
            "paused": paused,
            "active_window_s": active_window_s,
            "interactive": interactive,
            "once": once,
            "filter_query": filter_query,
            "filter_active": filter_active,
            "scroll_offset": scroll_offset,
            "max_height": max_height,
            "workload": workload,
            "explicit_no_color": no_color,
            "default_muted": default_muted,
            "theme": resolved,
        }
    )


def local_context(root: Path, config: dict[str, Any], interval: float = 1.0) -> Context:
    """Build the watch heading `Context` from a local run directory."""
    try:
        spec = lifecycle.read(root / "template.json")
    except (OSError, ValueError):
        spec = {}
    slo_doc: Any = spec.get("slo")
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        if (root / "lifecycle.json").exists():
            run_state = lifecycle._read_state(root)
            fleet_doc = lifecycle.read(Path(run_state["run"]) / "fleet.json")
            if isinstance(fleet_doc.get("slo"), dict):
                slo_doc = fleet_doc["slo"]
    ttft_slo = _positive_float(slo_doc.get("ttft_s")) if isinstance(slo_doc, dict) else None
    tpot_slo = _positive_float(slo_doc.get("tpot_s")) if isinstance(slo_doc, dict) else None
    return Context(
        instance=root,
        router=config["router_url"],
        model=(spec.get("model") or {}).get("served_name"),
        slots=(spec.get("runtime") or {}).get("slots"),
        interval=interval,
        ttft_slo_s=ttft_slo,
        tpot_slo_s=tpot_slo,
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
    """Fetch router state JSON and Prometheus metrics text over HTTP."""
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
    """Build a router `Fetch` callable authenticated with the control token in `root`."""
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
    """Poll a router, redraw the watch view until stopped, and return the last frame."""
    interval = context.interval

    def read() -> Sample:
        """Fetch one router sample stamped with the scraped or monotonic clock timestamp."""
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


def _refresh_console_size(console: Console, out: TextIO) -> None:
    """Refresh cached Rich `Console` dimensions after a `SIGWINCH` resize signal."""
    width: int | None = None
    height: int | None = None
    if hasattr(out, "fileno"):
        with contextlib.suppress(OSError, ValueError, io.UnsupportedOperation):
            term_sz = os.get_terminal_size(out.fileno())
            width, height = term_sz.columns, term_sz.lines
    if width is None:
        cols_env = os.environ.get("COLUMNS", "").strip()
        if cols_env.isdigit():
            width = int(cols_env)
    if height is None:
        lines_env = os.environ.get("LINES", "").strip()
        if lines_env.isdigit():
            height = int(lines_env)
    console._width = width
    console._height = height


def _apply_key(
    key: str,
    state: dict[str, Any],
) -> bool:
    """Update UI toggles, filter buffer, or viewport offset for `key`, returning True on quit."""
    if key == "\x03":
        return True
    if key == RESIZE_KEY:
        return False

    page_size = max(1, int(state.get("visible_engines") or 8))
    total = max(0, int(state.get("filtered_engines") or 0))
    max_offset = max(0, total - page_size)

    if key == "UP":
        state["scroll_offset"] = max(0, int(state.get("scroll_offset") or 0) - 1)
        return False
    if key == "DOWN":
        state["scroll_offset"] = min(max_offset, int(state.get("scroll_offset") or 0) + 1)
        return False
    if key == "PAGE_UP":
        state["scroll_offset"] = max(0, int(state.get("scroll_offset") or 0) - page_size)
        return False
    if key == "PAGE_DOWN":
        state["scroll_offset"] = min(max_offset, int(state.get("scroll_offset") or 0) + page_size)
        return False
    if key == "HOME":
        state["scroll_offset"] = 0
        return False
    if key == "END":
        state["scroll_offset"] = max_offset
        return False

    if state.get("filter_active"):
        pasted = paste_text(key)
        if pasted is not None:
            cleaned = "".join(ch for ch in pasted if ch.isprintable() and ch not in "\r\n\t")
            state["filter_query"] = str(state.get("filter_query") or "") + cleaned
            state["scroll_offset"] = 0
            return False
        if key == "ESC":
            state["filter_query"] = ""
            state["filter_active"] = False
            state["scroll_offset"] = 0
            return False
        if key == "ENTER":
            state["filter_active"] = False
            return False
        if key == "BACKSPACE":
            current = str(state.get("filter_query") or "")
            if current:
                state["filter_query"] = current[:-1]
                state["scroll_offset"] = 0
            else:
                state["filter_active"] = False
            return False
        if len(key) == 1 and key.isprintable():
            state["filter_query"] = str(state.get("filter_query") or "") + key
            state["scroll_offset"] = 0
        return False

    if key == "q":
        return True
    if key == "?":
        state["show_help"] = not bool(state.get("show_help"))
    elif key == "/":
        state["filter_active"] = True
        state["filter_query"] = ""
        state["scroll_offset"] = 0
    elif key == "ESC":
        if state.get("filter_query"):
            state["filter_query"] = ""
            state["scroll_offset"] = 0
        elif state.get("show_help"):
            state["show_help"] = False
    elif key == "w":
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
    workload: Callable[[], dict[str, Any] | None] | None = None,
    title: str | None = None,
    source: Callable[[], str] | None = None,
    keys: KeyReader | None = None,
    interactive: bool | None = None,
) -> dict:
    """Run the full-screen Rich watch loop and return the last observed frame."""
    name = title or "narwhal dev watch"
    title = title or ("narwhal dev demo" if (note or workload) else "narwhal dev watch")
    use_keys = keys is not None or (
        interactive is not False
        and note is None
        and workload is None
        and sys.stdin.isatty()
        and out.isatty()
    )
    retention_s = MAX_WINDOW_S if use_keys else WINDOW_S
    ui: dict[str, Any] = {
        "window_index": WINDOW_CHOICES.index(WINDOW_S),
        "show_controller": False,
        "show_engine_detail": False,
        "show_help": False,
        "paused": False,
        "filter_active": False,
        "filter_query": "",
        "scroll_offset": 0,
        "visible_engines": 8,
        "filtered_engines": 0,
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

    def render_current(line: str | None, current_workload: dict[str, Any] | None) -> None:
        """Render the current watch `Panel` fitted to `console.height` and refresh `live`."""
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
            show_help=ui["show_help"],
            paused=ui["paused"],
            active_window_s=active_window_s,
            interactive=use_keys,
            filter_query=ui["filter_query"],
            filter_active=ui["filter_active"],
            scroll_offset=ui["scroll_offset"],
            max_height=console.height,
            workload=current_workload,
            no_color=muted,
        )
        live.update(frame, refresh=True)
        if isinstance(frame, _WatchPanel):
            ui["visible_engines"] = frame.visible_engines
            ui["filtered_engines"] = frame.filtered_engines
            ui["scroll_offset"] = frame.scroll_offset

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
                    current_workload = workload() if workload else None
                    active_window_s = WINDOW_CHOICES[ui["window_index"]]
                    if ui["paused"] and window:
                        shown = view(_baseline(window, window[-1], active_window_s), window[-1])
                        render_current(line, current_workload)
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
                            render_current(line, current_workload)
                        except (
                            httpx.HTTPError,
                            ValueError,
                            KeyError,
                            TypeError,
                            AttributeError,
                        ) as exc:
                            err_style = "" if muted else "red"
                            live.update(
                                Panel(
                                    Text(f"router unreachable: {exc}", style=err_style),
                                    title=f"{name}  {source() if source else url}",
                                    border_style=err_style,
                                ),
                                refresh=True,
                            )
                    drawn += 1
                    if frames is not None and drawn >= frames:
                        break
                    if active_keys is None:
                        sleep(interval)
                    elif keys is not None:
                        eof_exit = False
                        while True:
                            pressed = active_keys.read_key(0.0)
                            if getattr(active_keys, "eof", False):
                                eof_exit = True
                                break
                            if pressed == RESIZE_KEY:
                                _refresh_console_size(console, out)
                                render_current(line, current_workload)
                                continue
                            break
                        if eof_exit or (pressed is not None and _apply_key(pressed, ui)):
                            break
                    else:
                        remaining = interval
                        quit_requested = False
                        while remaining > 0:
                            slice_s = min(KEY_POLL_S, remaining)
                            t0 = time.monotonic()
                            pressed = active_keys.read_key(slice_s)
                            if getattr(active_keys, "eof", False):
                                quit_requested = True
                                break
                            elapsed_s = max(0.001, time.monotonic() - t0)
                            if pressed is not None:
                                if pressed == RESIZE_KEY:
                                    _refresh_console_size(console, out)
                                elif _apply_key(pressed, ui):
                                    quit_requested = True
                                    break
                                if window:
                                    shown = view(
                                        _baseline(
                                            window, window[-1], WINDOW_CHOICES[ui["window_index"]]
                                        ),
                                        window[-1],
                                    )
                                    render_current(line, current_workload)
                            remaining -= elapsed_s
                        if quit_requested:
                            break
            except KeyboardInterrupt:
                pass
    finally:
        if raw_ctx is not None:
            raw_ctx.__exit__(None, None, None)
    return shown
