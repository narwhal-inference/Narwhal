"""Interactive terminal studio (`WhatIfStudio`) for counterfactual fleet simulation."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, TextIO

from rich import box
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..logo import SMALL, art
from ..profiling.card import CardHandoff, ProfileCard, load_profile_card
from ..scheduling.control import SLO
from ..terminal.braille import BraillePlot, BrailleSeries, ReferenceLine
from ..terminal.console import DARK_THEME, NarwhalTheme, active_theme, no_color_active
from ..terminal.keys import RESIZE_KEY
from ..terminal.keys import KeyReader as KeyReader
from ..terminal.keys import KeyStream as KeyStream
from ..terminal.keys import PosixKeyReader as PosixKeyReader
from ..terminal.keys import RawTerminal as RawTerminal
from .cards import BundledCard, list_bundled_cards, load_bundled_card
from .report import (
    FleetTarget,
    render_markdown_summary,
    write_fleet_yaml,
    write_html_report,
)
from .runner import (
    CardComparisonResult,
    CounterfactualReport,
    RateCliffResult,
    compare_cards,
    run_counterfactual,
    sweep_rate_cliff,
)
from .traces import (
    TRACE_FORMATS,
    TraceArrival,
    WorkloadShape,
    generate_shape,
    parse_shape,
    read_trace,
)

StudioView = Literal["timeline", "cliff", "compare"]

WORKLOAD_PRESETS: tuple[str, ...] = (
    "phase-shift",
    "steady",
    "prefill-heavy",
    "decode-heavy",
    "agentic",
    "burst",
)

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/cliff", "Run arrival-rate cliff sweep and switch plot"),
    ("/card", "Open type-to-filter profile card picker"),
    ("/compare", "Compare bundled profile cards on equal total GPUs"),
    ("/trace", "Switch workload preset or trace path (/trace <shape-or-path>)"),
    ("/slo", "Update TTFT and TPOT targets in seconds (/slo <ttft_s> <tpot_s>)"),
    ("/cost", "Set hourly GPU cost in USD (/cost <usd_per_gpu_hour>)"),
    ("/fleet", "Export winning NarwhalFleet YAML (/fleet [path] [kubernetes|ssh])"),
    ("/copy", "Copy Markdown scorecard to terminal clipboard via OSC-52"),
    ("/html", "Export self-contained offline SVG HTML report (/html [path])"),
)

_IGNORED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".mypy_cache"})


@dataclass(frozen=True)
class WorkspaceDiscovery:
    """Local artifacts discovered when `narwhal what-if` starts in a workspace."""

    cards: tuple[Path, ...]
    journals: tuple[Path, ...]
    traces: tuple[Path, ...]
    fleets: tuple[Path, ...]


def _is_sensitive_name(name: str) -> bool:
    """Return True when `name` matches a secret, credential, key, or `.env` filename."""
    lower = name.lower()
    return (
        lower.startswith(".env")
        or "secret" in lower
        or "token" in lower
        or "password" in lower
        or "credential" in lower
        or lower.endswith((".key", ".pem"))
    )


def discover_workspace(root: Path | None = None, *, max_depth: int = 3) -> WorkspaceDiscovery:
    """Discover local profile cards, journals, traces, and fleet manifests under `root`."""
    base = (Path.cwd() if root is None else Path(root)).resolve()
    cards: list[Path] = []
    journals: list[Path] = []
    traces: list[Path] = []
    fleets: list[Path] = []

    def walk(directory: Path, depth: int) -> None:
        """Recursively collect non-sensitive artifacts down to `max_depth`."""
        if depth > max_depth or not directory.is_dir():
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if _is_sensitive_name(name):
                continue
            if entry.is_dir():
                if name not in _IGNORED_DIRS and not name.startswith("."):
                    walk(entry, depth + 1)
                continue
            if not entry.is_file():
                continue
            lower = name.lower()
            if lower.endswith(".card.json"):
                cards.append(entry)
            elif "journal" in lower and lower.endswith(".jsonl"):
                journals.append(entry)
                traces.append(entry)
            elif lower in ("narwhal-fleet.yaml", "narwhal-fleet.yml", "fleet.json"):
                fleets.append(entry)
            elif lower.endswith((".jsonl", ".csv")):
                traces.append(entry)

    walk(base, 0)
    return WorkspaceDiscovery(
        cards=tuple(cards[:16]),
        journals=tuple(journals[:16]),
        traces=tuple(traces[:24]),
        fleets=tuple(fleets[:16]),
    )


def detect_trace_format(path: Path) -> str:
    """Infer the `TRACE_FORMATS` entry for `path` from its suffix and first non-empty line."""
    suffix = path.suffix.lower()
    with path.open(encoding="utf-8") as handle:
        first_line = ""
        for raw in handle:
            stripped = raw.strip()
            if stripped:
                first_line = stripped
                break
    if not first_line:
        return "journal" if suffix != ".csv" else "burst-csv"
    if suffix == ".csv" or not first_line.startswith("{"):
        if "ContextTokens" in first_line or "TIMESTAMP" in first_line:
            return "azure-csv"
        return "burst-csv"
    try:
        obj = json.loads(first_line)
    except ValueError:
        return "journal"
    if isinstance(obj, dict):
        meta = obj.get("meta")
        if (
            obj.get("schema") == "narwhal.journal"
            or (isinstance(meta, dict) and meta.get("schema") == "narwhal.journal")
            or ("arrived" in obj and "rid" in obj)
        ):
            return "journal"
        if "usage" in obj or "prompt_tokens" in obj:
            return "usage-jsonl"
        if "input_length" in obj or "requests" in obj:
            return "block-trace"
    return "journal"


def fuzzy_match_commands(query: str) -> tuple[str, ...]:
    """Return slash commands that match `query` by prefix, substring, or subsequence."""
    needle = query.strip().lstrip("/").lower()
    if not needle:
        return tuple(cmd for cmd, _ in SLASH_COMMANDS)
    scored: list[tuple[int, str]] = []
    for cmd, _desc in SLASH_COMMANDS:
        bare = cmd.lstrip("/")
        if bare.startswith(needle):
            scored.append((0, cmd))
        elif needle in bare:
            scored.append((1, cmd))
        else:
            it = iter(bare)
            if all(ch in it for ch in needle):
                scored.append((2, cmd))
    scored.sort(key=lambda item: (item[0], item[1]))
    return tuple(cmd for _, cmd in scored)


def _default_bundled(catalog: Sequence[BundledCard]) -> BundledCard:
    """Return the default single-GPU 35B profile card or the first catalog entry."""
    return next(
        (c for c in catalog if c.card.environment.tp_size == 1 and "35b" in c.slug),
        catalog[0],
    )


class WhatIfStudio:
    """Interactive terminal studio for counterfactual fleet simulation."""

    def __init__(
        self,
        *,
        card: ProfileCard | None = None,
        card_slug: str | None = None,
        trace_path: Path | None = None,
        trace_format: str = "auto",
        shape_spec: str = "phase-shift",
        num_engines: int = 8,
        slo: SLO | None = None,
        rate_scale: float = 1.0,
        gpu_hour_usd: float | None = None,
        fleet_out_path: Path | None = None,
        html_out_path: Path | None = None,
        fleet_target: FleetTarget = "kubernetes",
        workspace: Path | None = None,
        start_in_picker: bool = False,
        console: Console | None = None,
        key_reader: KeyReader | None = None,
        stdin: TextIO | None = None,
        use_alt_screen: bool = True,
        catalog: Sequence[BundledCard] | None = None,
        presets: Sequence[str] | None = None,
        record_frames: bool = False,
    ) -> None:
        """Initialize the studio state, discovered workspace artifacts, and terminal console."""
        self._catalog: tuple[BundledCard, ...] | None = None if catalog is None else tuple(catalog)
        self._presets: tuple[str, ...] = (
            WORKLOAD_PRESETS if presets is None or len(presets) == 0 else tuple(presets)
        )
        self.discovery = discover_workspace(workspace)
        self._extra_cards: list[tuple[str, ProfileCard]] = []
        for cpath in self.discovery.cards:
            with contextlib.suppress(OSError, ValueError):
                self._extra_cards.append((cpath.stem, load_profile_card(cpath)))

        if card is not None:
            self.card = card
            self.card_slug = card_slug or "custom-card"
        elif card_slug:
            self.card = load_bundled_card(card_slug)
            self.card_slug = card_slug
        elif self._extra_cards:
            self.card_slug, self.card = self._extra_cards[0]
        else:
            chosen = _default_bundled(self.catalog)
            self.card = chosen.card
            self.card_slug = chosen.slug

        self._native_handoff = self.card.handoff
        self.trace_path = trace_path
        self.trace_format = trace_format
        self.shape_spec = shape_spec
        self._preset_index = self._presets.index(shape_spec) if shape_spec in self._presets else 0
        self.num_engines = max(2, min(64, int(num_engines)))
        self.slo = slo or SLO(ttft_s=2.0, tpot_s=0.045, router_overhead_s=0.05)
        self.rate_scale = max(0.1, float(rate_scale))
        self.gpu_hour_usd = gpu_hour_usd
        self.fleet_out_path = fleet_out_path or Path("narwhal-fleet.yaml")
        self.html_out_path = html_out_path or Path("narwhal-what-if.html")
        self.fleet_target: FleetTarget = fleet_target

        self.view: StudioView = "timeline"
        self.cursor_index: int | None = None
        self.picker_open = start_in_picker
        self.picker_query = ""
        self.picker_index = 0
        self.command_open = False
        self.command_buffer = ""
        self.status_message = "Ready. Press / for commands or q to quit."
        self.last_clipboard_markdown = ""

        no_color_env = no_color_active()
        self.console = (
            Console(no_color=no_color_env, color_system=None if no_color_env else "auto")
            if console is None
            else console
        )
        self._explicit_dimensions = console is not None and (
            console._width is not None or console._height is not None
        )
        self._stdin = stdin
        self._key_reader: KeyReader = PosixKeyReader(stdin) if key_reader is None else key_reader
        self._owns_termios = key_reader is None
        self._use_alt_screen = use_alt_screen
        self._record_frames = record_frames
        self.rendered_frames: list[str] = []

        self._report: CounterfactualReport | None = None
        self._cliff: RateCliffResult | None = None
        self._comparison: CardComparisonResult | None = None
        self._dirty = True

    @property
    def catalog(self) -> tuple[BundledCard, ...]:
        """Bundled profile cards loaded and verified on first access."""
        if self._catalog is None:
            self._catalog = list_bundled_cards()
        return self._catalog

    def _no_color(self) -> bool:
        """Return True when ANSI colors are disabled on `console` or the active environment."""
        return bool(self.console.no_color or no_color_active())

    def _palette(self) -> NarwhalTheme:
        """Return the active `NarwhalTheme` palette resolved for `self._no_color()`."""
        resolved = active_theme()
        if self._no_color():
            return resolved
        return DARK_THEME if resolved.no_color else resolved

    def _all_picker_cards(self) -> list[tuple[str, ProfileCard]]:
        """Return discovered and bundled profile cards matching `self.picker_query`."""
        items = list(self._extra_cards)
        items.extend((entry.slug, entry.card) for entry in self.catalog)
        if not self.picker_query.strip():
            return items
        q = self.picker_query.strip().lower()
        filtered = [
            (slug, c)
            for slug, c in items
            if q in slug.lower()
            or q in c.environment.model.lower()
            or q in c.environment.backend.lower()
        ]
        return filtered or items

    def _load_arrivals(self) -> tuple[tuple[TraceArrival, ...], str, WorkloadShape | None]:
        """Load timestamped arrivals from `trace_path` or synthesize them from `shape_spec`."""
        block_sz = max(1, self.card.environment.block_size)
        raw_pblock = self.card.samples.get("prefill_block_tokens")
        if isinstance(raw_pblock, int) and not isinstance(raw_pblock, bool):
            block_sz = max(block_sz, raw_pblock)
        if self.trace_path is not None:
            fmt = (
                detect_trace_format(self.trace_path)
                if self.trace_format in ("", "auto")
                else self.trace_format
            )
            if fmt not in TRACE_FORMATS:
                fmt = detect_trace_format(self.trace_path)
            arrivals = tuple(
                read_trace(
                    self.trace_path,
                    fmt,
                    block_size=block_sz,
                    rate_scale=self.rate_scale,
                )
            )
            return arrivals, f"{self.trace_path.name} ({fmt})", None
        shape = parse_shape(self.shape_spec)
        arrivals = tuple(generate_shape(shape, block_size=block_sz, rate_scale=self.rate_scale))
        phase_names = " -> ".join(p.name for p in shape.phases)
        return arrivals, f"{self.shape_spec} [{phase_names}]", shape

    def _recompute(self) -> CounterfactualReport:
        """Re-run counterfactual and active secondary simulations after a parameter change."""
        arrivals, label, _shape = self._load_arrivals()
        splits = tuple(dict.fromkeys((1, self.num_engines // 2, self.num_engines - 1)))
        valid_splits = tuple(p for p in splits if 1 <= p < self.num_engines)
        self._report = run_counterfactual(
            self.card,
            arrivals,
            slo=self.slo,
            num_engines=self.num_engines,
            fixed_splits=valid_splits,
            fixed_admissions=("predictive", "none"),
            gpu_hour_usd=self.gpu_hour_usd,
            card_slug=self.card_slug,
            trace_label=label,
        )
        if self.view == "cliff":
            cliff_sample = arrivals[: min(len(arrivals), 240)]
            self._cliff = sweep_rate_cliff(
                self.card,
                cliff_sample,
                slo=self.slo,
                num_engines=self.num_engines,
                rate_scales=(0.5, 0.75, 1.0, 1.25, 1.5),
                fixed_splits=valid_splits[:1],
                gpu_hour_usd=self.gpu_hour_usd,
                card_slug=self.card_slug,
            )
        elif self.view == "compare":
            total_gpus = max(2, self.num_engines * self.card.environment.tp_size)
            self._comparison = compare_cards(
                self.catalog,
                arrivals[: min(len(arrivals), 240)],
                slo=self.slo,
                total_gpus=total_gpus,
                fixed_splits=(),
                gpu_hour_usd=self.gpu_hour_usd,
                skip_incompatible=True,
            )
        self._dirty = False
        self._clamp_cursor()
        return self._report

    def _bucket_count(self) -> int:
        """Return the number of scrubbable buckets in the active chart view."""
        report = self._ensure_report()
        if self.view == "cliff" and self._cliff is not None:
            return len(self._cliff.points)
        if self.view == "compare":
            return 0
        return len(report.adaptive.split_timeline)

    def _clamp_cursor(self) -> None:
        """Clamp `self.cursor_index` to the active view's available buckets."""
        if self.cursor_index is None:
            return
        if self._report is None:
            return
        if self.view == "cliff" and self._cliff is not None:
            count = len(self._cliff.points)
        elif self.view == "compare":
            count = 0
        else:
            count = len(self._report.adaptive.split_timeline)
        self.cursor_index = None if count <= 0 else max(0, min(self.cursor_index, count - 1))

    def _scrub_cursor(self, key: str) -> None:
        """Move the time or rate cursor for `LEFT`, `RIGHT`, `HOME`, or `END`."""
        count = self._bucket_count()
        if count <= 0:
            self.cursor_index = None
            return
        if key == "HOME":
            self.cursor_index = 0
        elif key == "END":
            self.cursor_index = count - 1
        elif key == "RIGHT":
            if self.cursor_index is None:
                self.cursor_index = min(count - 1, 1)
            else:
                self.cursor_index = min(count - 1, self.cursor_index + 1)
        elif key == "LEFT":
            if self.cursor_index is None:
                self.cursor_index = max(0, count - 2)
            else:
                self.cursor_index = max(0, self.cursor_index - 1)
        report = self._ensure_report()
        if self.view == "cliff" and self._cliff is not None and self.cursor_index is not None:
            pt = self._cliff.points[self.cursor_index]
            top = pt.strategies[0].attainment * 100.0 if pt.strategies else 0.0
            self.status_message = (
                f"Cursor {pt.offered_rps:.1f} req/s ({pt.rate_scale:.2f}x) · SLO {top:.1f}%"
            )
        elif self.cursor_index is not None:
            sample = report.adaptive.split_timeline[self.cursor_index]
            self.status_message = (
                f"t={sample.at_s:.1f}s · {sample.prefill_engines}P:{sample.decode_engines}D · "
                f"load P={sample.prefill_load:.2f}x D={sample.decode_load:.2f}x"
            )

    def _emit_osc52(self, markdown_text: str) -> None:
        """Write an OSC-52 clipboard sequence containing `markdown_text` to `console.file`."""
        self.last_clipboard_markdown = markdown_text
        encoded = base64.b64encode(markdown_text.encode("utf-8")).decode("ascii")
        seq = f"\x1b]52;c;{encoded}\x07"
        out_file = self.console.file
        out_file.write(seq)
        out_file.flush()

    def _toggle_transport(self) -> None:
        """Toggle the card's KV handoff transport between `ucx_rdma` and `ucx_tcp`."""
        current = "ucx_rdma" if self.card.handoff is None else self.card.handoff.transport
        if current == "ucx_rdma":
            next_handoff = CardHandoff(
                transport="ucx_tcp",
                fixed_s=0.006,
                per_token_s=1.8e-5,
            )
        elif self._native_handoff is not None and self._native_handoff.transport == "ucx_rdma":
            next_handoff = self._native_handoff
        else:
            next_handoff = CardHandoff(
                transport="ucx_rdma",
                fixed_s=0.0015,
                per_token_s=1.2e-6,
            )
        self.card = replace(self.card, handoff=next_handoff)
        self.status_message = f"KV transport -> {next_handoff.transport}"
        self._dirty = True

    def _ensure_report(self) -> CounterfactualReport:
        """Return the cached `CounterfactualReport`, recomputing when dirty."""
        if self._dirty or self._report is None:
            return self._recompute()
        return self._report

    def _export_fleet(self, path: Path | None = None, target: FleetTarget | None = None) -> None:
        """Export the winning fleet configuration as a `NarwhalFleet` YAML file."""
        report = self._ensure_report()
        out = path or self.fleet_out_path
        chosen_target = target or self.fleet_target
        write_fleet_yaml(
            report,
            out,
            card=self.card,
            slo=self.slo,
            target=chosen_target,
            overwrite=True,
        )
        self.status_message = f"Wrote {chosen_target} NarwhalFleet -> {out}"

    def _export_html(self, path: Path | None = None) -> None:
        """Export an offline self-contained HTML report with inline SVG charts."""
        report = self._ensure_report()
        out = path or self.html_out_path
        write_html_report(
            report,
            out,
            rate_cliff=self._cliff,
            card=self.card,
            target=self.fleet_target,
            overwrite=True,
        )
        self.status_message = f"Wrote offline HTML report -> {out}"

    def _execute_slash_command(self, raw: str) -> None:
        """Parse and execute one interactive `/` command line."""
        text = raw.strip()
        if not text:
            return
        if not text.startswith("/"):
            text = "/" + text
        parts = text.split()
        head = parts[0].lower()
        matches = fuzzy_match_commands(head)
        cmd = head if head in dict(SLASH_COMMANDS) else (matches[0] if matches else head)

        try:
            if cmd == "/cliff":
                self.view = "cliff"
                self.cursor_index = None
                self._dirty = True
                self.status_message = "Switched to rate-cliff view"
            elif cmd == "/card":
                if len(parts) >= 2:
                    candidate = Path(parts[1])
                    if candidate.is_file():
                        self.card = load_profile_card(candidate)
                        self.card_slug = candidate.stem
                    else:
                        self.card = load_bundled_card(parts[1])
                        self.card_slug = parts[1]
                    self._native_handoff = self.card.handoff
                    self._dirty = True
                    self.status_message = f"Loaded card {self.card_slug}"
                else:
                    self.picker_open = True
                    self.picker_query = ""
                    self.picker_index = 0
                    self.status_message = "Type to filter profile cards, Enter to select"
            elif cmd == "/compare":
                self.view = "compare"
                self.cursor_index = None
                self._dirty = True
                self.status_message = "Comparing cards on equal total GPUs"
            elif cmd == "/trace":
                if len(parts) < 2:
                    self._preset_index = (self._preset_index + 1) % len(self._presets)
                    self.trace_path = None
                    self.shape_spec = self._presets[self._preset_index]
                    self.cursor_index = None
                    self._dirty = True
                    self.status_message = f"Preset -> {self.shape_spec}"
                else:
                    arg = parts[1]
                    p = Path(arg)
                    if p.is_file():
                        self.trace_path = p
                        self.trace_format = parts[2] if len(parts) >= 3 else "auto"
                        self.cursor_index = None
                        self._dirty = True
                        self.status_message = f"Loaded trace {p.name}"
                    else:
                        parse_shape(arg)
                        self.trace_path = None
                        self.shape_spec = arg
                        self.cursor_index = None
                        self._dirty = True
                        self.status_message = f"Shape -> {arg}"
            elif cmd == "/slo":
                if len(parts) < 3:
                    raise ValueError("usage: /slo <ttft_s> <tpot_s>")
                ttft_v = float(parts[1])
                tpot_v = float(parts[2])
                if ttft_v <= 0.0 or tpot_v <= 0.0:
                    raise ValueError("TTFT and TPOT targets must be positive")
                self.slo = SLO(
                    ttft_s=ttft_v,
                    tpot_s=tpot_v,
                    router_overhead_s=self.slo.router_overhead_s,
                )
                self._dirty = True
                self.status_message = f"SLO -> TTFT {ttft_v:.2f}s, TPOT {tpot_v:.3f}s"
            elif cmd == "/cost":
                if len(parts) < 2:
                    raise ValueError("usage: /cost <usd_per_gpu_hour>")
                usd = float(parts[1])
                if usd <= 0.0:
                    raise ValueError("GPU hourly USD must be positive")
                self.gpu_hour_usd = usd
                self._dirty = True
                self.status_message = f"GPU cost -> ${usd:.2f}/GPU-hr"
            elif cmd == "/fleet":
                out_p = Path(parts[1]) if len(parts) >= 2 else self.fleet_out_path
                tgt: FleetTarget = (
                    "ssh" if (len(parts) >= 3 and parts[2] == "ssh") else self.fleet_target
                )
                self._export_fleet(out_p, tgt)
            elif cmd == "/copy":
                self._emit_osc52(render_markdown_summary(self._ensure_report()))
                self.status_message = "Copied Markdown scorecard via OSC-52"
            elif cmd == "/html":
                out_h = Path(parts[1]) if len(parts) >= 2 else self.html_out_path
                self._export_html(out_h)
            else:
                self.status_message = f"Unknown command {head}"
        except (OSError, ValueError) as exc:
            self.status_message = f"Error: {exc}"

    def _refresh_size(self) -> None:
        """Refresh console dimensions on `SIGWINCH` when dimensions were not pinned explicitly."""
        if self._explicit_dimensions:
            return
        out = self.console.file
        width: int | None = None
        height: int | None = None
        if hasattr(out, "fileno"):
            with contextlib.suppress(OSError, ValueError, io.UnsupportedOperation):
                sz = os.get_terminal_size(out.fileno())
                width, height = sz.columns, sz.lines
        if width is None:
            cols_env = os.environ.get("COLUMNS", "").strip()
            if cols_env.isdigit():
                width = int(cols_env)
        if height is None:
            lines_env = os.environ.get("LINES", "").strip()
            if lines_env.isdigit():
                height = int(lines_env)
        self.console._width = width
        self.console._height = height

    def _handle_key(self, key: str) -> bool:
        """Process one keystroke token and return False when the user quits."""
        if key == RESIZE_KEY:
            self._refresh_size()
            return True
        if self.picker_open:
            cards = self._all_picker_cards()
            if key == "ESC":
                self.picker_open = False
                return True
            if key == "q" and not self.picker_query:
                return False
            if key == "UP":
                self.picker_index = max(0, self.picker_index - 1)
                return True
            if key == "DOWN":
                self.picker_index = min(max(0, len(cards) - 1), self.picker_index + 1)
                return True
            if key == "TAB":
                self._preset_index = (self._preset_index + 1) % len(self._presets)
                self.trace_path = None
                self.shape_spec = self._presets[self._preset_index]
                self._dirty = True
                return True
            if key == "BACKSPACE":
                self.picker_query = self.picker_query[:-1]
                self.picker_index = 0
                return True
            if key == "ENTER":
                if cards:
                    idx = min(self.picker_index, len(cards) - 1)
                    self.card_slug, self.card = cards[idx]
                    self._native_handoff = self.card.handoff
                    self._dirty = True
                    self.status_message = f"Selected {self.card_slug}"
                self.picker_open = False
                return True
            if len(key) == 1 and key.isprintable():
                self.picker_query += key
                self.picker_index = 0
            return True

        if self.command_open:
            if key == "ESC":
                self.command_open = False
                self.command_buffer = ""
                return True
            if key == "BACKSPACE":
                if self.command_buffer:
                    self.command_buffer = self.command_buffer[:-1]
                else:
                    self.command_open = False
                return True
            if key == "TAB":
                head = self.command_buffer.split()[0] if self.command_buffer.strip() else ""
                matches = fuzzy_match_commands(head)
                if matches:
                    self.command_buffer = matches[0].lstrip("/") + " "
                return True
            if key == "ENTER":
                cmd_text = self.command_buffer
                self.command_open = False
                self.command_buffer = ""
                self._execute_slash_command(cmd_text)
                return True
            if len(key) == 1 and key.isprintable():
                self.command_buffer += key
            return True

        if key == "q":
            return False
        if key == "/":
            self.command_open = True
            self.command_buffer = ""
        elif key == "ESC":
            if self.cursor_index is not None:
                self.cursor_index = None
                self.status_message = "Cleared time cursor"
        elif key in ("LEFT", "RIGHT", "HOME", "END"):
            self._scrub_cursor(key)
        elif key == "UP":
            self.num_engines = min(64, self.num_engines + 1)
            self.status_message = f"Engines -> {self.num_engines}"
            self._dirty = True
        elif key == "DOWN":
            self.num_engines = max(2, self.num_engines - 1)
            self.status_message = f"Engines -> {self.num_engines}"
            self._dirty = True
        elif key in ("+", "="):
            self.rate_scale = round(min(10.0, self.rate_scale * 1.25), 3)
            self.status_message = f"Traffic scale -> {self.rate_scale:.2f}x"
            self._dirty = True
        elif key in ("-", "_"):
            self.rate_scale = round(max(0.2, self.rate_scale / 1.25), 3)
            self.status_message = f"Traffic scale -> {self.rate_scale:.2f}x"
            self._dirty = True
        elif key == "t":
            self._toggle_transport()
        elif key == "v":
            self.view = "cliff" if self.view != "cliff" else "timeline"
            self.cursor_index = None
            self.status_message = f"View -> {self.view}"
            self._dirty = True
        elif key == "c":
            self.view = "compare" if self.view != "compare" else "timeline"
            self.cursor_index = None
            self.status_message = f"View -> {self.view}"
            self._dirty = True
        elif key == "f":
            self._export_fleet()
        elif key == "m":
            self._emit_osc52(render_markdown_summary(self._ensure_report()))
            self.status_message = "Copied Markdown scorecard via OSC-52"
        return True

    def _render_role_ribbon(self, report: CounterfactualReport, inner_w: int) -> Text:
        """Render the horizontal dominant-role history ribbon with switch markers and cursor."""
        no_color = self._no_color()
        palette = self._palette()
        ribbon_w = max(12, inner_w - 10)
        timeline = report.adaptive.split_timeline
        flips_ts = [float(f["at_s"]) for f in report.adaptive.flips]
        out = Text(no_wrap=True, overflow="crop")
        out.append("roles ", style="" if no_color else palette.muted)
        if not timeline:
            out.append("─" * ribbon_w, style="" if no_color else palette.muted)
            return out

        cursor_col: int | None = None
        if (
            self.view == "timeline"
            and self.cursor_index is not None
            and 0 <= self.cursor_index < len(timeline)
        ):
            t_hi = max(1.0, float(timeline[-1].at_s))
            t_lo = float(timeline[0].at_s) if len(timeline) > 1 else 0.0
            span = max(1e-6, t_hi - t_lo)
            cursor_col = min(
                ribbon_w - 1,
                max(
                    0,
                    round(
                        ((float(timeline[self.cursor_index].at_s) - t_lo) / span) * (ribbon_w - 1)
                    ),
                ),
            )

        t_max = max(1.0, float(timeline[-1].at_s))
        for col in range(ribbon_w):
            if cursor_col is not None and col == cursor_col:
                out.append("▼", style="" if no_color else palette.strong)
                continue
            t0 = (col / ribbon_w) * t_max
            t1 = ((col + 1) / ribbon_w) * t_max
            if any(t0 <= ft < t1 for ft in flips_ts):
                out.append("|" if no_color else "┃", style="" if no_color else "bold white")
                continue
            idx = min(len(timeline) - 1, int((col / ribbon_w) * len(timeline)))
            sample = timeline[idx]
            prefill_dominant = sample.prefill_engines >= sample.decode_engines
            if no_color:
                out.append("P" if prefill_dominant else "D")
            else:
                out.append("█", style=palette.prefill if prefill_dominant else palette.decode)
        return out

    def _render_cursor_readout(self, report: CounterfactualReport) -> Text | None:
        """Render instantaneous metrics at the active `cursor_index` bucket, or return None."""
        if self.cursor_index is None:
            return None
        no_color = self._no_color()
        palette = self._palette()
        if self.view == "cliff" and self._cliff is not None:
            pts = self._cliff.points
            if not (0 <= self.cursor_index < len(pts)):
                return None
            pt = pts[self.cursor_index]
            strat = pt.strategies[0] if pt.strategies else None
            att = 0.0 if strat is None else strat.attainment * 100.0
            tok_s = 0.0 if strat is None else strat.goodput_tokens_per_s
            ok = att >= self._cliff.target_attainment * 100.0
            badge = "[PASS]" if ok else "[MISS]"
            st = "" if no_color else (palette.ok if ok else palette.bad)
            line = Text(no_wrap=True, overflow="crop")
            line.append(
                f"Cursor [{self.cursor_index + 1}/{len(pts)}] {pt.offered_rps:.2f} req/s "
                f"({pt.rate_scale:.2f}x) · SLO {att:.1f}% · {tok_s:,.0f} tok/s ",
                style="" if no_color else palette.strong,
            )
            line.append(badge, style=st)
            return line

        tl = report.adaptive.split_timeline
        if self.view != "timeline" or not (0 <= self.cursor_index < len(tl)):
            return None
        s = tl[self.cursor_index]
        peak_load = max(float(s.prefill_load), float(s.decode_load))
        if peak_load > 1.0:
            verdict, v_style = "[BREACH]", palette.bad
        elif peak_load >= 0.85:
            verdict, v_style = "[WARN]", palette.warn
        else:
            verdict, v_style = "[OK]", palette.ok
        line = Text(no_wrap=True, overflow="crop")
        line.append(
            f"Cursor t={s.at_s:.1f}s [{self.cursor_index + 1}/{len(tl)}] · "
            f"{s.prefill_engines}P:{s.decode_engines}D "
            f"(act {s.active_prefill}P/{s.active_decode}D) · "
            f"load P={s.prefill_load:.2f}x D={s.decode_load:.2f}x SLO ",
            style="" if no_color else palette.strong,
        )
        line.append(verdict, style="" if no_color else v_style)
        return line

    def _render_picker(self, inner_w: int, max_rows: int) -> RenderableType:
        """Render the type-to-filter profile card and workload preset picker."""
        no_color = self._no_color()
        palette = self._palette()
        cards = self._all_picker_cards()
        header = Text(
            f"⠑⢦⡄ Narwhal What-If — Card & Workload Picker  [preset: {self.shape_spec}]",
            style="" if no_color else palette.brand,
            no_wrap=True,
            overflow="crop",
        )
        filter_line = Text(
            f"Filter: {self.picker_query or '(type to filter)'}   "
            f"[Tab] cycle preset   [Enter] launch",
            style="" if no_color else palette.warn,
            no_wrap=True,
            overflow="crop",
        )
        ws_summary = (
            f"Workspace: {len(self.discovery.journals)} journal(s), "
            f"{len(self.discovery.cards)} local card(s), "
            f"{len(self.discovery.fleets)} fleet file(s)"
        )
        ws_line = Text(
            ws_summary[:inner_w],
            style="" if no_color else palette.muted,
            no_wrap=True,
            overflow="crop",
        )

        tbl = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
        tbl.add_column("Slug", no_wrap=True, ratio=2)
        tbl.add_column("GPU / TP", no_wrap=True, ratio=1)
        tbl.add_column("Model", no_wrap=True, ratio=2)
        shown_limit = max(4, max_rows - 9)
        start = max(0, self.picker_index - shown_limit + 1)
        for offset, (slug, c) in enumerate(cards[start : start + shown_limit]):
            idx = start + offset
            marker = "> " if idx == self.picker_index else "  "
            row_style = (
                "" if no_color else (f"bold {palette.ok}" if idx == self.picker_index else "")
            )
            env = c.environment
            tbl.add_row(
                f"{marker}{slug}",
                f"{env.gpu_model} TP{env.tp_size}",
                env.model,
                style=row_style,
            )
        return Group(header, filter_line, ws_line, tbl)

    def _render_flight_deck(
        self,
        report: CounterfactualReport,
        inner_w: int,
        total_h: int,
    ) -> RenderableType:
        """Render the main simulation flight deck with Braille chart, cursor, and scorecard."""
        no_color = self._no_color()
        palette = self._palette()
        wide = inner_w >= 96 and total_h >= 30
        env = self.card.environment
        transport = "none" if self.card.handoff is None else self.card.handoff.transport

        title_line = Text(
            f"⠑⢦⡄ NARWHAL WHAT-IF  {env.model} · {self.num_engines}x {env.gpu_model} "
            f"TP{env.tp_size} · {transport} · {self.rate_scale:.2f}x",
            style="" if no_color else palette.brand,
            no_wrap=True,
            overflow="crop",
        )
        gain_txt = (
            ""
            if report.adaptive_gain_pp is None
            else f" ({report.adaptive_gain_pp:+.1f} pp vs fixed)"
        )
        verdict = Text(
            f"Winner: {report.winner.label} · {report.winner.attainment * 100.0:.1f}% SLO"
            f"{gain_txt} · {report.adaptive.role_switches} flips · "
            f"bottleneck: {report.winner.dominant_bottleneck}",
            style="" if no_color else f"bold {palette.ok}",
            no_wrap=True,
            overflow="crop",
        )
        phase_bar = Text(
            f"Workload: {report.trace_label or self.shape_spec} · "
            f"{report.offered_requests} reqs · "
            f"SLO TTFT<={self.slo.ttft_s:.2f}s TPOT<={self.slo.tpot_s * 1000.0:.0f}ms",
            style="" if no_color else palette.muted,
            no_wrap=True,
            overflow="crop",
        )

        if wide:
            top_grid = Table.grid(padding=(0, 2))
            top_grid.add_column(no_wrap=True)
            top_grid.add_column(ratio=1)
            top_grid.add_row(art(SMALL), Group(title_line, verdict, phase_bar))
            header_block: RenderableType = top_grid
        else:
            header_block = Group(title_line, verdict, phase_bar)

        ribbon = self._render_role_ribbon(report, inner_w)
        cursor_readout = self._render_cursor_readout(report)
        plot_rows = 8 if total_h >= 30 else 4
        cursor_style = "bold #0f172a" if palette.kind == "light" else "bold bright_white"

        if self.view == "cliff" and self._cliff is not None:
            series_map: dict[str, list[tuple[float, float]]] = {}
            for pt in self._cliff.points:
                for strat in pt.strategies[:3]:
                    series_map.setdefault(strat.label, []).append(
                        (pt.offered_rps, strat.attainment * 100.0)
                    )
            styles = (palette.prefill, palette.decode, palette.ok)
            cliff_cursor_x: float | None = None
            if self.cursor_index is not None and 0 <= self.cursor_index < len(self._cliff.points):
                cliff_cursor_x = float(self._cliff.points[self.cursor_index].offered_rps)
            center_block: RenderableType = BraillePlot(
                [
                    BrailleSeries(lbl, pts, style=styles[idx % len(styles)])
                    for idx, (lbl, pts) in enumerate(series_map.items())
                ],
                references=(ReferenceLine(95.0, label="SLO 95%", style=palette.warn),),
                height=plot_rows,
                x_label="offered req/s",
                y_min=0.0,
                y_max=100.0,
                cursor_x=cliff_cursor_x,
                cursor_style=cursor_style,
            )
        elif self.view == "compare" and self._comparison is not None:
            cmp_tbl = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
            cmp_tbl.add_column("Card", no_wrap=True, ratio=3)
            cmp_tbl.add_column("Pool", justify="right", no_wrap=True)
            cmp_tbl.add_column("SLO%", justify="right", no_wrap=True)
            cmp_tbl.add_column("Tok/GPU/s", justify="right", no_wrap=True)
            for entry in self._comparison.entries[: max(3, plot_rows + 1)]:
                cmp_tbl.add_row(
                    entry.slug[:30],
                    f"{entry.num_engines}xTP{entry.tp_size}",
                    f"{entry.winner.attainment * 100.0:.1f}%",
                    f"{entry.winner.goodput_tokens_per_gpu_s:.0f}",
                )
            center_block = cmp_tbl
        else:
            tl = report.adaptive.split_timeline
            p_pts = [(float(s.at_s), float(s.prefill_load)) for s in tl] or [(0.0, 0.0), (1.0, 0.0)]
            d_pts = [(float(s.at_s), float(s.decode_load)) for s in tl] or [(0.0, 0.0), (1.0, 0.0)]
            tl_cursor_x: float | None = None
            if self.cursor_index is not None and 0 <= self.cursor_index < len(tl):
                tl_cursor_x = float(tl[self.cursor_index].at_s)
            center_block = BraillePlot(
                (
                    BrailleSeries("Prefill load", p_pts, style=palette.prefill),
                    BrailleSeries("Decode load", d_pts, style=palette.decode),
                ),
                references=(ReferenceLine(1.0, label="SLO 1.0", style=palette.warn),),
                height=plot_rows,
                x_label="time (s)",
                y_min=0.0,
                cursor_x=tl_cursor_x,
                cursor_style=cursor_style,
            )

        score = Table(
            box=box.SIMPLE_HEAD,
            show_edge=total_h >= 26 or cursor_readout is None,
            pad_edge=False,
            expand=True,
        )
        score.add_column("Strategy", no_wrap=True, ratio=2)
        score.add_column("SLO%", justify="right", no_wrap=True)
        score.add_column("Tok/s", justify="right", no_wrap=True)
        score.add_column("TTFT95", justify="right", no_wrap=True)
        if wide and self.gpu_hour_usd is not None:
            score.add_column("$/1M", justify="right", no_wrap=True)

        key_rows = [report.adaptive]
        if report.best_fixed_predictive is not None:
            key_rows.append(report.best_fixed_predictive)
        if report.best_fixed_unbounded is not None:
            key_rows.append(report.best_fixed_unbounded)
        if report.aggregated is not None:
            key_rows.append(report.aggregated)

        for row in key_rows[:4]:
            ttft_s = "-" if row.ttft_p95_s is None else f"{row.ttft_p95_s:.2f}s"
            cells = [
                row.label[:26],
                f"{row.attainment * 100.0:.1f}%",
                f"{row.goodput_tokens_per_s:.0f}",
                ttft_s,
            ]
            if wide and self.gpu_hour_usd is not None:
                cval = row.usd_per_1m_goodput_tokens
                cells.append("-" if cval is None else f"${cval:.2f}")
            row_st = (
                ""
                if no_color
                else (f"bold {palette.ok}" if row.strategy_id == report.winner.strategy_id else "")
            )
            score.add_row(*cells, style=row_st)

        if self.command_open:
            head = self.command_buffer.split()[0] if self.command_buffer.strip() else ""
            hints = " ".join(fuzzy_match_commands(head)[:4])
            prompt = Text(
                f"/{self.command_buffer}█   ({hints})",
                style="" if no_color else f"bold {palette.warn}",
                no_wrap=True,
                overflow="crop",
            )
        else:
            keys_line = (
                "[↑/↓]eng [←/→]scrub [+/-]rate [t]xport "
                "[v]cliff [c]cmp [f]yaml [m]copy [/]cmd [q]quit"
            )
            prompt = Text(
                f"{keys_line} · {self.status_message}",
                style="" if no_color else palette.muted,
                no_wrap=True,
                overflow="crop",
            )

        blocks: list[RenderableType] = [header_block, ribbon, center_block]
        if cursor_readout is not None:
            blocks.append(cursor_readout)
        blocks.extend([score, prompt])
        return Group(*blocks)

    def render_frame(self) -> Panel:
        """Render the current studio view into a Rich `Panel` sized to the console."""
        width = max(40, self.console.width)
        height = max(18, self.console.height)
        inner_w = max(36, width - 4)
        no_color = self._no_color()
        palette = self._palette()

        body = (
            self._render_picker(inner_w, height)
            if self.picker_open
            else self._render_flight_deck(self._ensure_report(), inner_w, height)
        )
        return Panel(
            body,
            title="narwhal what-if",
            border_style="" if no_color else palette.border,
            width=width,
            padding=(0, 1),
        )

    def _record_snapshot(self, frame: RenderableType) -> None:
        """Capture a rendered snapshot of `frame` into `self.rendered_frames` for tests."""
        no_color = self._no_color()
        buf = io.StringIO()
        snap = Console(
            file=buf,
            width=self.console.width,
            height=self.console.height,
            no_color=no_color,
            force_terminal=not no_color,
            color_system=None if no_color else "standard",
        )
        snap.print(frame)
        self.rendered_frames.append(buf.getvalue())
        if len(self.rendered_frames) > 64:
            del self.rendered_frames[0]

    def run(self) -> CounterfactualReport:
        """Run the studio loop, restore terminal settings on exit, and return the report."""
        term_ctx: contextlib.AbstractContextManager[Any] = (
            RawTerminal(self._stdin) if self._owns_termios else contextlib.nullcontext()
        )
        with (
            term_ctx,
            Live(
                console=self.console,
                screen=self._use_alt_screen,
                auto_refresh=False,
            ) as live,
        ):
            try:
                while True:
                    frame = self.render_frame()
                    if self._record_frames:
                        self._record_snapshot(frame)
                    live.update(frame, refresh=True)
                    key = self._key_reader.read_key(0.25)
                    if getattr(self._key_reader, "eof", False):
                        break
                    if key is None:
                        continue
                    if not self._handle_key(key):
                        break
            except KeyboardInterrupt:
                pass
        return self._ensure_report()
