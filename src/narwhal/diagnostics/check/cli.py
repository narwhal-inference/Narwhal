"""CLI entry point for `narwhal-check` preflight, calibration, KV evidence, and output checks."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from importlib import resources
from pathlib import Path

import httpx

from ... import command_results as results
from ...cli_support import add_tool_metrics_argument, add_version_argument, tool_metrics_url
from ...config import FleetConfig
from ...contracts import manifest
from ...observability.tools import ToolActivity, serve_tool_metrics
from ...profiling.calibration import MIN_SAMPLES_PER_GROUP, write_build_evidence
from ...profiling.probe.calibrate import calibrate
from ...profiling.probe.drain import router_headers
from ...terminal.activity_view import live_activity
from .evidence import verify_directed_kv_evidence
from .output import REQUESTS, OutputCheck
from .preflight import run


def main(argv: list[str] | None = None) -> int:
    """Run `narwhal-check` and return its exit status."""
    return results.invoke("narwhal-check", argv, _main, operation="check")


def build_parser() -> argparse.ArgumentParser:
    """Build the `narwhal-check` argument parser."""
    ap = argparse.ArgumentParser(
        description="Run the preflight gates on the running engines of a fleet and on their "
        "measured profiles. By default, the consume gate probes KV handoffs across every "
        "directed engine pair. Optional flags write or check saved KV evidence, measure "
        "first-token latency per pair, or check routed responses across two engines.",
    )
    add_version_argument(ap)
    results.add_format(ap)
    ap.add_argument(
        "--fleet",
        help="JSON file for the fleet config, required unless you pass --print-example-config or "
        "--print-contract-versions",
    )
    ap.add_argument(
        "--ring",
        action="store_true",
        help="probe a ring of directed pairs covering each engine as producer and consumer "
        "instead of the full mesh",
    )
    ap.add_argument(
        "--calibrate-first-token",
        action="store_true",
        help="measure first-token latency across every directed engine pair and write results to "
        "--calibration-out",
    )
    ap.add_argument(
        "--input-tokens",
        help="comma-separated counts of input tokens for calibration probes. Each count plus 2 "
        "output tokens must fit every engine's context limit",
    )
    ap.add_argument(
        "--samples",
        type=int,
        default=MIN_SAMPLES_PER_GROUP,
        help="number of KV handoffs per pair and input length. A complete calibration "
        f"requires at least {MIN_SAMPLES_PER_GROUP} (default: %(default)s)",
    )
    ap.add_argument(
        "--observation-timeout-s",
        type=float,
        help="first-token timeout in seconds for each calibration probe, above "
        "engine.first_token_timeout_s and at most serving.request_timeout_s",
    )
    ap.add_argument(
        "--calibration-out",
        type=Path,
        help="output JSON path for the first-token calibration file. The target path must not "
        "exist",
    )
    ap.add_argument(
        "--calibration-base",
        type=Path,
        help="calibration file from an earlier run. narwhal-check reuses complete groups for "
        "unchanged engines and measures the rest",
    )
    ap.add_argument(
        "--calibration-builds-into",
        type=Path,
        metavar="FILE",
        help="existing calibration file to update under the builds key, indexed by contract "
        "fingerprint",
    )
    ap.add_argument(
        "--pairs-with",
        metavar="IID",
        help="engine ID for partial calibration. Calibration measures only pairs with this "
        "engine and marks other pairs unmeasured for a later --calibration-base run",
    )
    ap.add_argument(
        "--router-url",
        help="router URL using NARWHAL_ROUTER_TOKEN. Calibration checks that target engines "
        "remain drained or outside the fleet. --check-output sends prompts here",
    )
    ap.add_argument(
        "--check-output",
        action="store_true",
        help=f"send {REQUESTS} coded prompts to one engine and {REQUESTS} through the router "
        "across engine pairs, checking every reply for its code. This mode requires "
        "--router-url, --journal, and first-token calibration",
    )
    ap.add_argument(
        "--journal",
        type=Path,
        help="JSONL request journal for the router at --router-url. --check-output reads it to "
        "check which engines served each request",
    )
    ap.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="number of KV transfer probes per pair. Values below 1 count as 1. "
        "--calibrate-first-token requires 1 (default: %(default)s)",
    )
    ap.add_argument(
        "--no-kv",
        action="store_true",
        help="skip the hca, produce, and consume gates",
    )
    ap.add_argument(
        "--evidence-out",
        type=Path,
        help="output JSON path for directed KV evidence from a full-mesh preflight. The path "
        "must not exist, and the fleet config must define engine_contract (default: none)",
    )
    ap.add_argument(
        "--verify-evidence",
        type=Path,
        help="JSON file of directed KV evidence to check against the fleet, profiles, and "
        "engine processes. The fleet config must define engine_contract. This mode ignores "
        "--ring, --no-kv, and --repeats",
    )
    add_tool_metrics_argument(ap)
    ap.add_argument(
        "--print-example-config",
        action="store_true",
        help="print the example fleet config with comments and exit. This flag overrides "
        "--print-contract-versions",
    )
    ap.add_argument(
        "--print-contract-versions",
        action="store_true",
        help="print JSON versions for every contract that this build reads and writes, and exit",
    )
    return ap


def _main(argv: list[str]) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.print_example_config:
        results.set_operation("print-example-config")
        example = resources.files("narwhal").joinpath("fleet.example.json").read_text()
        results.set_data(json.loads(example))
        print(example, end="")
        return 0
    if args.print_contract_versions:
        results.set_operation("print-contract-versions")
        results.set_data(manifest())
        print(json.dumps(manifest(), indent=2))
        return 0

    if args.fleet is None:
        ap.error("give --fleet")
    if args.calibrate_first_token:
        if args.input_tokens is None or args.observation_timeout_s is None:
            ap.error("calibration requires --input-tokens and --observation-timeout-s")
        if args.calibration_out is None:
            ap.error("calibration requires --calibration-out")
        if args.evidence_out is not None or args.verify_evidence is not None:
            ap.error("calibration is exclusive with directed KV evidence modes")
        if args.ring or args.no_kv or args.repeats != 1:
            ap.error("calibration always probes the full directed mesh with --samples")
    elif args.check_output and (args.router_url is None or args.journal is None):
        ap.error("--check-output requires --router-url and --journal")
    elif (
        args.input_tokens is not None
        or args.calibration_out is not None
        or args.calibration_base is not None
        or args.calibration_builds_into is not None
        or args.pairs_with is not None
        or (args.router_url is not None and not args.check_output)
        or args.observation_timeout_s is not None
        or args.samples != MIN_SAMPLES_PER_GROUP
    ):
        ap.error("calibration options require --calibrate-first-token")
    if args.router_url is not None and not args.router_url.startswith(("http://", "https://")):
        ap.error("--router-url takes an http:// or https:// URL")
    if args.journal is not None and not args.check_output:
        ap.error("--journal requires --check-output")
    if args.check_output and (
        args.calibrate_first_token
        or args.evidence_out is not None
        or args.verify_evidence is not None
        or args.metrics_url is not None
        or args.ring
        or args.no_kv
        or args.repeats != 1
    ):
        ap.error("--check-output accepts only --fleet, --router-url, --journal and --format")
    if args.evidence_out is not None and (args.ring or args.no_kv):
        ap.error("--evidence-out requires the full KV mesh")
    if args.evidence_out is not None and args.verify_evidence is not None:
        ap.error("choose --evidence-out or --verify-evidence")
    if args.metrics_url is not None and args.verify_evidence is not None:
        ap.error("--metrics-url applies only to preflight and calibration")
    if args.evidence_out is not None:
        results.add_artifact("directed_kv_evidence", args.evidence_out)
    metrics_url = tool_metrics_url(ap, args.metrics_url) if args.verify_evidence is None else None
    from ...cli_support import failure

    try:
        cfg = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"load fleet {args.fleet}", exc, 2)
    if results.json_mode():
        results.protect_environment(cfg.engine_api_key_env)
    try:
        if args.check_output:
            results.set_operation("check-output")
            activity = ToolActivity("check-output")
            return asyncio.run(
                OutputCheck(cfg, args.router_url, args.journal, activity=activity).run()
            )
        if args.calibrate_first_token:
            calibration_out = args.calibration_out
            input_tokens = args.input_tokens
            observation_timeout_s = args.observation_timeout_s
            if calibration_out is None or input_tokens is None or observation_timeout_s is None:
                raise ValueError("calibration options are incomplete")
            if args.calibration_builds_into is not None:
                if not args.calibration_builds_into.is_file():
                    raise ValueError(
                        f"--calibration-builds-into {args.calibration_builds_into} does not exist"
                    )
                if args.calibration_builds_into.resolve() == calibration_out.resolve():
                    raise ValueError("--calibration-builds-into must differ from --calibration-out")
                results.add_artifact("calibration_builds_target", args.calibration_builds_into)
            results.set_operation("calibrate-first-token")
            if args.router_url is not None:
                router_headers()
            results.add_artifact("first_token_calibration", calibration_out)
            lengths = tuple(int(part) for part in input_tokens.split(","))
            activity = ToolActivity("calibration")
            with (
                serve_tool_metrics(activity, metrics_url),
                live_activity(activity, title="narwhal check calibrate"),
            ):
                code = asyncio.run(
                    calibrate(
                        cfg,
                        input_tokens=lengths,
                        samples_per_group=args.samples,
                        observation_timeout_s=observation_timeout_s,
                        out=calibration_out,
                        base=args.calibration_base,
                        activity=activity,
                        router_url=args.router_url,
                        pairs_with=args.pairs_with,
                    )
                )
            if code == 0 and args.calibration_builds_into is not None:
                write_build_evidence(
                    args.calibration_builds_into,
                    json.loads(calibration_out.read_text()),
                )
            return code
        if args.verify_evidence is not None:
            results.set_operation("verify-evidence")
            results.add_artifact("directed_kv_evidence", args.verify_evidence)
            problems = asyncio.run(
                verify_directed_kv_evidence(cfg, Path(args.fleet), args.verify_evidence)
            )
            results.set_data({"failed": problems})
            for problem in problems:
                results.record_error("evidence_gate_failed", problem, stage="verify-evidence")
                print(f"  FAIL  {problem}")
            if problems:
                return 1
            print("directed KV evidence matches the current fleet, profiles, and processes")
            return 0
        activity = ToolActivity("preflight")
        with (
            serve_tool_metrics(activity, metrics_url),
            live_activity(activity, title="narwhal check preflight"),
        ):
            return asyncio.run(
                run(
                    cfg,
                    not args.ring,
                    args.no_kv,
                    args.repeats,
                    evidence_out=args.evidence_out,
                    fleet_path=Path(args.fleet),
                    activity=activity,
                )
            )
    except ValueError as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"check fleet {args.fleet}", exc, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"check fleet {args.fleet}", exc, 1)


if __name__ == "__main__":
    sys.exit(main())
