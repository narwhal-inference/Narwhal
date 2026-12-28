"""`narwhal observe` subcommands for managing the local monitoring stack."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from ... import command_results as results
from ...cli_support import failure
from . import make_targets
from .start import cli as start_cli
from .start.readiness import DEFAULT_READY_TIMEOUT_S


def add_commands(commands: Any) -> None:
    """Register `narwhal observe` and its `up` and `targets` subcommands."""
    observe = commands.add_parser(
        "observe",
        help="Start the monitoring stack and write Prometheus discovery targets",
        description="Manage the local Prometheus and Grafana monitoring stack.",
    )
    verbs = observe.add_subparsers(dest="observe_action", required=True)

    up = verbs.add_parser(
        "up",
        help="Start the monitoring stack and wait for Prometheus collection",
        description="Start Prometheus and Grafana with Docker Compose and check target scraping.",
    )
    results.add_format(up)
    up.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT_S,
        help="seconds to wait for readiness and collection (default: %(default)s)",
    )
    up.add_argument(
        "--router-url", action="append", help="router HTTP origin for Prometheus to scrape"
    )
    up.add_argument(
        "--targets-url",
        default=os.environ.get(make_targets.TARGETS_URL_ENV),
        help="HTTP origin that serves engine discovery targets",
    )
    up.add_argument(
        "--sidecar-url",
        action="append",
        help="HTTP origin of an attestation sidecar to scrape",
    )
    up.add_argument(
        "--witness-url",
        default=os.environ.get(make_targets.WITNESS_URL_ENV) or None,
        help="HTTP origin of the lease witness to scrape",
    )
    up.add_argument(
        "--engine-gpu",
        action="append",
        help="DCGM exporter entry for an engine GPU, formatted as IID=UUID@ORIGIN",
    )
    up.add_argument(
        "--fleet-name",
        default=os.environ.get(make_targets.FLEET_ENV) or make_targets.DEFAULT_FLEET,
        help="fleet label on scraped metric series (default: %(default)s)",
    )
    up.add_argument(
        "--alertmanager-url",
        default=os.environ.get(make_targets.ALERTMANAGER_ENV) or None,
        help="Alertmanager HTTP origin",
    )

    targets = verbs.add_parser(
        "targets",
        help="Write Prometheus target files for a router or router pair",
        description="Write JSON target files that Prometheus uses for router and engine discovery.",
    )
    results.add_format(targets)
    targets.add_argument("--router-url", action="append", required=True, help="router HTTP origin")
    targets.add_argument(
        "--targets-url",
        help="HTTP origin of the load balancer that reaches the primary router",
    )
    targets.add_argument(
        "--output-dir",
        type=Path,
        default=make_targets.DEFAULT_TARGETS_DIR,
        help="output directory for JSON target files (default: %(default)s)",
    )


def _up_argv(args: argparse.Namespace) -> list[str]:
    argv = ["--ready-timeout", str(args.ready_timeout), "--fleet-name", args.fleet_name]
    for flag, attr in (
        ("--router-url", "router_url"),
        ("--sidecar-url", "sidecar_url"),
        ("--engine-gpu", "engine_gpu"),
    ):
        for item in getattr(args, attr, None) or []:
            argv.extend([flag, item])
    for flag, attr in (
        ("--targets-url", "targets_url"),
        ("--witness-url", "witness_url"),
        ("--alertmanager-url", "alertmanager_url"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            argv.extend([flag, value])
    return argv


def run(args: argparse.Namespace) -> int:
    """Run `narwhal observe up` or `narwhal observe targets` and return the exit status."""
    action = args.observe_action
    results.set_operation(f"observe {action}")
    if action == "up":
        code = start_cli.main(_up_argv(args))
        if code != 0:
            results.set_status("error")
        return code
    try:
        contract = make_targets.write_targets(args.router_url, args.targets_url, args.output_dir)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", "observe targets", exc, 2)
    results.set_data(
        {
            "routers": list(contract.routers),
            "targets": contract.targets,
            "output_dir": str(args.output_dir),
        }
    )
    if not results.json_mode():
        print(f"wrote routers {', '.join(contract.routers)} to {args.output_dir}")
    return 0
