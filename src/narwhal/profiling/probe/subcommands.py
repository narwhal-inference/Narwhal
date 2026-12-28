"""`narwhal profile` subcommands that delegate to `narwhal-profile`."""

from __future__ import annotations

import argparse
from typing import Any

from ... import command_results as results
from ...cli_support import add_tool_metrics_argument, documentation
from .sweep import (
    CACHED_PREFIX_LENS,
    CACHED_SUFFIX_LENS,
    DECODE_CONCURRENCY,
    DECODE_INPUT_LENS,
    DECODE_REPEATS,
    DECODE_TOKENS,
    PREFILL_LENS,
    PREFILL_REPEATS,
)


def add_commands(commands: Any) -> None:
    """Register `narwhal profile` and its subcommands on the root parser."""
    profile = commands.add_parser(
        "profile",
        help="Measure, refit, merge, and copy engine performance profiles",
        description="Measure prefill and decode curves or manage saved profile stores.",
        epilog=documentation("reference/cli/profile.md"),
    )
    verbs = profile.add_subparsers(dest="profile_action", required=True)

    sweep = verbs.add_parser(
        "sweep",
        help="Measure prefill and decode curves on running engines",
        description="Measure prefill and decode curves of running engines into a profile store.",
    )
    results.add_format(sweep)
    add_tool_metrics_argument(sweep)
    sweep.add_argument("--fleet", required=True, help="path to the fleet JSON file")
    sweep.add_argument("--only", action="append", default=[], help="engine ID to profile")
    sweep.add_argument("--out", help="output path for the profile store")
    sweep.add_argument("--limits", help="profiling limits file listing max_num_seqs per engine")
    router = sweep.add_mutually_exclusive_group()
    router.add_argument("--router-url", help="router URL for checking drained state")
    router.add_argument(
        "--no-router",
        action="store_true",
        help="declare that no router serves the fleet engines",
    )
    sweep.add_argument(
        "--observation-timeout-s", type=float, help="HTTP timeout in seconds for each sweep request"
    )
    sweep.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the existing profile store and sample sidecar",
    )
    sweep.add_argument(
        "--prefill-lens",
        default=",".join(str(n) for n in PREFILL_LENS),
        help="comma-separated counts of input tokens for the prefill sweep (default: %(default)s)",
    )
    sweep.add_argument(
        "--decode-concurrency",
        default=",".join(str(n) for n in DECODE_CONCURRENCY),
        help="comma-separated counts of concurrent decode streams (default: %(default)s)",
    )
    sweep.add_argument(
        "--decode-input-lens",
        default=",".join(str(n) for n in DECODE_INPUT_LENS),
        help="comma-separated counts of input tokens for the decode sweep (default: %(default)s)",
    )
    sweep.add_argument(
        "--cached-prefix-lens",
        default=",".join(str(n) for n in CACHED_PREFIX_LENS),
        help="comma-separated counts of cached prefix tokens (default: %(default)s)",
    )
    sweep.add_argument(
        "--cached-suffix-lens",
        default=",".join(str(n) for n in CACHED_SUFFIX_LENS),
        help="comma-separated counts of uncached suffix tokens (default: %(default)s)",
    )
    sweep.add_argument(
        "--decode-tokens",
        type=int,
        default=DECODE_TOKENS,
        help="output tokens per decode stream (default: %(default)s)",
    )
    sweep.add_argument(
        "--decode-repeats",
        type=int,
        default=DECODE_REPEATS,
        help="repetitions per decode sweep point (default: %(default)s)",
    )
    sweep.add_argument(
        "--warmup-requests",
        type=int,
        default=0,
        help="discarded warmup requests per role (default: %(default)s)",
    )
    sweep.add_argument(
        "--prefill-repeats",
        type=int,
        default=PREFILL_REPEATS,
        help="repetitions per prefill length (default: %(default)s)",
    )
    sweep.add_argument(
        "--colocated", action="store_true", help="send load to colocated peer engines"
    )
    sweep.add_argument(
        "--neighbour-prefill-rps",
        type=float,
        help="requests per second to each prefill neighbour",
    )
    sweep.add_argument(
        "--neighbour-decode-rps",
        type=float,
        help="requests per second to each decode neighbour",
    )
    sweep.add_argument(
        "--neighbour-prefill-tokens",
        type=int,
        help="input tokens per request to a prefill neighbour",
    )
    sweep.add_argument(
        "--neighbour-decode-input-tokens",
        type=int,
        help="input tokens per request to a decode neighbour",
    )
    sweep.add_argument(
        "--neighbour-decode-output-tokens",
        type=int,
        help="output tokens per request to a decode neighbour",
    )

    refit = verbs.add_parser(
        "refit",
        help="Refit prefill curves from a saved sample sidecar",
        description="Refit prefill curves from saved samples without contacting engines.",
    )
    results.add_format(refit)
    refit.add_argument("--fleet", required=True, help="path to the fleet JSON file")
    refit.add_argument(
        "--samples",
        "--refit-samples",
        dest="samples",
        required=True,
        help="path to the sample sidecar",
    )
    refit.add_argument("--out", required=True, help="output path for the profile store")

    merge = verbs.add_parser(
        "merge",
        help="Merge measured profile stores into one fleet store",
        description="Merge measured profile stores and keep rows for the configured fleet.",
    )
    results.add_format(merge)
    merge.add_argument("--fleet", required=True, help="path to the fleet JSON file")
    merge.add_argument(
        "--store",
        "--merge",
        dest="stores",
        action="append",
        required=True,
        help="path to a measured profile store",
    )
    merge.add_argument("--out", required=True, help="output path for the profile store")

    copy = verbs.add_parser(
        "copy",
        help="Copy one measured profile to another engine of the same generation",
        description="Copy a measured profile from one engine to a matching target engine.",
    )
    results.add_format(copy)
    copy.add_argument("--fleet", required=True, help="path to the fleet JSON file")
    copy.add_argument(
        "--from", dest="copy_from", required=True, metavar="IID", help="source engine ID"
    )
    copy.add_argument(
        "--to", dest="to_engine", required=True, metavar="IID", help="target engine ID"
    )
    copy.add_argument("--out", required=True, help="output path for the profile store")


def _sweep_argv(args: argparse.Namespace) -> list[str]:
    argv = ["--fleet", args.fleet]
    for iid in args.only:
        argv.extend(["--only", iid])
    for flag, attr in (
        ("--out", "out"),
        ("--limits", "limits"),
        ("--router-url", "router_url"),
        ("--observation-timeout-s", "observation_timeout_s"),
        ("--metrics-url", "metrics_url"),
        ("--prefill-lens", "prefill_lens"),
        ("--decode-concurrency", "decode_concurrency"),
        ("--decode-input-lens", "decode_input_lens"),
        ("--cached-prefix-lens", "cached_prefix_lens"),
        ("--cached-suffix-lens", "cached_suffix_lens"),
        ("--decode-tokens", "decode_tokens"),
        ("--decode-repeats", "decode_repeats"),
        ("--warmup-requests", "warmup_requests"),
        ("--prefill-repeats", "prefill_repeats"),
        ("--neighbour-prefill-rps", "neighbour_prefill_rps"),
        ("--neighbour-decode-rps", "neighbour_decode_rps"),
        ("--neighbour-prefill-tokens", "neighbour_prefill_tokens"),
        ("--neighbour-decode-input-tokens", "neighbour_decode_input_tokens"),
        ("--neighbour-decode-output-tokens", "neighbour_decode_output_tokens"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            argv.extend([flag, str(value)])
    if args.no_router:
        argv.append("--no-router")
    if args.overwrite:
        argv.append("--overwrite")
    if args.colocated:
        argv.append("--colocated")
    return argv


def run(args: argparse.Namespace) -> int:
    """Run `narwhal profile` by delegating to `narwhal-profile` and return the exit status."""
    from . import cli as probe_cli

    action = args.profile_action
    results.set_operation(f"profile {action}")
    if action == "sweep":
        return probe_cli._main(_sweep_argv(args))
    if action == "refit":
        return probe_cli._main(
            ["--fleet", args.fleet, "--refit-samples", args.samples, "--out", args.out]
        )
    if action == "merge":
        argv = ["--fleet", args.fleet, "--out", args.out]
        for store in args.stores:
            argv.extend(["--merge", store])
        return probe_cli._main(argv)
    return probe_cli._main(
        [
            "--fleet",
            args.fleet,
            "--copy-from",
            args.copy_from,
            "--only",
            args.to_engine,
            "--out",
            args.out,
        ]
    )
