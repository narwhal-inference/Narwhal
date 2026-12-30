"""CLI entry point for `narwhal what-if` in interactive and headless modes."""

from __future__ import annotations

import argparse
import contextlib
import math
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..cli_support import documentation, failure
from ..profiling.card import CardHandoff, ProfileCard, load_profile_card
from ..scheduling.control import SLO
from .cards import BundledCard, list_bundled_cards, load_bundled_card
from .report import FleetTarget, render_markdown_summary, write_fleet_yaml, write_html_report
from .runner import compare_cards, find_min_engines, run_counterfactual, sweep_rate_cliff
from .traces import TRACE_FORMATS, TraceArrival, generate_shape, parse_shape, read_trace
from .tui import WhatIfStudio, _default_bundled, detect_trace_format, discover_workspace

DESCRIPTION = (
    "Replay timestamped traces or synthetic workload shapes against sample-verified profile cards, "
    "compare adaptive role switching with fixed splits, and write a NarwhalFleet file."
)


def add_commands(commands: Any) -> argparse.ArgumentParser:
    """Register the `what-if` subcommand on the root `narwhal` parser."""
    parser: argparse.ArgumentParser = commands.add_parser(
        "what-if",
        help="Replay traces against profile cards and compare adaptive vs. fixed fleet splits",
        description=DESCRIPTION,
        epilog=documentation("reference/cli/what-if.md"),
    )
    configure_parser(parser)
    return parser


def configure_parser(parser: argparse.ArgumentParser) -> None:
    """Add command-line options for `narwhal what-if` to `parser`."""
    results.add_format(parser)
    parser.add_argument(
        "--card",
        help="bundled profile card slug or path to a .card.json file "
        "(default: discovered workspace card or bundled B200 card)",
    )
    parser.add_argument(
        "--list-cards",
        action="store_true",
        help="list bundled profile cards with their hardware, model, and KV bounds and exit",
    )
    parser.add_argument(
        "--trace",
        type=Path,
        help="recorded trace file to replay (journal JSONL, block trace, usage JSONL, or CSV)",
    )
    parser.add_argument(
        "--trace-format",
        choices=("auto", *TRACE_FORMATS),
        default="auto",
        help="format of --trace (default: %(default)s)",
    )
    parser.add_argument(
        "--shape",
        default="phase-shift",
        help="synthetic workload preset, inline phase DSL, or JSON shape file when --trace is "
        "unset (default: %(default)s)",
    )
    parser.add_argument(
        "--engines",
        type=int,
        default=8,
        help="number of engines in the simulated fleet, from 2 to 64 (default: %(default)s)",
    )
    parser.add_argument(
        "--ttft-s",
        type=float,
        default=2.0,
        help="time-to-first-token SLO target in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--tpot-s",
        type=float,
        default=0.045,
        help="time-per-output-token SLO target in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--router-overhead-s",
        type=float,
        default=0.05,
        help="router overhead deducted from the TTFT budget in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--rate-scale",
        type=float,
        default=1.0,
        help="multiplier applied to trace or shape arrival rates (default: %(default)s)",
    )
    parser.add_argument(
        "--window",
        help="source time window in seconds or START..END range to clip arrivals",
    )
    parser.add_argument(
        "--transport",
        choices=("ucx_rdma", "ucx_tcp"),
        help="KV handoff transport override for the card",
    )
    parser.add_argument(
        "--gpu-hour-usd",
        type=float,
        help="hourly cost of one GPU in USD to report USD / 1M goodput tokens",
    )
    parser.add_argument(
        "--find-min-engines",
        action="store_true",
        help="find the smallest engine count meeting --target-attainment",
    )
    parser.add_argument(
        "--strategy",
        choices=("counterfactual", "elastic"),
        default="counterfactual",
        help="simulation strategy: counterfactual (fixed fleet) or elastic (autoscaling pool) "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--min-engines",
        type=int,
        help="minimum engine count for --strategy elastic, from 2 to 64 (default: 2)",
    )
    parser.add_argument(
        "--max-engines",
        type=int,
        default=16,
        help="maximum engine count for --find-min-engines and --strategy elastic "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--boot-latency-s",
        type=float,
        default=60.0,
        help="engine boot latency in seconds for --strategy elastic (default: %(default)s)",
    )
    parser.add_argument(
        "--target-attainment",
        type=float,
        default=0.95,
        help="SLO attainment fraction required by --find-min-engines and --cliff "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--cliff",
        action="store_true",
        help="sweep arrival-rate multipliers and report the highest passing req/s per strategy",
    )
    parser.add_argument(
        "--compare",
        help="comma-separated card slugs or .card.json paths (or all) to compare on equal GPUs",
    )
    parser.add_argument(
        "--total-gpus",
        type=int,
        help="total GPU pool for --compare (default: --engines * card tp_size)",
    )
    parser.add_argument(
        "--html-out",
        type=Path,
        help="output path for a self-contained offline HTML report with inline SVG charts",
    )
    parser.add_argument(
        "--fleet-out",
        type=Path,
        help="output path for a schema-validated NarwhalFleet YAML manifest for the winning "
        "strategy",
    )
    parser.add_argument(
        "--target",
        choices=("kubernetes", "ssh"),
        default="kubernetes",
        help="deployment target for --fleet-out (default: %(default)s)",
    )
    parser.add_argument(
        "--no-interactive",
        action="store_true",
        help="run headless without launching the interactive terminal studio",
    )


def _resolve_card(
    spec: str | None,
    *,
    workspace: Path | None = None,
) -> tuple[str, ProfileCard]:
    if not spec:
        for cpath in discover_workspace(workspace).cards:
            with contextlib.suppress(OSError, ValueError):
                return cpath.stem, load_profile_card(cpath)
        chosen = _default_bundled(list_bundled_cards())
        return chosen.slug, chosen.card
    candidate = Path(spec)
    if candidate.is_file():
        return candidate.stem, load_profile_card(candidate)
    card = load_bundled_card(spec)
    return spec, card


def _apply_transport_override(card: ProfileCard, transport: str | None) -> ProfileCard:
    if not transport:
        return card
    if card.handoff is not None and card.handoff.transport == transport:
        return card
    if transport == "ucx_tcp":
        return replace(
            card,
            handoff=CardHandoff(transport="ucx_tcp", fixed_s=0.006, per_token_s=1.8e-5),
        )
    return replace(
        card,
        handoff=CardHandoff(transport="ucx_rdma", fixed_s=0.0015, per_token_s=1.2e-6),
    )


def _validate_args(args: argparse.Namespace) -> SLO:
    if not (2 <= args.engines <= 64):
        raise ValueError("--engines must lie between 2 and 64")
    if not (math.isfinite(args.ttft_s) and args.ttft_s > 0.0):
        raise ValueError("--ttft-s must be a positive finite number")
    if not (math.isfinite(args.tpot_s) and args.tpot_s > 0.0):
        raise ValueError("--tpot-s must be a positive finite number")
    if not (math.isfinite(args.router_overhead_s) and args.router_overhead_s >= 0.0):
        raise ValueError("--router-overhead-s must be a nonnegative finite number")
    if not (math.isfinite(args.rate_scale) and args.rate_scale > 0.0):
        raise ValueError("--rate-scale must be a positive finite number")
    if args.gpu_hour_usd is not None and not (
        math.isfinite(args.gpu_hour_usd) and args.gpu_hour_usd > 0.0
    ):
        raise ValueError("--gpu-hour-usd must be a positive finite number")
    if not (0.0 < args.target_attainment <= 1.0):
        raise ValueError("--target-attainment must lie in (0.0, 1.0]")
    if args.max_engines < 2 or args.max_engines > 64:
        raise ValueError("--max-engines must lie between 2 and 64")
    if args.min_engines is not None and (args.min_engines < 2 or args.min_engines > 64):
        raise ValueError("--min-engines must lie between 2 and 64")
    if not (math.isfinite(args.boot_latency_s) and args.boot_latency_s >= 0.0):
        raise ValueError("--boot-latency-s must be a nonnegative finite number")
    sweep_modes = sum(bool(flag) for flag in (args.compare, args.find_min_engines, args.cliff))
    if sweep_modes > 1:
        raise ValueError("--compare, --find-min-engines, and --cliff are mutually exclusive")
    if args.strategy == "elastic":
        if sweep_modes > 0:
            raise ValueError(
                "--strategy elastic cannot combine with --compare, --find-min-engines, or --cliff"
            )
        eff_min = 2 if args.min_engines is None else args.min_engines
        if eff_min > args.engines:
            raise ValueError("--min-engines must not exceed --engines when --strategy elastic")
        if args.max_engines < args.engines:
            raise ValueError("--max-engines must be at least --engines when --strategy elastic")
        if eff_min > args.max_engines:
            raise ValueError("--min-engines must not exceed --max-engines")
    if args.fleet_out is not None and (args.compare or args.cliff):
        raise ValueError("--fleet-out cannot combine with --compare or --cliff")
    if args.html_out is not None and sweep_modes > 0:
        raise ValueError("--html-out cannot combine with --compare, --find-min-engines, or --cliff")
    if args.fleet_out is not None and args.fleet_out.exists():
        raise FileExistsError(f"fleet output path already exists: {args.fleet_out}")
    return SLO(
        ttft_s=float(args.ttft_s),
        tpot_s=float(args.tpot_s),
        router_overhead_s=float(args.router_overhead_s),
    )


def _load_cli_arrivals(
    args: argparse.Namespace,
    card: ProfileCard,
) -> tuple[tuple[TraceArrival, ...], str]:
    block_sz = max(1, card.environment.block_size)
    raw_pblock = card.samples.get("prefill_block_tokens")
    if isinstance(raw_pblock, int) and not isinstance(raw_pblock, bool):
        block_sz = max(block_sz, raw_pblock)

    if args.trace is not None:
        if not args.trace.is_file():
            raise FileNotFoundError(f"trace file not found: {args.trace}")
        fmt = (
            detect_trace_format(args.trace)
            if args.trace_format == "auto"
            else str(args.trace_format)
        )
        arrivals = tuple(
            read_trace(
                args.trace,
                fmt,
                block_size=block_sz,
                rate_scale=args.rate_scale,
                window=args.window,
            )
        )
        return arrivals, f"{args.trace.name} ({fmt})"

    shape = parse_shape(args.shape)
    arrivals = tuple(
        generate_shape(
            shape,
            block_size=block_sz,
            rate_scale=args.rate_scale,
            window=args.window,
        )
    )
    return arrivals, str(args.shape)


def _should_run_interactive(args: argparse.Namespace) -> bool:
    if (
        results.json_mode()
        or args.no_interactive
        or args.list_cards
        or args.find_min_engines
        or args.cliff
        or args.compare
        or args.strategy == "elastic"
        or args.html_out is not None
        or args.fleet_out is not None
    ):
        return False
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _run_list_cards() -> int:
    cards = list_bundled_cards()
    rows = [entry.to_dict() for entry in cards]
    results.set_data({"cards": rows})
    if results.json_mode():
        return 0
    print(f"{'SLUG':<42} {'GPU':<12} {'TP':>2}  {'BACKEND':<8} {'MODEL'}")
    for row in rows:
        print(
            f"{row['slug']:<42} {row['gpu_model']:<12} {row['tp_size']:>2}  "
            f"{row['backend']:<8} {row['model']}"
        )
    return 0


def run(args: argparse.Namespace) -> int:
    """Run `narwhal what-if` and return its exit code."""
    results.set_operation("what-if")
    try:
        if args.list_cards:
            return _run_list_cards()

        slo = _validate_args(args)

        if _should_run_interactive(args):
            zero_arg = args.card is None and args.trace is None and args.shape == "phase-shift"
            explicit_card: ProfileCard | None = None
            explicit_slug: str | None = None
            if args.card is not None:
                explicit_slug, explicit_card = _resolve_card(args.card)
                explicit_card = _apply_transport_override(explicit_card, args.transport)
            studio = WhatIfStudio(
                card=explicit_card,
                card_slug=explicit_slug,
                trace_path=args.trace,
                trace_format=args.trace_format,
                shape_spec=args.shape,
                num_engines=args.engines,
                slo=slo,
                rate_scale=args.rate_scale,
                gpu_hour_usd=args.gpu_hour_usd,
                fleet_target=args.target,
                start_in_picker=zero_arg,
            )
            if args.card is None and args.transport:
                studio.card = _apply_transport_override(studio.card, args.transport)
                studio._native_handoff = studio.card.handoff
            rep = studio.run()
            results.set_data(rep.to_document(include_timelines=False))
            return 0

        slug, card = _resolve_card(args.card)
        card = _apply_transport_override(card, args.transport)
        arrivals, trace_label = _load_cli_arrivals(args, card)

        if args.compare:
            raw_tokens = [tok.strip() for tok in str(args.compare).split(",") if tok.strip()]
            compare_items: list[ProfileCard | BundledCard | tuple[str, ProfileCard]]
            if raw_tokens == ["all"]:
                compare_items = list(list_bundled_cards())
                skip_incompat = True
            else:
                compare_items = [_resolve_card(tok) for tok in raw_tokens]
                skip_incompat = False
            total_gpus = (
                args.total_gpus
                if args.total_gpus is not None
                else args.engines * card.environment.tp_size
            )
            cmp_res = compare_cards(
                compare_items,
                arrivals,
                slo=slo,
                total_gpus=total_gpus,
                gpu_hour_usd=args.gpu_hour_usd,
                skip_incompatible=skip_incompat,
            )
            doc = cmp_res.to_document()
            results.set_data(doc)
            if not results.json_mode():
                print(
                    f"Equal-GPU comparison ({total_gpus} GPUs): winner {cmp_res.winner.slug} "
                    f"({cmp_res.winner.winner.attainment * 100.0:.1f}% SLO)"
                )
                for entry in cmp_res.entries:
                    print(
                        f"  {entry.slug:<42} {entry.num_engines}xTP{entry.tp_size}  "
                        f"SLO {entry.winner.attainment * 100.0:5.1f}%  "
                        f"{entry.winner.goodput_tokens_per_gpu_s:7.1f} tok/GPU/s"
                    )
            return 0

        if args.find_min_engines:
            min_e = min(2, args.max_engines)
            sizing = find_min_engines(
                card,
                arrivals,
                slo=slo,
                target_attainment=args.target_attainment,
                min_engines=min_e,
                max_engines=args.max_engines,
                gpu_hour_usd=args.gpu_hour_usd,
                card_slug=slug,
            )
            doc = sizing.to_document()
            results.set_data(doc)
            if args.fleet_out is not None and sizing.recommended is not None:
                results.add_artifact("fleet_yaml", args.fleet_out)
                tgt: FleetTarget = "ssh" if args.target == "ssh" else "kubernetes"
                write_fleet_yaml(
                    sizing.recommended,
                    args.fleet_out,
                    card=card,
                    slo=slo,
                    target=tgt,
                    overwrite=False,
                )
            if not results.json_mode():
                if sizing.recommended_engines is None:
                    print(
                        f"No engine count up to {args.max_engines} reached "
                        f"{args.target_attainment * 100.0:.1f}% SLO attainment."
                    )
                else:
                    print(
                        f"Recommended minimum fleet: {sizing.recommended_engines} engines "
                        f"({sizing.recommended_gpus} GPUs)"
                    )
            return 0

        if args.cliff:
            cliff = sweep_rate_cliff(
                card,
                arrivals,
                slo=slo,
                num_engines=args.engines,
                target_attainment=args.target_attainment,
                gpu_hour_usd=args.gpu_hour_usd,
                card_slug=slug,
            )
            doc = cliff.to_document()
            results.set_data(doc)
            if not results.json_mode():
                print(
                    f"Rate-cliff sweep ({args.engines} engines, "
                    f"target {args.target_attainment * 100.0:.1f}% SLO):"
                )
                for sid, rps in cliff.cliff_rps.items():
                    rps_txt = "none" if rps is None else f"{rps:.2f} req/s"
                    print(f"  {sid:<28} {rps_txt}")
            return 0

        report = run_counterfactual(
            card,
            arrivals,
            slo=slo,
            num_engines=args.engines,
            include_elastic=args.strategy == "elastic",
            min_engines=args.min_engines,
            max_engines=args.max_engines if args.strategy == "elastic" else None,
            boot_latency_s=args.boot_latency_s,
            gpu_hour_usd=args.gpu_hour_usd,
            card_slug=slug,
            trace_label=trace_label,
        )
        fleet_tgt: FleetTarget = "ssh" if args.target == "ssh" else "kubernetes"
        if args.fleet_out is not None:
            results.add_artifact("fleet_yaml", args.fleet_out)
            write_fleet_yaml(
                report,
                args.fleet_out,
                card=card,
                slo=slo,
                target=fleet_tgt,
                overwrite=False,
            )
        if args.html_out is not None:
            results.add_artifact("html_report", args.html_out)
            write_html_report(
                report,
                args.html_out,
                card=card,
                target=fleet_tgt,
                overwrite=True,
            )

        doc = report.to_document(include_timelines=False)
        results.set_data(doc)
        if not results.json_mode():
            print(render_markdown_summary(report), end="")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", "what-if", exc, 2)


def main(argv: list[str] | None = None) -> int:
    """Run `narwhal what-if` from `python -m narwhal.simulation.cli`."""
    parser = argparse.ArgumentParser(prog="narwhal what-if", description=DESCRIPTION)
    configure_parser(parser)
    return results.invoke(
        "narwhal",
        argv,
        lambda parsed_argv: run(parser.parse_args(parsed_argv)),
        operation="what-if",
        capture_child_stdout=False,
    )


if __name__ == "__main__":
    raise SystemExit(main())
