"""Zero-argument branded welcome view and read-only workspace summary."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import yaml
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from .. import __version__, logo
from .console import NarwhalTheme, active_theme, osc8_link, render_console

WELCOME_DOCS_URL = "https://docs.narwhal-inference.com/reference/cli/narwhal/"
_MAX_INSPECT_BYTES = 524_288

COMMAND_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "Setup",
        "Validate fleet manifests, check prerequisites, and print shell completions",
        ("config", "doctor", "completion"),
    ),
    (
        "Deploy",
        "Deploy fleets to SSH hosts, Kubernetes, or this workstation",
        ("deploy", "dev"),
    ),
    (
        "Operate",
        "Inspect, drain, readmit, roll, and monitor running fleets",
        ("fleet", "fleets", "observe"),
    ),
    (
        "Measure",
        "Sweep engine profiles, verify cards, run trials, and replay traces",
        ("profile", "card", "trial", "what-if"),
    ),
    (
        "Diagnose",
        "Run preflight gates, summarize request journals, and collect bundles",
        ("check", "journal", "diagnostics"),
    ),
)

STARTER_COMMANDS: tuple[tuple[str, str], ...] = (
    (
        "narwhal dev demo",
        "Start a local fleet and watch live prefill and decode role switches",
    ),
    (
        "narwhal deploy init",
        "Create a NarwhalFleet manifest for SSH hosts or this workstation",
    ),
    (
        "narwhal doctor",
        "Check workstation prerequisites, manifests, and cluster readiness",
    ),
    (
        "narwhal --help",
        "List all command families, options, and runnable examples",
    ),
)


@dataclass(frozen=True)
class WorkspaceSummary:
    """Read-only summary of detected manifests and local run state in a directory."""

    target: str | None
    manifest: str | None
    local_run: str | None
    deploy_run: str | None
    summary: str


def _safe_read_text(path: Path) -> str | None:
    """Read UTF-8 text from regular file `path` when within `_MAX_INSPECT_BYTES`."""
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > _MAX_INSPECT_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    """Parse a JSON object from `path` read-only, or return None on any error."""
    text = _safe_read_text(path)
    if text is None:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _pid_alive(pid: int) -> bool:
    """Return True when process `pid` exists on the local host."""
    if pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _manifest_target_from_spec(document: Mapping[str, Any]) -> str:
    """Infer `'local'`, `'ssh'`, or `'kubernetes'` from a `NarwhalFleet` mapping."""
    spec = document.get("spec")
    if isinstance(spec, Mapping):
        if "local" in spec:
            return "local"
        if "ssh" in spec:
            return "ssh"
    return "kubernetes"


def _inspect_local_run(base: Path) -> tuple[str | None, str | None]:
    """Inspect `runs/dev` read-only and return `(manifest_rel, local_run_status)`."""
    runs_dev = base / "runs" / "dev"
    fleet_yaml = runs_dev / "fleet.yaml"
    instance_json = runs_dev / "instance.json"
    lifecycle_json = runs_dev / "lifecycle.json"
    has_fleet = fleet_yaml.is_file()
    has_instance = instance_json.is_file()
    has_lifecycle = lifecycle_json.is_file()
    if not (has_fleet or has_instance or has_lifecycle):
        return None, None
    manifest_rel = "runs/dev/fleet.yaml" if has_fleet else "runs/dev/instance.json"
    instance_doc = _safe_read_json(instance_json) if has_instance else None
    engine_count = instance_doc.get("engine_count") if instance_doc else None
    count_note = (
        f" ({engine_count} engines)"
        if isinstance(engine_count, int) and not isinstance(engine_count, bool) and engine_count > 0
        else ""
    )
    lifecycle_doc = _safe_read_json(lifecycle_json) if has_lifecycle else None
    if lifecycle_doc is not None:
        phase = str(lifecycle_doc.get("phase") or "stopped")
        processes = lifecycle_doc.get("processes")
        pids = [
            ident["pid"]
            for entry in (processes if isinstance(processes, list) else ())
            if isinstance(entry, Mapping)
            and isinstance(ident := entry.get("identity"), Mapping)
            and type(ident.get("pid")) is int
        ]
        if phase in ("ready", "launched", "starting") and pids:
            alive = sum(1 for pid in pids if _pid_alive(pid))
            if alive == len(pids):
                state = phase
            elif alive > 0:
                state = "degraded"
            else:
                state = "stopped"
        elif phase in ("ready", "launched", "starting"):
            state = "stopped"
        else:
            state = phase
        return manifest_rel, f"runs/dev {state}{count_note}"
    if has_instance:
        return manifest_rel, f"runs/dev prepared{count_note}"
    return manifest_rel, "runs/dev initialized"


def _inspect_recorded_runs(base: Path) -> tuple[str | None, str | None]:
    """Inspect `.narwhal/runs` read-only and return `(target, run_summary)`."""
    runs_root = base / ".narwhal" / "runs"
    try:
        if not runs_root.is_dir():
            return None, None
        children = sorted(entry for entry in runs_root.iterdir() if entry.is_dir())
    except OSError:
        return None, None
    for child in children[:8]:
        record = _safe_read_json(child / "run.json")
        if record is None:
            continue
        run_target = record.get("target")
        target = str(run_target) if run_target in ("ssh", "kubernetes", "local") else None
        label = f".narwhal/runs/{child.name}"
        return target, f"{label} ({target})" if target else label
    return None, None


def detect_workspace(cwd: Path | None = None) -> WorkspaceSummary:
    """Inspect `cwd` read-only for fleet manifests and local or recorded runs."""
    base = Path.cwd() if cwd is None else cwd
    target: str | None = None
    manifest: str | None = None
    parts: list[str] = []

    for candidate in ("narwhal-fleet.yaml", "narwhal-fleet.yml"):
        path = base / candidate
        raw = _safe_read_text(path)
        if raw is None:
            continue
        manifest = candidate
        try:
            parsed = yaml.safe_load(raw)
        except yaml.YAMLError:
            parts.append(f"{candidate} (invalid YAML)")
            break
        if isinstance(parsed, Mapping) and ("apiVersion" in parsed or "kind" in parsed):
            target = _manifest_target_from_spec(parsed)
            parts.append(f"{candidate} (target: {target})")
        else:
            parts.append(f"{candidate} (unrecognized manifest)")
        break

    local_manifest, local_run = _inspect_local_run(base)
    if local_run is not None:
        if target is None:
            target = "local"
        if manifest is None:
            manifest = local_manifest
        parts.append(local_run)

    for rel_json in ("fleet.json", "config/fleet.json"):
        router_doc = _safe_read_json(base / rel_json)
        if router_doc is None:
            continue
        engines = router_doc.get("engines")
        count = len(engines) if isinstance(engines, list) else 0
        if manifest is None:
            manifest = rel_json
        if target is None:
            target = "local" if rel_json.startswith("runs/") else "router"
        suffix = f" ({count} engines)" if count else ""
        parts.append(f"{rel_json}{suffix}")
        break

    recorded_target, deploy_run = _inspect_recorded_runs(base)
    if deploy_run is not None:
        if target is None and recorded_target is not None:
            target = recorded_target
        parts.append(deploy_run)

    summary = "  ·  ".join(parts) if parts else "no fleet manifest in current directory"
    return WorkspaceSummary(
        target=target,
        manifest=manifest,
        local_run=local_run,
        deploy_run=deploy_run,
        summary=summary,
    )


def _workspace_style(workspace: WorkspaceSummary, theme: NarwhalTheme) -> str:
    """Choose the semantic theme style for the workspace status summary."""
    if theme.no_color:
        return ""
    text = workspace.summary
    if "invalid YAML" in text or "degraded" in text or "failed" in text:
        return theme.warn
    if workspace.local_run and (
        "ready" in workspace.local_run or "launched" in workspace.local_run
    ):
        return theme.ok
    if workspace.target is not None or workspace.manifest is not None:
        return theme.info
    return theme.muted


def build_welcome(
    cwd: Path | None = None,
    *,
    theme: NarwhalTheme | None = None,
    width: int = 80,
    ascii_only: bool = False,
) -> RenderableType:
    """Build the frameless branded welcome renderable for zero-argument `narwhal`."""
    resolved = active_theme() if theme is None else theme
    workspace = detect_workspace(cwd)
    title = Text.assemble(
        ("Narwhal", resolved.brand),
        (f"  v{__version__}", resolved.muted),
    )
    tagline = Text(
        "Disaggregated LLM inference router and fleet CLI.",
        style=resolved.muted,
    )
    manifest_text = workspace.manifest or "no fleet manifest in current directory"
    if "invalid YAML" in workspace.summary or "unrecognized" in workspace.summary:
        manifest_text = workspace.summary.split("  ·  ", 1)[0]
    elif workspace.manifest and workspace.target in ("ssh", "kubernetes", "local"):
        manifest_text = f"{workspace.manifest} (target: {workspace.target})"
    ws_line = Text.assemble(
        ("Workspace  ", resolved.strong),
        (manifest_text, _workspace_style(workspace, resolved)),
    )
    target_label = workspace.target or "none"
    target_line = Text.assemble(
        ("Target     ", resolved.strong),
        (target_label, resolved.info if workspace.target else resolved.muted),
    )
    meta_rows: list[RenderableType] = [title, tagline, Text(""), ws_line, target_line]
    if workspace.local_run:
        local_style = (
            ""
            if resolved.no_color
            else (
                resolved.ok
                if "ready" in workspace.local_run or "launched" in workspace.local_run
                else (resolved.warn if "degraded" in workspace.local_run else resolved.info)
            )
        )
        meta_rows.append(
            Text.assemble(
                ("Local run  ", resolved.strong),
                (workspace.local_run, local_style),
            )
        )
    elif workspace.deploy_run:
        meta_rows.append(
            Text.assemble(
                ("Run        ", resolved.strong),
                (workspace.deploy_run, resolved.info),
            )
        )
    info_block = Group(*meta_rows)

    if ascii_only:
        header: RenderableType = info_block
    elif width >= 72:
        emblem = logo.art(logo.SMALL, theme=resolved)
        header_grid = Table.grid(padding=(0, 3))
        header_grid.add_column(no_wrap=True)
        header_grid.add_column(ratio=1, vertical="middle")
        header_grid.add_row(emblem, info_block)
        header = header_grid
    else:
        emblem = logo.art(logo.SMALL, theme=resolved)
        header = Group(emblem, Text(""), info_block)

    families = Table.grid(padding=(0, 2))
    families.add_column(no_wrap=True)
    families.add_column(no_wrap=True)
    families.add_column(ratio=1, overflow="fold")
    for category, purpose, commands in COMMAND_CATEGORIES:
        families.add_row(
            Text(f"  {category}", style=resolved.strong),
            Text(", ".join(commands), style=resolved.command),
            Text(purpose, style=resolved.muted),
        )

    starters = Table.grid(padding=(0, 3))
    starters.add_column(no_wrap=True)
    starters.add_column(ratio=1, overflow="fold")
    for cmd, hint in STARTER_COMMANDS:
        starters.add_row(
            Text(f"  {cmd}", style=resolved.command),
            Text(hint, style=resolved.muted),
        )

    docs_line = Text.assemble(
        ("  Docs  ", resolved.muted),
        osc8_link(WELCOME_DOCS_URL, WELCOME_DOCS_URL, theme=resolved),
    )
    return Group(
        header,
        Text(""),
        Text("Command families", style=resolved.strong),
        families,
        Text(""),
        Text("Get started", style=resolved.strong),
        starters,
        Text(""),
        docs_line,
    )


def render_welcome(
    *,
    file: TextIO | None = None,
    cwd: Path | None = None,
    width: int | None = None,
) -> None:
    """Render the zero-argument branded welcome view to `file` (default `sys.stdout`)."""
    stream = sys.stdout if file is None else file
    console = render_console(file=stream, width=width)
    theme = active_theme()
    view = build_welcome(
        cwd,
        theme=theme,
        width=console.width,
        ascii_only=console.options.ascii_only,
    )
    console.print(view)
