"""CLI subcommands for `narwhal trial` (`prepare` and `run`) backed by `load_trial`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .. import backends
from .. import command_results as results
from ..cli_support import documentation, failure
from ..files import digest as file_digest
from ..observability.tools import ToolActivity
from ..redaction import credential_field, credential_name
from ..terminal.activity_view import live_activity
from ..terminal.console import render_console
from . import load_trial, target_infer
from .spec import fleet_spec


def _pick_ready_socket(sockets: Mapping[str, Path], timeout_s: float) -> str:
    """Select the first forwarded URL that returns HTTP 200 on `/ready`, or the first URL."""
    probe_timeout = min(timeout_s, 10.0)
    urls = list(sockets)
    for url in urls:
        transport = httpx.HTTPTransport(uds=os.fspath(sockets[url]))
        try:
            with httpx.Client(
                transport=transport, timeout=probe_timeout, trust_env=False
            ) as probe_client:
                if probe_client.get(url.rstrip("/") + "/ready").status_code == 200:
                    return url
        except httpx.HTTPError:
            continue
    return urls[0]


def add_commands(commands: Any) -> None:
    """Register `narwhal trial` and its `prepare` and `run` subcommands."""
    trial = commands.add_parser(
        "trial",
        help="Prepare synthetic workloads and run capacity trials against a router",
        description="Prepare synthetic workloads and run SLO-attainment trials against a router.",
        epilog=documentation("reference/cli/trial.md"),
    )
    verbs = trial.add_subparsers(dest="trial_action", required=True)

    prepare = verbs.add_parser(
        "prepare",
        help="Generate a synthetic workload file from the router's served model",
        description="Fetch a seed completion and write workload.json and seed-response.json.",
    )
    _common_options(prepare)
    prepare.add_argument(
        "--input-tokens",
        type=int,
        default=8192,
        help="prompt tokens per request (default: %(default)s)",
    )
    prepare.add_argument(
        "--output-tokens",
        type=int,
        default=128,
        help="output tokens per request (default: %(default)s)",
    )
    prepare.add_argument(
        "--seed",
        type=int,
        default=1729,
        help="random seed for workload prompts (default: %(default)s)",
    )
    prepare.add_argument(
        "--prefix-tokens",
        type=int,
        help="shared-prefix length in tokens (requires --families)",
    )
    prepare.add_argument(
        "--families",
        type=int,
        help="number of distinct shared-prefix families (requires --prefix-tokens)",
    )

    run_cmd = verbs.add_parser(
        "run",
        help="Send a prepared workload at a fixed rate and measure SLO attainment",
        description="Send a prepared workload through a router at a fixed rate and report SLO "
        "attainment.",
    )
    _common_options(run_cmd)
    run_cmd.add_argument(
        "--workload", type=Path, required=True, help="path to workload.json from prepare"
    )
    run_cmd.add_argument(
        "--router-token-env",
        help="environment variable that holds the router control token",
    )
    run_cmd.add_argument(
        "--state-base",
        help="HTTP origin for /narwhal/state when --base uses a load balancer",
    )
    run_cmd.add_argument(
        "--state-socket",
        type=Path,
        help="Unix socket for /narwhal/state when --unix-socket uses a load balancer",
    )
    run_cmd.add_argument("--expected-model", help="served model name that the workload must match")
    run_cmd.add_argument(
        "--run-seed",
        type=int,
        default=0,
        help="per-run seed for shared-prefix suffixes (default: %(default)s)",
    )
    run_cmd.add_argument(
        "--rate",
        type=float,
        default=0.5,
        help="requests sent per second (default: %(default)s)",
    )
    run_cmd.add_argument(
        "--requests",
        type=int,
        default=200,
        help="number of requests to send (default: %(default)s)",
    )
    run_cmd.add_argument(
        "--ttft", type=float, default=2.0, help="TTFT budget in seconds (default: %(default)s)"
    )
    run_cmd.add_argument(
        "--tpot", type=float, default=0.0333, help="TPOT budget in seconds (default: %(default)s)"
    )
    run_cmd.add_argument(
        "--attainment",
        type=float,
        default=0.95,
        help="fraction of requests that must meet --ttft and --tpot (default: %(default)s)",
    )
    run_cmd.add_argument(
        "--max-inflight",
        type=int,
        default=64,
        help="maximum concurrent requests in flight (default: %(default)s)",
    )
    run_cmd.add_argument(
        "--max-lag",
        type=float,
        default=0.05,
        help="maximum start lag in seconds after scheduled time (default: %(default)s)",
    )


def _common_options(parser: argparse.ArgumentParser) -> None:
    results.add_format(parser)
    parser.add_argument("--base", help="router HTTP origin")
    parser.add_argument("--unix-socket", type=Path, help="Unix socket for router requests")
    parser.add_argument(
        "--fleet", type=Path, help="NarwhalFleet YAML file used to resolve router settings"
    )
    parser.add_argument(
        "--run", type=Path, help="local or SSH run directory used to resolve router settings"
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="new output directory that must not exist yet"
    )
    parser.add_argument(
        "--api-key-env", help="environment variable that holds the request bearer token"
    )
    parser.add_argument(
        "--backend",
        choices=backends.names(),
        help="engine backend (default: backend from --fleet or local template)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="timeout in seconds per request and drain wait (default: %(default)s)",
    )


def _wire_local(root: Path, args: argparse.Namespace) -> tuple[str, str, dict[str, str] | None]:
    from ..dev import launch as dev_launch
    from ..dev import lifecycle

    resolved = root.resolve()
    config = lifecycle.instance(resolved)
    base = str(config["router_url"]).rstrip("/")
    template_path = resolved / "template.json"
    backend = args.backend
    if backend is None and template_path.is_file():
        template = json.loads(template_path.read_text(encoding="utf-8"))
        backend = str((template.get("runtime") or {}).get("backend") or backends.DEFAULT_BACKEND)
    token = dev_launch.router_token(resolved)
    router_headers = {"authorization": f"Bearer {token}"} if token else None
    return base, backend or backends.DEFAULT_BACKEND, router_headers


def _resolve_connection(
    args: argparse.Namespace, stack: contextlib.ExitStack
) -> tuple[str, Path | None, str | None, Path | None, dict[str, str], dict[str, str] | None, str]:
    api_headers: dict[str, str] = {}
    if args.api_key_env:
        token = os.environ.get(args.api_key_env)
        if not token:
            raise ValueError(f"environment variable {args.api_key_env} is unset or empty")
        api_headers["authorization"] = "Bearer " + token

    router_headers: dict[str, str] | None = None
    router_env = getattr(args, "router_token_env", None)
    if router_env:
        token = os.environ.get(router_env)
        if not token:
            raise ValueError(f"environment variable {router_env} is unset or empty")
        router_headers = {"authorization": "Bearer " + token}

    backend = args.backend or backends.DEFAULT_BACKEND
    if getattr(args, "api_key_env", None):
        results.protect_environment(args.api_key_env)
    if getattr(args, "router_token_env", None):
        results.protect_environment(args.router_token_env)
    base = args.base.rstrip("/") if args.base else None
    unix_socket = args.unix_socket
    state_base = getattr(args, "state_base", None)
    state_socket = getattr(args, "state_socket", None)

    if base is None:
        if args.run is not None and target_infer.target_of_run(args.run) == "local":
            base, backend, local_router = _wire_local(args.run, args)
            router_headers = router_headers or local_router
        elif args.fleet is not None and args.fleet.is_file():
            target = target_infer.target_of_manifest(args.fleet)
            if target == "local":
                base, backend, local_router = _wire_local(args.fleet.parent, args)
                router_headers = router_headers or local_router
            elif target == "ssh":
                loaded = fleet_spec.load(args.fleet, target="ssh", environ=os.environ)
                env = loaded.env
                for key, value in env.items():
                    if value and (credential_name(key) or credential_field(key)):
                        results.protect_value(value)
                base = (
                    env.get("NARWHAL_ROUTER_URL") or env.get("NARWHAL_LOAD_BALANCER_URL") or ""
                ).rstrip("/")
                if not base:
                    raise ValueError(f"{args.fleet}: no router or load balancer URL configured")
                backend = args.backend or env.get("NARWHAL_ENGINE_BACKEND") or backend
                api_key = env.get("NARWHAL_API_KEY")
                if api_key and not api_headers:
                    api_headers = {"authorization": "Bearer " + api_key}
                router_token = env.get("NARWHAL_ROUTER_TOKEN")
                if router_token and router_headers is None:
                    router_headers = {"authorization": "Bearer " + router_token}
                from ..fleet import cli as fleet_cli

                reach = stack.enter_context(
                    fleet_cli.forwarded(
                        {**fleet_spec.workstation(os.environ), **env},
                        (args.run or Path("runs") / "trial") / "live" / "trial",
                    )
                )
                if reach.sockets and unix_socket is None:
                    active = _pick_ready_socket(reach.sockets, args.timeout)
                    base = active.rstrip("/")
                    unix_socket = reach.sockets[active]
            else:
                raise ValueError("--base is required for Kubernetes fleets")
        elif target_infer.resolve_target(None) == "local":
            base, backend, local_router = _wire_local(target_infer.LOCAL_RUN_DIR, args)
            router_headers = router_headers or local_router
        else:
            raise ValueError("pass --base, --fleet, or --run pointing to a fleet")

    if state_base is not None:
        state_base = state_base.rstrip("/")
    return base, unix_socket, state_base, state_socket, api_headers, router_headers, backend


def _validate(args: argparse.Namespace) -> None:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError("--timeout must be finite and positive")
    for option, value in (
        ("--base", getattr(args, "base", None)),
        ("--state-base", getattr(args, "state_base", None)),
    ):
        if value is None:
            continue
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                f"{option} requires an HTTP origin/path with credentials supplied through "
                "--api-key-env"
            )
    if args.trial_action == "prepare":
        if args.input_tokens <= 0 or args.output_tokens <= 0 or args.seed < 0:
            raise ValueError("--input-tokens and --output-tokens must be positive, --seed >= 0")
        if (args.prefix_tokens is None) != (args.families is None):
            raise ValueError("--prefix-tokens and --families must be set together")
        if args.prefix_tokens is not None and not 1 <= args.prefix_tokens < args.input_tokens:
            raise ValueError("--prefix-tokens must be positive and shorter than --input-tokens")
        if args.families is not None and args.families < 0:
            raise ValueError("--families must be nonnegative")
        return
    for key in ("rate", "requests", "ttft", "tpot", "max_inflight", "max_lag"):
        value = getattr(args, key)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"--{key.replace('_', '-')} must be finite and positive")
    if not 0 < args.attainment <= 1 or args.run_seed < 0:
        raise ValueError("--attainment must be in (0, 1] and --run-seed must be nonnegative")
    if args.state_base and args.state_socket:
        raise ValueError("--state-base and --state-socket exclude each other")


def _print_prepare(out: Path, workload: dict[str, Any]) -> None:
    console = render_console()
    muted = bool(console.no_color)
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="" if muted else "dim", no_wrap=True)
    grid.add_column(ratio=1, overflow="fold")
    grid.add_row("Workload", str(out / "workload.json"))
    grid.add_row("Model", str(workload.get("model")))
    grid.add_row("Kind", str(workload.get("kind")))
    grid.add_row(
        "Tokens",
        f"{workload.get('input_tokens')} in / {workload.get('output_tokens')} out",
    )
    console.print(
        Panel(
            grid,
            title="Trial workload prepared",
            title_align="left",
            border_style="" if muted else "cyan",
            padding=(0, 2),
        )
    )


def _print_run(report: dict[str, Any]) -> None:
    console = render_console()
    muted = bool(console.no_color)
    passed = bool(report.get("candidate_pass"))
    badge = Text(
        "PASS" if passed else "FAIL",
        style="" if muted else ("bold green" if passed else "bold red"),
    )
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="" if muted else "dim", no_wrap=True)
    grid.add_column(ratio=1, overflow="fold")
    grid.add_row("Result", badge)
    grid.add_row(
        "Attainment",
        f"{report['attainment'] * 100:.1f}%  (target {report['required_attainment'] * 100:.1f}%)",
    )
    grid.add_row(
        "Requests",
        f"{report['completed']}/{report['offered']} completed  ·  "
        f"{report['completed_rps_including_drain']:.2f} req/s",
    )
    ttft = report.get("ttft_s") or {}
    tpot = report.get("tpot_s") or {}
    grid.add_row(
        "TTFT (s)",
        f"p50={_fmt(ttft.get('p50'))}  p95={_fmt(ttft.get('p95'))}  p99={_fmt(ttft.get('p99'))}",
    )
    grid.add_row(
        "TPOT (ms)",
        f"p50={_fmt_ms(tpot.get('p50'))}  p95={_fmt_ms(tpot.get('p95'))}  "
        f"p99={_fmt_ms(tpot.get('p99'))}",
    )
    console.print(
        Panel(
            grid,
            title="Capacity trial",
            title_align="left",
            border_style="" if muted else ("green" if passed else "red"),
            padding=(0, 2),
        )
    )


def _fmt(value: Any) -> str:
    return "-" if value is None else f"{float(value):.3f}"


def _fmt_ms(value: Any) -> str:
    return "-" if value is None else f"{float(value) * 1000:.1f}"


def run(args: argparse.Namespace) -> int:
    """Run `narwhal trial prepare` or `narwhal trial run`."""
    action = args.trial_action
    results.set_operation(f"trial {action}")
    try:
        _validate(args)
        out = args.out.resolve()
        with contextlib.ExitStack() as stack:
            (
                base,
                unix_socket,
                state_base,
                state_socket,
                api_headers,
                router_headers,
                backend,
            ) = _resolve_connection(args, stack)
            args.backend = backend
            args.out = out
            args.run_id = uuid.uuid4().hex
            out.mkdir(mode=0o700, parents=True, exist_ok=False)
            workload_path = getattr(args, "workload", None)
            load_trial.private_json(
                out / "manifest.json",
                {
                    **load_trial.provenance(),
                    "run_id": args.run_id,
                    "settings": {
                        key: str(val) if isinstance(val, Path) else val
                        for key, val in vars(args).items()
                    },
                    "workload_sha256": (
                        file_digest(workload_path)
                        if workload_path and workload_path.is_file()
                        else None
                    ),
                },
            )

            async def execute() -> tuple[int, dict[str, Any]]:
                max_conn = getattr(args, "max_inflight", 4) + 1
                limits = httpx.Limits(max_connections=max_conn)
                transport = (
                    httpx.AsyncHTTPTransport(uds=str(unix_socket), limits=limits)
                    if unix_socket
                    else None
                )
                async with contextlib.AsyncExitStack() as astack:
                    client = await astack.enter_async_context(
                        httpx.AsyncClient(
                            headers=api_headers,
                            timeout=args.timeout,
                            trust_env=False,
                            limits=limits,
                            transport=transport,
                        )
                    )
                    if action == "prepare":
                        await load_trial.prepare(client, base, args)
                        workload = json.loads((out / "workload.json").read_text(encoding="utf-8"))
                        return 0, workload
                    state = None
                    if state_socket or state_base:
                        state = await astack.enter_async_context(
                            httpx.AsyncClient(
                                headers=api_headers,
                                timeout=args.timeout,
                                trust_env=False,
                                transport=httpx.AsyncHTTPTransport(uds=str(state_socket))
                                if state_socket
                                else None,
                            )
                        )
                    activity = ToolActivity("trial")
                    with live_activity(activity, title="narwhal trial run"):
                        code = await load_trial.run_trial(
                            client,
                            base,
                            args,
                            state,
                            state_base,
                            router_headers,
                            activity=activity,
                        )
                    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
                    return code, summary

            code, data = asyncio.run(execute())
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        print("narwhal: trial: interrupted", file=sys.stderr)
        return 130
    except (ValueError, KeyError, TypeError, FileExistsError, FileNotFoundError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"trial {action}", exc, 2)
    except (OSError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"trial {action}", exc, 4)

    results.set_data(data)
    if action == "prepare":
        results.add_artifact("workload", args.out / "workload.json")
        if not results.json_mode():
            _print_prepare(args.out, data)
        return 0
    results.add_artifact("trial_summary", args.out / "summary.json")
    if not results.json_mode():
        _print_run(data)
    if code != 0:
        results.set_status("failed_gate")
        results.record_error("gate_failed", "capacity trial missed target attainment", stage="run")
        return 1
    return 0
