"""The `narwhal config` command, which validates and inspects fleet files offline."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..command_results import add_format, invoke, json_mode, set_data, set_operation
from ..terminal.console import render_console
from .inspection import inspect_config
from .model import FleetConfig

DESCRIPTION = "Validate a router fleet file and print its effective configuration."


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
    """Add the `validate` and `inspect` actions to the `narwhal config` parser."""
    parser.description = DESCRIPTION
    parser.epilog = "Run narwhal-check --fleet PATH after profiling to check live fleet readiness."
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        (
            "validate",
            "Validate the schema version, fields, endpoint references and cross-field limits of a "
            "router fleet file and print its engine count.",
        ),
        (
            "inspect",
            "Validate a router fleet file and print its settings with defaults, its derived "
            "limits and its artifact paths.",
        ),
    ):
        action = actions.add_parser(name, help=help_text, description=help_text)
        action.add_argument("--fleet", required=True, help="path of the router fleet file")
        add_format(action)


def run(args: argparse.Namespace) -> int:
    """Load the fleet file and print the validation result or the effective configuration."""
    set_operation(f"config {args.action}")
    try:
        config = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if json_mode():
            raise
        cause = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        if not cause.startswith(f"{args.fleet}: "):
            cause = f"{args.fleet}: {cause}"
        print(f"narwhal: config {args.action}: {cause}", file=sys.stderr)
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
