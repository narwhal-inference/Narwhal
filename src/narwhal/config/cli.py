"""CLI subcommands that validate, inspect, and compare fleet configuration files offline."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from rich import box
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..command_results import add_format, invoke, json_mode, set_data, set_operation
from ..terminal.console import render_console
from ..terminal.diagnostics import has_source_diagnostic, render_diagnostic
from ..terminal.help_formatter import NarwhalArgumentParser
from .inspection import inspect_config
from .model import FleetConfig

DESCRIPTION = "Validate, inspect, and diff router fleet files and NarwhalFleet YAML manifests."


def main(argv: list[str] | None = None) -> int:
    """Run `narwhal config` and return its exit code."""
    return invoke("narwhal", argv, _main, operation="config", capture_child_stdout=False)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for `narwhal config`."""
    parser = NarwhalArgumentParser(prog="narwhal config")
    configure_parser(parser)
    return parser


def _main(argv: list[str] | None = None) -> int:
    """Parse `narwhal config` arguments and run the selected action."""
    return run(build_parser().parse_args(argv))


def configure_parser(parser: argparse.ArgumentParser) -> None:
    """Add `validate`, `inspect`, and `diff` actions to the `narwhal config` parser."""
    parser.description = DESCRIPTION
    parser.epilog = "Run narwhal-check --fleet PATH after profiling to check live fleet readiness."
    actions = parser.add_subparsers(dest="action", required=True)
    validate = actions.add_parser(
        "validate",
        help="Validate a JSON router-fleet file or YAML NarwhalFleet manifest offline",
        description=(
            "Validate schema version, fields, endpoints, and cross-field limits in a fleet "
            "file or NarwhalFleet manifest offline."
        ),
    )
    validate.add_argument(
        "--fleet",
        required=True,
        help="path to the JSON router-fleet file or YAML NarwhalFleet manifest",
    )
    add_format(validate)

    inspect = actions.add_parser(
        "inspect",
        help="Inspect a JSON router-fleet file or YAML NarwhalFleet manifest offline",
        description=(
            "Validate a fleet file or NarwhalFleet manifest offline and print effective "
            "settings, topology, SLO targets, and TTFT budget."
        ),
    )
    inspect.add_argument(
        "--fleet",
        required=True,
        help="path to the JSON router-fleet file or YAML NarwhalFleet manifest",
    )
    inspect.add_argument(
        "--model",
        metavar="PATH",
        help="local model directory or config.json used to estimate the TTFT budget",
    )
    add_format(inspect)

    diff = actions.add_parser(
        "diff",
        help="Compare two JSON router-fleet files or two YAML NarwhalFleet manifests offline",
        description=(
            "Compare two fleet files or two NarwhalFleet manifests offline and print field "
            "differences with secrets redacted."
        ),
    )
    diff.add_argument(
        "--left", required=True, type=Path, help="path to the left configuration file"
    )
    diff.add_argument(
        "--right", required=True, type=Path, help="path to the right configuration file"
    )
    add_format(diff)


def run(args: argparse.Namespace) -> int:
    """Validate, inspect, or compare fleet configuration files offline."""
    set_operation(f"config {args.action}")
    if args.action == "diff":
        return _run_diff(args)
    from . import manifest

    fleet_path = Path(args.fleet)
    try:
        kind = manifest.detect_kind(fleet_path)
        if kind == manifest.MANIFEST_KIND:
            result = manifest.inspect_manifest(fleet_path, model=getattr(args, "model", None))
            set_data(result)
            if json_mode():
                return 0
            if args.action == "inspect":
                _print_manifest(result)
            else:
                print(
                    f"Validated {result['source']}: "
                    f"NarwhalFleet ({result['target']}, {result['engine_count']} engines)"
                )
            return 0
        if getattr(args, "model", None) is not None:
            raise ValueError("--model applies to NarwhalFleet YAML manifests only")
        config = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if json_mode():
            raise
        cause = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        if not cause.startswith((f"{args.fleet}: ", f"{args.fleet} ")):
            cause = f"{args.fleet}: {cause}"
        render_diagnostic(
            command="narwhal",
            operation=f"config {args.action}",
            detail=cause,
            error=exc,
            source_path=fleet_path,
            file=sys.stderr,
        )
        return 2
    result = inspect_config(config, args.fleet)
    set_data(result)
    if json_mode():
        return 0
    if args.action == "inspect":
        _print_effective(result)
    else:
        print(f"Validated {result['source']}: {len(config.engines)} engines")
    return 0


def _run_diff(args: argparse.Namespace) -> int:
    """Compare two fleet configuration files and print redacted field differences."""
    from . import manifest

    try:
        diff_result = manifest.diff_configs(args.left, args.right)
    except (OSError, ValueError) as exc:
        if json_mode():
            raise
        cause = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        source_path: Path | None = getattr(exc, "source_path", None)
        if source_path is None:
            for candidate in (args.left, args.right):
                if str(candidate) in cause or has_source_diagnostic(
                    detail=cause, error=exc, source_path=candidate
                ):
                    source_path = candidate
                    break
        render_diagnostic(
            command="narwhal",
            operation="config diff",
            detail=cause,
            error=exc,
            source_path=source_path,
            file=sys.stderr,
        )
        return 2
    set_data(diff_result)
    if json_mode():
        return 0
    if diff_result["equal"]:
        print("No differences.")
        return 0
    console = render_console()
    muted = bool(console.no_color)
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Field", overflow="fold", style="" if muted else "cyan")
    table.add_column("Left", overflow="fold")
    table.add_column("Right", overflow="fold")
    for row in diff_result["differences"]:
        table.add_row(
            str(row["field"]),
            manifest.format_value(row["left"]),
            manifest.format_value(row["right"]),
        )
    console.print(table)
    return 0


def _slo_line(slo: dict[str, Any]) -> str:
    """Format a one-line summary of TTFT, TPOT, and router-overhead SLO targets."""
    ttft = slo.get("ttft_s")
    tpot = slo.get("tpot_s")
    overhead = slo.get("router_overhead_s")
    parts = []
    if ttft is not None:
        parts.append(f"TTFT <= {float(ttft):g}s")
    if tpot is not None:
        parts.append(f"TPOT <= {float(tpot) * 1000:g}ms")
    if overhead is not None:
        parts.append(f"overhead {float(overhead) * 1000:g}ms")
    return "  ·  ".join(parts) or "-"


def _print_manifest(result: dict[str, Any]) -> None:
    """Print a summary panel for a validated NarwhalFleet manifest."""
    console = render_console()
    muted = bool(console.no_color)
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="" if muted else "dim", no_wrap=True)
    grid.add_column(ratio=1, overflow="fold")
    grid.add_row(
        "Source",
        Text(f"{result['source']}  (valid)", style="" if muted else "green", overflow="fold"),
    )
    grid.add_row("Target", f"NarwhalFleet ({result['target']})")
    grid.add_row("Model", str(result.get("model") or "-"))
    topology_parts = [
        f"{result['engine_count']} engines",
        f"{result['routers']} {'router' if result['routers'] == 1 else 'routers'}",
        f"backend {result['backend']}",
    ]
    if result.get("transport"):
        topology_parts.append(str(result["transport"]))
    grid.add_row("Topology", "  ·  ".join(topology_parts))
    grid.add_row("SLO targets", _slo_line(result.get("slo") or {}))
    estimate = result.get("estimate")
    if isinstance(estimate, dict):
        verdict = str(estimate.get("verdict") or "unknown")
        style = ""
        if not muted:
            style = "green" if verdict == "fits" else "yellow" if verdict == "close" else "red"
        detail = str(estimate.get("message") or verdict)
        grid.add_row("TTFT budget", Text(detail, style=style, overflow="fold"))
    console.print(
        Panel(
            grid,
            title="Effective configuration",
            title_align="left",
            border_style="" if muted else "cyan",
            padding=(0, 2),
        )
    )


def _print_effective(result: dict[str, Any]) -> None:
    """Print a summary panel for a validated router-fleet configuration."""
    console = render_console()
    muted = bool(console.no_color)
    settings = result["settings"]
    derived = result["derived"]
    artifacts = result["artifact_paths"]
    slo = settings.get("slo") or {}
    serving = settings.get("serving") or {}
    engine_count = derived.get("engine_count", len(settings.get("engines") or []))
    backend = settings.get("backend") or "default"
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="" if muted else "dim", no_wrap=True)
    grid.add_column(ratio=1, overflow="fold")
    grid.add_row(
        "Source",
        Text(f"{result['source']}  (valid)", style="" if muted else "green", overflow="fold"),
    )
    grid.add_row("Model", str(settings.get("model") or "-"))
    grid.add_row("Engines", f"{engine_count} engines  ·  backend {backend}")
    ttft = slo.get("ttft_s")
    tpot = slo.get("tpot_s")
    overhead = slo.get("router_overhead_s")
    slo_parts = []
    if ttft is not None:
        slo_parts.append(f"TTFT <= {ttft:g}s")
    if tpot is not None:
        slo_parts.append(f"TPOT <= {tpot * 1000:g}ms")
    if overhead is not None:
        slo_parts.append(f"overhead {overhead * 1000:g}ms")
    grid.add_row("SLO targets", "  ·  ".join(slo_parts) or "-")
    grid.add_row(
        "Limits",
        f"max_concurrent {derived.get('max_concurrent')}  ·  "
        f"queue {serving.get('queue_capacity', '-')}  ·  "
        f"control_conns {derived.get('control_connections')}",
    )
    grid.add_row(
        "Artifacts",
        f"{artifacts.get('profiles')}  ·  {artifacts.get('state')}  ·  {artifacts.get('journal')}",
    )
    console.print(
        Panel(
            grid,
            title="Effective configuration",
            title_align="left",
            border_style="" if muted else "cyan",
            padding=(0, 2),
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
