"""`narwhal observe` subcommands for the local monitoring stack."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

from rich import box
from rich.table import Table
from rich.text import Text

from ... import command_results as results
from ...cli_support import failure
from ...terminal.console import chip, interactive_console, osc8_link
from . import make_targets
from .start import cli as start_cli
from .start.readiness import DEFAULT_READY_TIMEOUT_S
from .start.services import StartupError, configured_services
from .start.stack import ComposeStack, compose_problem


def add_commands(commands: Any) -> None:
    """Register `narwhal observe` and its `up`, `status`, `down`, and `targets` subcommands."""
    observe = commands.add_parser(
        "observe",
        help="Start, inspect, and stop the monitoring stack and write discovery targets",
        description="Manage the local Prometheus and Grafana monitoring stack.",
    )
    verbs = observe.add_subparsers(dest="observe_action", required=True)

    up = verbs.add_parser(
        "up",
        help="Start the monitoring stack and wait for Prometheus collection",
        description="Start Prometheus and Grafana with Docker Compose and check target scraping.",
    )
    results.add_format(up)
    up.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT_S,
        help="seconds to wait for readiness and collection (default: %(default)s)",
    )
    up.add_argument(
        "--router-url", action="append", help="router HTTP origin for Prometheus to scrape"
    )
    up.add_argument(
        "--targets-url",
        default=os.environ.get(make_targets.TARGETS_URL_ENV),
        help="HTTP origin that serves engine discovery targets",
    )
    up.add_argument(
        "--sidecar-url",
        action="append",
        help="HTTP origin of an attestation sidecar to scrape",
    )
    up.add_argument(
        "--witness-url",
        default=os.environ.get(make_targets.WITNESS_URL_ENV) or None,
        help="HTTP origin of the lease witness to scrape",
    )
    up.add_argument(
        "--engine-gpu",
        action="append",
        help="DCGM exporter entry for an engine GPU, formatted as IID=UUID@ORIGIN",
    )
    up.add_argument(
        "--fleet-name",
        default=os.environ.get(make_targets.FLEET_ENV) or make_targets.DEFAULT_FLEET,
        help="fleet label on scraped metric series (default: %(default)s)",
    )
    up.add_argument(
        "--alertmanager-url",
        default=os.environ.get(make_targets.ALERTMANAGER_ENV) or None,
        help="Alertmanager HTTP origin",
    )
    up.add_argument("--fleet", metavar="NAME", help="saved fleet name")

    status = verbs.add_parser(
        "status",
        help="Inspect the running state and endpoints of the monitoring stack",
        description="Inspect the Docker Compose services of the local Prometheus and Grafana "
        "monitoring stack.",
    )
    results.add_format(status)
    status.add_argument(
        "--fleet-name",
        default=os.environ.get(make_targets.FLEET_ENV) or make_targets.DEFAULT_FLEET,
        help="fleet label for the Compose project (default: %(default)s)",
    )
    status.add_argument("--fleet", metavar="NAME", help="saved fleet name")

    down = verbs.add_parser(
        "down",
        help="Stop and remove the monitoring stack containers",
        description="Stop and remove the Docker Compose monitoring project for a fleet.",
    )
    results.add_format(down)
    down.add_argument(
        "--fleet-name",
        default=os.environ.get(make_targets.FLEET_ENV) or make_targets.DEFAULT_FLEET,
        help="fleet label for the Compose project (default: %(default)s)",
    )
    down.add_argument(
        "--volumes",
        action="store_true",
        help="remove named Prometheus and Grafana data volumes",
    )
    down.add_argument("--fleet", metavar="NAME", help="saved fleet name")

    targets = verbs.add_parser(
        "targets",
        help="Write Prometheus target files for a router or router pair",
        description="Write JSON target files that Prometheus uses for router and engine discovery.",
    )
    results.add_format(targets)
    targets.add_argument("--router-url", action="append", required=True, help="router HTTP origin")
    targets.add_argument(
        "--targets-url",
        help="HTTP origin of the load balancer that reaches the primary router",
    )
    targets.add_argument(
        "--output-dir",
        type=Path,
        default=make_targets.DEFAULT_TARGETS_DIR,
        help="output directory for JSON target files (default: %(default)s)",
    )
    targets.add_argument("--fleet", metavar="NAME", help="saved fleet name")


def _up_argv(args: argparse.Namespace) -> list[str]:
    """Build the argument list forwarded to `observability.stack.start.cli.main`."""
    argv = ["--ready-timeout", str(args.ready_timeout), "--fleet-name", args.fleet_name]
    for flag, attr in (
        ("--router-url", "router_url"),
        ("--sidecar-url", "sidecar_url"),
        ("--engine-gpu", "engine_gpu"),
    ):
        for item in getattr(args, attr, None) or []:
            argv.extend([flag, item])
    for flag, attr in (
        ("--targets-url", "targets_url"),
        ("--witness-url", "witness_url"),
        ("--alertmanager-url", "alertmanager_url"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            argv.extend([flag, value])
    return argv


def _validate_fleet_name(fleet: str) -> str:
    """Validate `fleet` against `make_targets.FLEET_NAME` and return it."""
    resolved = fleet or make_targets.DEFAULT_FLEET
    if not make_targets.FLEET_NAME.fullmatch(resolved):
        raise ValueError(
            f"{make_targets.FLEET_ENV} {resolved!r} must be lowercase letters, digits, '.', '_' "
            "or '-', starting with a letter or digit, at most 63 characters"
        )
    return resolved


def render_status(document: Mapping[str, Any], *, file: TextIO | None = None) -> None:
    """Render monitoring stack status as a Rich table on terminals or plain lines on pipes."""
    console = interactive_console(json=results.json_mode(), file=file)
    overall = str(document.get("status") or "stopped")
    fleet = str(document.get("fleet") or make_targets.DEFAULT_FLEET)
    project = str(document.get("project") or "")
    services = document.get("services") or []
    if console is not None:
        muted = bool(console.no_color)
        table = Table(
            title=f"narwhal observe status ({fleet}, {overall})",
            title_justify="left",
            box=box.SIMPLE_HEAD,
            pad_edge=False,
        )
        table.add_column("Service", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Endpoint", no_wrap=True)
        table.add_column("Container", no_wrap=True)
        state_colors = {"running": "green", "stopped": "cyan", "restarting": "yellow"}
        for row in services:
            svc_state = str(row.get("state") or "stopped")
            badge_color = state_colors.get(svc_state, "red")
            url = str(row.get("url") or "-")
            endpoint = (
                osc8_link(url, url, no_color=muted)
                if svc_state == "running" and url.startswith("http")
                else Text(url, style="" if muted else "dim")
            )
            cid = str(row.get("container_id") or "-")
            table.add_row(
                str(row.get("service") or "-"),
                Text(*chip(svc_state.upper(), badge_color, no_color=muted)),
                endpoint,
                Text(cid, style="" if muted else "dim"),
            )
        console.print(table)
        return

    lines = [f"{project} ({fleet}): {overall}"]
    for row in services:
        cid = row.get("container_id")
        suffix = f"  ({cid})" if cid else ""
        lines.append(f"  {row.get('service')}: {row.get('state')}  {row.get('url')}{suffix}")
    text = "\n".join(lines) + "\n"
    if file is not None:
        file.write(text)
    else:
        print(text, end="")


def _open_stack(fleet: str, *, env: Mapping[str, str] | None = None) -> ComposeStack:
    """Verify Docker Compose availability and construct a read/teardown `ComposeStack`."""
    if problem := compose_problem():
        raise StartupError(problem)
    return ComposeStack(
        env=os.environ if env is None else env,
        fleet=fleet,
        create_secrets=False,
    )


def _normalize_docker_error(exc: Exception) -> StartupError:
    """Convert subprocess failures from Docker Compose into clean `StartupError` messages."""
    if isinstance(exc, StartupError):
        return exc
    if isinstance(exc, subprocess.CalledProcessError):
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        return StartupError(detail or f"docker compose exited {exc.returncode}")
    if isinstance(exc, subprocess.TimeoutExpired):
        cmd = (
            " ".join(str(part) for part in exc.cmd)
            if isinstance(exc.cmd, list | tuple)
            else str(exc.cmd)
        )
        return StartupError(f"command exceeded {exc.timeout:g}s: {cmd}")
    return StartupError(str(exc))


def _grafana_url(document: Mapping[str, Any], env: Mapping[str, str] | None = None) -> str:
    """Grafana HTTP URL reported by `services` or configured in `env`."""
    for row in document.get("services") or ():
        if isinstance(row, Mapping) and row.get("service") == "grafana" and row.get("url"):
            return str(row["url"])
    active_env = os.environ if env is None else env
    for svc in configured_services(active_env):
        if svc.name == "grafana":
            return svc.listener.url
    return "http://127.0.0.1:3000"


def stack_status(
    fleet_name: str = "",
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Inspect monitoring stack status and return the structured payload with `grafana_url`."""
    active_env = os.environ if env is None else env
    fleet = _validate_fleet_name(fleet_name or active_env.get(make_targets.FLEET_ENV) or "")
    try:
        stack = _open_stack(fleet, env=active_env)
        document = dict(stack.status())
    except (
        StartupError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        raise _normalize_docker_error(exc) from None
    document.setdefault("grafana_url", _grafana_url(document, active_env))
    return document


def stack_up(
    fleet_name: str = "",
    *,
    router_urls: tuple[str, ...] | list[str] = (),
    targets_url: str | None = None,
    ready_timeout: float = DEFAULT_READY_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Start the monitoring stack, wait for collection, and return status with `grafana_url`."""
    import contextlib
    import io

    active_env = os.environ if env is None else env
    if ready_timeout <= 0:
        raise ValueError("--ready-timeout must be positive")
    routers = list(router_urls) or [active_env.get(make_targets.ROUTER_URL_ENV, "")]
    if not make_targets.router_urls(routers):
        raise ValueError(f"--router-url or {make_targets.ROUTER_URL_ENV} is required")
    fleet = _validate_fleet_name(fleet_name or active_env.get(make_targets.FLEET_ENV) or "")
    try:
        contract = make_targets.load_contract(
            routers,
            targets_url
            if targets_url is not None
            else active_env.get(make_targets.TARGETS_URL_ENV),
            sidecars=[active_env.get(make_targets.SIDECAR_URLS_ENV, "")],
            fleet=fleet,
            alertmanager=active_env.get(make_targets.ALERTMANAGER_ENV) or None,
            witness=active_env.get(make_targets.WITNESS_URL_ENV) or None,
            gpus=[active_env.get(make_targets.ENGINE_GPUS_ENV, "")],
        )
        if problem := compose_problem():
            raise StartupError(problem)
        stack = ComposeStack(env=active_env, fleet=contract.fleet)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            launched = start_cli.start(active_env, stack, contract, timeout_s=ready_timeout)
        services = configured_services(active_env)
        rows = [
            {
                "service": svc.name,
                "state": "running",
                "url": svc.listener.url,
                "container_id": launched[svc.name].cid[:12] if svc.name in launched else "",
            }
            for svc in services
        ]
        document: dict[str, Any] = {
            "fleet": contract.fleet,
            "project": stack.project,
            "status": "running",
            "services": rows,
        }
        document["grafana_url"] = _grafana_url(document, active_env)
        return document
    except (
        StartupError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        raise _normalize_docker_error(exc) from None


def stack_down(
    fleet_name: str = "",
    *,
    volumes: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Stop the monitoring stack and return the structured teardown payload."""
    active_env = os.environ if env is None else env
    fleet = _validate_fleet_name(fleet_name or active_env.get(make_targets.FLEET_ENV) or "")
    try:
        stack = _open_stack(fleet, env=active_env)
        stack.down(volumes=volumes)
    except (
        StartupError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
    ) as exc:
        raise _normalize_docker_error(exc) from None
    return {
        "fleet": fleet,
        "project": stack.project,
        "status": "stopped",
        "volumes_removed": volumes,
        "grafana_url": _grafana_url({}, active_env),
    }


def _run_status(args: argparse.Namespace) -> int:
    """Execute `narwhal observe status` and return its exit code."""
    context = "observe status"
    try:
        fleet = _validate_fleet_name(args.fleet_name)
        stack = _open_stack(fleet)
        document = stack.status()
    except ValueError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 2)
    except (
        StartupError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        err = _normalize_docker_error(exc)
        if results.json_mode():
            raise err from None
        return failure("narwhal", context, err, 4)

    results.set_data(document)
    if not results.json_mode():
        render_status(document)
    if document["status"] == "degraded":
        results.set_status("degraded")
        return 3
    results.set_status("success")
    return 0


def _run_down(args: argparse.Namespace) -> int:
    """Execute `narwhal observe down` and return its exit code."""
    context = "observe down"
    volumes = bool(getattr(args, "volumes", False))
    try:
        fleet = _validate_fleet_name(args.fleet_name)
        stack = _open_stack(fleet)
        stack.down(volumes=volumes)
    except ValueError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 2)
    except (
        StartupError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
    ) as exc:
        err = _normalize_docker_error(exc)
        if results.json_mode():
            raise err from None
        return failure("narwhal", context, err, 4)

    document = {
        "fleet": fleet,
        "project": stack.project,
        "status": "stopped",
        "volumes_removed": volumes,
    }
    results.set_data(document)
    results.set_status("success")
    if not results.json_mode():
        extra = " and removed volumes" if volumes else ""
        print(f"stopped {stack.project}{extra}")
    return 0


def run(args: argparse.Namespace) -> int:
    """Dispatch `narwhal observe` subcommands and return the exit status."""
    action = args.observe_action
    results.set_operation(f"observe {action}")
    if action == "up":
        code = start_cli.main(_up_argv(args))
        if code != 0:
            results.set_status("error")
        return code
    if action == "status":
        return _run_status(args)
    if action == "down":
        return _run_down(args)
    try:
        contract = make_targets.write_targets(args.router_url, args.targets_url, args.output_dir)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", "observe targets", exc, 2)
    results.set_data(
        {
            "routers": list(contract.routers),
            "targets": contract.targets,
            "output_dir": str(args.output_dir),
        }
    )
    if not results.json_mode():
        print(f"wrote routers {', '.join(contract.routers)} to {args.output_dir}")
    return 0
