"""Workspace discovery and trace-format detection for counterfactual fleet simulation."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .cards import BundledCard

WORKLOAD_PRESETS: tuple[str, ...] = (
    "phase-shift",
    "steady",
    "prefill-heavy",
    "decode-heavy",
    "agentic",
    "burst",
)

_IGNORED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".mypy_cache"})


@dataclass(frozen=True)
class WorkspaceDiscovery:
    """Local artifacts discovered when `narwhal what-if` inspects a workspace."""

    cards: tuple[Path, ...]
    journals: tuple[Path, ...]
    traces: tuple[Path, ...]
    fleets: tuple[Path, ...]


def _is_sensitive_name(name: str) -> bool:
    """Whether `name` matches a secret, credential, key, or `.env` filename."""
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


def _default_bundled(catalog: Sequence[BundledCard]) -> BundledCard:
    """Return the default single-GPU 35B profile card or the first catalog entry."""
    return next(
        (c for c in catalog if c.card.environment.tp_size == 1 and "35b" in c.slug),
        catalog[0],
    )
