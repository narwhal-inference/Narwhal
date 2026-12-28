"""The `narwhal dev` command: `ask`, `watch` and `demo` on the fleet of a workstation."""

from __future__ import annotations

import argparse
import math
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx
from rich import box
from rich.console import Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure
from ..deployment.spec.inputs import InputError
from ..logo import SMALL, art
from ..terminal.console import chip, render_console
from . import ask, demo, lifecycle, watch
from . import target as local_target


def add_commands(commands: Any) -> None:
    """Add `narwhal dev` and its `ask`, `watch` and `demo` commands to the parser."""
    dev = commands.add_parser(
        "dev",
        help="Exercise a fleet that narwhal deploy runs on this workstation",
        description="Exercise a local fleet started by narwhal deploy run --target local.",
        epilog=documentation("reference/cli/dev.md"),
    )
    actions = dev.add_subparsers(dest="action", required=True)
    descriptions = {
        "ask": "Send one prompt through the router of a launched fleet and report the reply and "
        "the engines that served it. The report holds the time to first token and the tokens per "
        "second. With --repeat, send that many requests at --concurrency and report the spread.",
        "watch": "Display each engine's role and in-flight requests for a launched fleet, "
        "from the state and metrics of the router. Each frame also shows the time to first token "
        "and the time per output token at the median and the 95th percentile, the throughput and "
        "the role switches.",
        "demo": "Send long replies and then long prompts through a local fleet while the live "
        "view shows the engines change roles. Write the fleet file first when the run directory "
        "holds none, and start the fleet when it is not up. Each phase sends at --concurrency for "
        "--phase-seconds. Report the requests that each phase sent and failed, the role switches "
        "and the final split.",
    }
    for name, description in descriptions.items():
        action = actions.add_parser(name, help=description, description=description)
        results.add_format(action)
        action.add_argument(
            "--run",
            type=Path,
            default=local_target.DEFAULT_RUN,
            help="run directory of the fleet (default: %(default)s)",
        )
        if name == "demo":
            action.add_argument(
                "--concurrency",
                type=int,
                default=demo.CONCURRENCY,
                help="requests in flight at once (default: %(default)s)",
            )
            action.add_argument(
                "--phase-seconds",
                type=float,
                default=demo.PHASE_SECONDS,
                help="seconds of the long-reply phase and of the long-prompt phase "
                "(default: %(default)s)",
            )
            action.add_argument(
                "--model-name",
                help="served name of the model, from an installed template whose engines start "
                "directly. Applies when demo writes the fleet file (default: the model of the "
                "default template)",
            )
            action.add_argument(
                "--accelerator",
                help="engine build: auto, none (CPU only), or a pinned build name from the "
                "template. Used when demo writes the fleet file (default: auto)",
            )
            action.add_argument(
                "--engine-count",
                type=int,
                help="number of engines, from 2 to 8. Applies when demo writes the fleet file "
                "(default: the template's count, 4)",
            )
            action.add_argument(
                "--port-base",
                type=int,
                help="TCP port of the router. Engine ports start one above it. Applies when demo "
                "writes the fleet file (default: the template's ports, router 18000 and engines "
                "from 18101)",
            )
        if name in ("watch", "demo"):
            action.add_argument(
                "--interval",
                type=float,
                default=1.0,
                help="seconds between redraws (default: %(default)s)",
            )
        if name == "watch":
            action.add_argument(
                "--once",
                action="store_true",
                help="print one frame from two readings one interval apart and exit",
            )
        if name == "ask":
            action.add_argument("prompt", nargs="?", help="one prompt to send")
            action.add_argument(
                "--repeat",
                type=int,
                help="number of requests to send. Each request uses the prompt when one is given, "
                "and the built-in prompts otherwise",
            )
            action.add_argument(
                "--concurrency",
                type=int,
                default=1,
                help="requests in flight at once with --repeat (default: %(default)s)",
            )
            action.add_argument(
                "--max-tokens",
                type=int,
                default=128,
                help="output token limit of each request (default: %(default)s)",
            )


def check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject `narwhal dev` arguments that are out of range."""
    if args.action in ("watch", "demo") and not (
        math.isfinite(args.interval) and args.interval > 0
    ):
        parser.error("--interval must be a positive number")
    if args.action == "demo" and not (
        args.concurrency >= 1 and math.isfinite(args.phase_seconds) and args.phase_seconds > 0
    ):
        parser.error("--concurrency and --phase-seconds must be positive")
    if args.action == "ask":
        if args.prompt is None and args.repeat is None:
            parser.error("dev ask takes a prompt, --repeat for the built-in prompts, or both")
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            parser.error("--repeat, --concurrency and --max-tokens must be positive")


def run(args: argparse.Namespace) -> int:
    """Run the selected `narwhal dev` command and return its exit status."""
    results.set_operation("dev " + args.action)
    root = args.run.expanduser().absolute()
    results.set_data({"run": str(root)})
    for name in ("instance.json", "lifecycle.json", "fleet.json"):
        results.add_artifact(name.removesuffix(".json"), root / name)
    context = f"dev {args.action} {root}"
    if args.action != "demo":
        try:
            try:
                lifecycle.instance(root)
            except FileNotFoundError:
                if (root / "instance.json").exists():
                    raise
                raise FileNotFoundError(
                    f"no fleet here; start one with narwhal deploy run --target local --run {root}"
                ) from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if results.json_mode():
                raise
            return failure("narwhal", f"{context}: load instance", exc, 2)
    try:
        if args.action == "watch":
            once = args.once or results.json_mode()
            result = watch.run(root, interval=args.interval, once=once)
            results.set_data(result)
            if once and not results.json_mode():
                cfg = lifecycle.instance(root)
                watch.print_once(
                    result,
                    watch.local_context(root, cfg, args.interval),
                    "narwhal dev watch",
                )
            return 0
        if args.action == "ask":
            streamed = {"wrote": False, "ended_nl": False}

            def emit_piece(piece: str) -> None:
                streamed["wrote"] = True
                streamed["ended_nl"] = piece.endswith("\n")
                sys.stdout.write(piece)
                sys.stdout.flush()

            callback = emit_piece if (args.repeat is None and not results.json_mode()) else None
            result = ask.run(
                root,
                prompt=args.prompt,
                repeat=args.repeat,
                concurrency=args.concurrency,
                max_tokens=args.max_tokens,
                on_text=callback,
            )
            results.set_data(result)
            failed = result.get("failed")
            if failed:
                results.set_status("failed_gate")
                results.record_error(
                    "gate_failed", f"{failed} of {result['requests']} requests failed"
                )
            if not results.json_mode():
                if args.repeat is None:
                    _print_ask_footer(result, streamed)
                else:
                    _print_repeat_summary(result)
            return 1 if failed else 0
        result = _demo(root, args)
        results.set_data(result)
        failed = result.get("failed")
        if failed:
            results.set_status("failed_gate")
            results.record_error("gate_failed", f"{failed} of {result['requests']} requests failed")
        if not results.json_mode():
            _print_demo_summary(result, root)
        return 1 if failed else 0
    except metadata.PackageNotFoundError as exc:
        results.record_error("runtime_package_missing", str(exc), stage="runtime-package")
        return failure("narwhal", f"{context}: load runtime package", exc, 2)
    except InputError as exc:
        if results.json_mode():
            raise
        return failure(
            "narwhal", f"{context}: read the fleet file", ValueError("; ".join(exc.problems)), 2
        )
    except lifecycle.LifecycleDocumentError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"{context}: load lifecycle", exc, 2)
    except (KeyError, TypeError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"{context}: read instance input", exc, 2)
    except (
        OSError,
        ValueError,
        lifecycle.LifecycleOperationError,
        httpx.HTTPError,
        subprocess.SubprocessError,
    ) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)


def _format_ms(value: float | None) -> str:
    if value is None:
        return "-"
    if value < 1.0:
        return f"{value * 1000:.1f} ms" if value < 0.1 else f"{value * 1000:.0f} ms"
    return f"{value:.2f} s"


def print_ask_footer(result: dict[str, Any], streamed: dict[str, bool]) -> None:
    """Print the engine attribution and timing footer after a streamed reply."""
    _print_ask_footer(result, streamed)


def print_repeat_summary(result: dict[str, Any]) -> None:
    """Print a Rich latency and throughput table for repeated ask requests."""
    _print_repeat_summary(result)


def _print_ask_footer(result: dict[str, Any], streamed: dict[str, bool]) -> None:
    """Print the engine attribution and timing footer after a streamed reply."""
    if not streamed["wrote"] and result.get("reply"):
        reply = str(result["reply"])
        sys.stdout.write(reply)
        streamed["wrote"] = True
        streamed["ended_nl"] = reply.endswith("\n")
    if streamed["wrote"] and not streamed["ended_nl"]:
        sys.stdout.write("\n")
    sys.stdout.write("\n")
    sys.stdout.flush()
    console = render_console()
    muted = bool(console.no_color)
    arrow = "->" if console.options.ascii_only else "→"
    mark = "[ok]" if console.options.ascii_only else "✓"
    engines = result.get("engines") or {}
    prefill = str(engines.get("prefill") or "-")
    decode = str(engines.get("decode") or "-")
    tps = "-" if result.get("tokens_per_second") is None else f"{result['tokens_per_second']} tok/s"
    tokens = result.get("output_tokens")
    tok_label = "-" if tokens is None else f"{tokens} output tokens"
    footer = Text.assemble(
        (f"{mark} ", "" if muted else "bold green"),
        ("prefill ", "" if muted else "dim"),
        (prefill, "" if muted else "bold cyan"),
        (f"  {arrow}  ", "" if muted else "dim"),
        ("decode ", "" if muted else "dim"),
        (decode, "" if muted else "bold magenta"),
        ("  ·  TTFT ", "" if muted else "dim"),
        (_format_ms(result.get("ttft_s")), "" if muted else "bold"),
        ("  ·  ", "" if muted else "dim"),
        (tps, "" if muted else "bold"),
        (f"  ·  {tok_label}", "" if muted else "dim"),
    )
    console.print(footer)


def _print_repeat_summary(result: dict[str, Any]) -> None:
    """Print a Rich latency and throughput table for `narwhal dev ask --repeat`."""
    console = render_console()
    muted = bool(console.no_color)
    total = int(result.get("requests", 0))
    failed = int(result.get("failed", 0))
    served = total - failed
    ttft = result.get("ttft_s") or {}
    tpot = result.get("tpot_s") or {}
    rps = "-" if result.get("requests_per_second") is None else f"{result['requests_per_second']}"
    tps = (
        "-"
        if result.get("output_tokens_per_second") is None
        else f"{result['output_tokens_per_second']:,.1f}"
    )
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Metric", no_wrap=True)
    table.add_column("p50", justify="right", no_wrap=True)
    table.add_column("p95", justify="right", no_wrap=True)
    table.add_column("Summary", no_wrap=True)
    ok_style = "" if muted else ("red" if failed else "green")
    table.add_row(
        "time to first token",
        _format_ms(ttft.get("p50")),
        _format_ms(ttft.get("p95")),
        Text(f"{served} / {total} served  ·  {failed} failed", style=ok_style),
    )
    table.add_row(
        "time per output token",
        _format_ms(tpot.get("p50")),
        _format_ms(tpot.get("p95")),
        Text(f"{rps} req/s  ·  {tps} output tok/s", style="" if muted else "bright_cyan"),
    )
    table.add_row(
        "elapsed",
        f"{result.get('seconds', 0):.2f} s",
        "",
        Text(f"concurrency {result.get('concurrency', 1)}", style="" if muted else "dim"),
    )
    console.print(table)
    for error in result.get("errors") or []:
        console.print(Text(f"  error: {error}", style="" if muted else "red"))


def _print_demo_summary(result: dict[str, Any], root: Path) -> None:
    """Print a Rich completion panel and next commands for `narwhal dev demo`."""
    console = render_console()
    muted = bool(console.no_color)
    failed = int(result.get("failed", 0))
    status = str(result.get("status", "completed"))
    accent = (
        "" if muted else ("red" if failed else ("yellow" if status == "interrupted" else "green"))
    )
    phases = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    phases.add_column("Phase", no_wrap=True)
    phases.add_column("Sent", justify="right", no_wrap=True)
    phases.add_column("Failed", justify="right", no_wrap=True)
    for index, phase in enumerate(result.get("phases") or [], 1):
        p_fail = int(phase.get("failed", 0))
        phases.add_row(
            f"{index}  {phase.get('name', '')} ({result.get('phase_seconds', 0):g}s)",
            str(phase.get("requests", 0)),
            Text(str(p_fail), style="" if muted else ("red" if p_fail else "green")),
        )
    split = result.get("split") or {}
    heading = Text.assemble(
        (f"demo {status}", f"bold {accent}".strip() if accent else "bold"),
        (
            f"  ·  {result.get('role_switches', 0)} role switches  ·  "
            f"{result.get('requests', 0)} requests, {failed} failed",
            "" if muted else "dim",
        ),
    )
    split_line = Text.assemble(
        ("Final split  ", "" if muted else "dim"),
        chip(f"{split.get('prefill', 0)} prefill", "cyan", no_color=muted),
        " ",
        chip(f"{split.get('decode', 0)} decode", "magenta", no_color=muted),
    )
    summary: RenderableType = Group(heading, Text(""), phases, Text(""), split_line)
    if console.width >= 80 and not console.options.ascii_only:
        grid = Table.grid(padding=(0, 3))
        grid.add_column(no_wrap=True, vertical="middle")
        grid.add_column(ratio=1)
        logo_art = art(SMALL)
        if muted:
            logo_art = Text(logo_art.plain, no_wrap=True)
        grid.add_row(logo_art, summary)
        body: RenderableType = grid
    else:
        body = summary
    console.print(Panel(body, border_style=accent or "none", padding=(1, 2)))
    run_flag = "" if root == local_target.DEFAULT_RUN.absolute() else f" --run {root}"
    cmd_style = "" if muted else "bright_cyan"
    dim_style = "" if muted else "dim"
    console.print(
        Padding(
            Group(
                Text.assemble(
                    ("Next  ", dim_style),
                    (f"narwhal dev watch{run_flag}", cmd_style),
                    ("  # watch roles and latencies live", dim_style),
                ),
                Text.assemble(
                    ("      ", dim_style),
                    (f"narwhal deploy down --target local{run_flag} --delete", cmd_style),
                    ("  # stop the fleet and remove its run directory", dim_style),
                ),
            ),
            (0, 1),
        )
    )


def _demo(root: Path, args: argparse.Namespace) -> dict:
    """Write the fleet file and start the fleet when needed, then run the demo."""
    path = root / local_target.FLEET_FILE
    fields = {
        field: value
        for field, value in (
            ("accelerator", args.accelerator),
            ("engineCount", args.engine_count),
            ("portBase", args.port_base),
        )
        if value is not None
    }
    if not path.exists():
        name = local_target.template_for_model(args.model_name) if args.model_name else None
        print(f"writing {path} ...", file=sys.stderr, flush=True)
        local_target.init(root, template_name=name, local=fields)
    elif fields or args.model_name:
        raise InputError(
            [
                f"{path} already sets the fleet; edit its spec.local in place of --model-name, "
                "--accelerator, --engine-count and --port-base"
            ]
        )
    fleet = local_target.load(path)
    if not local_target.prepared(fleet, root) or lifecycle.status(root)["status"] != "ready":
        print("starting the fleet ...", file=sys.stderr, flush=True)
        local_target.run(fleet, root)
    return demo.run(
        root, seconds=args.phase_seconds, concurrency=args.concurrency, interval=args.interval
    )
