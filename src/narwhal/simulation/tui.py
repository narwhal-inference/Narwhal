"""Interactive terminal counterfactual fleet studio (`WhatIfStudio`) using Rich and termios."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import select
import sys
import termios
import tty
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol, TextIO

from rich import box
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..logo import SMALL, art
from ..profiling.card import CardHandoff, ProfileCard, load_profile_card
from ..scheduling.control import SLO
from .braille import BraillePlot, BrailleSeries, ReferenceLine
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


class KeyReader(Protocol):
    """Source of normalized single-keystroke events for `WhatIfStudio`."""

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Next normalized key token, or `None` when timed out or exhausted."""


class KeyStream:
    """Deterministic in-memory `KeyReader` for headless tests."""

    def __init__(self, keys: Sequence[str]) -> None:
        self._keys = list(keys)
        self._index = 0

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Return the next scripted key token, or `'q'` once the stream ends."""
        _ = timeout_s
        if self._index >= len(self._keys):
            return "q"
        token = self._keys[self._index]
        self._index += 1
        return token


class RawTerminal(contextlib.AbstractContextManager["RawTerminal"]):
    """Context manager putting a TTY file descriptor into cbreak mode with guaranteed restore."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = sys.stdin if stream is None else stream
        self._fd: int | None = None
        self._saved: list[Any] | None = None

    def __enter__(self) -> RawTerminal:
        if hasattr(self._stream, "isatty") and self._stream.isatty():
            fd = self._stream.fileno()
            saved = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
            except BaseException:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                raise
            self._saved = saved
            self._fd = fd
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        _ = (exc_type, exc, tb)
        if self._fd is not None and self._saved is not None:
            fd, saved = self._fd, self._saved
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            finally:
                self._fd = None
                self._saved = None


class PosixKeyReader:
    """Non-blocking POSIX `KeyReader` decoding arrow and editing escape sequences."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = sys.stdin if stream is None else stream

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read and normalize one keystroke from the cbreak terminal descriptor."""
        fd = self._stream.fileno()
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout_s))
        if not ready:
            return None
        ch = os.read(fd, 1).decode("utf-8", errors="ignore")
        if not ch:
            return "q"
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\t":
            return "TAB"
        if ch == "\x1b":
            more, _, _ = select.select([fd], [], [], 0.02)
            if not more:
                return "ESC"
            seq = os.read(fd, 2).decode("utf-8", errors="ignore")
            mapping = {
                "[A": "UP",
                "[B": "DOWN",
                "[C": "RIGHT",
                "[D": "LEFT",
            }
            return mapping.get(seq, "ESC")
        return ch


@dataclass(frozen=True)
class WorkspaceDiscovery:
    """Local artifacts discovered when `narwhal what-if` starts in a workspace."""

    cards: tuple[Path, ...]
    journals: tuple[Path, ...]
    traces: tuple[Path, ...]
    fleets: tuple[Path, ...]


def _is_sensitive_name(name: str) -> bool:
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
    """Scan a workspace directory for local profile cards, journals, traces, and fleet files."""
    base = (Path.cwd() if root is None else Path(root)).resolve()
    cards: list[Path] = []
    journals: list[Path] = []
    traces: list[Path] = []
    fleets: list[Path] = []

    def walk(directory: Path, depth: int) -> None:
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
    """Infer one of `TRACE_FORMATS` from a file's extension and first non-empty record."""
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
    """Ordered slash commands matching a typed query prefix or subsequence."""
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
    return next(
        (c for c in catalog if c.card.environment.tp_size == 1 and "35b" in c.slug),
        catalog[0],
    )


class WhatIfStudio:
    """Interactive Rich + termios flight deck for counterfactual fleet simulation."""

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
        self.picker_open = start_in_picker
        self.picker_query = ""
        self.picker_index = 0
        self.command_open = False
        self.command_buffer = ""
        self.status_message = "Ready. Press / for commands or q to quit."
        self.last_clipboard_markdown = ""

        no_color_env = bool(os.environ.get("NO_COLOR"))
        self.console = (
            Console(no_color=no_color_env, color_system=None if no_color_env else "auto")
            if console is None
            else console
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
        """Lazily verified catalog of bundled profile cards."""
        if self._catalog is None:
            self._catalog = list_bundled_cards()
        return self._catalog

    def _no_color(self) -> bool:
        return bool(self.console.no_color or os.environ.get("NO_COLOR"))

    def _all_picker_cards(self) -> list[tuple[str, ProfileCard]]:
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
        return self._report

    def _emit_osc52(self, markdown_text: str) -> None:
        self.last_clipboard_markdown = markdown_text
        encoded = base64.b64encode(markdown_text.encode("utf-8")).decode("ascii")
        seq = f"\x1b]52;c;{encoded}\x07"
        out_file = self.console.file
        out_file.write(seq)
        out_file.flush()

    def _toggle_transport(self) -> None:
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
        if self._dirty or self._report is None:
            return self._recompute()
        return self._report

    def _export_fleet(self, path: Path | None = None, target: FleetTarget | None = None) -> None:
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
                self._dirty = True
                self.status_message = "Comparing cards on equal total GPUs"
            elif cmd == "/trace":
                if len(parts) < 2:
                    self._preset_index = (self._preset_index + 1) % len(self._presets)
                    self.trace_path = None
                    self.shape_spec = self._presets[self._preset_index]
                    self._dirty = True
                    self.status_message = f"Preset -> {self.shape_spec}"
                else:
                    arg = parts[1]
                    p = Path(arg)
                    if p.is_file():
                        self.trace_path = p
                        self.trace_format = parts[2] if len(parts) >= 3 else "auto"
                        self._dirty = True
                        self.status_message = f"Loaded trace {p.name}"
                    else:
                        parse_shape(arg)
                        self.trace_path = None
                        self.shape_spec = arg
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

    def _handle_key(self, key: str) -> bool:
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
            self.status_message = f"View -> {self.view}"
            self._dirty = True
        elif key == "c":
            self.view = "compare" if self.view != "compare" else "timeline"
            self.status_message = f"View -> {self.view}"
            self._dirty = True
        elif key == "f":
            self._export_fleet()
        elif key == "m":
            self._emit_osc52(render_markdown_summary(self._ensure_report()))
            self.status_message = "Copied Markdown scorecard via OSC-52"
        return True

    def _render_role_ribbon(self, report: CounterfactualReport, inner_w: int) -> Text:
        no_color = self._no_color()
        ribbon_w = max(12, inner_w - 10)
        timeline = report.adaptive.split_timeline
        flips_ts = [float(f["at_s"]) for f in report.adaptive.flips]
        out = Text(no_wrap=True, overflow="crop")
        out.append("roles ", style="" if no_color else "dim")
        if not timeline:
            out.append("─" * ribbon_w, style="" if no_color else "dim")
            return out

        t_max = max(1.0, float(timeline[-1].at_s))
        for col in range(ribbon_w):
            t0 = (col / ribbon_w) * t_max
            t1 = ((col + 1) / ribbon_w) * t_max
            if any(t0 <= ft < t1 for ft in flips_ts):
                out.append("┃", style="" if no_color else "bold white")
                continue
            idx = min(len(timeline) - 1, int((col / ribbon_w) * len(timeline)))
            sample = timeline[idx]
            prefill_dominant = sample.prefill_engines >= sample.decode_engines
            if no_color:
                out.append("P" if prefill_dominant else "D")
            else:
                out.append("█", style="cyan" if prefill_dominant else "magenta")
        return out

    def _render_picker(self, inner_w: int, max_rows: int) -> RenderableType:
        no_color = self._no_color()
        cards = self._all_picker_cards()
        header = Text(
            f"⠑⢦⡄ Narwhal What-If — Card & Workload Picker  [preset: {self.shape_spec}]",
            style="" if no_color else "bold bright_cyan",
            no_wrap=True,
            overflow="crop",
        )
        filter_line = Text(
            f"Filter: {self.picker_query or '(type to filter)'}   "
            f"[Tab] cycle preset   [Enter] launch",
            style="" if no_color else "yellow",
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
            style="" if no_color else "dim",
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
            row_style = "" if no_color else ("bold green" if idx == self.picker_index else "")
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
        no_color = self._no_color()
        wide = inner_w >= 96 and total_h >= 30
        env = self.card.environment
        transport = "none" if self.card.handoff is None else self.card.handoff.transport

        title_line = Text(
            f"⠑⢦⡄ NARWHAL WHAT-IF  {env.model} · {self.num_engines}x {env.gpu_model} "
            f"TP{env.tp_size} · {transport} · {self.rate_scale:.2f}x",
            style="" if no_color else "bold bright_cyan",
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
            style="" if no_color else "bold green",
            no_wrap=True,
            overflow="crop",
        )
        phase_bar = Text(
            f"Workload: {report.trace_label or self.shape_spec} · "
            f"{report.offered_requests} reqs · "
            f"SLO TTFT<={self.slo.ttft_s:.2f}s TPOT<={self.slo.tpot_s * 1000.0:.0f}ms",
            style="" if no_color else "dim",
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
        plot_rows = 8 if total_h >= 30 else 4

        if self.view == "cliff" and self._cliff is not None:
            series_map: dict[str, list[tuple[float, float]]] = {}
            for pt in self._cliff.points:
                for strat in pt.strategies[:3]:
                    series_map.setdefault(strat.label, []).append(
                        (pt.offered_rps, strat.attainment * 100.0)
                    )
            styles = ("cyan", "magenta", "green")
            center_block: RenderableType = BraillePlot(
                [
                    BrailleSeries(lbl, pts, style=styles[idx % len(styles)])
                    for idx, (lbl, pts) in enumerate(series_map.items())
                ],
                references=(ReferenceLine(95.0, label="SLO 95%", style="yellow"),),
                height=plot_rows,
                x_label="offered req/s",
                y_min=0.0,
                y_max=100.0,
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
            center_block = BraillePlot(
                (
                    BrailleSeries("Prefill load", p_pts, style="cyan"),
                    BrailleSeries("Decode load", d_pts, style="magenta"),
                ),
                references=(ReferenceLine(1.0, label="SLO 1.0", style="yellow"),),
                height=plot_rows,
                x_label="time (s)",
                y_min=0.0,
            )

        score = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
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
                else ("bold green" if row.strategy_id == report.winner.strategy_id else "")
            )
            score.add_row(*cells, style=row_st)

        if self.command_open:
            head = self.command_buffer.split()[0] if self.command_buffer.strip() else ""
            hints = " ".join(fuzzy_match_commands(head)[:4])
            prompt = Text(
                f"/{self.command_buffer}█   ({hints})",
                style="" if no_color else "bold yellow",
                no_wrap=True,
                overflow="crop",
            )
        else:
            keys_line = "[↑/↓]eng [+/-]rate [t]xport [v]cliff [c]cmp [f]yaml [m]copy [/]cmd [q]quit"
            prompt = Text(
                f"{keys_line} · {self.status_message}",
                style="" if no_color else "dim",
                no_wrap=True,
                overflow="crop",
            )

        return Group(header_block, ribbon, center_block, score, prompt)

    def render_frame(self) -> Panel:
        """Build the current Rich `Panel` frame fitted strictly to console dimensions."""
        width = max(40, self.console.width)
        height = max(18, self.console.height)
        inner_w = max(36, width - 4)
        no_color = self._no_color()

        body = (
            self._render_picker(inner_w, height)
            if self.picker_open
            else self._render_flight_deck(self._ensure_report(), inner_w, height)
        )
        return Panel(
            body,
            title="narwhal what-if",
            border_style="" if no_color else "blue",
            width=width,
            padding=(0, 1),
        )

    def _record_snapshot(self, frame: RenderableType) -> None:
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
        """Run the interactive studio event loop and guarantee terminal mode restoration."""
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
                    if key is None:
                        continue
                    if not self._handle_key(key):
                        break
            except KeyboardInterrupt:
                pass
        return self._ensure_report()
