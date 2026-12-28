"""The `narwhal config` command, which validates and inspects fleet files offline."""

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
from ..redaction import Redactor
from ..terminal.console import render_console
from .inspection import inspect_config
from .model import FleetConfig

DESCRIPTION = "Validate, inspect, and diff router fleet files and NarwhalFleet YAML manifests."


def main(argv: list[str] | None = None) -> int:
    """Run `narwhal config` and return its exit status."""
    return invoke("narwhal", argv, _main, operation="config", capture_child_stdout=False)


def build_parser() -> argparse.ArgumentParser:
    """Parser of the `narwhal config` command."""
    parser = argparse.ArgumentParser(prog="narwhal config")
    configure_parser(parser)
    return parser


def _main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


def configure_parser(parser: argparse.ArgumentParser) -> None:
    """Add `validate`, `inspect`, and `diff` actions to the `narwhal config` parser."""
    parser.description = DESCRIPTION
    parser.epilog = "Run narwhal-check --fleet PATH after profiling to check live fleet readiness."
    actions = parser.add_subparsers(dest="action", required=True)
    validate = actions.add_parser(
        "validate",
        help="Validate a router fleet JSON file or NarwhalFleet YAML manifest offline.",
        description=(
            "Validate schema version, fields, endpoint references, and cross-field limits of a "
            "router fleet file or NarwhalFleet YAML manifest offline."
        ),
    )
    validate.add_argument(
        "--fleet",
        required=True,
        help="path of the router fleet JSON or NarwhalFleet YAML file",
    )
    add_format(validate)

    inspect = actions.add_parser(
        "inspect",
        help="Inspect a router fleet JSON file or NarwhalFleet YAML manifest offline.",
        description=(
            "Validate a router fleet file or NarwhalFleet YAML manifest offline and print its "
            "effective settings, topology, SLO targets, and optional TTFT feasibility."
        ),
    )
    inspect.add_argument(
        "--fleet",
        required=True,
        help="path of the router fleet JSON or NarwhalFleet YAML file",
    )
    inspect.add_argument(
        "--model",
        metavar="PATH",
        help="model directory or config.json for offline TTFT budget estimation",
    )
    add_format(inspect)

    diff = actions.add_parser(
        "diff",
        help="Compare two router fleet JSON files or two NarwhalFleet YAML manifests offline.",
        description=(
            "Compare two router fleet JSON files or two NarwhalFleet YAML manifests offline and "
            "print field differences with secret values and references redacted."
        ),
    )
    diff.add_argument("--left", required=True, type=Path, help="path of the first config file")
    diff.add_argument("--right", required=True, type=Path, help="path of the second config file")
    add_format(diff)


def run(args: argparse.Namespace) -> int:
    """Validate, inspect, or diff fleet configuration files offline."""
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
        if not cause.startswith(f"{args.fleet}: "):
            cause = f"{args.fleet}: {cause}"
        print(f"narwhal: config {args.action}: {Redactor().text(cause)}", file=sys.stderr)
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
    """Diff two fleet configuration files and print redacted field differences."""
    from . import manifest

    try:
        diff_result = manifest.diff_configs(args.left, args.right)
    except (OSError, ValueError) as exc:
        if json_mode():
            raise
        cause = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        print(f"narwhal: config diff: {Redactor().text(cause)}", file=sys.stderr)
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
    """Format SLO targets as one summary line."""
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
    """Print a validated NarwhalFleet YAML summary panel."""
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
    """Print an effective fleet configuration as a Rich summary panel."""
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
