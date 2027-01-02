"""CLI entry point and top-level parser for `narwhal`."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from contextvars import ContextVar
from pathlib import Path

from . import command_results as results
from .cli_support import add_version_argument, documentation
from .terminal.help_formatter import NarwhalArgumentParser

_raw_arguments: ContextVar[tuple[str, ...] | None] = ContextVar(
    "narwhal_raw_arguments", default=None
)


def main(argv: list[str] | None = None) -> int:
    """Run the `narwhal` CLI and return its exit code."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    token = _raw_arguments.set(tuple(arguments))
    try:
        selected, _ = results.output_arguments(arguments)
        selected, _ = results.color_arguments(selected)
        selected, _ = results.theme_arguments(selected)
        return results.invoke(
            "narwhal",
            arguments,
            _main,
            operation="dev",
            capture_child_stdout=selected[:1]
            not in (
                ["config"],
                ["diagnostics"],
                ["what-if"],
                ["completion"],
                ["journal"],
                ["doctor"],
            ),
        )
    finally:
        _raw_arguments.reset(token)


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level `narwhal` argument parser with all subcommands."""
    parser = NarwhalArgumentParser(
        prog="narwhal",
        description="Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation. "
        "Manage a running fleet, validate fleet configs, and collect diagnostics.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            documentation("reference/cli/narwhal.md") + "\n\n"
            "Installed commands:\n"
            "  narwhal          Deploy a fleet to SSH hosts, a Kubernetes cluster or this "
            "workstation\n"
            "  narwhal-engine   Inspect an engine host, write and check the launch directory of "
            "an engine, and start, probe and stop engines\n"
            "  narwhal-check    Run the preflight gates on the running engines of a fleet and on "
            "their measured profiles\n"
            "  narwhal-attest   Serve the attestation of one engine process, with its process "
            "start, cache residency, HCA counter and metrics routes\n"
            "  narwhal-serve    Run a router over the engines of a router fleet file\n"
            "  narwhal-profile  Measure the prefill and decode curves of running engines and "
            "write a profile for each to the profiles.path of the fleet config\n"
            "  narwhal-witness  Serve the lease through which a pair of routers elects its primary"
        ),
    )
    add_version_argument(parser)
    results.add_format(parser)
    results.add_color(parser)
    results.add_theme(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    from . import completion
    from .config import cli as config_cli
    from .deployment import cli as deploy_cli
    from .deployment import trial_cli
    from .dev import cli as dev_cli
    from .diagnostics import bundle, doctor
    from .diagnostics.check import subcommands as check_subcommands
    from .fleet import cli as fleet_cli
    from .fleet import names_cli
    from .observability import journal_cli
    from .observability.stack import cli as observe_cli
    from .profiling import card_cli
    from .profiling.probe import subcommands as profile_subcommands
    from .simulation import cli as simulation_cli

    config_cli.configure_parser(
        commands.add_parser("config", help=config_cli.DESCRIPTION.removesuffix("."))
    )
    completion.add_commands(commands)
    bundle.add_commands(commands)
    doctor.add_commands(commands)
    deploy_cli.add_commands(commands)
    fleet_cli.add_commands(commands)
    names_cli.add_commands(commands)
    dev_cli.add_commands(commands)
    profile_subcommands.add_commands(commands)
    card_cli.add_commands(commands)
    check_subcommands.add_commands(commands)
    trial_cli.add_commands(commands)
    observe_cli.add_commands(commands)
    journal_cli.add_commands(commands)
    simulation_cli.add_commands(commands)
    return parser


def _main(argv: list[str]) -> int:
    """Parse CLI arguments and dispatch the selected subcommand."""
    if not argv and not results.json_mode() and sys.stdin.isatty() and sys.stdout.isatty():
        from .app import host

        status = host.open_app()
        if status is None and host.offer():
            status = host.open_app()
        if status is None:
            return host.missing_app_error("narwhal", fallback="narwhal --help")
        return status
    if (
        tuple(argv) == ("deploy", "init")
        and not results.json_mode()
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        from .app import host

        return host.launch_screen(
            {"page": "deploy", "section": "setup"},
            command_name="deploy init",
            fallback="narwhal deploy init --target local",
        )
    from . import completion
    from .cli_support import failure
    from .config import cli as config_cli
    from .deployment import cli as deploy_cli
    from .deployment import trial_cli
    from .dev import cli as dev_cli
    from .diagnostics import bundle, doctor
    from .diagnostics.check import subcommands as check_subcommands
    from .fleet import cli as fleet_cli
    from .fleet import names, names_cli
    from .observability import journal_cli
    from .observability.stack import cli as observe_cli
    from .profiling import card_cli
    from .profiling.probe import subcommands as profile_subcommands
    from .simulation import cli as simulation_cli

    parser = build_parser()
    prior_cwd = Path.cwd()
    prior_env: dict[str, str | None] = {}
    try:
        try:
            multi_request = names.extract_multi_fleets(argv, parser)
        except (OSError, ValueError) as error:
            if results.json_mode():
                raise
            return failure("narwhal", "fleets", error, 2)
        if multi_request is not None:
            from .fleet import multi

            command_path, selected_names, rest_argv = multi_request
            return multi.run_multi(command_path, selected_names, rest_argv, parser)
        try:
            for key, value in names.environment(argv).items():
                prior_env[key] = os.environ.get(key)
                os.environ[key] = value
            directory = names.folder(argv, parser)
            argv = names.expand(argv, parser)
        except (OSError, ValueError) as error:
            if results.json_mode():
                raise
            return failure("narwhal", "fleets", error, 2)
        args = parser.parse_args(argv)
        if directory is not None and args.command != "config":
            names.enter(args, directory, parser, argv)
        if args.command == "deploy":
            raw = _raw_arguments.get()
            args._raw_argv = list(raw) if raw is not None else list(argv)
        if args.command == "dev":
            dev_cli.check_arguments(parser, args)
        if args.command == "config":
            return config_cli.run(args)
        if args.command == "completion":
            return completion.run(args, parser)
        if args.command == "diagnostics":
            return bundle.run(args)
        if args.command == "doctor":
            return doctor.run(args)
        if args.command == "deploy":
            return deploy_cli.run(args)
        if args.command == "fleet":
            return fleet_cli.run(args)
        if args.command == "fleets":
            return names_cli.run(args)
        if args.command == "profile":
            return profile_subcommands.run(args)
        if args.command == "card":
            return card_cli.run(args)
        if args.command == "check":
            return check_subcommands.run(args)
        if args.command == "trial":
            return trial_cli.run(args)
        if args.command == "observe":
            return observe_cli.run(args)
        if args.command == "journal":
            return journal_cli.run(args)
        if args.command == "what-if":
            return simulation_cli.run(args)
        return dev_cli.run(args)
    finally:
        for key, previous in prior_env.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
        with contextlib.suppress(OSError):
            os.chdir(prior_cwd)


if __name__ == "__main__":
    raise SystemExit(main())
