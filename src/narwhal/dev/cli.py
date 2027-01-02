"""CLI subcommands `ask`, `watch`, and `demo` for a local workstation fleet."""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any, TextIO

import httpx
from rich import box
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure
from ..deployment.spec.inputs import InputError
from ..logo import SMALL, art
from ..terminal.ask_stream import (
    TurnStreamRenderer,
    format_cache_share,
    repl_available,
)
from ..terminal.console import active_theme, chip, interactive_console, render_console
from . import ask, demo, lifecycle, watch
from . import target as local_target


def add_commands(commands: Any) -> None:
    """Register `narwhal dev` and its subcommands on the argument parser."""
    dev = commands.add_parser(
        "dev",
        help="Send prompts, watch live metrics, or run a role-switch demo on a local fleet",
        description="Send prompts, watch live metrics, or run a role-switch demo on a local fleet.",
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
        action.add_argument("--fleet", metavar="NAME", help="saved fleet name")
        if name == "demo":
            action.add_argument(
                "--concurrency",
                type=int,
                default=demo.CONCURRENCY,
                help="number of concurrent requests in flight (default: %(default)s)",
            )
            action.add_argument(
                "--phase-seconds",
                type=float,
                default=demo.PHASE_SECONDS,
                help="duration in seconds for each demo phase (default: %(default)s)",
            )
            action.add_argument(
                "--model-name",
                help="served model name from an installed direct-start template when demo writes "
                "fleet.yaml (default: model from the default template)",
            )
            action.add_argument(
                "--accelerator",
                help="engine build name (auto, none for CPU only, or a template build) when demo "
                "writes fleet.yaml (default: auto)",
            )
            action.add_argument(
                "--engine-count",
                type=int,
                help="number of engines, from 2 to 8, when demo writes fleet.yaml "
                "(default: template count, 4)",
            )
            action.add_argument(
                "--port-base",
                type=int,
                help="TCP port for the router when demo writes fleet.yaml. Engine ports start at "
                "port-base + 1 (default: router 18000, engines from 18101)",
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
                help="print one frame from two samples one interval apart and exit",
            )
        if name == "ask":
            action.add_argument("prompt", nargs="?", help="prompt text to send to the router")
            action.add_argument(
                "--repeat",
                type=int,
                help="number of requests to send, repeating the prompt argument or cycling through "
                "built-in prompts",
            )
            action.add_argument(
                "--concurrency",
                type=int,
                default=1,
                help="number of concurrent requests in flight with --repeat (default: %(default)s)",
            )
            action.add_argument(
                "--max-tokens",
                type=int,
                default=128,
                help="maximum output tokens per request (default: %(default)s)",
            )
            action.add_argument(
                "--raw",
                action="store_true",
                help="print unformatted model output without Markdown styling",
            )


def check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Validate `narwhal dev` arguments and reject invalid flag combinations."""
    if args.action in ("watch", "demo") and not (
        math.isfinite(args.interval) and args.interval > 0
    ):
        parser.error("--interval must be a positive number")
    if args.action == "demo" and not (
        args.concurrency >= 1 and math.isfinite(args.phase_seconds) and args.phase_seconds > 0
    ):
        parser.error("--concurrency and --phase-seconds must be positive")
    if args.action == "ask":
        if (
            args.prompt is None
            and args.repeat is None
            and not repl_available(json_mode=results.json_mode())
        ):
            parser.error("dev ask takes a prompt, --repeat for the built-in prompts, or both")
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            parser.error("--repeat, --concurrency and --max-tokens must be positive")


def _run_remote_dev(args: argparse.Namespace, host: str, remote_dir: str) -> int:
    """Run `narwhal dev {ask,demo}` against a remote local `HOST:DIR` fleet over SSH."""
    from ..fleet import ask as fleet_ask
    from ..fleet import remote
    from ..runtime.control_token import headers

    label = f"{host}:{remote_dir}"
    context = f"dev {args.action} {label}"
    results.set_data({"run": label})
    if args.action == "demo":
        tail = [
            "dev",
            "demo",
            "--concurrency",
            str(args.concurrency),
            "--phase-seconds",
            str(args.phase_seconds),
            "--interval",
            str(args.interval),
        ]
        for flag, attr in (
            ("--model-name", "model_name"),
            ("--accelerator", "accelerator"),
            ("--engine-count", "engine_count"),
            ("--port-base", "port_base"),
        ):
            val = getattr(args, attr, None)
            if val is not None:
                tail.extend([flag, str(val)])
        try:
            code, doc, stderr = remote.run_remote_narwhal(host, remote_dir, tail)
        except OSError as exc:
            if results.json_mode():
                raise
            return failure("narwhal", context, exc, 1)
        if doc is None or not isinstance(doc.get("data"), dict):
            err = remote.RemoteFleetError(stderr or f"remote dev demo exited {code}")
            if results.json_mode():
                raise err
            return failure("narwhal", context, err, 1)
        exit_code, remote_status, err_code, err_msg = remote.extract_remote_error(code, doc, stderr)
        if remote_status == "invalid_input" or exit_code == 2:
            val_err = ValueError(err_msg)
            if results.json_mode():
                raise val_err
            return failure("narwhal", context, val_err, 2)
        result = doc["data"]
        if (exit_code != 0 or remote_status not in ("success", "degraded")) and (
            remote_status != "failed_gate" and exit_code != 1
        ):
            rem_err = remote.RemoteFleetError(err_msg)
            if results.json_mode():
                raise rem_err
            return failure("narwhal", context, rem_err, 4)
        results.set_data(result)
        failed = result.get("failed")
        if failed or remote_status == "failed_gate" or exit_code == 1:
            results.set_status("failed_gate")
            detail = (
                f"{failed} of {result['requests']} requests failed"
                if failed and "requests" in result
                else err_msg
            )
            results.record_error(err_code or "gate_failed", detail)
            if not results.json_mode():
                if "phases" in result:
                    _print_demo_summary(result, Path(label))
                else:
                    return failure("narwhal", context, RuntimeError(detail), 1)
            return 1
        if not results.json_mode():
            _print_demo_summary(result, Path(label))
        return 0

    raw = bool(getattr(args, "raw", False))
    if args.prompt is None and args.repeat is None:
        from ..app import host as app_host
        from ..app.fleets import _saved
        from ..fleet.names import SavedFleet

        remote_src = _saved(
            label,
            SavedFleet(
                target="local",
                host=host,
                run=remote_dir,
            ),
        )
        return app_host.launch_screen(
            {
                "page": "ask",
                "fleet": remote_src.location,
                "mode": "chat",
                "maxTokens": int(args.max_tokens),
            },
            command_name="dev ask",
            fallback="narwhal dev ask 'PROMPT' (or --format json)",
            extra_sources=(remote_src,),
        )
    streamed = {"wrote": False, "ended_nl": False}

    def emit_piece(piece: str) -> None:
        streamed["wrote"] = True
        streamed["ended_nl"] = piece.endswith("\n")
        sys.stdout.write(piece)
        sys.stdout.flush()

    runner = remote.RemoteRun(host, remote_dir)
    try:
        sock = runner.socket()
        phase = (runner.documents.get("lifecycle.json") or {}).get("phase")
        if phase not in ask.PHASES:
            raise ValueError(
                f"dev ask requires a launched instance; {label} is {phase or 'stopped'}"
            )
        url = runner.address.rstrip("/")
        template = runner.documents.get("template.json") or {}
        control_map = headers(runner.token) if runner.token else {}
        callback = emit_piece if (args.repeat is None and not results.json_mode()) else None
        result = asyncio.run(
            fleet_ask.ask_remote(
                [url],
                prompt=args.prompt,
                repeat=args.repeat,
                concurrency=args.concurrency,
                max_tokens=args.max_tokens,
                model=(template.get("model") or {}).get("served_name"),
                api_headers=fleet_ask.api_headers_from(os.environ),
                control_headers=control_map,
                sockets={url: sock},
                on_text=callback,
            )
        )
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 2 if isinstance(exc, ValueError) else 1)
    finally:
        runner.close()

    results.set_data(result)
    failed = result.get("failed")
    if failed:
        results.set_status("failed_gate")
        results.record_error("gate_failed", f"{failed} of {result['requests']} requests failed")
    if not results.json_mode():
        if args.repeat is None:
            _print_ask_footer(result, streamed, raw=raw)
        else:
            _print_repeat_summary(result)
    return 1 if failed else 0


def run(args: argparse.Namespace) -> int:
    """Run the selected `narwhal dev` command and return its exit status."""
    from ..fleet import remote as remote_mod

    results.set_operation("dev " + args.action)
    if remote_loc := remote_mod.parse_remote_local(args.run):
        return _run_remote_dev(args, *remote_loc)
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
            if not once and sys.stdin.isatty() and sys.stdout.isatty():
                state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
                if state.get("phase") not in watch.PHASES:
                    raise ValueError(
                        f"dev watch requires a launched instance; this one is "
                        f"{state.get('phase', 'stopped')}"
                    )
                from ..app import host
                from ..app.fleets import source_for_local_run

                src = source_for_local_run(root)
                return host.launch_screen(
                    {"page": "fleet", "fleet": src.location, "name": src.name},
                    command_name="dev watch",
                    fallback="narwhal dev watch --once (or --format json)",
                    extra_sources=(src,),
                )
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
            raw = bool(getattr(args, "raw", False))
            if args.prompt is None and args.repeat is None:
                state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
                if state.get("phase") not in ask.PHASES:
                    raise ValueError(
                        f"dev ask requires a launched instance; this one is "
                        f"{state.get('phase', 'stopped')}"
                    )
                from ..app import host
                from ..app.fleets import source_for_local_run

                src = source_for_local_run(root)
                return host.launch_screen(
                    {
                        "page": "ask",
                        "fleet": src.location,
                        "mode": "chat",
                        "maxTokens": int(args.max_tokens),
                    },
                    command_name="dev ask",
                    fallback="narwhal dev ask 'PROMPT' (or --format json)",
                    extra_sources=(src,),
                )
            streamed = {"wrote": False, "ended_nl": False}
            tty_console = (
                None
                if (raw or args.repeat is not None)
                else interactive_console(json=results.json_mode())
            )
            if tty_console is not None:
                try:
                    with TurnStreamRenderer(tty_console, manage_raw_terminal=True) as renderer:
                        result = ask.run(
                            root,
                            prompt=args.prompt,
                            repeat=args.repeat,
                            concurrency=args.concurrency,
                            max_tokens=args.max_tokens,
                            on_text=renderer.on_text,
                            on_reasoning=renderer.on_reasoning,
                        )
                        renderer.finish(result)
                except KeyboardInterrupt:
                    if results.json_mode():
                        raise
                    return 130
                streamed = {"wrote": True, "ended_nl": True}
            else:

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
                    _print_ask_footer(result, streamed, raw=raw)
                else:
                    _print_repeat_summary(result)
            return 1 if failed else 0
        if not results.json_mode() and sys.stdin.isatty() and sys.stdout.isatty():
            from ..app import host, node
            from ..app.fleets import source_for_local_run

            if node.find() is None:
                return host.missing_app_error("dev demo", fallback="narwhal dev demo --format json")
            _ensure_demo_fleet(root, args)
            src = source_for_local_run(root)
            return host.launch_screen(
                {
                    "page": "ask",
                    "fleet": src.location,
                    "mode": "demo",
                    "demoSeconds": float(args.phase_seconds),
                    "demoConcurrency": int(args.concurrency),
                    "autoStartDemo": True,
                },
                command_name="dev demo",
                fallback="narwhal dev demo --format json",
                extra_sources=(src,),
            )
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


def print_ask_footer(
    result: dict[str, Any],
    streamed: dict[str, bool],
    *,
    raw: bool = False,
    file: TextIO | None = None,
    console: Console | None = None,
) -> None:
    """Print the footer with engine IDs, latency, and prefix-cache share after a reply."""
    _print_ask_footer(result, streamed, raw=raw, file=file, console=console)


def print_repeat_summary(result: dict[str, Any]) -> None:
    """Print a Rich table of latency and throughput for repeated requests."""
    _print_repeat_summary(result)


def _print_ask_footer(
    result: dict[str, Any],
    streamed: dict[str, bool],
    *,
    raw: bool = False,
    file: TextIO | None = None,
    console: Console | None = None,
) -> None:
    """Print the footer with engine IDs, latency, and prefix-cache share after a reply."""
    out = sys.stdout if file is None else file
    if not streamed["wrote"] and result.get("reply"):
        reply = str(result["reply"])
        out.write(reply)
        streamed["wrote"] = True
        streamed["ended_nl"] = reply.endswith("\n")
    if streamed["wrote"] and not streamed["ended_nl"]:
        out.write("\n")
    if console is None:
        out.write("\n")
        out.flush()
        target_console = (
            Console(
                file=out,
                highlight=False,
                markup=False,
                no_color=True,
                color_system=None,
                force_terminal=False,
            )
            if raw
            else render_console(file=out)
        )
    else:
        target_console = console
    muted = bool(target_console.no_color)
    theme = active_theme()
    ok_style = f"bold {theme.ok}".strip() if not theme.no_color else "bold green"
    prefill_style = f"bold {theme.prefill}".strip() if not theme.no_color else "bold cyan"
    decode_style = f"bold {theme.decode}".strip() if not theme.no_color else "bold magenta"
    muted_style = theme.muted if not theme.no_color else "dim"
    strong_style = theme.strong if not theme.no_color else "bold"
    arrow = "->" if target_console.options.ascii_only else "→"
    mark = "[ok]" if target_console.options.ascii_only else "✓"
    dot = "*" if target_console.options.ascii_only else "·"
    engines = result.get("engines") or {}
    prefill = str(engines.get("prefill") or "-")
    decode = str(engines.get("decode") or "-")
    tps = "-" if result.get("tokens_per_second") is None else f"{result['tokens_per_second']} tok/s"
    tokens = result.get("output_tokens")
    tok_label = "-" if tokens is None else f"{tokens} output tokens"
    parts: list[tuple[str, str] | str] = [
        (f"{mark} ", "" if muted else ok_style),
    ]
    if result.get("fleet"):
        parts.extend(
            [
                ("fleet ", "" if muted else muted_style),
                (str(result["fleet"]), "" if muted else strong_style),
                (f"  {dot}  ", "" if muted else muted_style),
            ]
        )
    parts.extend(
        [
            ("prefill ", "" if muted else muted_style),
            (prefill, "" if muted else prefill_style),
            (f"  {arrow}  ", "" if muted else muted_style),
            ("decode ", "" if muted else muted_style),
            (decode, "" if muted else decode_style),
            (f"  {dot}  TTFT ", "" if muted else muted_style),
            (_format_ms(result.get("ttft_s")), "" if muted else strong_style),
            (f"  {dot}  ", "" if muted else muted_style),
            (tps, "" if muted else strong_style),
            (f"  {dot}  {tok_label}", "" if muted else muted_style),
        ]
    )
    cache_share = format_cache_share(result.get("prefix_cache"))
    if cache_share is not None:
        parts.extend(
            [
                (f"  {dot}  cache ", "" if muted else muted_style),
                (cache_share, "" if muted else strong_style),
            ]
        )
    target_console.print(Text.assemble(*parts))


def _print_repeat_summary(result: dict[str, Any]) -> None:
    """Print a Rich table of latency and throughput for `narwhal dev ask --repeat`."""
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
    """Print a Rich summary panel and next commands for `narwhal dev demo`."""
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


def _ensure_demo_fleet(root: Path, args: argparse.Namespace) -> None:
    """Initialize and start the local workstation fleet for `narwhal dev demo` when absent."""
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


def _demo(root: Path, args: argparse.Namespace) -> dict:
    """Initialize and start the local fleet if absent, then run the demo."""
    _ensure_demo_fleet(root, args)
    return demo.run(
        root, seconds=args.phase_seconds, concurrency=args.concurrency, interval=args.interval
    )
