"""CLI subcommands `add`, `list`, `forget`, and `endpoint` for `narwhal fleets`."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from typing import Any

from rich import box
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure
from ..terminal.console import active_theme, render_console
from . import endpoint, names

DESCRIPTION = (
    "Name local, HOST:DIR, SSH, and Kubernetes fleets, and use a name wherever --fleet applies."
)
ACTIONS = {
    "add": "Save a name for a fleet.",
    "list": "List the saved fleets.",
    "forget": "Delete a saved name. The fleet keeps running.",
}
ENDPOINT_DESCRIPTION = "Start, inspect, and stop a local HAProxy endpoint across saved fleets."
ENDPOINT_ACTIONS = {
    "up": "Start or update the local HAProxy endpoint across saved fleets.",
    "status": (
        "Show the running state, bind address, and fleet weights of the multi-fleet endpoint."
    ),
    "down": "Stop the multi-fleet HAProxy endpoint and close any SSH forwards.",
}


def add_commands(commands: Any) -> None:
    """Register `narwhal fleets` and its `add`, `list`, `forget`, and `endpoint` subcommands."""
    parser = commands.add_parser(
        "fleets",
        help=DESCRIPTION.removesuffix("."),
        description=DESCRIPTION,
        epilog=documentation("reference/cli/narwhal.md"),
    )
    actions = parser.add_subparsers(dest="action", required=True)
    made = {}
    for name, description in ACTIONS.items():
        made[name] = actions.add_parser(
            name, help=description.split(". ")[0].removesuffix("."), description=description
        )
        results.add_format(made[name])
    for name in ("add", "forget"):
        made[name].add_argument("name", metavar="NAME", help="fleet name")
    made["add"].add_argument(
        "location",
        metavar="LOCATION",
        nargs="?",
        help="run directory of a local fleet, HOST:DIR for one on another machine, or a fleet "
        "file for SSH hosts or Kubernetes",
    )
    made["add"].add_argument(
        "--namespace", metavar="NAMESPACE", help="Kubernetes namespace of the fleet"
    )
    made["add"].add_argument(
        "--url",
        metavar="URL",
        help="client HTTP or HTTPS URL for an SSH or Kubernetes fleet",
    )

    ep = actions.add_parser(
        "endpoint",
        help="Serve saved fleets behind one local HAProxy endpoint",
        description=ENDPOINT_DESCRIPTION,
    )
    ep_actions = ep.add_subparsers(dest="endpoint_action", required=True)
    ep_made = {}
    for name, description in ENDPOINT_ACTIONS.items():
        ep_made[name] = ep_actions.add_parser(
            name, help=description.split(". ")[0].removesuffix("."), description=description
        )
        results.add_format(ep_made[name])
    ep_made["up"].add_argument(
        "names",
        nargs="*",
        metavar="NAME",
        help="saved fleet names to serve (default: all saved fleets)",
    )
    ep_made["up"].add_argument(
        "--bind",
        default=endpoint.DEFAULT_BIND,
        metavar="ADDRESS",
        help="listen address as HOST:PORT (default: %(default)s)",
    )
    ep_made["up"].add_argument(
        "--port",
        type=int,
        metavar="PORT",
        help="TCP port overriding the port in --bind",
    )
    ep_made["up"].add_argument(
        "--url",
        action="append",
        default=[],
        metavar="FLEET=URL",
        help="reachable client HTTP or HTTPS URL for an SSH or Kubernetes fleet",
    )


def run(args: argparse.Namespace) -> int:
    """Run the selected `narwhal fleets` subcommand and return its exit status."""
    if args.action == "endpoint":
        return _run_endpoint(args)
    results.set_operation(f"fleets {args.action}")
    try:
        return {"add": _add, "list": _list, "forget": _forget}[args.action](args)
    except (OSError, ValueError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", f"fleets {args.action}", error, 2)


def _add(args: argparse.Namespace) -> int:
    """Save a named fleet entry and print or emit its summary."""
    saved = names.add(args.name, args.location, args.namespace, url=getattr(args, "url", None))
    return _report({args.name: saved}, f"{args.name} names {saved.location}")


def _list(args: argparse.Namespace) -> int:
    """Render all saved fleet entries as a Rich table or JSON payload."""
    fleets = dict(sorted(names.load().items()))
    if not fleets:
        return _report(fleets, "No fleet is saved. Add one with narwhal fleets add NAME LOCATION.")
    console, theme = render_console(), active_theme()
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    for heading in ("Fleet", "Target", "Location"):
        table.add_column(heading, no_wrap=heading != "Location", overflow="fold")
    for name, saved in fleets.items():
        table.add_row(
            Text(name, style=theme.strong), saved.target, Text(saved.location, style=theme.muted)
        )
    return _report(fleets, None if results.json_mode() else (console, table))


def _forget(args: argparse.Namespace) -> int:
    """Remove a saved fleet name from `fleets.json` without stopping the fleet."""
    fleets = names.load()
    if args.name not in fleets:
        raise ValueError(f"no fleet is named {args.name}")
    gone = fleets.pop(args.name)
    names.save(fleets)
    return _report({}, f"{args.name} no longer names {gone.location}")


def _report(fleets: dict[str, names.SavedFleet], shown: Any) -> int:
    """Record `fleets` in command result data and render `shown` in text mode."""
    results.set_data(
        {
            "fleets": [
                {
                    "name": name,
                    "target": one.target,
                    "location": one.location,
                    **({"url": one.url} if one.url else {}),
                }
                for name, one in fleets.items()
            ]
        }
    )
    if isinstance(shown, tuple):
        shown[0].print(shown[1])
    elif shown and not results.json_mode():
        print(shown)
    return 0


def _render_endpoint(document: Mapping[str, Any]) -> None:
    """Print the status header and fleet weights table for `narwhal fleets endpoint`."""
    console, theme = render_console(), active_theme()
    ascii_only = console.options.ascii_only
    state = str(document.get("status") or "stopped")
    if state == "running":
        mark, style = ("+" if ascii_only else "✓"), theme.ok
    elif state == "degraded":
        mark, style = ("!" if ascii_only else "⚠"), theme.warn
    else:
        mark, style = ("-" if ascii_only else "·"), theme.muted
    url = document.get("url")
    runtime = document.get("runtime")
    header = Text.assemble(
        (f"{mark} ", style),
        ("Multi-fleet endpoint  ", theme.strong),
        (state, style),
        (f"  {url}" if url else "", theme.code),
        (f"  ({runtime})" if runtime else "", theme.muted),
    )
    console.print(header, soft_wrap=True)
    rows = list(document.get("fleets") or [])
    if not rows:
        return
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Fleet", no_wrap=True)
    table.add_column("Target", no_wrap=True)
    table.add_column("Model", overflow="fold")
    table.add_column("Slots", justify="right", no_wrap=True)
    table.add_column("Weight", justify="right", no_wrap=True)
    table.add_column("Upstream", overflow="fold")
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        slots = row.get("slots")
        table.add_row(
            Text(str(row.get("fleet") or "-"), style=theme.strong),
            str(row.get("target") or "-"),
            str(row.get("model") or "-"),
            str(slots) if isinstance(slots, int) else "-",
            str(row.get("weight") or 1),
            Text(str(row.get("address") or "-"), style=theme.muted),
        )
    console.print(table)


def _run_endpoint(args: argparse.Namespace) -> int:
    """Execute `narwhal fleets endpoint {up,status,down}` and return its exit status."""
    sub = str(args.endpoint_action)
    op = f"fleets endpoint {sub}"
    results.set_operation(op)
    try:
        if sub == "up":
            overrides = endpoint.parse_url_overrides(args.url)
            document = endpoint.up(
                args.names,
                bind=args.bind,
                port=args.port,
                url_overrides=overrides,
            )
            results.set_data(document)
            if not results.json_mode():
                _render_endpoint(document)
            if document.get("status") == "degraded":
                results.set_status("degraded")
                return 3
            results.set_status("success")
            return 0
        if sub == "status":
            document = endpoint.status()
            results.set_data(document)
            if not results.json_mode():
                _render_endpoint(document)
            if document.get("status") == "degraded":
                results.set_status("degraded")
                return 3
            results.set_status("success")
            return 0
        document = endpoint.down()
        results.set_data(document)
        if not results.json_mode():
            if document.get("stopped"):
                print(f"Stopped multi-fleet endpoint at {document.get('bind') or '127.0.0.1'}.")
            else:
                print("Multi-fleet endpoint is not running.")
        results.set_status("success")
        return 0
    except (OSError, ValueError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", op, error, 2)
    except RuntimeError as error:
        if results.json_mode():
            raise
        return failure("narwhal", op, error, 4)
