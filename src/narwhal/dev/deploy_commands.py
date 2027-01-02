"""Handlers for `narwhal deploy` actions on the local target."""

from __future__ import annotations

import argparse
import inspect
import re
import sys
import threading
import time
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Any

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..deployment.pipeline import progress, run_record, stages
from ..deployment.pipeline.command_rows import (
    decision_rows,
    invalid,
    live_rows,
    stage_rows,
    stopped_stages,
)
from ..deployment.spec import inputs as deploy_inputs
from ..terminal.confirm import confirm_blast_radius
from ..terminal.console import active_theme
from . import downloads
from . import target as local_target


def _remote_local_run(run_dir: Path | None) -> tuple[str, str] | None:
    """Split `run_dir` into `(host, run)` when it names a remote `HOST:DIR` fleet."""
    if run_dir is None or run_dir.exists():
        return None
    from ..fleet import remote as remote_mod

    matched = re.fullmatch(r"([^\s:/]+):(.+)", str(run_dir))
    if not matched or matched[2].startswith("//"):
        return None
    if not remote_mod.DESTINATION.fullmatch(matched[1]):
        return None
    return matched[1], matched[2]


def _remote_local_command(args: argparse.Namespace, host: str, remote_dir: str) -> int:
    """Execute `narwhal deploy {run,status,down}` on `host` over non-interactive SSH."""
    from ..fleet import remote

    label = f"{host}:{remote_dir}"
    if args.action not in ("run", "status", "down"):
        invalid(args.action, [f"{label} is on another machine; run deploy {args.action} on {host}"])
        return 2
    if (
        args.action == "down"
        and getattr(args, "delete", False)
        and not confirm_blast_radius(
            command="narwhal deploy",
            action="down --delete",
            target_summary=f"local ({label})",
            impact=(
                f"Stops the remote local fleet on {host} and deletes {remote_dir}, including "
                "logs and downloaded assets."
            ),
            assume_yes=bool(getattr(args, "yes", False)),
        )
    ):
        results.set_status("interrupted")
        return 130

    tail = ["deploy", args.action, "--target", "local"]
    if args.action == "run" and getattr(args, "alongside", False):
        tail.append("--alongside")
    if args.action == "down":
        if getattr(args, "delete", False):
            tail.append("--delete")
        tail.append("--yes")

    try:
        code, doc, stderr = remote.run_remote_narwhal(host, remote_dir, tail)
    except OSError as error:
        results.record_error("operation_failed", str(error), stage=args.action)
        results.set_status("error")
        results.set_data({"host": host, "run": label})
        print(f"narwhal: deploy {args.action}: {error}", file=sys.stderr)
        return 4

    if doc is None:
        detail = stderr or f"remote deploy {args.action} on {host} exited {code}"
        results.record_error("operation_failed", detail, stage=args.action)
        results.set_status("error")
        results.set_data({"host": host, "run": label})
        print(f"narwhal: deploy {args.action}: {detail}", file=sys.stderr)
        return code if code in results.STATUS_BY_EXIT else 4

    raw_data = doc.get("data")
    data = dict(raw_data) if isinstance(raw_data, Mapping) else {}
    results.set_data({**data, "host": host, "run": label})
    remote_status = str(doc.get("status") or results.status_for_exit(code))
    if remote_status in results.EXIT_CODES:
        results.set_status(remote_status)
    for err_row in doc.get("errors") or []:
        if isinstance(err_row, Mapping):
            msg = str(err_row.get("message") or remote_status)
            results.record_error(
                str(err_row.get("code") or "operation_failed"),
                msg,
                stage=str(err_row.get("stage") or args.action),
            )
    exit_code = int(doc.get("exit_code", code))
    if exit_code != 0 and remote_status != "degraded":
        err_lines = [
            str(r.get("message"))
            for r in (doc.get("errors") or [])
            if isinstance(r, Mapping) and r.get("message")
        ]
        detail = "; ".join(err_lines) or stderr or remote_status
        print(f"narwhal: deploy {args.action}: {label}: {detail}", file=sys.stderr)
        return exit_code

    if not results.json_mode():
        if args.action == "run":
            for dl in data.get("downloaded") or []:
                print(f"downloaded {dl} on {host}")
            print(f"The fleet on {host} is ready at {data.get('router')}; run {label}.")
        elif args.action == "status":
            print(f"{label}: {data.get('status') or remote_status}")
            for problem in data.get("problems") or []:
                print(f"  {problem}")
        elif args.action == "down":
            for stopped_name in data.get("stopped") or []:
                print(f"{stopped_name}: stopped")
            print(f"{label}: {data.get('status') or 'stopped'}")
    return exit_code


def local_command(args: argparse.Namespace) -> int:
    """Run a `narwhal deploy` action on the local target and return its exit status."""
    if remote_loc := _remote_local_run(args.run):
        return _remote_local_command(args, *remote_loc)
    directory = (args.run or local_target.DEFAULT_RUN).expanduser().absolute()
    path: Path | None = None
    try:
        if args.action == "init":
            return _local_init(args, directory)
        if args.action in ("plan", "run"):
            path = (args.fleet or directory / local_target.FLEET_FILE).expanduser().absolute()
            results.add_artifact("fleet", path)
            fleet = local_target.load(path)
            return (_local_plan if args.action == "plan" else _local_run)(args, fleet, directory)
        if args.action == "status":
            return _local_status(directory)
        return _local_down(args, directory)
    except deploy_inputs.InputError as error:
        invalid(args.action, error.problems, source_path=path)
        return 2
    except metadata.PackageNotFoundError as error:
        results.record_error("runtime_package_missing", str(error), stage="runtime-package")
        results.set_status("invalid_input")
        print(f"narwhal: deploy {args.action}: runtime package missing: {error}", file=sys.stderr)
        return 2


def _init_download_row(name: str, done: int, total: int, rate_bps: float) -> Table:
    """Build a Rich progress row for one local asset download."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True)
    if total > 0:
        grid.add_column(no_wrap=True)
        grid.add_column(no_wrap=True)
        safe_total = max(total, 1)
        grid.add_row(
            Spinner("dots", style="cyan"),
            ProgressBar(
                total=safe_total,
                completed=min(done, safe_total),
                width=20,
                complete_style="bright_cyan",
                finished_style="green",
            ),
            Text(downloads.format_download_progress(name, done, total, rate_bps)),
        )
    else:
        grid.add_column(no_wrap=True)
        grid.add_row(
            Spinner("dots", style="cyan"),
            Text(downloads.format_download_progress(name, done, total, rate_bps)),
        )
    return grid


def _local_init(args: argparse.Namespace, directory: Path) -> int:
    """Write or reuse the local `fleet.yaml` manifest and fetch pinned assets."""
    refused = [
        f"--{option.replace('_', '-')} does not apply to --target local"
        for option in (
            "out",
            "name",
            "hosts",
            "known_hosts",
            "jump",
            "gpus_per_engine",
            "engine_key",
            "backend",
            "transport",
            "release",
            "release_manifest",
            "skip_signature_check",
            "model_token_env",
            "router_pair",
            "interface",
        )
        if getattr(args, option)
    ]
    if refused:
        invalid(args.action, refused)
        return 2
    fields: dict[str, Any] = {}
    for option, field in (
        ("engine_count", "engineCount"),
        ("port_base", "portBase"),
        ("accelerator", "accelerator"),
        ("model", "model"),
    ):
        if getattr(args, option) is not None:
            fields[field] = getattr(args, option)
    if "model" in fields:
        fields["model"] = str(Path(fields["model"]).expanduser().absolute())
    template = args.template
    if template is not None and "/" in template:
        template = str(Path(template).expanduser().absolute())
    results.add_artifact("fleet", directory / local_target.FLEET_FILE)
    console = progress.terminal(results.json_mode())
    if console is not None:
        with (
            Live(
                Text("Preparing local fleet...", style="dim"),
                console=console,
                transient=True,
                refresh_per_second=progress.REFRESH_PER_SECOND,
                redirect_stdout=False,
                redirect_stderr=False,
            ) as live,
            downloads.watch_downloads(
                lambda name, done, total, rate: live.update(
                    _init_download_row(name, done, total, rate), refresh=True
                )
            ),
        ):
            written = local_target.init(directory, template_name=template, local=fields)
    else:
        written = local_target.init(directory, template_name=template, local=fields)
    results.set_data(written)
    verb = "Wrote" if written["status"] == "written" else "Kept"
    print(f"{verb} {written['fleet']}: template {written['template']}")
    for name in written["downloaded"]:
        print(f"  downloaded {name}")
    run = "" if directory == local_target.DEFAULT_RUN.absolute() else f" --run {directory}"
    print(f"Then: narwhal deploy plan --target local{run}")
    return 0


def _local_plan(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    """Print the dry-run stage plan for the local workstation fleet."""
    planned = local_target.plan(fleet, directory)
    notes: list[str] = []
    if planned.result is not None:
        rows = decision_rows(planned.result.decisions)
        notes.extend(planned.result.notes)
    else:
        reason = (
            "no fleet is up, so run starts a new one"
            if planned.instance == "reused"
            else f"run writes the instance from {fleet.path} first"
        )
        rows = []
        for stage in planned.stages:
            rows.append({"stage": stage, "runs": True, "reasons": [reason]})
            print(f"{stage}: runs; {reason}")
    if planned.instance != "reused":
        notes.append(
            "run downloads the files the template pins that the run directory and the Hugging "
            "Face cache lack, then checks the host against the template"
        )
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "fleet": str(fleet.path),
            "instance": planned.instance,
            "stages": rows,
            "hosts": {},
            "notes": notes,
        }
    )
    if planned.problems:
        for problem in planned.problems:
            results.record_error("gate_failed", problem, stage="plan")
            print(f"narwhal: deploy plan: {problem}", file=sys.stderr)
        results.set_status("failed_gate")
        return 1
    return 0


def _local_run(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    """Prepare and start the local workstation fleet and report its readiness."""
    console = progress.terminal(results.json_mode())
    view: progress.View | None = None
    if console is not None:
        served = str((fleet.template.get("model") or {}).get("served_name") or "local")
        port = (fleet.local or {}).get("portBase") or (fleet.template.get("ports") or {}).get(
            "router", 18000
        )
        view = progress.View(
            console,
            title="narwhal deploy run",
            heading=progress.Heading(
                fleet=str(fleet.path),
                release="local",
                hosts="127.0.0.1",
                chips=("local", served),
                address=f"http://127.0.0.1:{port}",
            ),
        )
        view.begin(list(fleet.graph.stages.values()), {}, {})
    try:
        if view is not None:
            with (
                view.shown(),
                downloads.watch_downloads(
                    lambda name, done, total, rate: view.activity(
                        downloads.format_download_progress(name, done, total, rate)
                    )
                ),
            ):
                result = local_target.run(fleet, directory, alongside=args.alongside, observer=view)
        else:
            result = local_target.run(fleet, directory, alongside=args.alongside)
    except KeyboardInterrupt:
        results.set_data({"run": str(directory)})
        results.record_error("interrupted", "interrupted", stage="run")
        results.set_status("interrupted")
        if view is not None:
            view.interrupted(
                "Deployment interrupted.",
                f"narwhal deploy run --target local --run {directory}",
            )
            return 130
        print(
            "narwhal: deploy run: interrupted; run narwhal deploy run --target local to resume, "
            "or narwhal deploy down --target local to stop the fleet",
            file=sys.stderr,
        )
        return 130
    except Exception as error:
        stage = getattr(error, "run_stage", None)
        if not isinstance(stage, str):
            raise
        gate = stage == "verify" and not isinstance(error, stages.StageTimeout)
        status, code = ("failed_gate", "gate_failed") if gate else ("error", "operation_failed")
        context = None
        if isinstance(error, stages.StageTimeout):
            code, context = "stage_timeout", {"helper": error.stage, **error.context}
        results.set_data({"run": str(directory), "failed_stage": stage})
        results.record_error(code, str(error) or type(error).__name__, stage=stage, context=context)
        results.set_status(status)
        if view is not None:
            view.failed(
                progress.Failure(
                    key=stage,
                    status=status,
                    cause=str(error) or type(error).__name__,
                    log="",
                    evidence=str(directory),
                    recovery="Repair the cause and run the command again.",
                    resume=f"narwhal deploy run --target local --run {directory}",
                )
            )
            return 1 if gate else 4
        print(f"narwhal: deploy run: {stage} failed: {error}", file=sys.stderr)
        print(
            "Recovery: repair the cause and run again; run resumes at that stage",
            file=sys.stderr,
        )
        return 1 if gate else 4
    results.add_artifact(
        "run_record", Path(result["run"]) / local_target.launch.RECORD / run_record.RECORD
    )
    results.set_data({**result, "fleet": str(fleet.path)})
    if view is not None:
        facts = [
            ("Router", str(result["router"])),
            ("Run", str(result["run"])),
        ]
        if result["downloaded"]:
            facts.append(("Downloaded", ", ".join(result["downloaded"])))
        view.succeeded(
            "Local fleet is ready",
            facts,
            (
                f'narwhal dev ask --run {directory} "Hello"  # send a test prompt',
                f"narwhal fleet watch --target local --run {directory}  # watch roles and load",
            ),
        )
        return 0
    for name in result["downloaded"]:
        print(f"downloaded {name}")
    print(f"The fleet is ready at {result['router']}; run {result['run']}.")
    return 0


def _local_status(directory: Path) -> int:
    """Print recorded stage states and live process checks for the local fleet."""
    found = local_target.status(directory)
    record = found.pop("record")
    checks = found.pop("checks")
    print(f"{directory}: {found['status']}")
    for problem in found.get("problems", []):
        print(f"  {problem}")
    rows: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    if record is not None:
        rows, stopped = stage_rows(record, Path(found["run"]) / local_target.launch.RECORD)
    live = live_rows(checks)
    results.set_data(
        {
            **found,
            "state": found["status"],
            "run": str(directory),
            "generation": found.get("run"),
            "run_id": record["run_id"] if record else None,
            "stages": rows,
            "live": live,
        }
    )
    if stopped and found["status"] != "stopped":
        stopped_stages(stopped)
        return 1
    if found["status"] == "degraded":
        results.set_status("degraded")
        return 3
    return 0


class _LocalTeardownView:
    """Frameless `Live` teardown view for `narwhal deploy down --target local`."""

    def __init__(self, console: Console, directory: Path) -> None:
        self.console = console
        self.directory = directory
        self.began = time.monotonic()
        self._lock = threading.Lock()
        self._order: list[str] = []
        self._states: dict[str, str] = {}
        self._latest = "inspecting local processes"
        theme = active_theme()
        self._spinner = Spinner(
            "line" if console.options.ascii_only else "dots",
            style=theme.info,
        )

    def on_progress(self, event: str, name: str) -> None:
        """Record one teardown transition from `local_target.down`."""
        with self._lock:
            if name not in self._states:
                self._order.append(name)
                self._states[name] = "pending"
            if event == "plan":
                return
            self._states[name] = event
            if event == "stopping":
                self._latest = f"stopping {name}"
            elif event == "deleting":
                self._latest = f"removing {self.directory}"
            elif event in ("stopped", "removed"):
                self._latest = f"{name}: {event}"
            elif event == "not_running":
                self._latest = f"{name}: already stopped"

    def frame(self) -> RenderableType:
        """Build the current frameless Rich renderable for local teardown."""
        theme = active_theme()
        ascii_only = self.console.options.ascii_only
        ok_mark = "+" if ascii_only else "✓"
        skip_mark = "-" if ascii_only else "·"
        fail_mark = "x" if ascii_only else "✗"
        lead = "> " if ascii_only else "▸ "
        with self._lock:
            order = list(self._order)
            states = dict(self._states)
            latest = self._latest
        elapsed = progress.clock(time.monotonic() - self.began)
        header = Text.assemble(
            ("narwhal deploy down", theme.strong),
            (f"  {self.directory}  {elapsed}", theme.muted),
        )
        parts: list[RenderableType] = [header]
        if order:
            settled = sum(
                1 for n in order if states.get(n) in ("stopped", "not_running", "removed")
            )
            bar_row = Table.grid(padding=(0, 1), expand=True)
            bar_row.add_column(ratio=1)
            bar_row.add_column(no_wrap=True, justify="right")
            bar_row.add_row(
                ProgressBar(
                    total=max(len(order), 1),
                    completed=settled,
                    complete_style=theme.info,
                    finished_style=theme.ok,
                ),
                Text(f"{settled}/{len(order)}", style=theme.muted),
            )
            parts.append(bar_row)
            rows = Table.grid(padding=(0, 1))
            rows.add_column(no_wrap=True)
            rows.add_column(no_wrap=True)
            rows.add_column(no_wrap=True)
            for item in order:
                state = states.get(item, "pending")
                if state in ("stopping", "deleting"):
                    mark: RenderableType = self._spinner
                    label = "removing..." if state == "deleting" else "stopping..."
                    style = theme.info
                elif state in ("stopped", "removed"):
                    mark = Text(ok_mark, style=theme.ok)
                    label = state
                    style = theme.ok
                elif state == "failed":
                    mark = Text(fail_mark, style=theme.bad)
                    label = "failed"
                    style = theme.bad
                elif state == "not_running":
                    mark = Text(skip_mark, style=theme.muted)
                    label = "not running"
                    style = theme.muted
                else:
                    mark = Text(skip_mark, style=theme.muted)
                    label = "pending"
                    style = theme.muted
                rows.add_row(
                    mark,
                    Text(item, style=theme.strong if state in ("stopping", "deleting") else ""),
                    Text(label, style=style),
                )
            parts.append(rows)
        if latest:
            parts.append(
                Text.assemble(
                    (lead, theme.info),
                    (latest, theme.muted),
                    no_wrap=True,
                    overflow="ellipsis",
                )
            )
        return Group(*parts)


def _print_local_down_summary(console: Console, directory: Path, found: dict[str, Any]) -> None:
    """Print a frameless `✓` summary block after local teardown completes."""
    theme = active_theme()
    ascii_only = console.options.ascii_only
    ok_mark = "+" if ascii_only else "✓"
    skip_mark = "-" if ascii_only else "·"
    status = str(found.get("status") or "stopped")
    title = "Local fleet stopped and removed" if status == "removed" else "Local fleet stopped"
    console.print(
        Text.assemble(
            (f"{ok_mark} ", theme.ok),
            (title, theme.strong),
            (f"  {directory} ({status})", theme.muted),
        ),
        soft_wrap=True,
    )
    stopped = list(found.get("stopped") or [])
    if stopped:
        for name in stopped:
            console.print(
                Text.assemble(
                    (f"  {ok_mark} ", theme.ok),
                    (str(name), ""),
                    (": stopped", theme.muted),
                )
            )
    else:
        console.print(
            Text.assemble(
                (f"  {skip_mark} ", theme.muted),
                ("no running processes", theme.muted),
            )
        )


def _local_down(args: argparse.Namespace, directory: Path) -> int:
    """Stop the local fleet and optionally remove its run directory."""
    if args.delete:
        try:
            local_target.check_deletable(directory)
        except local_target.NotDeletable as error:
            invalid(args.action, [str(error)])
            results.set_data({"run": str(directory)})
            return 2
        if not confirm_blast_radius(
            command="narwhal deploy",
            action="down --delete",
            target_summary=f"local ({directory})",
            impact=(
                f"Stops the local fleet and deletes {directory}, including logs and downloaded "
                "assets."
            ),
            assume_yes=bool(getattr(args, "yes", False)),
        ):
            results.set_status("interrupted")
            return 130
    console = progress.terminal(results.json_mode())
    try:
        if console is not None:
            teardown_view = _LocalTeardownView(console, directory)
            params = inspect.signature(local_target.down).parameters
            with Live(
                get_renderable=teardown_view.frame,
                console=console,
                transient=True,
                refresh_per_second=progress.REFRESH_PER_SECOND,
                redirect_stdout=False,
                redirect_stderr=False,
            ) as live:

                def step(event: str, name: str) -> None:
                    teardown_view.on_progress(event, name)
                    live.refresh()

                if "on_progress" in params:
                    found = local_target.down(directory, delete=args.delete, on_progress=step)
                else:
                    found = local_target.down(directory, delete=args.delete)
        else:
            found = local_target.down(directory, delete=args.delete)
    except local_target.NotDeletable as error:
        invalid(args.action, [str(error)])
        results.set_data({"run": str(directory)})
        return 2
    except ValueError as error:
        results.record_error("operation_failed", str(error), stage="down")
        results.set_status("error")
        results.set_data({"run": str(directory)})
        print(f"narwhal: deploy down: {error}", file=sys.stderr)
        return 4
    results.set_data({**found, "run": str(directory)})
    if console is not None:
        _print_local_down_summary(console, directory, found)
        return 0
    for name in found["stopped"]:
        print(f"{name}: stopped")
    print(f"{directory}: {found['status']}")
    return 0
