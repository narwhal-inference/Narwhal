from __future__ import annotations

import argparse
from typing import Any

from rich import box
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure
from ..terminal.console import active_theme, render_console
from . import names

DESCRIPTION = "Name local, SSH, and Kubernetes fleets, and use a name wherever --fleet applies."
ACTIONS = {
    "add": "Save a name for a fleet.",
    "list": "List the saved fleets.",
    "forget": "Delete a saved name. The fleet keeps running.",
}


def add_commands(commands: Any) -> None:
    parser = commands.add_parser(
        "fleets",
        help=DESCRIPTION.removesuffix("."),
        description=DESCRIPTION,
        epilog=documentation("reference/cli/fleet.md"),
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


def run(args: argparse.Namespace) -> int:
    results.set_operation(f"fleets {args.action}")
    try:
        return {"add": _add, "list": _list, "forget": _forget}[args.action](args)
    except (OSError, ValueError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", f"fleets {args.action}", error, 2)


def _add(args: argparse.Namespace) -> int:
    if not names.NAME.fullmatch(args.name):
        raise ValueError(
            f"{args.name!r} is not a fleet name; use lowercase letters, digits, and hyphens"
        )
    fleets = names.load()
    if args.name in fleets:
        raise ValueError(f"{args.name} already names {fleets[args.name].location}; forget it first")
    saved = names.locate(args.location, args.namespace)
    names.save({**fleets, args.name: saved})
    return _report({args.name: saved}, f"{args.name} names {saved.location}")


def _list(args: argparse.Namespace) -> int:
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
    fleets = names.load()
    if args.name not in fleets:
        raise ValueError(f"no fleet is named {args.name}")
    gone = fleets.pop(args.name)
    names.save(fleets)
    return _report({}, f"{args.name} no longer names {gone.location}")


def _report(fleets: dict[str, names.SavedFleet], shown: Any) -> int:
    results.set_data(
        {
            "fleets": [
                {"name": name, "target": one.target, "location": one.location}
                for name, one in fleets.items()
            ]
        }
    )
    if isinstance(shown, tuple):
        shown[0].print(shown[1])
    elif shown and not results.json_mode():
        print(shown)
    return 0
