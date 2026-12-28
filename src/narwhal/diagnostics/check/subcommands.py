"""CLI subcommands for `narwhal check` backed by the `narwhal-check` runner."""

from __future__ import annotations

import argparse
from typing import Any

from ... import command_results as results
from ...cli_support import add_tool_metrics_argument, documentation
from ...profiling.calibration import MIN_SAMPLES_PER_GROUP


def add_commands(commands: Any) -> None:
    """Register `narwhal check` and its subcommands on the root parser."""
    check = commands.add_parser(
        "check",
        help="Run preflight gates, first-token calibration, output checks, and evidence checks",
        description="Run live fleet readiness, calibration, output, and KV evidence checks.",
        epilog=documentation("reference/cli/check.md"),
    )
    verbs = check.add_subparsers(dest="check_action", required=True)

    preflight = verbs.add_parser(
        "preflight",
        help="Run preflight gates on live engines and profiles",
        description="Check reachability, contracts, profiles, model, pace, and KV handoffs.",
    )
    results.add_format(preflight)
    add_tool_metrics_argument(preflight)
    preflight.add_argument("--fleet", required=True, help="JSON file path for the router fleet")
    preflight.add_argument(
        "--ring",
        action="store_true",
        help="probe a ring of engine pairs instead of the full mesh",
    )
    preflight.add_argument(
        "--no-kv", action="store_true", help="skip the hca, produce, and consume gates"
    )
    preflight.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="number of KV probes per directed pair (default: %(default)s)",
    )
    preflight.add_argument("--evidence-out", help="output JSON path for directed KV evidence")

    calibrate = verbs.add_parser(
        "calibrate",
        help="Measure first-token latency across every directed engine pair",
        description="Measure first-token latency for KV handoffs and write a calibration file.",
    )
    results.add_format(calibrate)
    add_tool_metrics_argument(calibrate)
    calibrate.add_argument("--fleet", required=True, help="JSON file path for the router fleet")
    calibrate.add_argument(
        "--input-tokens",
        required=True,
        help="comma-separated counts of input tokens for calibration",
    )
    calibrate.add_argument(
        "--observation-timeout-s",
        type=float,
        required=True,
        help="timeout in seconds for each first-token probe",
    )
    calibrate.add_argument(
        "--out",
        "--calibration-out",
        dest="calibration_out",
        required=True,
        help="output JSON path for the calibration file",
    )
    calibrate.add_argument(
        "--base",
        "--calibration-base",
        dest="base",
        help="JSON file from an earlier calibration run",
    )
    calibrate.add_argument(
        "--builds-into",
        "--calibration-builds-into",
        dest="builds_into",
        help="existing calibration file to update under the builds key",
    )
    calibrate.add_argument("--pairs-with", help="engine ID to measure in partial calibration")
    calibrate.add_argument(
        "--samples",
        type=int,
        default=MIN_SAMPLES_PER_GROUP,
        help="number of KV handoffs per pair and input length (default: %(default)s)",
    )
    calibrate.add_argument("--router-url", help="router URL to check engine drain state")

    output = verbs.add_parser(
        "output",
        help="Check responses for requests split across two engines",
        description="Send coded prompts through the router and check each response.",
    )
    results.add_format(output)
    output.add_argument("--fleet", required=True, help="JSON file path for the router fleet")
    output.add_argument("--router-url", required=True, help="router URL that receives test prompts")
    output.add_argument("--journal", required=True, help="JSONL file path of the request journal")

    verify = verbs.add_parser(
        "verify-evidence",
        help="Check saved directed KV evidence against the live fleet",
        description=("Check directed KV evidence against the fleet, profiles, and live processes."),
    )
    results.add_format(verify)
    verify.add_argument("--fleet", required=True, help="JSON file path for the router fleet")
    verify.add_argument(
        "--evidence", required=True, help="JSON file path of the directed KV evidence"
    )


def run(args: argparse.Namespace) -> int:
    """Dispatch `narwhal check` actions to the shared `narwhal-check` runner."""
    from . import cli as check_cli

    action = args.check_action
    results.set_operation(f"check {action}")
    if action == "preflight":
        argv = ["--fleet", args.fleet, "--repeats", str(args.repeats)]
        if args.ring:
            argv.append("--ring")
        if args.no_kv:
            argv.append("--no-kv")
        if args.evidence_out is not None:
            argv.extend(["--evidence-out", args.evidence_out])
        if args.metrics_url is not None:
            argv.extend(["--metrics-url", args.metrics_url])
        return check_cli._main(argv)
    if action == "calibrate":
        argv = [
            "--fleet",
            args.fleet,
            "--calibrate-first-token",
            "--input-tokens",
            args.input_tokens,
            "--observation-timeout-s",
            str(args.observation_timeout_s),
            "--calibration-out",
            args.calibration_out,
            "--samples",
            str(args.samples),
        ]
        for flag, attr in (
            ("--calibration-base", "base"),
            ("--calibration-builds-into", "builds_into"),
            ("--pairs-with", "pairs_with"),
            ("--router-url", "router_url"),
            ("--metrics-url", "metrics_url"),
        ):
            value = getattr(args, attr, None)
            if value is not None:
                argv.extend([flag, str(value)])
        return check_cli._main(argv)
    if action == "output":
        return check_cli._main(
            [
                "--fleet",
                args.fleet,
                "--check-output",
                "--router-url",
                args.router_url,
                "--journal",
                args.journal,
            ]
        )
    return check_cli._main(["--fleet", args.fleet, "--verify-evidence", args.evidence])
