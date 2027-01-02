"""Multi-fleet execution for inspection, HAProxy load generation, and lifecycle commands."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from rich import box
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import failure
from ..terminal import confirm
from ..terminal.ask_stream import TurnStreamRenderer, repl_available, run_chat_repl
from ..terminal.console import active_theme, chip, interactive_console, render_console
from . import ask as fleet_ask
from . import endpoint, names
from .names import SavedFleet


def _dispatch_single(args: argparse.Namespace) -> int:
    """Dispatch one parsed single-fleet `argparse.Namespace` to its package handler."""
    if args.command == "diagnostics":
        from ..diagnostics import bundle

        return bundle.run(args)
    if args.command == "doctor":
        from ..diagnostics import doctor

        return doctor.run(args)
    if args.command == "deploy":
        from ..deployment import cli as deploy_cli

        return deploy_cli.run(args)
    if args.command == "fleet":
        from . import cli as fleet_cli

        return fleet_cli.run(args)
    if args.command == "observe":
        from ..observability.stack import cli as observe_cli

        return observe_cli.run(args)
    if args.command == "journal":
        from ..observability import journal_cli

        return journal_cli.run(args)
    if args.command == "dev":
        from ..dev import cli as dev_cli

        return dev_cli.run(args)
    raise ValueError(f"unsupported multi-fleet command {args.command!r}")


def _print_fleet_header(
    console: Console,
    name: str,
    saved: SavedFleet,
    *,
    first: bool,
) -> None:
    """Render a frameless fleet section heading before per-fleet text output."""
    theme = active_theme()
    ascii_only = console.options.ascii_only
    lead = "> " if ascii_only else "▸ "
    dot = " - " if ascii_only else " · "
    if not first:
        console.print(Text(""))
    console.print(
        Text.assemble(
            (lead, theme.info),
            (name, theme.strong),
            (f"  {saved.target}{dot}{saved.location}", theme.muted),
        ),
        soft_wrap=True,
    )


def _replace_out_arg(argv: Sequence[str], new_out: Path) -> list[str]:
    """Return `argv` with `--out` rewritten to `new_out`."""
    replaced: list[str] = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            replaced.extend(argv[idx:])
            break
        if arg == "--out" and idx + 1 < len(argv):
            replaced.extend(["--out", str(new_out)])
            idx += 2
            continue
        if arg.startswith("--out="):
            replaced.append(f"--out={new_out}")
            idx += 1
            continue
        replaced.append(arg)
        idx += 1
    return replaced


def _absolutize_rest_paths(
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    cwd: Path,
) -> list[str]:
    """Resolve user-supplied `Path` option values in `rest_argv` against `cwd`."""
    _, leaf = names._leaf(parser, rest_argv)
    path_flags = {
        opt for action in leaf._actions if action.type is Path for opt in action.option_strings
    }
    if not path_flags:
        return list(rest_argv)
    out: list[str] = []
    idx = 0
    while idx < len(rest_argv):
        item = rest_argv[idx]
        if item == "--":
            out.extend(rest_argv[idx:])
            break
        if item in path_flags and idx + 1 < len(rest_argv):
            raw_val = Path(rest_argv[idx + 1]).expanduser()
            resolved = raw_val if raw_val.is_absolute() else (cwd / raw_val)
            out.extend([item, str(resolved)])
            idx += 2
            continue
        flag, sep, val = item.partition("=")
        if sep and flag in path_flags:
            raw_val = Path(val).expanduser()
            resolved = raw_val if raw_val.is_absolute() else (cwd / raw_val)
            out.append(f"{flag}={resolved}")
            idx += 1
            continue
        out.append(item)
        idx += 1
    return out


def _execute_fleet_subcommand(
    name: str,
    saved: SavedFleet,
    fleet_rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    *,
    operation: str,
    original_cwd: Path,
) -> results.SubresultCapture:
    """Run one fleet's expanded command with isolated working directory, env, and JSON result."""
    fleet_argv = [*fleet_rest_argv, "--fleet", name]
    prior_env: dict[str, str | None] = {}
    with results.capture_subresult(operation) as (cap, child):
        try:
            for key, value in names.environment(fleet_argv).items():
                prior_env[key] = os.environ.get(key)
                os.environ[key] = value
            directory = names.folder(fleet_argv, parser)
            expanded = names.expand(fleet_argv, parser)
            parsed = parser.parse_args(expanded)
            if directory is not None and parsed.command != "config":
                names.enter(parsed, directory, parser, expanded)
            parsed._raw_argv = list(expanded)
            code = _dispatch_single(parsed)
            cap.finalize(code, child.status)
            if cap.exit_code != 0 and not child.errors:
                results.record_error(
                    cap.status,
                    f"operation completed with {cap.status}",
                    stage=operation,
                )
        except SystemExit as exc:
            status = "success" if exc.code in (None, 0) else "invalid_input"
            cap.status = status
            cap.exit_code = results.EXIT_CODES[status]
            if status != "success":
                results.record_error(
                    "invalid_arguments",
                    "command arguments failed validation",
                    stage="arguments",
                )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RuntimeError,
            httpx.HTTPError,
            subprocess.SubprocessError,
            KeyboardInterrupt,
        ) as exc:
            status, err_code = results._exception(exc)
            cap.status = status
            cap.exit_code = results.EXIT_CODES[status]
            msg = str(exc) or status
            results.record_error(
                err_code,
                msg,
                stage=getattr(exc, "stage", operation),
                context=getattr(exc, "context", None),
            )
            if not results.json_mode():
                print(f"narwhal: {operation}: {name}: {msg}", file=sys.stderr)
        finally:
            os.chdir(original_cwd)
            for key, previous in prior_env.items():
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        cap.data = dict(child.data)
        cap.errors = list(child.errors)
    return cap


def _finalize_multi_results(
    operation: str,
    entries: Sequence[dict[str, Any]],
    *,
    extra_data: Mapping[str, Any] | None = None,
) -> int:
    """Record aggregated per-fleet results and errors and return the most severe exit status."""
    overall_code = results.most_severe_exit(int(item["exit_code"]) for item in entries)
    overall_status = results.status_for_exit(overall_code)
    results.set_status(overall_status)
    payload: dict[str, Any] = {"fleets": list(entries)}
    if extra_data:
        payload.update(extra_data)
    results.set_data(payload)
    for item in entries:
        if int(item["exit_code"]) == 0:
            continue
        fleet_name = str(item["fleet"])
        item_errors = item.get("errors") or []
        if item_errors:
            for err in item_errors:
                if not isinstance(err, Mapping):
                    continue
                ctx = dict(err["context"]) if isinstance(err.get("context"), Mapping) else {}
                ctx.setdefault("fleet", fleet_name)
                results.record_error(
                    str(err.get("code") or item["status"]),
                    f"{fleet_name}: {err.get('message') or item['status']}",
                    stage=str(err.get("stage") or operation),
                    context=ctx,
                )
        else:
            results.record_error(
                str(item["status"]),
                f"{fleet_name}: operation completed with {item['status']}",
                stage=operation,
                context={"fleet": fleet_name},
            )
    return overall_code


def _run_multi_follow(
    command_path: tuple[str, ...],
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    saved_map: Mapping[str, SavedFleet],
) -> int:
    """Stream `--follow` output concurrently across multiple fleets prefixed by fleet name."""
    operation = " ".join(command_path)
    original_cwd = Path.cwd()
    prepared = _absolutize_rest_paths(rest_argv, parser, original_cwd)
    no_follow = [tok for tok in prepared if tok != "--follow"]
    console = render_console()
    lock = threading.Lock()
    codes: dict[str, int] = {}
    stop_event = threading.Event()

    if command_path == ("journal", "tail"):
        from ..observability import journal_cli

        base_args = parser.parse_args(no_follow)

        def follow_one_journal(fleet_name: str) -> None:
            saved = saved_map[fleet_name]
            if saved.host:
                with lock:
                    print(
                        f"narwhal: {operation}: {fleet_name}: --follow requires a local journal",
                        file=sys.stderr,
                    )
                codes[fleet_name] = 2
                return
            try:
                expanded = names.expand([*no_follow, "--fleet", fleet_name], parser)
                parsed = parser.parse_args(expanded)
                j_path = journal_cli.resolve_journal(parsed.journal, parsed.run, cwd=original_cwd)

                def emit_row(row: dict[str, Any]) -> None:
                    formatted = journal_cli._format_tail_row(row, no_color=bool(console.no_color))
                    with lock:
                        console.print(Text.assemble((f"[{fleet_name}] ", "bold"), formatted))
                        console.file.flush()

                def wait_poll(sec: float) -> None:
                    if stop_event.wait(sec):
                        raise KeyboardInterrupt

                journal_cli.tail_journal(
                    j_path,
                    limit=base_args.tail,
                    follow=True,
                    slow_ms=base_args.slow_ms,
                    failed=base_args.failed,
                    retries=base_args.retries,
                    lending=base_args.lending,
                    sleep=wait_poll,
                    on_row=emit_row,
                )
                codes[fleet_name] = 0
            except KeyboardInterrupt:
                codes[fleet_name] = 0
            except (FileNotFoundError, ValueError) as exc:
                with lock:
                    print(f"narwhal: {operation}: {fleet_name}: {exc}", file=sys.stderr)
                codes[fleet_name] = 2
            except OSError as exc:
                with lock:
                    print(f"narwhal: {operation}: {fleet_name}: {exc}", file=sys.stderr)
                codes[fleet_name] = 4

        worker_fn = follow_one_journal
    else:
        from ..deployment import logs as deploy_logs
        from ..deployment.spec import fleet_spec
        from . import cli as fleet_cli

        def follow_one_logs(fleet_name: str) -> None:
            saved = saved_map[fleet_name]
            if saved.host:
                with lock:
                    print(
                        f"narwhal: {operation}: {fleet_name}: "
                        f"fleet logs --follow applies to local log files; "
                        f"{saved.location} is remote",
                        file=sys.stderr,
                    )
                codes[fleet_name] = 2
                return
            try:
                expanded = names.expand([*no_follow, "--fleet", fleet_name], parser)
                parsed = parser.parse_args(expanded)
                if parsed.tail < 1:
                    raise ValueError("--tail must be at least 1")
                base_dir = Path(saved.directory) if saved.directory else original_cwd
                if parsed.fleet is not None and not parsed.fleet.is_absolute():
                    parsed.fleet = base_dir / parsed.fleet
                if parsed.run is not None and not parsed.run.is_absolute():
                    parsed.run = base_dir / parsed.run
                fleet_cli._defaults(parsed)
                fleet_cli._check(parsed)
                loaded: Mapping[str, str] = {}
                if parsed.target != "local" and parsed.fleet is not None:
                    loaded = fleet_spec.load(
                        parsed.fleet,
                        target=parsed.target,
                        environ=os.environ,
                        base=base_dir,
                    ).env
                extra_secrets = (
                    deploy_logs.local_secrets(parsed.run)
                    if parsed.target == "local" and parsed.run is not None
                    else []
                )
                redactor = deploy_logs.build_redactor(
                    {**os.environ, **loaded}, extra_secrets=extra_secrets
                )

                def emit_log_line(line: deploy_logs.LogLine) -> None:
                    formatted = deploy_logs.format_line(line, no_color=bool(console.no_color))
                    with lock:
                        console.print(Text.assemble((f"[{fleet_name}] ", "bold"), formatted))
                        console.file.flush()

                if parsed.target == "local":
                    deploy_logs.read_local_logs(
                        parsed.run,
                        redactor,
                        targets=parsed.targets,
                        tail=parsed.tail,
                        follow=True,
                        on_line=emit_log_line,
                        stop_event=stop_event,
                    )
                elif parsed.target == "kubernetes":
                    namespace = fleet_cli._explain_namespace(parsed)
                    deploy_logs.read_kubernetes_logs(
                        namespace,
                        redactor,
                        targets=parsed.targets,
                        tail=parsed.tail,
                        follow=True,
                        on_line=emit_log_line,
                        stop_event=stop_event,
                    )
                else:
                    if parsed.run is None:
                        raise ValueError("--run is required to resolve remote SSH container logs")
                    entries = deploy_logs.resolve_ssh_entries(
                        parsed.run.resolve(), {**os.environ, **loaded}, targets=parsed.targets
                    )
                    if not entries:
                        deploy_logs.read_local_logs(
                            parsed.run.resolve(),
                            redactor,
                            targets=parsed.targets,
                            tail=parsed.tail,
                            follow=True,
                            on_line=emit_log_line,
                            stop_event=stop_event,
                        )
                    else:
                        deploy_logs.read_ssh_container_logs(
                            entries,
                            redactor,
                            known_hosts=loaded.get("NARWHAL_SSH_KNOWN_HOSTS"),
                            jump=loaded.get("NARWHAL_SSH_JUMP"),
                            tail=parsed.tail,
                            follow=True,
                            on_line=emit_log_line,
                            stop_event=stop_event,
                        )
                codes[fleet_name] = 0
            except KeyboardInterrupt:
                codes[fleet_name] = 0
            except (FileNotFoundError, ValueError, KeyError, TypeError) as exc:
                with lock:
                    print(f"narwhal: {operation}: {fleet_name}: {exc}", file=sys.stderr)
                codes[fleet_name] = 2
            except (OSError, RuntimeError) as exc:
                with lock:
                    print(f"narwhal: {operation}: {fleet_name}: {exc}", file=sys.stderr)
                codes[fleet_name] = 4

        worker_fn = follow_one_logs

    threads = [threading.Thread(target=worker_fn, args=(n,), daemon=True) for n in selected_names]
    for thread in threads:
        thread.start()
    try:
        while any(thread.is_alive() for thread in threads):
            for thread in threads:
                thread.join(0.2)
    except KeyboardInterrupt:
        stop_event.set()
        for thread in threads:
            thread.join(1.0)
        return 130
    return results.most_severe_exit(codes.values())


def _run_multi_read(
    command_path: tuple[str, ...],
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    saved_map: Mapping[str, SavedFleet],
) -> int:
    """Execute one of the 9 read-only inspection commands across `selected_names`."""
    operation = " ".join(command_path)
    results.set_operation(operation)
    probe_argv = (
        [*rest_argv, "--router", "http://127.0.0.1"]
        if command_path == ("diagnostics", "collect") and not names._has_flag(rest_argv, "--router")
        else list(rest_argv)
    )
    base_args = parser.parse_args(probe_argv)
    if getattr(base_args, "follow", False):
        if results.json_mode():
            raise ValueError("--follow streams continuously; run it without --format json")
        return _run_multi_follow(command_path, selected_names, rest_argv, parser, saved_map)

    original_cwd = Path.cwd()
    prepared_rest = _absolutize_rest_paths(rest_argv, parser, original_cwd)
    extra_top: dict[str, Any] = {}

    if command_path == ("diagnostics", "collect"):
        out_root = Path(base_args.out).expanduser()
        if not out_root.is_absolute():
            out_root = original_cwd / out_root
        if not out_root.parent.is_dir():
            err = FileNotFoundError(f"bundle parent directory does not exist: {out_root.parent}")
            if results.json_mode():
                raise err
            return failure("narwhal", operation, err, 2)
        if out_root.exists() and not out_root.is_dir():
            err_exists = FileExistsError(f"bundle output path already exists: {out_root}")
            if results.json_mode():
                raise err_exists
            return failure("narwhal", operation, err_exists, 2)
        collisions = [n for n in selected_names if (out_root / n).exists()]
        if collisions:
            err_col = FileExistsError(
                f"bundle subdirectory already exists: {out_root / collisions[0]}"
            )
            if results.json_mode():
                raise err_col
            return failure("narwhal", operation, err_col, 2)
        out_root.mkdir(mode=0o700, parents=False, exist_ok=True)
        extra_top["bundle"] = str(out_root)

    console = None if results.json_mode() else render_console()
    entries: list[dict[str, Any]] = []
    for index, name in enumerate(selected_names):
        saved = saved_map[name]
        if console is not None:
            _print_fleet_header(console, name, saved, first=index == 0)
        per_fleet_rest = (
            _replace_out_arg(prepared_rest, Path(extra_top["bundle"]) / name)
            if command_path == ("diagnostics", "collect")
            else prepared_rest
        )
        cap = _execute_fleet_subcommand(
            name,
            saved,
            per_fleet_rest,
            parser,
            operation=operation,
            original_cwd=original_cwd,
        )
        entries.append(
            {
                "fleet": name,
                "target": saved.target,
                "location": saved.location,
                "status": cap.status,
                "exit_code": cap.exit_code,
                "data": cap.data,
                "errors": cap.errors,
            }
        )
        if cap.exit_code == 130 or cap.status == "interrupted":
            break
    return _finalize_multi_results(operation, entries, extra_data=extra_top)


def _confirm_multi_down(
    selected_names: Sequence[str],
    saved_map: Mapping[str, SavedFleet],
    *,
    delete: bool,
    assume_yes: bool,
) -> bool:
    """List every named fleet and prompt `[y/N]` before stopping multiple fleets."""
    action_label = "down --delete" if delete else "down"
    impact = (
        f"Stops {len(selected_names)} fleets and deletes local run directories where --delete "
        "applies."
        if delete
        else f"Stops {len(selected_names)} named fleets."
    )
    details = [
        f"{name} ({saved_map[name].target}: {saved_map[name].location})" for name in selected_names
    ]
    return confirm.prompt_confirmation(
        command="narwhal deploy",
        action=action_label,
        target_summary=", ".join(selected_names),
        impact=impact,
        details=details,
        assume_yes=assume_yes,
        json_error="stopping multiple fleets with --format json requires --yes",
    )


def _run_multi_lifecycle(
    command_path: tuple[str, ...],
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    saved_map: Mapping[str, SavedFleet],
) -> int:
    """Execute `narwhal deploy run` or `narwhal deploy down` across `selected_names`."""
    operation = " ".join(command_path)
    results.set_operation(operation)
    base_args = parser.parse_args(list(rest_argv))
    action = command_path[1]

    if action == "down":
        try:
            confirmed = _confirm_multi_down(
                selected_names,
                saved_map,
                delete=bool(getattr(base_args, "delete", False)),
                assume_yes=bool(getattr(base_args, "yes", False)),
            )
        except ValueError as error:
            if results.json_mode():
                raise
            return failure("narwhal", operation, error, 2)
        if not confirmed:
            results.set_status("interrupted")
            results.set_data({"status": "cancelled", "fleets": []})
            return 130

    original_cwd = Path.cwd()
    prepared_rest = _absolutize_rest_paths(rest_argv, parser, original_cwd)
    console = None if results.json_mode() else render_console()
    entries: list[dict[str, Any]] = []

    for index, name in enumerate(selected_names):
        saved = saved_map[name]
        if console is not None:
            _print_fleet_header(console, name, saved, first=index == 0)
        per_fleet_rest = list(prepared_rest)
        if (
            action == "run"
            and saved.target == "local"
            and not names._has_flag(per_fleet_rest, "--alongside")
        ):
            per_fleet_rest.append("--alongside")
        if (
            action == "down"
            and not names._has_flag(per_fleet_rest, "--yes")
            and "-y" not in per_fleet_rest
        ):
            per_fleet_rest.append("--yes")
        cap = _execute_fleet_subcommand(
            name,
            saved,
            per_fleet_rest,
            parser,
            operation=operation,
            original_cwd=original_cwd,
        )
        entries.append(
            {
                "fleet": name,
                "target": saved.target,
                "location": saved.location,
                "status": cap.status,
                "exit_code": cap.exit_code,
                "data": cap.data,
                "errors": cap.errors,
            }
        )
        if cap.exit_code == 130 or cap.status == "interrupted":
            break
    return _finalize_multi_results(operation, entries)


def _format_ms(value: float | None) -> str:
    """Format a latency in seconds as milliseconds below 1 s or seconds otherwise."""
    if value is None:
        return "-"
    if value < 1.0:
        return f"{value * 1000:.1f} ms" if value < 0.1 else f"{value * 1000:.0f} ms"
    return f"{value:.2f} s"


def _print_per_fleet_load_table(fleets_rows: Sequence[Mapping[str, Any]]) -> None:
    """Render a frameless `box.SIMPLE_HEAD` per-fleet load breakdown table."""
    if not fleets_rows:
        return
    console, theme = render_console(), active_theme()
    muted = bool(console.no_color)
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Fleet", no_wrap=True)
    table.add_column("Weight", justify="right", no_wrap=True)
    table.add_column("Served", justify="right", no_wrap=True)
    table.add_column("Failed", justify="right", no_wrap=True)
    table.add_column("Throughput", justify="right", no_wrap=True)
    table.add_column("TTFT p50 / p95", justify="right", no_wrap=True)
    table.add_column("TPOT p50 / p95", justify="right", no_wrap=True)
    for row in fleets_rows:
        failed = int(row.get("failed") or 0)
        served = int(row.get("served") or 0)
        total = int(row.get("requests") or 0)
        tps = row.get("output_tokens_per_second")
        rps = row.get("requests_per_second")
        rate_label = (
            f"{tps:,.1f} tok/s"
            if isinstance(tps, int | float)
            else (f"{rps} req/s" if isinstance(rps, int | float) else "-")
        )
        raw_ttft = row.get("ttft_s")
        ttft: Mapping[str, Any] = raw_ttft if isinstance(raw_ttft, Mapping) else {}
        raw_tpot = row.get("tpot_s")
        tpot: Mapping[str, Any] = raw_tpot if isinstance(raw_tpot, Mapping) else {}
        fail_style = "" if muted else (theme.bad if failed else theme.ok)
        table.add_row(
            Text(str(row.get("fleet") or "-"), style=theme.strong),
            str(row.get("weight") or "-"),
            f"{served}/{total}",
            Text(str(failed), style=fail_style),
            rate_label,
            f"{_format_ms(ttft.get('p50'))} / {_format_ms(ttft.get('p95'))}",
            f"{_format_ms(tpot.get('p50'))} / {_format_ms(tpot.get('p95'))}",
        )
    console.print(table)


def _enrich_fleet_load_rows(
    rows: Sequence[Mapping[str, Any]],
    active_ep: endpoint.ActiveEndpoint,
) -> list[dict[str, Any]]:
    """Attach `target`, `location`, `slots`, and `weight` from `active_ep` to per-fleet rows."""
    meta = {item.name: item for item in active_ep.fleets}
    enriched: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("fleet") or "")
        info = meta.get(name)
        enriched.append(
            {
                "fleet": name,
                **({"target": info.target, "location": info.location} if info else {}),
                "slots": info.slots if info else None,
                "weight": info.weight if info else None,
                **dict(row),
            }
        )
    return enriched


def _single_model_for_load(
    active_ep: endpoint.ActiveEndpoint,
    selected_names: Sequence[str],
) -> str:
    """Verify all selected fleets serve the same model for multi-fleet `ask` or `demo`."""
    models = list(dict.fromkeys(item.model for item in active_ep.fleets if item.model))
    if not models:
        raise ValueError("cannot determine served model for the selected fleets")
    if len(models) > 1:
        pairs = ", ".join(f"{item.name}={item.model}" for item in active_ep.fleets)
        raise ValueError(
            f"selected fleets serve different models ({pairs}); choose fleets serving one model "
            "or start narwhal fleets endpoint up to route multiple models simultaneously"
        )
    return models[0]


def _run_multi_ask(
    command_path: tuple[str, ...],
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    saved_map: Mapping[str, SavedFleet],
) -> int:
    """Send `dev ask` or `fleet ask` traffic through the multi-fleet HAProxy endpoint."""
    from ..dev import ask as dev_ask
    from ..dev import cli as dev_cli

    operation = " ".join(command_path)
    results.set_operation(operation)
    args = parser.parse_args(list(rest_argv))
    if command_path == ("dev", "ask"):
        dev_cli.check_arguments(parser, args)
    else:
        if (
            args.prompt is None
            and args.repeat is None
            and not repl_available(json_mode=results.json_mode())
        ):
            if results.json_mode():
                raise ValueError(
                    "fleet ask takes a prompt, --repeat for the built-in prompts, or both"
                )
            return failure(
                "narwhal",
                operation,
                ValueError("fleet ask takes a prompt, --repeat for the built-in prompts, or both"),
                2,
            )
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            err = ValueError("--repeat, --concurrency and --max-tokens must be positive")
            if results.json_mode():
                raise err
            return failure("narwhal", operation, err, 2)

    raw = bool(getattr(args, "raw", False))
    timeout_s = float(getattr(args, "timeout", None) or dev_ask.REQUEST_TIMEOUT_S)
    api_headers = fleet_ask.api_headers_from(os.environ)

    try:
        with endpoint.ephemeral(selected_names, saved_map=saved_map) as active_ep:
            model = _single_model_for_load(active_ep, selected_names)
            if args.prompt is None and args.repeat is None:

                def send_repl_turn(
                    messages: list[dict[str, str]],
                    max_tokens: int,
                    on_text: Any,
                    on_reasoning: Any,
                ) -> dict[str, Any]:
                    body = dev_ask._body(
                        model, "", max_tokens, {"temperature": 0}, messages=messages
                    )
                    many_kw: dict[str, Any] = {
                        "headers": api_headers or None,
                        "timeout_s": timeout_s,
                    }
                    if on_reasoning is not None:
                        many_kw["on_reasoning"] = on_reasoning
                    answers, _ = asyncio.run(
                        dev_ask._many(
                            active_ep.url,
                            [body],
                            1,
                            None,
                            on_text=on_text,
                            **many_kw,
                        )
                    )
                    ans = answers[0]
                    if not ans.ok:
                        raise RuntimeError(f"the request failed: {ans.error}")
                    return {
                        "status": "answered",
                        "endpoint": active_ep.url,
                        "fleet": ans.fleet,
                        "model": model,
                        "reply": ans.text,
                        "ttft_s": dev_ask._round(ans.ttft_s, 4),
                        "output_tokens": ans.output_tokens,
                        "tokens_per_second": dev_ask._round(
                            None if not ans.tpot_s else 1 / ans.tpot_s, 1
                        ),
                        "engines": {"prefill": None, "decode": None},
                    }

                return run_chat_repl(
                    send_turn=send_repl_turn,
                    print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=raw),
                    fetch_state=lambda: (
                        active_ep.url,
                        None,
                        "inspect per-fleet state with narwhal fleet explain --fleet "
                        + ",".join(selected_names),
                    ),
                    explain_builder=lambda _doc, _url: {},
                    max_tokens=args.max_tokens,
                    raw=raw,
                    title=f"narwhal {operation}",
                )

            if args.repeat is None:
                bodies = [
                    dev_ask._body(model, args.prompt or "", args.max_tokens, {"temperature": 0})
                ]
            else:
                prompts = [
                    args.prompt or dev_ask.PROMPTS[i % len(dev_ask.PROMPTS)]
                    for i in range(args.repeat)
                ]
                bodies = [dev_ask._body(model, text, args.max_tokens, {}) for text in prompts]

            streamed = {"wrote": False, "ended_nl": False}
            tty_console = (
                None
                if (raw or args.repeat is not None)
                else interactive_console(json=results.json_mode())
            )
            renderer_cm: contextlib.AbstractContextManager[TurnStreamRenderer | None] = (
                TurnStreamRenderer(tty_console, manage_raw_terminal=True)
                if tty_console is not None
                else contextlib.nullcontext(None)
            )

            def emit_piece(piece: str) -> None:
                streamed["wrote"] = True
                streamed["ended_nl"] = piece.endswith("\n")
                sys.stdout.write(piece)
                sys.stdout.flush()

            with renderer_cm as renderer:
                if renderer is not None:
                    text_cb: Any = renderer.on_text
                    extra_cb: dict[str, Any] = {"on_reasoning": renderer.on_reasoning}
                else:
                    text_cb = (
                        emit_piece if (args.repeat is None and not results.json_mode()) else None
                    )
                    extra_cb = {}
                answers, elapsed_s = asyncio.run(
                    dev_ask._many(
                        active_ep.url,
                        bodies,
                        args.concurrency if args.repeat is not None else 1,
                        None,
                        on_text=text_cb,
                        headers=api_headers or None,
                        timeout_s=timeout_s,
                        **extra_cb,
                    )
                )
                combined = dev_ask.summarize_answers(
                    answers,
                    elapsed_s,
                    args.concurrency if args.repeat is not None else 1,
                    fleet_names=selected_names,
                )
                per_fleet = _enrich_fleet_load_rows(combined.get("fleets") or [], active_ep)
                if args.repeat is None:
                    ans = answers[0]
                    if not ans.ok:
                        raise RuntimeError(f"the request failed: {ans.error}")
                    meta = ans.narwhal if isinstance(ans.narwhal, Mapping) else {}
                    eng_obj = meta.get("engines")
                    raw_eng: Mapping[str, Any] = eng_obj if isinstance(eng_obj, Mapping) else {}
                    result_doc: dict[str, Any] = {
                        "status": "answered",
                        "endpoint": active_ep.url,
                        "reused_endpoint": active_ep.reused,
                        "model": model,
                        "fleet": ans.fleet,
                        "reply": ans.text,
                        "requests": 1,
                        "served": 1,
                        "failed": 0,
                        "ttft_s": dev_ask._round(ans.ttft_s, 4),
                        "tpot_s": dev_ask._round(ans.tpot_s, 4),
                        "output_tokens": ans.output_tokens,
                        "tokens_per_second": dev_ask._round(
                            None if not ans.tpot_s else 1 / ans.tpot_s, 1
                        ),
                        "engines": {
                            "prefill": raw_eng.get("prefill"),
                            "decode": raw_eng.get("decode"),
                        },
                        "fleets": per_fleet,
                    }
                    if ans.reasoning:
                        result_doc["reasoning"] = ans.reasoning
                        result_doc["reasoning_tokens"] = ans.reasoning_tokens
                        result_doc["reasoning_seconds"] = dev_ask._round(ans.reasoning_seconds, 4)
                    if renderer is not None:
                        renderer.finish(result_doc)
                        streamed = {"wrote": True, "ended_nl": True}
                else:
                    result_doc = {
                        **combined,
                        "endpoint": active_ep.url,
                        "reused_endpoint": active_ep.reused,
                        "model": model,
                        "fleets": per_fleet,
                    }
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except ValueError as error:
        if results.json_mode():
            raise
        return failure("narwhal", operation, error, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", operation, error, 1 if command_path[0] == "dev" else 4)

    results.set_data(result_doc)
    failed = int(result_doc.get("failed") or 0)
    if failed:
        results.set_status("failed_gate")
        results.record_error("gate_failed", f"{failed} of {result_doc['requests']} requests failed")
    else:
        results.set_status("success")
    if not results.json_mode():
        if args.repeat is None:
            dev_cli.print_ask_footer(result_doc, streamed, raw=raw)
            _print_per_fleet_load_table(result_doc["fleets"])
        else:
            dev_cli.print_repeat_summary(result_doc)
            _print_per_fleet_load_table(result_doc["fleets"])
    return 1 if failed else 0


def _open_demo_trackers(
    selected_names: Sequence[str],
    saved_map: Mapping[str, SavedFleet],
) -> list[Any]:
    """Construct one polling `Tracker` per named fleet for `narwhal dev demo`."""
    from ..app import fleets as app_fleets

    trackers = []
    for name in selected_names:
        saved = saved_map[name]
        if saved.target == "local" and not saved.host:
            source = app_fleets._local(Path(saved.run), name)
        else:
            source = app_fleets._saved(name, saved)
        trackers.append(app_fleets.Tracker(source))
    return trackers


def _render_demo_live_frame(
    console: Console,
    load: Any,
    active_ep: endpoint.ActiveEndpoint,
    snapshots: Sequence[Mapping[str, Any]],
) -> RenderableType:
    """Build a frameless Rich live renderable for multi-fleet `narwhal dev demo`."""
    theme = active_theme()
    muted = bool(console.no_color)
    note = load.note() or "starting load"
    header = Text.assemble(
        ("narwhal dev demo  ", theme.strong),
        (f"{active_ep.url}  ", theme.code),
        (note, theme.info),
    )
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Fleet", no_wrap=True)
    table.add_column("Weight", justify="right", no_wrap=True)
    table.add_column("Split", no_wrap=True)
    table.add_column("Switches", justify="right", no_wrap=True)
    table.add_column("Router Served", justify="right", no_wrap=True)
    weights = {item.name: item.weight for item in active_ep.fleets}
    for snap in snapshots:
        name = str(snap.get("name") or "-")
        engines = snap.get("engines") or []
        roles = [str(e.get("role") or "") for e in engines if isinstance(e, Mapping)]
        if snap.get("reachable"):
            split_cell: RenderableType = Text.assemble(
                chip(f"{roles.count('prefill')}P", "cyan", no_color=muted),
                " ",
                chip(f"{roles.count('decode')}D", "magenta", no_color=muted),
            )
            switches_label = str(snap.get("switches") or 0)
            served_label = str(snap.get("served") or 0)
        else:
            split_cell = Text(str(snap.get("trouble") or "serving"), style=theme.muted)
            switches_label = "-"
            served_label = "-"
        table.add_row(
            Text(name, style=theme.strong),
            str(weights.get(name, 1)),
            split_cell,
            switches_label,
            served_label,
        )
    return Group(header, table)


def _print_multi_demo_summary(result: Mapping[str, Any]) -> None:
    """Print combined and per-fleet summary tables for multi-fleet `narwhal dev demo`."""
    console, theme = render_console(), active_theme()
    muted = bool(console.no_color)
    failed = int(result.get("failed") or 0)
    state = str(result.get("status") or "completed")
    state_style = (
        ""
        if muted
        else (theme.bad if failed else (theme.warn if state == "interrupted" else theme.ok))
    )
    console.print(
        Text.assemble(
            (f"demo {state}", f"bold {state_style}".strip() if state_style else "bold"),
            (
                f"  ·  {result.get('endpoint')}  ·  {result.get('role_switches', 0)} role switches"
                f"  ·  {result.get('requests', 0)} requests, {failed} failed",
                "" if muted else theme.muted,
            ),
        ),
        soft_wrap=True,
    )
    phases = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    phases.add_column("Phase", no_wrap=True)
    phases.add_column("Sent", justify="right", no_wrap=True)
    phases.add_column("Failed", justify="right", no_wrap=True)
    for idx, phase in enumerate(result.get("phases") or [], 1):
        p_fail = int(phase.get("failed") or 0)
        phases.add_row(
            f"{idx}  {phase.get('name', '')} ({result.get('phase_seconds', 0):g}s)",
            str(phase.get("requests", 0)),
            Text(str(p_fail), style="" if muted else (theme.bad if p_fail else theme.ok)),
        )
    console.print(phases)
    _print_per_fleet_load_table(result.get("fleets") or [])


def _run_multi_demo(
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
    saved_map: Mapping[str, SavedFleet],
) -> int:
    """Run two-phase `narwhal dev demo` traffic through the multi-fleet HAProxy endpoint."""
    from ..dev import ask as dev_ask
    from ..dev import cli as dev_cli
    from ..dev import demo as dev_demo
    from ..dev import target as local_target

    operation = "dev demo"
    results.set_operation(operation)
    args = parser.parse_args(list(rest_argv))
    dev_cli.check_arguments(parser, args)
    single_init_flags = [
        flag
        for flag, attr in (
            ("--model-name", "model_name"),
            ("--accelerator", "accelerator"),
            ("--engine-count", "engine_count"),
            ("--port-base", "port_base"),
        )
        if getattr(args, attr, None) is not None
    ]
    if single_init_flags:
        err = ValueError(
            f"{', '.join(single_init_flags)} configures a single new local fleet; "
            "initialize saved fleets individually before running multi-fleet dev demo"
        )
        if results.json_mode():
            raise err
        return failure("narwhal", operation, err, 2)

    try:
        for name in selected_names:
            saved = saved_map[name]
            if saved.target == "local" and not saved.host:
                root = Path(saved.run).expanduser().resolve()
                fleet_file = root / local_target.FLEET_FILE
                if fleet_file.is_file() and not (root / "instance.json").is_file():
                    loaded_local = local_target.load(fleet_file)
                    local_target.run(loaded_local, root, alongside=True)

        with endpoint.ephemeral(selected_names, saved_map=saved_map) as active_ep:
            model = _single_model_for_load(active_ep, selected_names)
            load = dev_demo.Load(
                active_ep.url,
                model,
                {},
                args.phase_seconds,
                args.concurrency,
            )
            trackers = _open_demo_trackers(selected_names, saved_map)
            sender = threading.Thread(target=load.run, name="multi-dev-demo-load", daemon=True)
            sender.start()
            interrupted = False
            tty_console = interactive_console(json=results.json_mode())
            try:
                if tty_console is not None:
                    with Live(
                        _render_demo_live_frame(tty_console, load, active_ep, []),
                        console=tty_console,
                        transient=True,
                        refresh_per_second=4,
                    ) as live:
                        while not load.done.is_set():
                            for tr in trackers:
                                tr.poll()
                            snaps = [tr.snapshot() for tr in trackers]
                            live.update(
                                _render_demo_live_frame(tty_console, load, active_ep, snaps)
                            )
                            load.done.wait(min(args.interval, 0.5))
                else:
                    while sender.is_alive():
                        sender.join(0.2)
            except KeyboardInterrupt:
                interrupted = True
            finally:
                if interrupted or not load.done.is_set():
                    load.cancel()
                    sender.join()
                for tr in trackers:
                    tr.poll()
                final_snaps = {str(tr.source.name): tr.snapshot() for tr in trackers}
                for tr in trackers:
                    tr.close()

            if load.error is not None:
                raise load.error

            all_answers = [ans for phase in load.phases for ans in phase.answers]
            total_elapsed = sum(phase.elapsed_s for phase in load.phases)
            combined = dev_ask.summarize_answers(
                all_answers,
                total_elapsed,
                args.concurrency,
                fleet_names=selected_names,
            )
            enriched_fleets = _enrich_fleet_load_rows(combined.get("fleets") or [], active_ep)
            total_switches = 0
            combined_prefill = 0
            combined_decode = 0
            for row in enriched_fleets:
                snap = final_snaps.get(row["fleet"]) or {}
                engines = snap.get("engines") or []
                roles = [str(e.get("role") or "") for e in engines if isinstance(e, Mapping)]
                p_count = roles.count("prefill")
                d_count = roles.count("decode")
                sw = int(snap.get("switches") or 0)
                row["role_switches"] = sw
                row["split"] = {"prefill": p_count, "decode": d_count}
                total_switches += sw
                combined_prefill += p_count
                combined_decode += d_count

            phase_rows = []
            for phase in load.phases:
                p_summary = dev_ask.summarize_answers(
                    phase.answers,
                    phase.elapsed_s,
                    args.concurrency,
                    fleet_names=selected_names,
                )
                phase_rows.append(
                    {
                        "name": phase.name,
                        "requests": phase.requests,
                        "failed": phase.failed,
                        "fleets": p_summary.get("fleets") or [],
                    }
                )

            result_doc = {
                "status": "interrupted" if interrupted else "completed",
                "endpoint": active_ep.url,
                "reused_endpoint": active_ep.reused,
                "model": model,
                "concurrency": args.concurrency,
                "phase_seconds": args.phase_seconds,
                "seconds": combined["seconds"],
                "requests": combined["requests"],
                "served": combined["served"],
                "failed": combined["failed"],
                "requests_per_second": combined["requests_per_second"],
                "output_tokens_per_second": combined["output_tokens_per_second"],
                "ttft_s": combined["ttft_s"],
                "tpot_s": combined["tpot_s"],
                "phases": phase_rows,
                "role_switches": total_switches,
                "split": {"prefill": combined_prefill, "decode": combined_decode},
                "fleets": enriched_fleets,
            }
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except ValueError as error:
        if results.json_mode():
            raise
        return failure("narwhal", operation, error, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", operation, error, 1)

    results.set_data(result_doc)
    if interrupted:
        results.set_status("interrupted")
        if not results.json_mode():
            _print_multi_demo_summary(result_doc)
        return 130
    failed = int(result_doc.get("failed") or 0)
    if failed:
        results.set_status("failed_gate")
        results.record_error("gate_failed", f"{failed} of {result_doc['requests']} requests failed")
    else:
        results.set_status("success")
    if not results.json_mode():
        _print_multi_demo_summary(result_doc)
    return 1 if failed else 0


def run_multi(
    command_path: tuple[str, ...],
    selected_names: Sequence[str],
    rest_argv: Sequence[str],
    parser: argparse.ArgumentParser,
) -> int:
    """Dispatch a multi-fleet CLI invocation across inspection, load, or lifecycle runners."""
    saved_map = names.load()
    if command_path in names.MULTI_READ_COMMANDS:
        return _run_multi_read(command_path, selected_names, rest_argv, parser, saved_map)
    if command_path in names.MULTI_LIFECYCLE_COMMANDS:
        return _run_multi_lifecycle(command_path, selected_names, rest_argv, parser, saved_map)
    if command_path == ("dev", "demo"):
        return _run_multi_demo(selected_names, rest_argv, parser, saved_map)
    if command_path in (("dev", "ask"), ("fleet", "ask")):
        return _run_multi_ask(command_path, selected_names, rest_argv, parser, saved_map)
    raise ValueError(f"narwhal {' '.join(command_path)} takes one fleet")
