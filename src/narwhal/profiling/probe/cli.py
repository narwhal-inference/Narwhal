"""Command line of narwhal-profile."""

from __future__ import annotations

import argparse
import asyncio
import math
from pathlib import Path

import httpx

from ... import command_results as results
from ...cli_support import (
    add_tool_metrics_argument,
    add_version_argument,
    failure,
    tool_metrics_url,
)
from ...config import FleetConfig
from ...observability.tools import ToolActivity, serve_tool_metrics
from ...terminal.activity_view import live_activity
from ..card import ProfileCard, export_profile_card, load_fleet_for_card, verify_profile_card
from ..fitting import cached_fit_possible
from .drain import router_headers
from .fleet import run
from .neighbours import ColocatedWorkload
from .offline import copy_profile, merge_profiles, refit_saved_prefill
from .sweep import (
    CACHED_PREFIX_LENS,
    CACHED_SUFFIX_LENS,
    DECODE_CONCURRENCY,
    DECODE_INPUT_LENS,
    DECODE_REPEATS,
    DECODE_TOKENS,
    PREFILL_LENS,
    PREFILL_REPEATS,
    Sweep,
    warm_cases,
)


def _int_list(text: str) -> tuple[int, ...]:
    return tuple(int(item) for item in text.split(",") if item.strip())


def main(argv: list[str] | None = None) -> int:
    """Run narwhal-profile and return its exit status."""
    return results.invoke("narwhal-profile", argv, _main, operation="profile")


def _main(argv: list[str]) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    card_overrides = {
        key: value
        for key, value in (
            ("model", args.model),
            ("gpu_model", args.gpu_model),
            ("gpu_memory_gib", args.gpu_memory_gib),
            ("driver_version", args.driver_version),
            ("kv_bytes_per_token", args.kv_bytes_per_token),
        )
        if value is not None
    }
    if card_overrides and args.export_card is None:
        ap.error("card environment options require --export-card")
    if args.verify_card is not None:
        if (
            args.export_card is not None
            or args.merge
            or args.refit_samples is not None
            or args.copy_from is not None
            or args.out is not None
            or args.only
            or args.overwrite
            or args.limits is not None
            or args.colocated
            or args.router_url is not None
            or args.no_router
            or args.metrics_url is not None
            or args.observation_timeout_s is not None
        ):
            ap.error("--verify-card cannot combine with profiling or export options")
        results.set_operation("verify-card")
        results.add_artifact("profile_card", args.verify_card)
        try:
            verified = verify_profile_card(args.verify_card)
        except (OSError, ValueError) as exc:
            if results.json_mode():
                raise
            return failure("narwhal-profile", f"verify card {args.verify_card}", exc, 2)
        results.set_data(_card_data(verified))
        print(f"verified profile card {args.verify_card}")
        return 0
    if args.fleet is None:
        ap.error("the following arguments are required: --fleet")
    live = (
        not args.merge
        and args.refit_samples is None
        and args.copy_from is None
        and args.export_card is None
    )
    if args.observation_timeout_s is not None and (
        not math.isfinite(args.observation_timeout_s) or args.observation_timeout_s <= 0
    ):
        ap.error("--observation-timeout-s must be finite and positive")
    if args.observation_timeout_s is not None and not live:
        ap.error("--observation-timeout-s applies only to live profiling")
    if (args.router_url is not None or args.no_router) and not live:
        ap.error("--router-url and --no-router apply only to live profiling")
    if args.router_url is not None and not args.router_url.startswith(("http://", "https://")):
        ap.error("--router-url takes an http:// or https:// URL")
    if args.metrics_url is not None and not live:
        ap.error("--metrics-url applies only to live profiling")
    metrics_url = tool_metrics_url(ap, args.metrics_url) if live else None
    try:
        cfg = (
            load_fleet_for_card(args.fleet)
            if args.export_card is not None
            else FleetConfig.load(args.fleet)
        )
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"load fleet {args.fleet}", exc, 2)
    if args.out is not None and live:
        if args.overwrite:
            ap.error("--out takes a fresh path; drop --overwrite")
        cfg.profiles_path = args.out
    if results.json_mode():
        _record_request(args, cfg)
    if args.export_card is not None:
        if (
            args.merge
            or args.refit_samples is not None
            or args.copy_from is not None
            or args.out is not None
            or args.overwrite
            or args.limits is not None
            or args.colocated
        ):
            ap.error(
                "--export-card cannot combine with --out, --overwrite, --limits, --colocated, "
                "--merge, --refit-samples or --copy-from"
            )
        if len(args.only) > 1:
            ap.error("--export-card takes at most one --only engine")
        if args.export_card.resolve() == Path(args.fleet).resolve() or (
            args.export_card.exists() and args.export_card.samefile(args.fleet)
        ):
            ap.error("profile card must not replace the fleet config")
        try:
            exported = export_profile_card(
                cfg.profiles_path,
                args.export_card,
                fleet=Path(args.fleet),
                cfg=cfg,
                engine_id=args.only[0] if args.only else None,
                **card_overrides,
            )
        except (OSError, ValueError) as exc:
            if results.json_mode():
                raise
            return failure("narwhal-profile", f"export card {args.export_card}", exc, 2)
        results.set_data(_card_data(exported))
        print(f"exported profile card to {args.export_card}")
        return 0
    if any(
        path.resolve() == Path(args.fleet).resolve()
        or (path.exists() and path.samefile(args.fleet))
        for path in (cfg.profiles_path, cfg.profiles_path.with_suffix(".samples.json"))
    ):
        ap.error("profile outputs must not replace the fleet config")
    sweep = _sweep(ap, args)
    colocated_workload = _colocated_workload(ap, args)
    try:
        if args.router_url is not None:
            router_headers()
        if args.copy_from is not None:
            if args.merge or args.refit_samples is not None or args.overwrite:
                ap.error("--copy-from cannot combine with --merge, --refit-samples or --overwrite")
            if args.out is None or len(args.only) != 1:
                ap.error("--copy-from requires --out and one --only engine")
            return asyncio.run(copy_profile(cfg, args.copy_from, args.only[0], args.out))
        if args.merge:
            if args.refit_samples is not None or args.out is None or args.only or args.overwrite:
                ap.error("--merge requires --out and cannot combine with refit, only, or overwrite")
            return merge_profiles(args.merge, args.out, {engine.iid for engine in cfg.engines})
        if args.refit_samples is not None:
            if args.out is None or args.only:
                ap.error("--refit-samples requires --out and a complete fleet selection")
            return refit_saved_prefill(
                args.refit_samples, args.out, {engine.iid for engine in cfg.engines}
            )
        activity = ToolActivity("profiling")
        with (
            serve_tool_metrics(activity, metrics_url),
            live_activity(activity, title="narwhal profile sweep"),
        ):
            return asyncio.run(
                run(
                    cfg,
                    set(args.only) or None,
                    sweep,
                    overwrite=args.overwrite,
                    limits_path=args.limits,
                    colocated_workload=colocated_workload,
                    observation_timeout_s=args.observation_timeout_s,
                    activity=activity,
                    router_url=args.router_url,
                    no_router=args.no_router,
                )
            )
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"profile fleet {args.fleet}", exc, 2)
    except (RuntimeError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"profile fleet {args.fleet}", exc, 1)


def build_parser() -> argparse.ArgumentParser:
    """Parser of narwhal-profile."""
    ap = argparse.ArgumentParser(
        description="Measure the prefill and decode curves of running engines and write a "
        "profile for each to the profiles.path of the fleet config. With --refit-samples, refit "
        "the prefill curves from saved samples. With --merge, combine measured profile stores. "
        "With --copy-from, copy a measured profile to an engine of the same generation. Each "
        "mode also writes a .samples.json sidecar beside the profile store.",
    )
    add_version_argument(ap)
    add_tool_metrics_argument(ap)
    results.add_format(ap)
    ap.add_argument(
        "--fleet",
        help="fleet config JSON file. Required unless --verify-card is given",
    )
    ap.add_argument(
        "--export-card",
        type=Path,
        help="profile card path to write from one measured, non-colocated profile in "
        "profiles.path and its sample sidecar. The path must not exist",
    )
    ap.add_argument(
        "--verify-card",
        type=Path,
        help="profile card file to verify from its raw samples on CPU without a fleet config",
    )
    ap.add_argument(
        "--model",
        help="public model identifier recorded by --export-card "
        "(default: normalized model of the fleet config)",
    )
    ap.add_argument(
        "--gpu-model",
        help="GPU model name recorded by --export-card "
        "(default: hardware.accelerator of the fleet config)",
    )
    ap.add_argument(
        "--gpu-memory-gib",
        type=float,
        help="per-GPU memory in GiB recorded by --export-card "
        "(default: known size of the GPU model)",
    )
    ap.add_argument(
        "--driver-version",
        help="GPU driver version recorded by --export-card "
        "(default: discovered host driver or unknown)",
    )
    ap.add_argument(
        "--kv-bytes-per-token",
        type=int,
        help="KV cache bytes per token recorded by --export-card "
        "(default: derived from model config or engine contract)",
    )
    ap.add_argument(
        "--only",
        action="append",
        default=[],
        help="ID of an engine to profile. Repeat the option to select more engines (default: every "
        "engine of the fleet)",
    )
    ap.add_argument(
        "--refit-samples",
        type=Path,
        help="sample sidecar that covers every engine of the fleet. The command refits the "
        "prefill curves from it, keeps the decode fits and writes the profiles to --out. Cannot "
        "be combined with --only, --merge or --copy-from",
    )
    ap.add_argument(
        "--merge",
        type=Path,
        action="append",
        default=[],
        help="measured profile store with a sample sidecar. Repeat to merge stores, "
        "with later stores taking precedence for the same engine variant. Writes rows "
        "for fleet engines only to --out",
    )
    ap.add_argument(
        "--copy-from",
        metavar="IID",
        help="engine ID with a measured profile in profiles.path to copy to --only and "
        "write to --out. Both engines must attest the same generation and KV capacity",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help="profile store path to write. The path must not exist. Required with "
        "--refit-samples, --merge and --copy-from. The command writes the sample sidecar to the "
        "same path with the suffix .samples.json (default: profiles.path of the fleet config)",
    )
    ap.add_argument(
        "--limits",
        type=Path,
        help="profiling limits file listing max_num_seqs for every fleet engine. A live "
        "sweep drops the decode concurrency points above the limit of an engine and adds that "
        "limit as a point (default: no limit)",
    )
    router = ap.add_mutually_exclusive_group()
    router.add_argument(
        "--router-url",
        help="router URL. Queries /narwhal/engines and /narwhal/lifecycle with "
        "NARWHAL_ROUTER_TOKEN and fails unless profiled engines are drained or outside the fleet",
    )
    router.add_argument(
        "--no-router",
        action="store_true",
        help="declare that no router serves the engines of the fleet. Applies to a sweep with "
        "--only that switches engine roles",
    )
    ap.add_argument(
        "--observation-timeout-s",
        type=float,
        help="HTTP timeout in seconds of the health, tokenization, prefill, decode, metrics and "
        "generation requests of a live sweep (default: the built-in limit of each request)",
    )
    ap.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the profile store and the sample sidecar of a live sweep. With --only, the "
        "new store has the profiles of the selected engines only",
    )
    ap.add_argument(
        "--prefill-lens",
        default=",".join(str(n) for n in PREFILL_LENS),
        help="comma-separated input token counts of the prefill sweep. The sweep needs at least "
        "three distinct counts below the live max_model_len of each engine "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--decode-concurrency",
        default=",".join(str(n) for n in DECODE_CONCURRENCY),
        help="comma-separated counts of simultaneous decode streams. The sweep needs at least "
        "two distinct counts within each engine's --limits value (or a lower limit that "
        "narwhal-profile reads from attestation) "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--decode-input-lens",
        default=",".join(str(n) for n in DECODE_INPUT_LENS),
        help="comma-separated input token counts of the decode sweep. The sweep needs at least "
        "two distinct counts that leave room for --decode-tokens below the live max_model_len "
        "of each engine (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-prefix-lens",
        default=",".join(str(n) for n in CACHED_PREFIX_LENS),
        help="comma-separated cached prefix token counts of the warm prefill sweep. The sweep "
        "needs at least two distinct counts, and at least five prefix and suffix cases with "
        "--cached-suffix-lens (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-suffix-lens",
        default=",".join(str(n) for n in CACHED_SUFFIX_LENS),
        help="comma-separated uncached suffix token counts of the warm prefill sweep. The sweep "
        "needs at least two distinct counts (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-tokens",
        type=int,
        default=DECODE_TOKENS,
        help="output tokens of each decode stream, at least 3 (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-repeats",
        type=int,
        default=DECODE_REPEATS,
        help="repetitions of each decode input length and concurrency point, at least 1. The "
        "fit uses their median (default: %(default)s)",
    )
    ap.add_argument(
        "--warmup-requests",
        type=int,
        default=0,
        help="discarded requests that each engine serves in each role before its sweep, at "
        "least 0 (default: %(default)s)",
    )
    ap.add_argument(
        "--prefill-repeats",
        type=int,
        default=PREFILL_REPEATS,
        help="repetitions of each prefill length, at least 3. The fit uses their median "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--colocated",
        action="store_true",
        help="send load to peer engines in each profiled engine's shared_device group "
        "engine during the live sweep. Requires the five --neighbour-* options",
    )
    ap.add_argument(
        "--neighbour-prefill-rps",
        type=float,
        help="requests per second to each prefill neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-rps",
        type=float,
        help="requests per second to each decode neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-prefill-tokens",
        type=int,
        help="input tokens of each request to a prefill neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-input-tokens",
        type=int,
        help="input tokens of each request to a decode neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-output-tokens",
        type=int,
        help="output tokens of each request to a decode neighbour. Input plus output tokens fit "
        "the live max_model_len of the neighbour. Required with --colocated",
    )
    return ap


def _card_data(card: ProfileCard) -> dict[str, object]:
    env = card.environment
    return {
        "gpu_model": env.gpu_model,
        "backend": env.backend,
        "connector": env.connector,
        "model": env.model,
        "tp_size": env.tp_size,
    }


def _record_request(args: argparse.Namespace, cfg: FleetConfig) -> None:
    results.protect_environment(cfg.engine_api_key_env)
    if args.export_card is not None:
        results.set_operation("export-card")
        results.add_artifact("profile_card", args.export_card)
        return
    results.set_operation(
        "merge"
        if args.merge
        else "refit"
        if args.refit_samples
        else "copy"
        if args.copy_from
        else "profile"
    )
    output_path = args.out or cfg.profiles_path
    results.add_artifact("profiles", output_path)
    results.add_artifact("profile_samples", output_path.with_suffix(".samples.json"))
    results.set_data(
        {
            "engines": [
                engine.iid for engine in cfg.engines if not args.only or engine.iid in args.only
            ]
        }
    )


def _sweep(ap: argparse.ArgumentParser, args: argparse.Namespace) -> Sweep:
    try:
        sweep = Sweep(
            prefill_lens=_int_list(args.prefill_lens),
            decode_concurrency=_int_list(args.decode_concurrency),
            decode_input_lens=_int_list(args.decode_input_lens),
            decode_tokens=args.decode_tokens,
            decode_repeats=args.decode_repeats,
            prefill_repeats=args.prefill_repeats,
            cached_prefix_lens=_int_list(args.cached_prefix_lens),
            cached_suffix_lens=_int_list(args.cached_suffix_lens),
            warmup_requests=args.warmup_requests,
        )
    except ValueError:
        ap.error(
            "--prefill-lens, --decode-input-lens, --decode-concurrency, --cached-prefix-lens "
            "and --cached-suffix-lens take comma-separated integers"
        )
    if not cached_fit_possible(warm_cases(sweep)):
        ap.error(
            "the warm prefill fit needs two distinct prefix lengths, two distinct suffix "
            "lengths and at least five prefix and suffix cases"
        )
    if any(value <= 0 for value in (*sweep.cached_prefix_lens, *sweep.cached_suffix_lens)):
        ap.error("cached prefix and suffix lengths must be positive")
    if len(set(sweep.prefill_lens)) < 3:
        ap.error("the sweep needs at least three distinct prefill lengths")
    if sweep.warmup_requests < 0:
        ap.error("--warmup-requests must be at least 0")
    if len(set(sweep.decode_input_lens)) < 2 or len(set(sweep.decode_concurrency)) < 2:
        ap.error(
            "the decode fit needs two distinct input lengths and two distinct concurrency steps"
        )
    if any(value <= 0 for value in (*sweep.prefill_lens, *sweep.decode_input_lens)):
        ap.error("profile lengths must be positive")
    if any(value < 1 for value in sweep.decode_concurrency):
        ap.error("decode concurrency must be at least 1")
    if sweep.decode_tokens < 3 or sweep.prefill_repeats < 3 or sweep.decode_repeats < 1:
        ap.error(
            "--decode-tokens needs at least 3 (two intervals need three tokens); "
            "--prefill-repeats at least 3 for a repeat median; --decode-repeats at least 1"
        )
    return sweep


def _colocated_workload(
    ap: argparse.ArgumentParser, args: argparse.Namespace
) -> ColocatedWorkload | None:
    neighbour_values = (
        args.neighbour_prefill_rps,
        args.neighbour_decode_rps,
        args.neighbour_prefill_tokens,
        args.neighbour_decode_input_tokens,
        args.neighbour_decode_output_tokens,
    )
    if args.colocated:
        if any(
            value is None or not math.isfinite(value) or value <= 0 for value in neighbour_values
        ):
            ap.error("--colocated requires positive neighbour rates and token lengths")
        if any(type(value) is not int for value in neighbour_values[2:]):
            ap.error("neighbour token lengths must be integers")
        colocated_workload = ColocatedWorkload(*neighbour_values)
    else:
        if any(value is not None for value in neighbour_values):
            ap.error("neighbour load options require --colocated")
        colocated_workload = None
    return colocated_workload


if __name__ == "__main__":
    raise SystemExit(main())
