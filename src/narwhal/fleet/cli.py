"""CLI subcommands for `narwhal fleet` across SSH, Kubernetes, and local targets."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from rich import box
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure, positive_seconds
from ..deployment import target_infer
from ..deployment.kubernetes.fleet import MAX_DEADLINE_SECONDS
from ..dev.watch import _engine_order
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers, read_token
from ..terminal.activity_view import notify_completion
from ..terminal.confirm import add_yes_argument, confirm_blast_radius
from ..terminal.console import active_theme, chip, interactive_console
from ..terminal.help_formatter import NarwhalArgumentParser
from . import actions, record, restart, warm_standby
from . import autoscaling as fleet_autoscaling
from .routers import NoController, RouterClient, _require_one_fleet, _unconfirmed
from .watch import READ_SECONDS, Reader, enrich_state_with_run_stores

TIMEOUT_SECONDS = 600.0
WAVE_WARNING = (
    "narwhal: fleet drain: warning: during a wave, the router returns HTTP 503 for completion "
    "requests until every engine rejoins placement."
)
DESCRIPTIONS = {
    "status": "Print the readiness of each router, the router that holds the lease, the "
    "membership and every engine that differs from the fleet file.",
    "drain": "Take one engine or the whole fleet out of placement with a drain request to the "
    "router that controls the fleet.",
    "readmit": "Return each named engine that is drained or blocked to placement with one "
    "request per engine. The router readmits an engine when its readmission checks pass.",
    "join": "Validate a running engine and add it to the router's membership from the fleet "
    "file or an engine entry file.",
    "remove": "Drain one engine and remove it from the router's membership.",
    "restart": "Drain and restart one engine, or restart one router with --role, and check "
    "readiness.",
    "cordon": "Drain and stop engines while keeping their host-RAM checkpoint cache and profiles.",
    "restore": "Start cordoned engines from the host-RAM cache and return them to placement.",
    "autoscale": "Scale unpinned SSH engines from router demand using cordon and restore.",
    "reset": "Readmit each drained or blocked engine and join each engine that is in the fleet "
    "file and missing from the membership. Report each change. Members that the file "
    "does not name stay.",
    "watch": "Display each engine's role and in-flight requests from the state and metrics of "
    "the primary router. Each frame also shows the time to first token and the time per output "
    "token at the median and the 95th percentile, the throughput and the role switches. After a "
    "takeover, the view reads the router that holds the lease.",
    "explain": "Show the controller split scoring, demand evidence, active guards, and recent "
    "role flips from the router that holds the lease.",
    "logs": "Stream redacted, multiplexed logs from routers, engines, or all fleet roles.",
    "ask": "Send one prompt or repeated requests through a fleet router across targets.",
}
OUTCOMES: dict[str, tuple[str, int, str | None]] = {
    actions.OK: ("success", 0, None),
    actions.DEGRADED: ("degraded", 3, "fleet_differs"),
    actions.REFUSED: ("failed_gate", 1, "router_refused"),
    actions.FAILED: ("error", 4, "operation_failed"),
}


def _deadline(value: str) -> float:
    """Parse and cap a positive `--deadline` value in seconds."""
    seconds = positive_seconds(value)
    if seconds > MAX_DEADLINE_SECONDS:
        raise argparse.ArgumentTypeError(f"Use at most {MAX_DEADLINE_SECONDS:g} seconds")
    return seconds


def _router(value: str) -> str:
    """Validate and normalize a `--router` base URL argument."""
    if not value.startswith(("http://", "https://")) or "@" in value:
        raise argparse.ArgumentTypeError("Use the router's base URL, such as http://host:8000")
    return value.rstrip("/")


class _ActionParser(NarwhalArgumentParser):
    """Argument parser that requires either a positional argument or a paired option."""

    _one_of: tuple[tuple[str, str], tuple[str, str]] | None = None

    def parse_known_args(  # type: ignore[override]
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        """Parse known arguments and enforce the configured mutually exclusive argument pair."""
        parsed, remaining = super().parse_known_args(args, namespace)
        if self._one_of is not None:
            (first_attr, first_label), (second_attr, second_label) = self._one_of
            first_val = getattr(parsed, first_attr, None)
            second_val = getattr(parsed, second_attr, None)
            has_first = first_val is not None and first_val is not False
            has_second = second_val is not None and second_val is not False
            if has_first and has_second:
                self.error(f"argument {second_label}: not allowed with argument {first_label}")
            if not has_first and not has_second:
                self.error(f"one of the arguments {first_label} {second_label} is required")
        return parsed, remaining


def add_commands(commands: Any) -> None:
    """Register the `narwhal fleet` subcommand parser and its action subparsers."""
    fleet = commands.add_parser(
        "fleet",
        help="Inspect and manage a deployed fleet through the primary router",
        description="Inspect and manage a deployed fleet through the primary router.",
        epilog=documentation("reference/cli/fleet.md"),
    )
    verbs = fleet.add_subparsers(dest="action", required=True, parser_class=_ActionParser)
    for name, description in DESCRIPTIONS.items():
        verb = verbs.add_parser(name, help=description, description=description)
        results.add_format(verb)
        if name == "drain":
            verb.add_argument("engine", nargs="?", metavar="ENGINE", help="engine ID")
            verb.add_argument(
                "--wave",
                action="store_true",
                help="drain every member engine together as one whole-wave restart",
            )
            verb._one_of = (("engine", "ENGINE"), ("wave", "--wave"))
        if name == "remove":
            verb.add_argument("engines", nargs=1, metavar="ENGINE", help="engine ID")
        if name == "restart":
            verb.add_argument("engine", nargs="?", metavar="ENGINE", help="engine ID")
            verb.add_argument(
                "--role",
                choices=("router", "standby-router"),
                metavar="ROLE",
                help="router role: router or standby-router",
            )
            verb.add_argument(
                "--allow-outage",
                action="store_true",
                help="allow restarting a single router without a standby",
            )
            verb._one_of = (("engine", "ENGINE"), ("role", "--role"))
        if name == "readmit":
            verb.add_argument("engines", nargs="+", metavar="ENGINE", help="one or more engine IDs")
        if name == "cordon":
            verb.add_argument("engines", nargs="*", metavar="ENGINE", help="one or more engine IDs")
            verb.add_argument(
                "--node",
                metavar="NODE",
                help="host or node to cordon",
            )
            verb.add_argument(
                "--group",
                metavar="GROUP",
                help="node prefix or engine group to cordon",
            )
        if name == "restore":
            verb.add_argument(
                "engines", nargs="*", metavar="ENGINE", help="one or more cordoned engine IDs"
            )
            verb.add_argument(
                "--node",
                metavar="NODE",
                help="host or node to restore",
            )
            verb.add_argument(
                "--group",
                metavar="GROUP",
                help="node prefix or engine group to restore",
            )
            verb.add_argument(
                "--all",
                action="store_true",
                help="restore every cordoned engine",
            )
        if name == "autoscale":
            verb.add_argument(
                "--once",
                action="store_true",
                help="run one autoscaling check and exit",
            )
            verb.add_argument(
                "--poll-interval",
                type=positive_seconds,
                metavar="SECONDS",
                help="seconds between autoscaling checks (overrides "
                "spec.autoscaling.pollIntervalS)",
            )
        if name in ("cordon", "restore", "autoscale"):
            verb.add_argument(
                "--release-manifest",
                type=Path,
                metavar="FILE",
                help="local narwhal-release-manifest.json file matching "
                "spec.release.manifestSha256",
            )
            verb.add_argument(
                "--skip-signature-check",
                action="store_true",
                help="skip the cosign signature check on --release-manifest and print a warning",
            )
        if name == "join":
            verb.add_argument(
                "engine",
                nargs="?",
                metavar="ENGINE",
                help="engine ID in the fleet file",
            )
            verb.add_argument(
                "--entry",
                type=Path,
                metavar="FILE",
                help="path to an engine entry file in JSON or YAML",
            )
            verb._one_of = (("engine", "ENGINE"), ("entry", "--entry"))
        if name == "ask":
            verb.add_argument("prompt", nargs="?", help="one prompt to send")
            verb.add_argument(
                "--repeat",
                type=int,
                metavar="N",
                help="number of requests to send using prompt or built-in prompts",
            )
            verb.add_argument(
                "--concurrency",
                type=int,
                default=1,
                metavar="N",
                help="requests in flight at once with --repeat (default: %(default)s)",
            )
            verb.add_argument(
                "--max-tokens",
                type=int,
                default=128,
                metavar="N",
                help="maximum output tokens per request (default: %(default)s)",
            )
            verb.add_argument(
                "--raw",
                action="store_true",
                help="print unformatted model output without Markdown styling",
            )
        if name == "logs":
            verb.add_argument(
                "targets",
                nargs="+",
                metavar="TARGET",
                help="role, engine ID, routers, engines, or all",
            )
        verb.add_argument(
            "--target",
            choices=("ssh", "kubernetes", "local"),
            default=None,
            help="deployment target: ssh, kubernetes, or local (default: workspace target or ssh)",
        )
        verb.add_argument(
            "--fleet",
            type=Path,
            metavar="FILE",
            help="fleet manifest for narwhal deploy. Sets SSH routers and secrets, or the "
            "Kubernetes metadata.namespace (default: narwhal-fleet.yaml without --router, "
            "--namespace, or --run)",
        )
        verb.add_argument(
            "--run",
            type=Path,
            help="deploy run directory with the loaded fleet manifest and action log "
            "(default: existing run directory for the fleet)",
        )
        verb.add_argument(
            "--router",
            type=_router,
            action="append",
            default=[],
            metavar="URL",
            help="direct router base URL on SSH hosts, overriding fleet-file routers. "
            "Repeat for each router in a pair",
        )
        if name == "watch":
            verb.add_argument(
                "--interval",
                type=positive_seconds,
                default=1.0,
                metavar="SECONDS",
                help="seconds between redraws (default: %(default)s)",
            )
            verb.add_argument(
                "--once",
                action="store_true",
                help="print one frame from two readings one interval apart and exit",
            )
        if name == "logs":
            verb.add_argument(
                "--namespace",
                metavar="NAME",
                help="Kubernetes namespace for the fleet with --target kubernetes",
            )
            verb.add_argument(
                "--tail",
                type=int,
                default=50,
                metavar="N",
                help="number of trailing lines to show (default: %(default)s)",
            )
            verb.add_argument(
                "--follow",
                action="store_true",
                help="stream new log lines continuously",
            )
            verb.set_defaults(timeout=None)
            continue
        verb.add_argument(
            "--namespace",
            metavar="NAME",
            help="Kubernetes namespace for --target kubernetes "
            "(default: namespace from the fleet file or run directory)",
        )
        if name in ("drain", "remove", "restart", "cordon"):
            verb.add_argument(
                "--deadline",
                type=_deadline,
                metavar="SECONDS",
                help=f"drain timeout in seconds, at most {MAX_DEADLINE_SECONDS:g} (default: 300)",
            )
            add_yes_argument(verb)
        if name in ("drain", "remove"):
            wait_help = (
                "wait until the engine is drained, the wave is ready to stop, or the drain "
                "deadline passes"
                if name == "drain"
                else "wait until the engine leaves the membership or passes its drain deadline"
            )
            verb.add_argument(
                "--wait",
                action="store_true",
                help=wait_help,
            )
        wait_clause = (
            ", for the drain to finish with --wait"
            if name == "drain"
            else ", for the removal to finish with --wait"
            if name == "remove"
            else ", for the restart to finish"
            if name == "restart"
            else ", for the cordon to finish"
            if name == "cordon"
            else ", for the restore to finish"
            if name == "restore"
            else ""
        )
        verb.add_argument(
            "--timeout",
            type=positive_seconds,
            metavar="SECONDS",
            help="seconds allowed for each router request"
            + wait_clause
            + " and for the response of the fleet controller "
            f"(default: {TIMEOUT_SECONDS:g})",
        )
    from . import console as fleet_console

    fleet_console.add_console_parser(verbs)


def _defaults(args: argparse.Namespace) -> None:
    """Resolve the deployment target and populate default `--fleet` and `--run` paths."""
    from ..deployment.pipeline import command_rows
    from ..deployment.spec import deploy_init

    named = args.router or getattr(args, "namespace", None) or args.run is not None
    if args.target is None:
        args.target = target_infer.resolve_target(
            None,
            fleet=args.fleet,
            run=args.run,
            router=args.router,
        )
    if args.target == "local":
        if args.run is None:
            if args.fleet is not None and args.fleet.name == target_infer.LOCAL_FLEET_FILE:
                args.run = args.fleet.parent
            else:
                args.run = target_infer.LOCAL_RUN_DIR
        return
    if args.fleet is None and not named and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
    if args.run is None and args.fleet is not None and args.fleet.is_file():
        run = command_rows.default_run(args)
        if run.is_dir():
            args.run = run


def _check(args: argparse.Namespace) -> None:
    """Validate CLI option combinations for the selected target and action."""
    _defaults(args)
    if args.action == "restart":
        if getattr(args, "role", None) is not None and getattr(args, "deadline", None) is not None:
            raise ValueError("--deadline applies when restarting an engine, not --role")
        if getattr(args, "allow_outage", False) and getattr(args, "role", None) is None:
            raise ValueError("--allow-outage applies with --role only")
    if args.action == "cordon":
        selectors = sum(
            bool(x)
            for x in (
                getattr(args, "engines", None),
                getattr(args, "node", None),
                getattr(args, "group", None),
            )
        )
        if selectors != 1:
            raise ValueError("cordon takes one of ENGINE..., --node NODE, or --group GROUP")
    if args.action == "restore":
        selectors = sum(
            bool(x)
            for x in (
                getattr(args, "engines", None),
                getattr(args, "node", None),
                getattr(args, "group", None),
                getattr(args, "all", False),
            )
        )
        if selectors != 1:
            raise ValueError("restore takes one of ENGINE..., --node NODE, --group GROUP, or --all")
    if (
        getattr(args, "skip_signature_check", False)
        and getattr(args, "release_manifest", None) is None
    ):
        raise ValueError(
            "--skip-signature-check needs --release-manifest FILE: only a manifest built locally "
            "has no release signature"
        )
    if args.target == "local":
        if getattr(args, "namespace", None) is not None:
            raise ValueError(
                "--namespace names a Kubernetes fleet; use it with --target kubernetes"
            )
        if args.router:
            raise ValueError(
                "--router names a router on SSH hosts; --target local reads the run directory"
            )
        if args.action in ("restart", "cordon", "restore"):
            raise ValueError(
                f"{args.action} manages engine containers or pods on ssh or kubernetes; "
                "for a local fleet, run narwhal deploy down --target local and "
                "narwhal deploy run --target local"
            )
        if args.action == "autoscale":
            raise ValueError("autoscale runs the SSH autoscaling loop and requires --target ssh")
        if _remote_local(args.run) is not None and args.action not in (
            "status",
            "watch",
            "explain",
            "ask",
            "logs",
        ):
            raise ValueError(
                f"{args.run} is on another machine; open it with narwhal, or run the command there"
            )
        return
    if args.target == "kubernetes":
        if args.action == "autoscale":
            raise ValueError(
                "autoscale runs the SSH autoscaling loop; on Kubernetes, the fleet controller "
                "reconciles spec.autoscaling automatically"
            )
        if getattr(args, "release_manifest", None) is not None:
            raise ValueError(
                "--release-manifest applies to --target ssh; Kubernetes uses the cluster image set"
            )
        if getattr(args, "skip_signature_check", False):
            raise ValueError(
                "--skip-signature-check applies to --target ssh; Kubernetes uses the cluster "
                "image set"
            )
        if args.router:
            raise ValueError(
                "--router names a router on SSH hosts; on Kubernetes the controller reaches the "
                "routers"
            )
        if args.fleet is None and args.namespace is None and args.run is None:
            raise ValueError(
                "name the fleet with --fleet, --namespace or the --run directory that follows it"
            )
        return
    if args.namespace is not None:
        raise ValueError("--namespace names a Kubernetes fleet; use it with --target kubernetes")
    if args.fleet is None and not args.router:
        raise ValueError(
            "name the fleet with --fleet, or its routers with --router for a fleet started by hand"
        )
    if args.run is not None and args.fleet is None:
        raise ValueError("--run goes with --fleet, the fleet file the run deployed")
    if args.action == "reset" and args.run is None:
        raise ValueError("reset needs --run, whose fleet file the routers loaded")
    if args.action == "join" and getattr(args, "entry", None) is None and args.run is None:
        raise ValueError(
            "join ENGINE needs --run, whose fleet file the routers loaded, or --entry FILE"
        )
    if args.action in ("restart", "cordon", "restore", "autoscale") and (
        args.fleet is None or args.run is None
    ):
        raise ValueError(
            f"{args.action} needs --fleet and --run, the fleet file and run directory of "
            "narwhal deploy"
        )


def read_entry(path: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Read and validate one engine entry from a JSON or YAML file."""
    import yaml

    if path.is_dir():
        raise ValueError(f"{path} is a directory, not an engine entry file")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not a UTF-8 text file") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        problem = getattr(error, "problem", None)
        raise ValueError(
            f"{path} is not valid JSON or YAML{where}" + (f": {problem}" if problem else "")
        ) from None
    if not isinstance(raw, Mapping) or not all(isinstance(key, str) for key in raw):
        raise ValueError(f"{path} must hold one engine entry object")
    try:
        return actions.validate_entry(raw, env, str(path))
    except ValueError as error:
        message = str(error)
        raise ValueError(
            message if message.startswith(f"{path}") else f"{path}: {message}"
        ) from None


def _json(path: Path) -> Any:
    """Parse a UTF-8 JSON file."""
    return json.loads(path.read_text(encoding="utf-8"))


def run_engines(directory: Path) -> list[dict[str, Any]]:
    """Load configured engine entries from `fleet.json` in an SSH run directory."""
    from ..deployment.pipeline import run_record
    from ..deployment.pipeline.runner.contract import check_directory

    check_directory(directory)
    found = run_record.read(directory)
    if found["target"] != "ssh":
        raise ValueError(
            f"{directory} holds a {found['target']} run; give --target {found['target']}"
            if found["target"] == "kubernetes"
            else f"{directory} holds a {found['target']} run, not an SSH one"
        )
    entry = found["stages"].get("fleet-limits")
    if entry is None or entry["status"] != run_record.PASSED:
        raise ValueError(
            f"{directory} records no fleet file the routers loaded; run narwhal deploy run "
            f"--run {directory}"
        )
    return list(_json(directory / entry["directory"] / "fleet.json")["engines"])


def run_variables(directory: Path) -> dict[str, str]:
    """Load `deployment.env` variables from a completed `discover` stage in `directory`."""
    from ..deployment.pipeline import run_record
    from ..deployment.spec.role_env import read_environment

    entry = run_record.read(directory)["stages"].get("discover")
    if entry is None or entry["status"] != run_record.PASSED:
        return {}
    path = directory / entry["directory"] / "config" / "deployment.env"
    return read_environment(path) if path.is_file() else {}


def _loaded(args: argparse.Namespace) -> dict[str, str]:
    """Load deployment environment variables from `--fleet`, or return `{}` when unset."""
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.inputs import InputError

    if args.fleet is None:
        return {}
    try:
        return fleet_spec.load(args.fleet, target=args.target, environ=os.environ).env
    except InputError as error:
        problems = [fleet_spec.terms(problem) for problem in error.problems]
        raise ValueError(f"{args.fleet}: " + "; ".join(problems)) from None


ROUTERS = (("NARWHAL_ROUTER_URL", "router"), ("NARWHAL_STANDBY_ROUTER_URL", "standby-router"))


def _routers(args: argparse.Namespace, loaded: Mapping[str, str], token: str) -> list[str]:
    """Resolve router base URLs, and refuse `--router` URLs that belong to different fleets."""
    urls = list(args.router) or [
        loaded[name].rstrip("/") for name, _ in ROUTERS if loaded.get(name)
    ]
    if args.router and len(set(urls)) > 1:
        if token:
            _require_one_fleet(urls, headers(token), open_client=RouterClient)
        else:
            _unconfirmed(", ".join(urls[1:]), f"{ROUTER_TOKEN_ENV} is not set")
    return urls


def _logs(directory: Path | None) -> Path:
    """Choose the log directory for SSH port-forward sessions."""
    if directory is None:
        return Path("runs") / f"access-{uuid.uuid4().hex}"
    return directory / "live" / "fleet"


_FORWARD_CAUSE = re.compile(r": (ssh exited -?\d+|no forward listened within [0-9.]+s); inspect ")


class Unreachable(Exception):
    """Exception raised when an SSH port-forward cannot reach a router host."""

    pass


@dataclasses.dataclass(frozen=True)
class Reach:
    """Active SSH port-forwards and local Unix socket paths keyed by router URL."""

    sockets: Mapping[str, Path]
    held: Sequence[Any]

    def check(self) -> None:
        """Raise `Unreachable` if any held SSH port-forward exited."""
        from ..deployment.pipeline.commands import RemoteError

        for item in self.held:
            try:
                item.check()
            except RemoteError as error:
                raise _unreachable(error) from None


def _unreachable(error: Exception) -> Unreachable:
    """Format a port-forward failure with its target host, SSH error line, and log path."""
    context = getattr(error, "context", {})
    host, log = context.get("host", "a router's host"), context.get("log", "")
    ended = _FORWARD_CAUSE.search(str(error))
    said = ""
    with contextlib.suppress(OSError):
        lines = Path(log).read_text(errors="replace").splitlines() if log else []
        last = max(
            (n for n, line in enumerate(lines) if line.startswith("[forwards of ")), default=-1
        )
        written = [
            line.strip()
            for line in lines[last + 2 :]
            if line.strip() and not line.startswith("exit=")
        ]
        said = written[-1] if last >= 0 and written else ""
    cause = "; ".join(part for part in (said, ended[1] if ended else "") if part)
    return Unreachable(
        f"cannot reach the router on {host} over SSH: {cause or error}"
        + (f"; inspect {log}" if log else "")
    )


@contextlib.contextmanager
def forwarded(env: Mapping[str, str], logs: Path) -> Iterator[Reach]:
    """Open SSH port-forwards to every router configured in `env`."""
    from ..deployment.pipeline.commands import RemoteError
    from ..deployment.provision import discovery
    from ..deployment.spec.hosts import SSH

    hosts = discovery.derive_hosts(env)
    ssh = SSH(env, logs)
    sockets: dict[str, Path] = {}
    held = []
    with contextlib.ExitStack() as stack:
        for name, role in ROUTERS:
            url = env.get(name, "").rstrip("/")
            if not url:
                continue
            host = next((found for found in hosts if role in found.roles), None)
            origin = urlsplit(url)
            if host is None or not origin.hostname:
                raise ValueError(f"the fleet file names no host for the {role} at {url}")
            port = origin.port or (443 if origin.scheme == "https" else 80)
            try:
                item = stack.enter_context(
                    ssh.forward(host, "fleet", {role: (origin.hostname, port)})
                )
            except RemoteError as error:
                raise _unreachable(error) from None
            held.append(item)
            sockets[url] = item.sockets[role]
        yield Reach(sockets, held)


def _token(args: argparse.Namespace, loaded: Mapping[str, str]) -> str:
    """Read the router control token from the loaded fleet secrets or `os.environ`."""
    token = loaded.get(ROUTER_TOKEN_ENV) if args.fleet is not None else None
    if token is None:
        token = os.environ.get(ROUTER_TOKEN_ENV, "")
    return read_token({ROUTER_TOKEN_ENV: token})


def _clock_mmss(seconds: float) -> str:
    """Format `seconds` as `m:ss` or `h:mm:ss`."""
    minutes, rest = divmod(max(int(seconds), 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes}:{rest:02d}"


class FleetLiveView:
    """Frameless `Live` progress and in-flight drain countdown view for `narwhal fleet`."""

    def __init__(
        self,
        console: Console,
        *,
        action: str,
        target_label: str,
        step_order: Sequence[str] = (),
    ) -> None:
        self.console = console
        self.action = action
        self.target_label = target_label
        self.began = time.monotonic()
        self._lock = threading.Lock()
        self._step_order = list(step_order)
        self._step_states: dict[str, str] = dict.fromkeys(step_order, "pending")
        self._current: actions.StepProgress | None = None
        self._drain_tick: actions.DrainTick | None = None
        theme = active_theme()
        self._spinner = Spinner(
            "line" if console.options.ascii_only else "dots",
            style=theme.info,
        )
        self._live: Live | None = None

    def on_progress(self, step: actions.StepProgress) -> None:
        """Record a step progress transition and trigger a redraw."""
        with self._lock:
            self._current = step
            if step.step in self._step_states:
                self._step_states[step.step] = step.state
            elif step.step == "precheck" and step.state in (actions.REFUSED, actions.FAILED):
                self._step_order.insert(0, "precheck")
                self._step_states["precheck"] = step.state
            if step.step != "drain" and step.step != "wait":
                self._drain_tick = None
        if self._live is not None:
            self._live.refresh()

    def on_drain_tick(self, tick: actions.DrainTick) -> None:
        """Record a live in-flight drain polling snapshot and trigger a redraw."""
        with self._lock:
            self._drain_tick = tick
        if self._live is not None:
            self._live.refresh()

    def frame(self) -> RenderableType:
        """Build the current frameless Rich renderable for the active fleet action."""
        theme = active_theme()
        ascii_only = self.console.options.ascii_only
        ok_mark = "+" if ascii_only else "✓"
        warn_mark = "!" if ascii_only else "⚠"
        fail_mark = "x" if ascii_only else "✗"
        run_mark = ">" if ascii_only else "●"
        wait_mark = "." if ascii_only else "·"
        lead = "> " if ascii_only else "▸ "
        with self._lock:
            step_order = list(self._step_order)
            step_states = dict(self._step_states)
            current = self._current
            tick = self._drain_tick
        elapsed = _clock_mmss(time.monotonic() - self.began)
        header = Text.assemble(
            (f"narwhal fleet {self.action}", theme.strong),
            (f"  {self.target_label}" if self.target_label else "", theme.code),
            (f"  {elapsed}", theme.muted),
        )
        parts: list[RenderableType] = [header]
        if step_order:
            strip = Text()
            for idx, name in enumerate(step_order):
                if idx:
                    strip.append("   ")
                st = step_states.get(name, "pending")
                if st == actions.OK:
                    strip.append(f"{ok_mark} {name}", style=theme.ok)
                elif st == actions.DEGRADED:
                    strip.append(f"{warn_mark} {name}", style=theme.warn)
                elif st in (actions.REFUSED, actions.FAILED):
                    strip.append(f"{fail_mark} {name}", style=theme.bad)
                elif st == "running":
                    strip.append(f"{run_mark} {name}", style=theme.info)
                else:
                    strip.append(f"{wait_mark} {name}", style=theme.muted)
            parts.append(strip)
        if tick is not None:
            budget = max(float(tick.deadline_s or 1.0), 1.0)
            spent = min(max(tick.elapsed_s, 0.0), budget)
            bar = ProgressBar(
                total=budget,
                completed=spent,
                width=24,
                complete_style=theme.info,
                finished_style=theme.warn,
            )
            inflight_style = theme.warn if tick.in_flight > 0 else theme.ok
            rem_label = (
                f"deadline {_clock_mmss(tick.remaining_s)} left"
                if tick.remaining_s is not None
                else f"state {tick.state}"
            )
            countdown = Table.grid(padding=(0, 2))
            countdown.add_column(no_wrap=True)
            countdown.add_column(no_wrap=True)
            countdown.add_column(no_wrap=True)
            countdown.add_column(no_wrap=True)
            sep = "  |  " if ascii_only else "  ·  "
            countdown.add_row(
                self._spinner,
                bar,
                Text(f"in-flight {tick.in_flight}", style=inflight_style),
                Text(f"elapsed {_clock_mmss(tick.elapsed_s)}{sep}{rem_label}", style=theme.muted),
            )
            parts.append(countdown)
        elif current is not None:
            detail = current.detail or f"{current.step} {current.target}".strip()
            row = Table.grid(padding=(0, 1))
            row.add_column(no_wrap=True)
            row.add_column(no_wrap=True)
            row.add_row(
                self._spinner,
                Text.assemble((lead, theme.info), (detail, theme.muted)),
            )
            parts.append(row)
        else:
            row = Table.grid(padding=(0, 1))
            row.add_column(no_wrap=True)
            row.add_column(no_wrap=True)
            row.add_row(self._spinner, Text("contacting primary router...", style=theme.muted))
            parts.append(row)
        return Group(*parts)

    @contextlib.contextmanager
    def shown(self) -> Iterator[FleetLiveView]:
        """Display the transient live view while the fleet operation runs."""
        live = Live(
            get_renderable=self.frame,
            console=self.console,
            transient=True,
            refresh_per_second=8.0,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self._live = live
        with live:
            try:
                yield self
            finally:
                self._live = None


def _fleet_live_context(
    args: argparse.Namespace,
    console: Console | None,
) -> contextlib.AbstractContextManager[FleetLiveView | None]:
    """Create a `FleetLiveView` context for interactive TTY actions, or a null context."""
    if console is None or args.action == "status":
        return contextlib.nullcontext(None)
    if args.action == "restart":
        if getattr(args, "role", None) is not None:
            target_label = str(args.role)
            steps: tuple[str, ...] = ("stop", "start", "verify")
        else:
            raw_eng = getattr(args, "engine", None)
            target_label = str(
                raw_eng
                if raw_eng is not None
                else (args.engines[0] if getattr(args, "engines", None) else "")
            )
            steps = ("drain", "stop", "start", "readmit")
    elif args.action == "drain":
        target_label = (
            "wave" if getattr(args, "wave", False) else str(getattr(args, "engine", "") or "")
        )
        steps = ("drain", "wait") if getattr(args, "wait", False) else ("drain",)
    elif args.action == "remove":
        engs = getattr(args, "engines", None) or ()
        target_label = str(engs[0]) if engs else ""
        steps = ("remove", "wait") if getattr(args, "wait", False) else ("remove",)
    elif args.action == "readmit":
        target_label = ", ".join(getattr(args, "engines", None) or ())
        steps = ("readmit",)
    elif args.action == "join":
        target_label = str(getattr(args, "engine", None) or getattr(args, "entry", None) or "")
        steps = ("join",)
    elif args.action == "cordon":
        target_label = str(
            getattr(args, "node", None) or getattr(args, "group", None) or ""
        ) or ", ".join(getattr(args, "engines", None) or ())
        steps = ("drain", "stop")
    elif args.action == "restore":
        target_label = (
            "all"
            if getattr(args, "all", False)
            else str(getattr(args, "node", None) or getattr(args, "group", None) or "")
            or ", ".join(getattr(args, "engines", None) or ())
        )
        steps = ("verify-cache", "start", "readmit")
    else:
        target_label = "fleet"
        steps = ("reset",)
    return FleetLiveView(
        console, action=args.action, target_label=target_label, step_order=steps
    ).shown()


async def _perform(
    args: argparse.Namespace,
    urls: Sequence[str],
    fleet_engines: Sequence[Mapping[str, Any]] | None,
    token: str,
    timeout: float,
    env: Mapping[str, str],
    sockets: Mapping[str, Path] | None = None,
    entry: Mapping[str, Any] | None = None,
    on_progress: actions.ProgressCallback | None = None,
    on_drain_tick: actions.DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Run the requested fleet action through a `RouterClient`."""
    engines = (
        []
        if entry is not None
        else [args.engine]
        if getattr(args, "engine", None) is not None
        else list(getattr(args, "engines", []))
    )
    async with RouterClient(
        urls, timeout_s=timeout, headers=headers(token), sockets=sockets
    ) as client:
        return await actions.perform(
            args.action,
            client,
            engines=engines,
            fleet_engines=fleet_engines,
            entry=entry,
            wave=bool(getattr(args, "wave", False)),
            deadline_s=getattr(args, "deadline", None),
            wait=bool(getattr(args, "wait", False)),
            timeout_s=timeout,
            env=env,
            on_progress=on_progress,
            on_drain_tick=on_drain_tick,
        )


def _ssh(
    args: argparse.Namespace,
    timeout: float,
    *,
    console: Console | None = None,
) -> dict[str, Any]:
    """Run the requested fleet action against routers on SSH hosts."""
    from ..deployment.pipeline import run_record
    from ..deployment.spec import fleet_spec

    loaded = _loaded(args)
    token = _token(args, loaded)
    urls = _routers(args, loaded, token)
    directory = None if args.run is None else args.run.resolve()
    engines = None if directory is None else run_engines(directory)
    env: Mapping[str, str] = (
        os.environ if directory is None else {**os.environ, **loaded, **run_variables(directory)}
    )
    entry = (
        read_entry(args.entry, env)
        if getattr(args, "entry", None) is not None
        else actions.join_entry(
            engines=[args.engine] if getattr(args, "engine", None) is not None else (),
            fleet_engines=engines,
            env=env,
        )
        if args.action == "join"
        else None
    )

    if args.action in ("restart", "cordon", "restore"):
        if directory is None:
            raise ValueError(f"{args.action} needs the run directory of narwhal deploy run")

        @contextlib.contextmanager
        def open_client() -> Iterator[RouterClient]:
            if args.router:
                yield RouterClient(urls, timeout_s=timeout, headers=headers(token))
                return
            with forwarded({**fleet_spec.workstation(os.environ), **loaded}, _logs(directory)) as r:
                yield RouterClient(
                    urls, timeout_s=timeout, headers=headers(token), sockets=r.sockets
                )

        with _fleet_live_context(args, console) as live_view:
            on_prog = live_view.on_progress if live_view is not None else None
            on_tick = live_view.on_drain_tick if live_view is not None else None
            if args.action == "cordon":
                return warm_standby.ssh_cordon(
                    args,
                    loaded={**loaded, **run_variables(directory)},
                    directory=directory,
                    timeout_s=timeout,
                    open_client=open_client,
                    on_progress=on_prog,
                    on_drain_tick=on_tick,
                )
            if args.action == "restore":
                return warm_standby.ssh_restore(
                    args,
                    loaded={**loaded, **run_variables(directory)},
                    directory=directory,
                    timeout_s=timeout,
                    open_client=open_client,
                    on_progress=on_prog,
                )
            return restart.ssh_restart(
                args,
                loaded=loaded,
                directory=directory,
                timeout_s=timeout,
                open_client=open_client,
                urls=urls,
                on_progress=on_prog,
                on_drain_tick=on_tick,
                emit_plain=live_view is None,
            )

    def perform() -> dict[str, Any]:
        if getattr(args, "wave", False):
            print(WAVE_WARNING, file=sys.stderr)
        with _fleet_live_context(args, console) as live_view:
            on_prog = live_view.on_progress if live_view is not None else None
            on_tick = live_view.on_drain_tick if live_view is not None else None
            if args.router:
                return asyncio.run(
                    _perform(
                        args,
                        urls,
                        engines,
                        token,
                        timeout,
                        env,
                        entry=entry,
                        on_progress=on_prog,
                        on_drain_tick=on_tick,
                    )
                )
            logs = _logs(directory)
            with forwarded({**fleet_spec.workstation(os.environ), **loaded}, logs) as reach:
                document = asyncio.run(
                    _perform(
                        args,
                        urls,
                        engines,
                        token,
                        timeout,
                        env,
                        reach.sockets,
                        entry=entry,
                        on_progress=on_prog,
                        on_drain_tick=on_tick,
                    )
                )
                if document.get("outcome") == actions.FAILED:
                    reach.check()
                return document

    if directory is None or args.action == "status":
        doc = perform()
        if args.action == "status" and directory is not None:
            membership_engines = (
                (doc.get("membership") or {}).get("engines")
                if isinstance(doc.get("membership"), Mapping)
                else None
            )
            live_ids = (
                [
                    row["engine"]
                    for row in membership_engines
                    if isinstance(row, Mapping) and row.get("engine")
                ]
                if isinstance(membership_engines, list)
                else []
            )
            enriched = enrich_state_with_run_stores(
                {
                    "pools": {"live": live_ids},
                    "cordoned": doc.get("cordoned"),
                    "autoscaling": doc.get("autoscaling"),
                },
                directory,
            )
            if enriched.get("cordoned"):
                doc["cordoned"] = enriched["cordoned"]
            if enriched.get("autoscaling"):
                doc["autoscaling"] = enriched["autoscaling"]
        return doc
    with run_record.locked(directory):
        return perform()


def _kubernetes_session(
    args: argparse.Namespace,
) -> tuple[Any, str | None, dict[str, str]]:
    """Open a Kubernetes `Session` and resolve the target namespace and fleet variables."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes import cluster as cluster_client
    from ..deployment.pipeline.runner.contract import check_directory
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.fleet_resource import identity as fleet_resource

    env = fleet_spec.workstation(os.environ)
    loaded = _loaded(args)
    namespace = loaded.get(cluster_client.NAMESPACE)
    if args.namespace and namespace and args.namespace != namespace:
        raise ValueError(
            f"--namespace {args.namespace} differs from the fleet file's metadata.namespace; "
            "give one of them"
        )
    namespace = namespace or args.namespace
    if args.run is not None:
        directory = args.run.resolve()
        check_directory(directory)
        followed = kubernetes_cli.Session(directory, {**env, cluster_client.NAMESPACE: ""})
        bound = followed.binding()
        if bound is None:
            raise ValueError(
                f"{directory} follows no {fleet_resource.KIND}; leave out --run, or name the run "
                "directory narwhal deploy run --target kubernetes made"
            )
        namespace = namespace or str(bound.get("namespace") or "")
        session = kubernetes_cli.Session(directory, {**env, cluster_client.NAMESPACE: namespace})
        session.check_bound(session.live())
    else:
        logs = Path("runs") / f"access-{uuid.uuid4().hex}" / kubernetes_cli.KUBECTL_LOGS
        session = kubernetes_cli.Session(
            Path("runs"), {**env, cluster_client.NAMESPACE: str(namespace)}, logs=logs.resolve()
        )
    return session, namespace, loaded


def _kubernetes(
    args: argparse.Namespace,
    timeout: float,
    *,
    console: Console | None = None,
) -> dict[str, Any]:
    """Submit the fleet action to the Kubernetes fleet controller and return its result."""
    session, namespace, _ = _kubernetes_session(args)
    entry = read_entry(args.entry, os.environ) if getattr(args, "entry", None) is not None else None
    engines = (
        [args.engine]
        if getattr(args, "engine", None) is not None
        else list(getattr(args, "engines", []))
    )
    wave = bool(getattr(args, "wave", False))
    role = getattr(args, "role", None)
    allow_outage = bool(getattr(args, "allow_outage", False))
    wait = bool(getattr(args, "wait", False))
    if wave:
        print(WAVE_WARNING, file=sys.stderr)
    extra: dict[str, Any] = {}
    if wave:
        extra["wave"] = True
    if role is not None:
        extra["role"] = str(role)
    if allow_outage:
        extra["allow_outage"] = True
    if wait:
        extra["wait"] = True
    if getattr(args, "node", None) is not None:
        extra["node"] = str(args.node)
    if getattr(args, "group", None) is not None:
        extra["group"] = str(args.group)
    if getattr(args, "all", False):
        extra["all_engines"] = True
    with _fleet_live_context(args, console) as live_view:
        if live_view is not None:
            live_view.on_progress(
                actions.StepProgress(
                    args.action,
                    str(namespace or "cluster"),
                    "running",
                    f"waiting for Kubernetes fleet controller in {namespace or 'cluster'}",
                    0,
                    1,
                )
            )
        request, document = session.fleet_request(
            args.action,
            engines,
            getattr(args, "deadline", None),
            timeout,
            entry=entry,
            **extra,
        )
    return {**document, "nonce": request.nonce, "namespace": namespace}


_REMOTE_LOCAL = re.compile(r"([^\s:/-][^\s:/]*):(.+)")


def _remote_local(run: Path | None) -> tuple[str, str] | None:
    """Return `(host, run_dir)` when `run` names a `HOST:DIR` remote local fleet, or None."""
    if run is None or run.exists():
        return None
    matched = _REMOTE_LOCAL.fullmatch(str(run))
    return (matched[1], matched[2]) if matched else None


def _run_label(run: Path | None) -> str | None:
    """Format `run` as `HOST:DIR` for remote local runs or a resolved local path."""
    if run is None:
        return None
    if remote_loc := _remote_local(run):
        return f"{remote_loc[0]}:{remote_loc[1]}"
    return str(run.resolve())


@contextlib.contextmanager
def _open_remote_local(host: str, run_dir: str) -> Iterator[tuple[Any, Path]]:
    """Open an SSH Unix-socket forward to a remote local fleet and yield `(remote_run, sock)`."""
    from .remote import RemoteRun

    remote_run = RemoteRun(host, run_dir)
    try:
        sock = remote_run.socket()
        phase = (remote_run.documents.get("lifecycle.json") or {}).get("phase")
        if phase in ("stopped", "failed"):
            raise ValueError(f"the local fleet in {run_dir} on {host} is {phase}")
        yield remote_run, sock
    finally:
        remote_run.close()


def _local_state(directory: Path) -> tuple[dict[str, Any], str, list[dict[str, Any]] | None]:
    """Load the instance config, router token, and engine list for a running local fleet."""
    from ..dev import launch as dev_launch
    from ..dev import lifecycle

    root = directory.resolve()
    if not (root / "instance.json").is_file() or not (root / "lifecycle.json").is_file():
        raise ValueError(
            f"no local fleet here; start one with narwhal deploy run --target local --run {root}"
        )
    state = lifecycle.read_state(root)
    if state.get("phase") not in ("launched", "ready"):
        raise ValueError(
            f"the local fleet in {root} is {state.get('phase')}; start it with "
            f"narwhal deploy run --target local --run {root}"
        )
    config = lifecycle.instance(root)
    token = dev_launch.router_token(root)
    state_run = Path(state["run"])
    fleet_path = state_run / "fleet.json"
    engines = list(_json(fleet_path)["engines"]) if fleet_path.is_file() else None
    return config, token, engines


def _local(
    args: argparse.Namespace,
    timeout: float,
    *,
    console: Console | None = None,
) -> dict[str, Any]:
    """Run the requested fleet action against a local fleet router."""
    if remote_loc := _remote_local(args.run):
        with _open_remote_local(*remote_loc) as (remote_run, sock):
            url = remote_run.address.rstrip("/")
            return asyncio.run(
                _perform(
                    args,
                    [url],
                    None,
                    remote_run.token,
                    timeout,
                    os.environ,
                    sockets={url: sock},
                )
            )
    config, token, engines = _local_state(args.run)
    if getattr(args, "wave", False):
        print(WAVE_WARNING, file=sys.stderr)
    entry = (
        read_entry(args.entry, os.environ)
        if getattr(args, "entry", None) is not None
        else actions.join_entry(
            engines=[args.engine] if getattr(args, "engine", None) is not None else (),
            fleet_engines=engines,
            env=os.environ,
        )
        if args.action == "join"
        else None
    )
    with _fleet_live_context(args, console) as live_view:
        return asyncio.run(
            _perform(
                args,
                [config["router_url"]],
                engines,
                token,
                timeout,
                os.environ,
                entry=entry,
                on_progress=live_view.on_progress if live_view is not None else None,
                on_drain_tick=live_view.on_drain_tick if live_view is not None else None,
            )
        )


def _follow(args: argparse.Namespace, once: bool) -> dict[str, Any]:
    """Stream live metrics from the primary router and return the final frame."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.spec import fleet_spec
    from ..dev import watch

    if args.target == "local":
        if remote_loc := _remote_local(args.run):
            with _open_remote_local(*remote_loc) as (remote_run, sock):
                url = remote_run.address.rstrip("/")
                template = remote_run.documents.get("template.json") or {}
                client = RouterClient(
                    [url],
                    timeout_s=READ_SECONDS,
                    headers=headers(remote_run.token),
                    sockets={url: sock},
                )
                with Reader(client) as reader:
                    context = watch.Context(
                        instance=args.run,
                        router=reader.url,
                        model=(template.get("model") or {}).get("served_name"),
                        slots=(template.get("runtime") or {}).get("slots"),
                        interval=args.interval,
                    )
                    shown = watch.follow(
                        reader.url,
                        context,
                        once=once,
                        fetch=reader.fetch,
                        title="narwhal fleet watch",
                        source=lambda: reader.url,
                    )
                    return {"router": reader.url, **shown}
        config, token, _ = _local_state(args.run)
        url = config["router_url"]
        context = watch.Context(
            instance=args.run.resolve(),
            router=url,
            model=None,
            slots=None,
            interval=args.interval,
        )
        shown = watch.follow(
            url,
            context,
            once=once,
            fetch=lambda target_url: watch.http_fetch(target_url, token),
            title="narwhal fleet watch",
            source=lambda: url,
        )
        return {"router": url, **shown}

    directory = None if args.run is None else args.run.resolve()
    if args.target == "kubernetes":
        timeout = args.timeout or TIMEOUT_SECONDS
        session, namespace, loaded = _kubernetes_session(args)
        with kubernetes_cli.KubernetesWatchReader(
            session,
            interval_s=args.interval,
            once=once,
            timeout_s=timeout,
        ) as k8s_reader:
            context = watch.Context(
                instance=directory or args.fleet,
                router=k8s_reader.url,
                model=loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
                slots=None,
                interval=args.interval,
            )
            shown = watch.follow(
                k8s_reader.url,
                context,
                once=once,
                fetch=k8s_reader.fetch,
                title="narwhal fleet watch",
                source=lambda: k8s_reader.url,
            )
            return {"router": k8s_reader.url, "namespace": namespace, **shown}
    loaded = _loaded(args)
    token = _token(args, loaded)
    urls = _routers(args, loaded, token)
    with contextlib.ExitStack() as stack:
        sockets: Mapping[str, Path] | None = None
        check = None
        if not args.router:
            env = {**fleet_spec.workstation(os.environ), **loaded}
            reach = stack.enter_context(forwarded(env, _logs(directory)))
            sockets, check = reach.sockets, reach.check
        client = RouterClient(urls, timeout_s=READ_SECONDS, headers=headers(token), sockets=sockets)
        reader = stack.enter_context(Reader(client, check=check))
        context = watch.Context(
            instance=directory or args.fleet,
            router=reader.url,
            model=loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
            slots=None,
            interval=args.interval,
        )

        def fetch_ssh(url: str) -> tuple[dict[str, Any], str]:
            state, metrics = reader.fetch(url)
            return enrich_state_with_run_stores(state, directory), metrics

        shown = watch.follow(
            reader.url,
            context,
            once=once,
            fetch=fetch_ssh,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )
        return {"router": reader.url, **shown}


def _watch(args: argparse.Namespace) -> int:
    """Run `narwhal fleet watch` and return its exit code."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..dev import watch

    context = "fleet watch"
    once = args.once or results.json_mode()
    try:
        _check(args)
        shown = _follow(args, once)
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except Unreachable as error:
        return _failed("operation_failed", error)
    except kubernetes_cli.FleetRequestError as error:
        return _failed("follow_timeout" if error.timeout else "operation_failed", error)
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except httpx.HTTPError as error:
        return _failed(
            "no_controller" if isinstance(error, NoController) else "operation_failed", error
        )
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    document = {
        "target": args.target,
        "run": _run_label(args.run),
        **shown,
    }
    results.set_data(document)
    if once:
        watch.print_once(
            shown,
            watch.Context(
                instance=args.run or args.fleet,
                router=document["router"],
                model=None,
                slots=None,
                interval=args.interval,
            ),
            "narwhal fleet watch",
            json=results.json_mode(),
        )
    return 0


def _failed(code: str, error: Exception) -> int:
    """Record a failed `watch` and return its exit code."""
    results.record_error(code, str(error), stage="watch")
    results.set_status("error")
    print(f"narwhal: fleet watch: {error}", file=sys.stderr)
    return 4


def relaunch_hint(document: Mapping[str, Any], engine: str) -> str:
    """Format the operator command hint to relaunch `engine` after peer KV-transfer failures."""
    quoted = shlex.quote(engine)
    if document.get("target") == "kubernetes":
        namespace = document.get("namespace")
        scope = f" --namespace {shlex.quote(str(namespace))}" if namespace else ""
        return (
            f"{engine} needs a relaunch: its peers' KV transfers to its process fail, as after "
            f"a long freeze. Run narwhal fleet restart {quoted} --target kubernetes{scope}."
        )
    if document.get("target") == "local":
        run = document.get("run")
        scope = f" --run {shlex.quote(str(run))}" if run else ""
        return (
            f"{engine} needs a relaunch: its peers' KV transfers to its process fail, as after "
            f"a long freeze. Run narwhal deploy down --target local{scope} and "
            f"narwhal deploy run --target local{scope}."
        )
    fleet_path = document.get("fleet")
    run = document.get("run")
    parts: list[str] = []
    if fleet_path and run:
        parts.extend(["--fleet", shlex.quote(str(fleet_path)), "--run", shlex.quote(str(run))])
    elif fleet_path:
        parts.extend(["--fleet", shlex.quote(str(fleet_path))])
    scope = (" " + " ".join(parts)) if parts else ""
    return (
        f"{engine} needs a relaunch: its peers' KV transfers to its process fail, as after a "
        f"long freeze. Run narwhal fleet restart {quoted}{scope}."
    )


# Routers keep drained engines in the draining set, so hide the duplicate draining flag.
DRAIN_STATES = ("draining", "drained", "deadline_exceeded")


def _recorded_containers(
    directory: Path | None,
    iid: str,
    fleet_engines: Sequence[Mapping[str, Any]] | None,
) -> tuple[str, str, str] | None:
    """Look up the recorded host, engine container, and sidecar container for `iid`."""
    from ..deployment.pipeline import run_record

    if directory is None:
        return None
    with contextlib.suppress(OSError, ValueError, KeyError):
        found = run_record.read(directory)
        if found.get("target") != "ssh":
            return None
        match = re.fullmatch(r"n([1-9][0-9]*)", iid)
        node: int | None = None
        if fleet_engines is not None:
            configured = [str(item.get("iid")) for item in fleet_engines]
            if iid not in configured:
                return None
            node = int(match[1]) if match else configured.index(iid) + 1
        elif match:
            node = int(match[1])
        if node is None:
            return None
        role = f"engine-{node}"
        stages = found.get("stages") or {}
        engine_entry = stages.get(run_record.key("engine-start", role))
        if not isinstance(engine_entry, Mapping):
            return None
        processes = engine_entry.get("processes") or []
        proc = processes[0] if processes and isinstance(processes[0], Mapping) else {}
        identity = (engine_entry.get("products") or {}).get("engine_identity") or {}
        host = str(proc.get("host") or identity.get("host") or "")
        engine_container = str(
            proc.get("container")
            or str(proc.get("container_id") or identity.get("container_id") or "")[:12]
        )
        if not engine_container:
            return None
        sidecar_entry = stages.get(run_record.key("sidecar-start", role))
        sidecar_container = ""
        if isinstance(sidecar_entry, Mapping):
            sprocs = sidecar_entry.get("processes") or []
            sproc = sprocs[0] if sprocs and isinstance(sprocs[0], Mapping) else {}
            sidentity = (sidecar_entry.get("products") or {}).get("sidecar_identity") or {}
            sidecar_container = str(
                sproc.get("container")
                or str(sproc.get("container_id") or sidentity.get("container_id") or "")[:12]
            )
        if not sidecar_container and found.get("run_id"):
            sidecar_container = f"narwhal-{found['run_id']}-sidecar-{node}"
        if sidecar_container:
            return host, engine_container, sidecar_container
    return None


def _annotate_remove(document: Mapping[str, Any], directory: Path | None) -> None:
    """Attach post-leave container or pod instructions and fleet-file warnings to remove changes."""
    if document.get("action") != "remove":
        return
    fleet_engines: list[dict[str, Any]] | None = None
    if document.get("target") != "kubernetes" and directory is not None:
        with contextlib.suppress(OSError, ValueError, KeyError):
            fleet_engines = run_engines(directory)
    for change in document.get("changes") or []:
        if not isinstance(change, dict) or change.get("action") != "remove":
            continue
        iid = str(change.get("engine") or "")
        in_fleet_file = change.get("in_fleet_file")
        if change.get("left") is True:
            if document.get("target") == "kubernetes":
                if in_fleet_file is True:
                    change["stop_hint"] = (
                        f"NarwhalFleet owns {iid}'s pod and sidecar. Do not delete the pod "
                        "directly. Update NarwhalFleet to stop them permanently."
                    )
                else:
                    namespace = document.get("namespace")
                    ns_flag = f" --namespace {shlex.quote(str(namespace))}" if namespace else ""
                    command = f"kubectl delete pod <engine-pod>{ns_flag}"
                    change["stop_command"] = command
                    change["stop_hint"] = f"Stop {iid}'s standalone pod and sidecar: {command}"
            else:
                recorded = (
                    None
                    if in_fleet_file is False
                    else _recorded_containers(directory, iid, fleet_engines)
                )
                if recorded is not None:
                    host, engine_container, sidecar_container = recorded
                    pair = f"{shlex.quote(engine_container)} {shlex.quote(sidecar_container)}"
                    command = f"docker stop {pair} && docker rm {pair}"
                    where = f"on {host}" if host else "on the engine's host"
                else:
                    command = (
                        "docker stop <engine-container> <sidecar-container> && "
                        "docker rm <engine-container> <sidecar-container>"
                    )
                    where = "on the engine's host"
                change["stop_command"] = command
                change["stop_hint"] = f"Stop its engine and sidecar containers {where}: {command}"
        if change.get("outcome") == actions.OK and in_fleet_file is True:
            change["warning"] = (
                f"Warning: the fleet file still lists {iid}. narwhal fleet reset and the next "
                f"deployment add {iid} back."
            )


def _outcome_cell(console: Console, outcome: str) -> Text:
    """Format a styled outcome cell with an adaptive glyph for a Rich summary table."""
    theme = active_theme()
    ascii_only = console.options.ascii_only
    if outcome == actions.OK:
        mark = "+" if ascii_only else "✓"
        return Text(f"{mark} {outcome}", style=theme.ok)
    if outcome == actions.DEGRADED:
        mark = "!" if ascii_only else "⚠"
        return Text(f"{mark} {outcome}", style=theme.warn)
    if outcome in (actions.REFUSED, actions.FAILED):
        mark = "x" if ascii_only else "✗"
        return Text(f"{mark} {outcome}", style=theme.bad)
    mark = "-" if ascii_only else "·"
    return Text(f"{mark} {outcome}", style=theme.muted)


def _print_restart_rich(console: Console, document: Mapping[str, Any]) -> None:
    """Print `narwhal fleet restart` steps as a frameless `box.SIMPLE_HEAD` Rich table."""
    theme = active_theme()
    steps = list(document.get("steps") or [])
    fallback_target = (
        str(document.get("role"))
        if document.get("role")
        else ", ".join(str(e) for e in (document.get("engines") or [])) or "target"
    )
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Target", no_wrap=True)
    table.add_column("Step", no_wrap=True)
    table.add_column("Location", no_wrap=True)
    table.add_column("Outcome", no_wrap=True)
    table.add_column("Detail", overflow="fold")
    continuations: list[str] = []
    for step in steps:
        target = str(step.get("engine") or step.get("role") or fallback_target)
        where = str(step.get("router") or step.get("host") or step.get("pod") or "-")
        outcome = str(step.get("outcome") or actions.FAILED)
        detail = str(step.get("reason") or step.get("error") or "")
        detail_style = theme.bad if outcome in (actions.REFUSED, actions.FAILED) else theme.muted
        table.add_row(
            Text(target, style=theme.strong),
            str(step.get("step") or "-"),
            Text(where, style=theme.muted),
            _outcome_cell(console, outcome),
            Text(detail, style=detail_style),
        )
        cont = step.get("continue_with")
        if isinstance(cont, str) and cont and cont not in continuations:
            continuations.append(cont)
    doc_cont = document.get("continue_with")
    if isinstance(doc_cont, str) and doc_cont and doc_cont not in continuations:
        continuations.append(doc_cont)
    if steps:
        console.print(table)
    elif document.get("error"):
        console.print(Text(str(document["error"]), style=theme.bad), soft_wrap=True)
    for cont in continuations:
        console.print(
            Text.assemble(("Continue with: ", theme.muted), (cont, theme.command)),
            soft_wrap=True,
        )


def _print_changes_rich(console: Console, document: Mapping[str, Any]) -> None:
    """Print fleet lifecycle and membership mutations as a frameless `box.SIMPLE_HEAD` table."""
    theme = active_theme()
    ascii_only = console.options.ascii_only
    warn_mark = "!" if ascii_only else "⚠"
    changes = list(document.get("changes") or [])
    if changes:
        table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
        table.add_column("Action", no_wrap=True)
        table.add_column("Engine", no_wrap=True)
        table.add_column("Router", no_wrap=True)
        table.add_column("Outcome", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Detail", overflow="fold")
        for change in changes:
            outcome = str(change.get("outcome") or actions.FAILED)
            after = change.get("after")
            if change.get("left") is True:
                after_label = "removed"
                after_style = theme.muted
            elif isinstance(after, Mapping) and after.get("state"):
                st = str(after["state"])
                placed = "in placement" if after.get("accepts_new") else "out of placement"
                after_label = f"{st} ({placed})"
                after_style = (
                    theme.ok if st == "active" and after.get("accepts_new") else theme.warn
                )
            else:
                after_label = "-"
                after_style = theme.muted
            details: list[str] = []
            if change.get("reason"):
                details.append(str(change["reason"]))
            waited = change.get("waited")
            if isinstance(waited, Mapping) and waited.get("waited_s") is not None:
                details.append(f"waited {float(waited['waited_s']):.1f}s")
            if change.get("error"):
                details.append(str(change["error"]))
            detail_style = (
                theme.bad
                if outcome in (actions.REFUSED, actions.FAILED)
                else (theme.warn if outcome == actions.DEGRADED else theme.muted)
            )
            table.add_row(
                str(change.get("action") or document.get("action") or "-"),
                Text(str(change.get("engine") or "-"), style=theme.strong),
                Text(str(change.get("router") or document.get("router") or "-"), style=theme.muted),
                _outcome_cell(console, outcome),
                Text(after_label, style=after_style),
                Text("; ".join(details), style=detail_style),
            )
        console.print(table)
    elif document.get("error"):
        console.print(Text(str(document["error"]), style=theme.bad), soft_wrap=True)
    for change in changes:
        if change.get("stop_hint"):
            console.print(Text(f"  {change['stop_hint']}", style=theme.muted), soft_wrap=True)
        if change.get("warning"):
            console.print(Text(f"  {change['warning']}", style=theme.warn), soft_wrap=True)
    for row in document.get("differences") or []:
        console.print(
            Text(
                f"  {warn_mark} {row['engine']} still differs from the fleet file: "
                f"{row['difference']}",
                style=theme.warn,
            ),
            soft_wrap=True,
        )


def _print(document: Mapping[str, Any], *, console: Console | None = None) -> None:
    """Print an action document as Rich tables on terminals or plain text on pipes."""
    active = interactive_console(json=results.json_mode()) if console is None else console
    if document["action"] == "status":
        if active is not None:
            _print_status_rich(active, document)
            return
        for router in document.get("routers") or []:
            state = "ready" if router["ready"] else f"not ready ({router['reason'] or 'no reason'})"
            holder = " holds the lease," if router["url"] == document.get("router") else ""
            print(f"Router {router['url']}:{holder} {state}")
        membership = document.get("membership")
        if membership is not None:
            lease = document.get("lease") or {}
            generation = membership["generation"]
            print(f"Lease epoch {lease.get('epoch')}; membership generation {generation}")
            wave = document.get("wave") or {}
            if wave.get("active"):
                wave_id = f" {wave['id']}" if wave.get("id") else ""
                ready = "ready to stop" if wave.get("ready_to_stop") else "not ready to stop"
                members = ", ".join(wave.get("members") or []) or "none"
                print(f"Wave{wave_id}: active, {ready}; members: {members}")
            for row in sorted(
                membership["engines"], key=lambda item: _engine_order(str(item.get("engine") or ""))
            ):
                flags = [
                    name
                    for name in ("ejected", "draining", "quarantined", "leaving")
                    if row[name] and not (name == "draining" and row["state"] in DRAIN_STATES)
                ]
                if row.get("build") == "next":
                    flags.append("next build")
                placed = "in placement" if row["accepts_new"] else "out of placement"
                extra = f", {', '.join(flags)}" if flags else ""
                print(f"  {row['engine']}: {row['role']}, {row['state']}, {placed}{extra}")
        cordoned_rows = sorted(
            document.get("cordoned") or [],
            key=lambda item: _engine_order(
                str(item.get("iid") or "") if isinstance(item, Mapping) else ""
            ),
        )
        for item in cordoned_rows:
            if isinstance(item, Mapping) and item.get("iid"):
                is_warm = (
                    bool(item["warm_standby"])
                    if isinstance(item.get("warm_standby"), bool)
                    else bool(item.get("warm_standby_path"))
                )
                warm_note = ", warm-standby" if is_warm else ""
                where = f", node {item['node']}" if item.get("node") else ""
                print(f"  {item['iid']}: standby, cordoned{warm_note}{where}")
        if isinstance(document.get("autoscaling"), Mapping):
            from ..dev import watch as dev_watch

            summary = dev_watch.autoscaling_text(document["autoscaling"])
            if summary:
                print(f"Autoscaling: {summary}")
        found = document.get("differences")
        if found:
            print("Differs from the fleet file:")
            for row in found:
                detail = f": {row['error']}" if row.get("error") else ""
                print(f"  {row['engine']}: {row['difference'].replace('_', ' ')}{detail}")
                if row.get("relaunch"):
                    print(f"    {relaunch_hint(document, row['engine'])}")
        elif found is not None and membership is not None:
            print("Every engine matches the fleet file.")
        return
    if document["action"] in ("restart", "cordon", "restore"):
        if active is not None:
            _print_restart_rich(active, document)
            return
        formatter = (
            restart.format_step if document["action"] == "restart" else warm_standby.format_step
        )
        for step in document.get("steps") or []:
            if not step.get("printed"):
                for line in formatter(step):
                    print(line)
        return
    if active is not None:
        _print_changes_rich(active, document)
        return
    for change in document.get("changes") or []:
        where = f" at {change['router']}" if change.get("router") else ""
        line = f"{change['action']} {change['engine']}{where}: {change['outcome']}"
        if change.get("reason"):
            line += f" ({change['reason']})"
        if change.get("error"):
            line += f": {change['error']}"
        print(line)
        if change.get("stop_hint"):
            print(f"  {change['stop_hint']}")
        if change.get("warning"):
            print(f"  {change['warning']}")
    for row in document.get("differences") or []:
        print(f"  {row['engine']} still differs from the fleet file: {row['difference']}")


def _print_status_rich(console: Any, document: Mapping[str, Any]) -> None:
    """Print `narwhal fleet status` as Rich router and engine membership tables."""
    muted = bool(console.no_color)
    routers = document.get("routers") or []
    lease = document.get("lease") or {}
    membership = document.get("membership")
    if routers:
        r_table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
        r_table.add_column("Router", no_wrap=True)
        r_table.add_column("Role", no_wrap=True)
        r_table.add_column("State", no_wrap=True)
        r_table.add_column("Lease / Detail", no_wrap=True)
        for router in routers:
            is_holder = router["url"] == document.get("router")
            badge = (
                chip("PRIMARY", "green", no_color=muted)
                if is_holder
                else chip("STANDBY", "cyan", no_color=muted)
            )
            state_label = "ready" if router["ready"] else (router["reason"] or "not ready")
            state_style = "" if muted else ("green" if router["ready"] else "yellow")
            detail_parts = []
            if is_holder and lease.get("epoch") is not None:
                detail_parts.append(f"epoch {lease['epoch']}")
            if is_holder and membership is not None:
                detail_parts.append(f"membership gen {membership['generation']}")
            if not is_holder and not router["ready"] and router["reason"] == "shadowing":
                detail_parts.append("ready for takeover")
            r_table.add_row(
                router["url"],
                Text(*badge),
                Text(state_label, style=state_style),
                Text("  ·  ".join(detail_parts), style="" if muted else "dim"),
            )
        console.print(r_table)
    if membership is not None:
        e_table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
        e_table.add_column("Engine", no_wrap=True)
        e_table.add_column("Role", no_wrap=True)
        e_table.add_column("State", no_wrap=True)
        e_table.add_column("Placement", no_wrap=True)
        e_table.add_column("Flags", no_wrap=True)
        for row in sorted(
            membership["engines"], key=lambda item: _engine_order(str(item.get("engine") or ""))
        ):
            role = str(row["role"] or "-")
            role_color = "cyan" if role == "prefill" else "magenta"
            role_cell = (
                Text(*chip(role, role_color, no_color=muted))
                if role in ("prefill", "decode")
                else Text(role)
            )
            state = str(row["state"])
            state_style = "" if muted else ("green" if state == "active" else "yellow")
            placed = "in placement" if row["accepts_new"] else "out of placement"
            placed_style = "" if muted else ("dim" if row["accepts_new"] else "yellow")
            flags = [
                name
                for name in ("ejected", "draining", "quarantined", "leaving")
                if row[name] and not (name == "draining" and state in DRAIN_STATES)
            ]
            if row.get("build") == "next":
                flags.append("next build")
            e_table.add_row(
                row["engine"],
                role_cell,
                Text(state, style=state_style),
                Text(placed, style=placed_style),
                Text(", ".join(flags), style="" if muted else ("yellow" if flags else "dim")),
            )
        cordon_glyph = "~" if (console.options.ascii_only or muted) else "◇"
        for item in sorted(
            document.get("cordoned") or [],
            key=lambda row: _engine_order(
                str(row.get("iid") or "") if isinstance(row, Mapping) else ""
            ),
        ):
            if not isinstance(item, Mapping) or not item.get("iid"):
                continue
            role_cell = (
                Text("[~standby]")
                if muted
                else Text(*chip(f"{cordon_glyph} standby", "blue", no_color=False))
            )
            state_cell = (
                Text("[~cordoned]")
                if muted
                else Text(f"{cordon_glyph} cordoned", style=active_theme().info)
            )
            is_warm = (
                bool(item["warm_standby"])
                if isinstance(item.get("warm_standby"), bool)
                else bool(item.get("warm_standby_path"))
            )
            node_note = f"node {item['node']}" if item.get("node") else ""
            flags_text = ", ".join(p for p in ("warm-standby" if is_warm else "", node_note) if p)
            e_table.add_row(
                str(item["iid"]),
                role_cell,
                state_cell,
                Text("warm RAM" if is_warm else "cordoned", style="" if muted else "dim"),
                Text(flags_text, style="" if muted else active_theme().info),
            )
        console.print(e_table)
    if isinstance(document.get("autoscaling"), Mapping):
        from ..dev import watch as dev_watch

        theme = active_theme()
        console.print(
            dev_watch.autoscaling_line(
                document["autoscaling"],
                palette=theme,
                muted=muted,
                ascii_only=bool(console.options.ascii_only),
            )
        )
    found = document.get("differences")
    if found:
        warn_mark = "!" if console.options.ascii_only else "⚠"
        console.print(
            Text(
                f"{warn_mark} Differs from the fleet file:",
                style="" if muted else "bold yellow",
            )
        )
        for row in found:
            detail = f": {row['error']}" if row.get("error") else ""
            console.print(Text(f"  {row['engine']}: {row['difference'].replace('_', ' ')}{detail}"))
            if row.get("relaunch"):
                console.print(Text(f"    {relaunch_hint(document, row['engine'])}"))
    elif found is not None and membership is not None:
        console.print(Text("Every engine matches the fleet file.", style="" if muted else "green"))


def _explain_namespace(args: argparse.Namespace) -> str:
    """Resolve the Kubernetes namespace from `--fleet`, `--namespace`, or `--run`."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes import cluster as cluster_client
    from ..deployment.pipeline.runner.contract import check_directory
    from ..deployment.spec import fleet_spec

    env = fleet_spec.workstation(os.environ)
    namespace = _loaded(args).get(cluster_client.NAMESPACE)
    if args.namespace and namespace and args.namespace != namespace:
        raise ValueError(
            f"--namespace {args.namespace} differs from the fleet file's metadata.namespace; "
            "give one of them"
        )
    namespace = namespace or args.namespace
    if args.run is not None:
        directory = args.run.resolve()
        check_directory(directory)
        followed = kubernetes_cli.Session(directory, {**env, cluster_client.NAMESPACE: ""})
        bound = followed.binding()
        if bound is not None:
            namespace = namespace or str(bound.get("namespace") or "")
    if not namespace:
        raise ValueError(
            "name the fleet with --fleet, --namespace or the --run directory that follows it"
        )
    return str(namespace)


def _explain(args: argparse.Namespace) -> int:
    """Run `narwhal fleet explain` and return its exit code."""
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..deployment.spec import fleet_spec
    from . import explain

    context = "fleet explain"
    timeout = args.timeout or READ_SECONDS
    try:
        _check(args)
        if args.target == "local":
            if remote_loc := _remote_local(args.run):
                with _open_remote_local(*remote_loc) as (remote_run, sock):
                    url = remote_run.address.rstrip("/")
                    router, state = asyncio.run(
                        explain.fetch_state([url], remote_run.token, timeout, sockets={url: sock})
                    )
            else:
                config, token, _ = _local_state(args.run)
                router, state = asyncio.run(
                    explain.fetch_state([config["router_url"]], token, timeout)
                )
        elif args.target == "kubernetes":
            namespace = _explain_namespace(args)
            router, state = explain.fetch_kubernetes_state(namespace, timeout)
        else:
            loaded = _loaded(args)
            token = _token(args, loaded)
            urls = _routers(args, loaded, token)
            directory = None if args.run is None else args.run.resolve()
            if args.router:
                router, state = asyncio.run(explain.fetch_state(urls, token, timeout))
            else:
                env = {**fleet_spec.workstation(os.environ), **loaded}
                with forwarded(env, _logs(directory)) as reach:
                    router, state = asyncio.run(
                        explain.fetch_state(urls, token, timeout, sockets=reach.sockets)
                    )
    except Unreachable as error:
        results.record_error("operation_failed", str(error), stage="explain")
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except httpx.HTTPError as error:
        code = "no_controller" if isinstance(error, NoController) else "operation_failed"
        results.record_error(code, str(error), stage="explain")
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    document = explain.build_explanation(
        state,
        router=router,
        target=args.target,
        run=_run_label(args.run),
    )
    results.set_data(document)
    if not results.json_mode():
        explain.render_explanation(document)
    results.set_status("success")
    return 0


def _logs_action(args: argparse.Namespace) -> int:
    """Run `narwhal fleet logs` and return its exit code."""
    from ..deployment import logs as deploy_logs
    from ..deployment.kubernetes.target import deployment as kubernetes_target

    context = "fleet logs"
    try:
        if args.follow and results.json_mode():
            raise ValueError("--follow streams continuously; run it without --format json")
        if args.tail < 1:
            raise ValueError("--tail must be at least 1")
        _check(args)
        loaded = _loaded(args) if args.target != "local" else {}
        remote_loc = _remote_local(args.run) if args.target == "local" else None
        extra_secrets = (
            deploy_logs.local_secrets(args.run)
            if (args.target == "local" and remote_loc is None)
            else []
        )
        redactor = deploy_logs.build_redactor({**os.environ, **loaded}, extra_secrets=extra_secrets)
        _, emitter = deploy_logs.make_emitter(json_mode=results.json_mode())
        if args.target == "local" and remote_loc is not None:
            from . import remote

            host, remote_dir = remote_loc
            if args.follow:
                raise ValueError(
                    f"fleet logs --follow applies to local log files; {host}:{remote_dir} is remote"
                )
            code, doc, stderr = remote.run_remote_narwhal(
                host,
                remote_dir,
                [
                    "fleet",
                    "logs",
                    *args.targets,
                    "--target",
                    "local",
                    "--tail",
                    str(args.tail),
                ],
            )
            if doc is None:
                raise remote.RemoteFleetError(stderr or f"remote fleet logs exited {code}")
            if doc.get("status") == "invalid_input" or code == 2:
                errs = doc.get("errors") or []
                msg = (
                    str(errs[0].get("message") or "invalid input")
                    if errs and isinstance(errs[0], Mapping)
                    else (stderr or "invalid input")
                )
                raise ValueError(msg)
            raw_lines = ((doc.get("data") or {}).get("lines")) or []
            lines = [
                deploy_logs.LogLine(
                    source=redactor.text(str(item.get("source") or f"{host}:{remote_dir}")),
                    role=str(item.get("role") or "router"),
                    timestamp=(
                        str(item["timestamp"]) if item.get("timestamp") is not None else None
                    ),
                    text=redactor.text(str(item.get("text") or "")),
                )
                for item in raw_lines
                if isinstance(item, Mapping)
            ]
            if emitter is not None:
                for entry in lines:
                    emitter(entry)
        elif args.target == "local":
            lines = deploy_logs.read_local_logs(
                args.run,
                redactor,
                targets=args.targets,
                tail=args.tail,
                follow=args.follow,
                on_line=emitter,
            )
        elif args.target == "kubernetes":
            namespace = _explain_namespace(args)
            lines = deploy_logs.read_kubernetes_logs(
                namespace,
                redactor,
                targets=args.targets,
                tail=args.tail,
                follow=args.follow,
                on_line=emitter,
            )
        else:
            if args.run is None:
                raise ValueError("--run is required to resolve remote SSH container logs")
            entries = deploy_logs.resolve_ssh_entries(
                args.run.resolve(), {**os.environ, **loaded}, targets=args.targets
            )
            if not entries:
                lines = deploy_logs.read_local_logs(
                    args.run.resolve(),
                    redactor,
                    targets=args.targets,
                    tail=args.tail,
                    follow=args.follow,
                    on_line=emitter,
                )
            else:
                lines = deploy_logs.read_ssh_container_logs(
                    entries,
                    redactor,
                    known_hosts=loaded.get("NARWHAL_SSH_KNOWN_HOSTS"),
                    jump=loaded.get("NARWHAL_SSH_JUMP"),
                    tail=args.tail,
                    follow=args.follow,
                    on_line=emitter,
                )
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except (OSError, RuntimeError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    results.set_data({"target": args.target, "lines": [line.as_dict() for line in lines]})
    results.set_status("success")
    return 0


def _run_fleet_ask_repl(args: argparse.Namespace, *, timeout: float, raw: bool) -> int:
    """Launch the interactive multi-turn chat REPL for `narwhal fleet ask`."""
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..deployment.spec import fleet_spec
    from ..dev import ask as dev_ask
    from ..dev import cli as dev_cli
    from ..terminal.ask_stream import run_chat_repl
    from . import ask as fleet_ask
    from . import explain as fleet_explain

    run_label = _run_label(args.run)

    def build_exp(state_doc: Any, router_url: str) -> dict[str, Any]:
        return fleet_explain.build_explanation(
            state_doc, router=router_url, target=args.target, run=run_label
        )

    if args.target == "local":
        if remote_loc := _remote_local(args.run):
            with _open_remote_local(*remote_loc) as (remote_run, sock):
                url = remote_run.address.rstrip("/")
                template = remote_run.documents.get("template.json") or {}
                cached_remote_model: list[str | None] = [
                    (template.get("model") or {}).get("served_name")
                ]
                remote_headers = fleet_ask.api_headers_from(os.environ)
                remote_token = remote_run.token
                remote_control = headers(remote_token) if remote_token else {}
                remote_sockets = {url: sock}

                def send_remote_local(
                    messages: list[dict[str, str]],
                    max_tokens: int,
                    on_text: Any,
                    on_reasoning: Any,
                ) -> dict[str, Any]:
                    kw: dict[str, Any] = {"messages": messages, "sockets": remote_sockets}
                    if on_reasoning is not None:
                        kw["on_reasoning"] = on_reasoning
                    res = asyncio.run(
                        fleet_ask.ask_remote(
                            [url],
                            max_tokens=max_tokens,
                            model=cached_remote_model[0],
                            timeout_s=timeout,
                            api_headers=remote_headers,
                            control_headers=remote_control,
                            on_text=on_text,
                            **kw,
                        )
                    )
                    if isinstance(res.get("model"), str) and res["model"]:
                        cached_remote_model[0] = str(res["model"])
                    return res

                def fetch_remote_local_state() -> tuple[
                    str | None, dict[str, Any] | None, str | None
                ]:
                    try:
                        resolved, payload = asyncio.run(
                            fleet_explain.fetch_state(
                                [url],
                                remote_token,
                                min(timeout, READ_SECONDS),
                                sockets=remote_sockets,
                            )
                        )
                        return resolved, payload, None
                    except (OSError, ValueError, httpx.HTTPError) as exc:
                        return url, None, str(exc)

                return run_chat_repl(
                    send_turn=send_remote_local,
                    print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=raw),
                    fetch_state=fetch_remote_local_state,
                    explain_builder=build_exp,
                    max_tokens=args.max_tokens,
                    raw=raw,
                    title="narwhal fleet ask",
                )
        config, token, _ = _local_state(args.run)
        root = args.run.resolve()
        router_url = str(config["router_url"])

        def send_local(
            messages: list[dict[str, str]],
            max_tokens: int,
            on_text: Any,
            on_reasoning: Any,
        ) -> dict[str, Any]:
            kw: dict[str, Any] = {"messages": messages}
            if on_reasoning is not None:
                kw["on_reasoning"] = on_reasoning
            return dev_ask.run(root, max_tokens=max_tokens, on_text=on_text, **kw)

        def fetch_local_state() -> tuple[str | None, dict[str, Any] | None, str | None]:
            try:
                resolved, payload = asyncio.run(
                    fleet_explain.fetch_state([router_url], token, min(timeout, READ_SECONDS))
                )
                return resolved, payload, None
            except (OSError, ValueError, httpx.HTTPError) as exc:
                return router_url, None, str(exc)

        return run_chat_repl(
            send_turn=send_local,
            print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=raw),
            fetch_state=fetch_local_state,
            explain_builder=build_exp,
            max_tokens=args.max_tokens,
            raw=raw,
            title="narwhal fleet ask",
        )

    if args.target == "kubernetes":
        namespace = _explain_namespace(args)
        loaded_k8s = _loaded(args)
        merged_k8s = {**os.environ, **loaded_k8s}
        api_map = fleet_ask.api_headers_from(merged_k8s)
        control_k8s: dict[str, str] | None = None
        with contextlib.suppress(ValueError):
            control_k8s = headers(_token(args, loaded_k8s))

        def send_k8s(
            messages: list[dict[str, str]],
            max_tokens: int,
            on_text: Any,
            on_reasoning: Any,
        ) -> dict[str, Any]:
            kw: dict[str, Any] = {"messages": messages}
            if control_k8s is not None:
                kw["control_headers"] = control_k8s
            if on_reasoning is not None:
                kw["on_reasoning"] = on_reasoning
            return fleet_ask.ask_kubernetes(
                namespace,
                max_tokens=max_tokens,
                timeout_s=timeout,
                api_headers=api_map,
                on_text=on_text,
                **kw,
            )

        def fetch_k8s_state() -> tuple[str | None, dict[str, Any] | None, str | None]:
            try:
                router_pod, payload = fleet_explain.fetch_kubernetes_state(
                    namespace, min(timeout, READ_SECONDS)
                )
                return router_pod, payload, None
            except (
                OSError,
                ValueError,
                RuntimeError,
                httpx.HTTPError,
                kubernetes_target.ClusterError,
            ) as exc:
                return f"namespace/{namespace}", None, str(exc)

        return run_chat_repl(
            send_turn=send_k8s,
            print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=raw),
            fetch_state=fetch_k8s_state,
            explain_builder=build_exp,
            max_tokens=args.max_tokens,
            raw=raw,
            title="narwhal fleet ask",
        )

    loaded = _loaded(args)
    merged = {**os.environ, **loaded}
    cached_model: list[str | None] = [loaded.get("NARWHAL_ENGINE_MODEL_NAME")]
    headers_map = fleet_ask.api_headers_from(merged)
    token_str = ""
    with contextlib.suppress(ValueError):
        token_str = _token(args, loaded)
    control_map = headers(token_str) if token_str else {}
    urls = _routers(args, loaded, token_str)
    directory = None if args.run is None else args.run.resolve()
    with contextlib.ExitStack() as stack:
        sockets: Mapping[str, Path] | None = None
        if not args.router:
            env = {**fleet_spec.workstation(os.environ), **loaded}
            reach = stack.enter_context(forwarded(env, _logs(directory)))
            sockets = reach.sockets

        def send_ssh(
            messages: list[dict[str, str]],
            max_tokens: int,
            on_text: Any,
            on_reasoning: Any,
        ) -> dict[str, Any]:
            kw: dict[str, Any] = {"messages": messages}
            if sockets is not None:
                kw["sockets"] = sockets
            if on_reasoning is not None:
                kw["on_reasoning"] = on_reasoning
            res = asyncio.run(
                fleet_ask.ask_remote(
                    urls,
                    max_tokens=max_tokens,
                    model=cached_model[0],
                    timeout_s=timeout,
                    api_headers=headers_map,
                    control_headers=control_map,
                    on_text=on_text,
                    **kw,
                )
            )
            if isinstance(res.get("model"), str) and res["model"]:
                cached_model[0] = str(res["model"])
            return res

        def fetch_ssh_state() -> tuple[str | None, dict[str, Any] | None, str | None]:
            if not token_str:
                return (
                    urls[0] if urls else None,
                    None,
                    "set NARWHAL_ROUTER_TOKEN to read /narwhal/state",
                )
            try:
                resolved, payload = asyncio.run(
                    fleet_explain.fetch_state(
                        urls,
                        token_str,
                        min(timeout, READ_SECONDS),
                        sockets=sockets,
                    )
                )
                return resolved, payload, None
            except (OSError, ValueError, httpx.HTTPError) as exc:
                return urls[0] if urls else None, None, str(exc)

        return run_chat_repl(
            send_turn=send_ssh,
            print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=raw),
            fetch_state=fetch_ssh_state,
            explain_builder=build_exp,
            max_tokens=args.max_tokens,
            raw=raw,
            title="narwhal fleet ask",
        )


def _ask_action(args: argparse.Namespace) -> int:
    """Run `narwhal fleet ask` and return its exit code."""
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..deployment.spec import fleet_spec
    from ..dev import ask as dev_ask
    from ..dev import cli as dev_cli
    from ..terminal.ask_stream import TurnStreamRenderer, repl_available
    from . import ask as fleet_ask

    context = "fleet ask"
    raw = bool(getattr(args, "raw", False))
    streamed = {"wrote": False, "ended_nl": False}

    def emit_piece(piece: str) -> None:
        streamed["wrote"] = True
        streamed["ended_nl"] = piece.endswith("\n")
        sys.stdout.write(piece)
        sys.stdout.flush()

    try:
        if (
            args.prompt is None
            and args.repeat is None
            and not repl_available(json_mode=results.json_mode())
        ):
            raise ValueError("fleet ask takes a prompt, --repeat for the built-in prompts, or both")
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            raise ValueError("--repeat, --concurrency and --max-tokens must be positive")
        _check(args)
        timeout = args.timeout or fleet_ask.DEFAULT_TIMEOUT_S
        if args.prompt is None and args.repeat is None:
            return _run_fleet_ask_repl(args, timeout=timeout, raw=raw)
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
        with renderer_cm as renderer:
            if renderer is not None:
                callback: Any = renderer.on_text
                extra_cb: dict[str, Any] = {"on_reasoning": renderer.on_reasoning}
            else:
                callback = emit_piece if (args.repeat is None and not results.json_mode()) else None
                extra_cb = {}
            if args.target == "local":
                if remote_loc := _remote_local(args.run):
                    with _open_remote_local(*remote_loc) as (remote_run, sock):
                        url = remote_run.address.rstrip("/")
                        template = remote_run.documents.get("template.json") or {}
                        control_map = headers(remote_run.token) if remote_run.token else {}
                        result = asyncio.run(
                            fleet_ask.ask_remote(
                                [url],
                                prompt=args.prompt,
                                repeat=args.repeat,
                                concurrency=args.concurrency,
                                max_tokens=args.max_tokens,
                                model=(template.get("model") or {}).get("served_name"),
                                timeout_s=timeout,
                                api_headers=fleet_ask.api_headers_from(os.environ),
                                control_headers=control_map,
                                sockets={url: sock},
                                on_text=callback,
                                **extra_cb,
                            )
                        )
                else:
                    _local_state(args.run)
                    result = dev_ask.run(
                        args.run.resolve(),
                        prompt=args.prompt,
                        repeat=args.repeat,
                        concurrency=args.concurrency,
                        max_tokens=args.max_tokens,
                        on_text=callback,
                        **extra_cb,
                    )
            elif args.target == "kubernetes":
                namespace = _explain_namespace(args)
                loaded_k8s = _loaded(args)
                merged_k8s = {**os.environ, **loaded_k8s}
                k8s_extra = dict(extra_cb)
                with contextlib.suppress(ValueError):
                    k8s_extra["control_headers"] = headers(_token(args, loaded_k8s))
                result = fleet_ask.ask_kubernetes(
                    namespace,
                    prompt=args.prompt,
                    repeat=args.repeat,
                    concurrency=args.concurrency,
                    max_tokens=args.max_tokens,
                    timeout_s=timeout,
                    api_headers=fleet_ask.api_headers_from(merged_k8s),
                    on_text=callback,
                    **k8s_extra,
                )
            else:
                loaded = _loaded(args)
                merged = {**os.environ, **loaded}
                model = loaded.get("NARWHAL_ENGINE_MODEL_NAME")
                headers_map = fleet_ask.api_headers_from(merged)
                token = ""
                with contextlib.suppress(ValueError):
                    token = _token(args, loaded)
                control_map = headers(token) if token else {}
                urls = _routers(args, loaded, token)
                if args.router:
                    result = asyncio.run(
                        fleet_ask.ask_remote(
                            urls,
                            prompt=args.prompt,
                            repeat=args.repeat,
                            concurrency=args.concurrency,
                            max_tokens=args.max_tokens,
                            model=model,
                            timeout_s=timeout,
                            api_headers=headers_map,
                            control_headers=control_map,
                            on_text=callback,
                            **extra_cb,
                        )
                    )
                else:
                    env = {**fleet_spec.workstation(os.environ), **loaded}
                    directory = None if args.run is None else args.run.resolve()
                    with forwarded(env, _logs(directory)) as reach:
                        result = asyncio.run(
                            fleet_ask.ask_remote(
                                urls,
                                prompt=args.prompt,
                                repeat=args.repeat,
                                concurrency=args.concurrency,
                                max_tokens=args.max_tokens,
                                model=model,
                                timeout_s=timeout,
                                api_headers=headers_map,
                                control_headers=control_map,
                                sockets=reach.sockets,
                                on_text=callback,
                                **extra_cb,
                            )
                        )
            if renderer is not None:
                renderer.finish(result)
                streamed = {"wrote": True, "ended_nl": True}
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except Unreachable as error:
        results.record_error("operation_failed", str(error), stage="ask")
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    results.set_data(result)
    failed = result.get("failed")
    if failed:
        results.set_status("failed_gate")
        results.record_error("gate_failed", f"{failed} of {result['requests']} requests failed")
    else:
        results.set_status("success")
    if not results.json_mode():
        if args.repeat is None:
            dev_cli.print_ask_footer(result, streamed, raw=raw)
        else:
            dev_cli.print_repeat_summary(result)
    return 1 if failed else 0


def _fleet_target_summary(args: argparse.Namespace) -> str:
    """Format a concise target label for blast-radius confirmation prompts."""
    where = (
        str(args.fleet)
        if args.fleet is not None
        else str(args.namespace)
        if getattr(args, "namespace", None)
        else str(args.run)
        if args.run is not None
        else ", ".join(args.router)
        if getattr(args, "router", None)
        else "default"
    )
    return f"{args.target} ({where})"


def _confirm_fleet_action(args: argparse.Namespace) -> bool:
    """Prompt for confirmation on traffic-impacting fleet actions unless `--yes` is set."""
    assume_yes = bool(getattr(args, "yes", False))
    if args.action == "drain" and bool(getattr(args, "wave", False)):
        return confirm_blast_radius(
            command="narwhal fleet",
            action="drain --wave",
            target_summary=_fleet_target_summary(args),
            impact=(
                "Drains every member engine together. The router returns HTTP 503 until every "
                "engine rejoins placement."
            ),
            assume_yes=assume_yes,
        )
    if args.action == "cordon":
        selector = (
            f"--node {args.node}"
            if getattr(args, "node", None)
            else f"--group {args.group}"
            if getattr(args, "group", None)
            else " ".join(getattr(args, "engines", None) or ())
        )
        return confirm_blast_radius(
            command="narwhal fleet",
            action=f"cordon {selector}".strip(),
            target_summary=_fleet_target_summary(args),
            impact=(
                "Drains and stops the selected engines while keeping checkpoints cached in host "
                "RAM."
            ),
            assume_yes=assume_yes,
        )
    if args.action == "remove":
        engine_id = str((getattr(args, "engines", None) or [""])[0])
        return confirm_blast_radius(
            command="narwhal fleet",
            action=f"remove {engine_id}".strip(),
            target_summary=_fleet_target_summary(args),
            impact=f"Drains {engine_id} and removes it from router membership.",
            assume_yes=assume_yes,
        )
    if args.action == "restart" and bool(getattr(args, "allow_outage", False)):
        role_name = str(getattr(args, "role", None) or "router")
        return confirm_blast_radius(
            command="narwhal fleet",
            action=f"restart --role {role_name} --allow-outage",
            target_summary=_fleet_target_summary(args),
            impact=(
                f"Restarts {role_name} without a ready standby router and interrupts serving "
                "traffic."
            ),
            assume_yes=assume_yes,
        )
    return True


def format_autoscale_tick(tick: Mapping[str, Any], *, timestamp: str | None = None) -> str:
    """Format one SSH autoscaling check result as a single-line summary."""
    parts: list[str] = []
    if timestamp:
        parts.append(timestamp)
    if tick.get("mode"):
        parts.append(f"mode={tick['mode']}")
    parts.append(f"action={tick.get('action') or 'hold'}")
    if tick.get("engine"):
        parts.append(f"engine={tick['engine']}")
    if tick.get("active_engines") is not None and tick.get("desired_engines") is not None:
        parts.append(f"active={tick['active_engines']}/{tick['desired_engines']}")
    if tick.get("cordoned_engines") is not None:
        parts.append(f"cordoned={tick['cordoned_engines']}")
    stab = tick.get("stabilization_remaining_s")
    if isinstance(stab, int | float) and not isinstance(stab, bool) and stab > 0:
        parts.append(f"stabilizing={stab:.0f}s")
    if tick.get("lease_holder"):
        parts.append(f"lease={tick['lease_holder']}")
    if tick.get("reason"):
        parts.append(f"reason={tick['reason']}")
    parts.append(f"outcome={tick.get('outcome') or actions.OK}")
    if tick.get("error"):
        parts.append(f"error={tick['error']}")
    return "  ".join(parts)


AUTOSCALE_RECENT_TICKS = 20


async def _run_autoscale_loop(
    autoscaler: Any,
    *,
    on_tick: Any,
) -> list[dict[str, Any]]:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[tuple[signal.Signals, Any]] = []
    used_loop_signals: list[signal.Signals] = []

    def request_stop(*_args: Any) -> None:
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            used_loop_signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            with contextlib.suppress(ValueError):
                previous = signal.getsignal(sig)
                signal.signal(sig, request_stop)
                installed.append((sig, previous))
    try:
        return list(await autoscaler.run(stop=stop, on_tick=on_tick, collect=False))
    finally:
        for sig in used_loop_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
        for sig, previous in installed:
            with contextlib.suppress(ValueError):
                signal.signal(sig, previous)


def _autoscale(args: argparse.Namespace) -> int:
    from ..deployment.spec import autoscaling as spec_autoscaling
    from ..deployment.spec import fleet_spec
    from ..deployment.spec import warm_standby as spec_warm_standby
    from ..deployment.spec.inputs import InputError
    from ..deployment.ssh.autoscaling import SshAutoscaler

    context = "fleet autoscale"
    timeout = args.timeout or TIMEOUT_SECONDS
    try:
        _check(args)
        release_file = getattr(args, "release_manifest", None)
        skip_sig = bool(getattr(args, "skip_signature_check", False))
        if skip_sig:
            print(
                f"narwhal: {context}: warning: skipping cosign signature check on {release_file}",
                file=sys.stderr,
            )
        try:
            loaded_spec = fleet_spec.load(
                args.fleet,
                target="ssh",
                environ=os.environ,
                manifest=release_file is not None,
                release_file=release_file,
                signed=not skip_sig,
            )
        except InputError as error:
            problems = [fleet_spec.terms(problem) for problem in error.problems]
            raise ValueError(f"{args.fleet}: " + "; ".join(problems)) from None
        loaded = loaded_spec.env
        directory = args.run.resolve()
        fleet_doc = warm_standby._run_fleet_doc(directory)
        merged_env = {**os.environ, **loaded, **run_variables(directory)}
        settings = spec_autoscaling.from_env(merged_env)
        if settings is None:
            raise ValueError(
                f"{args.fleet}: set spec.autoscaling.enabled to true before running "
                "narwhal fleet autoscale"
            )
        if args.poll_interval is not None:
            settings = dataclasses.replace(settings, poll_interval_s=float(args.poll_interval))
        ws_settings = spec_warm_standby.from_env(merged_env)
        tree_sha = merged_env.get("NARWHAL_MODEL_TREE_SHA256") or (
            warm_standby._recorded_discovery_tree(directory)
        )
        token = _token(args, loaded)
        urls = _routers(args, loaded, token)
        once = bool(getattr(args, "once", False))

        with contextlib.ExitStack() as stack:
            reach: Any = None
            sockets: Mapping[str, Path] | None = None
            if not args.router:
                forward_env = {**fleet_spec.workstation(os.environ), **loaded}
                reach = stack.enter_context(forwarded(forward_env, _logs(directory)))
                sockets = reach.sockets

            def open_client() -> RouterClient:
                return RouterClient(
                    urls,
                    timeout_s=timeout,
                    headers=headers(token),
                    sockets=sockets,
                )

            autoscaler = SshAutoscaler(
                run_directory=directory,
                fleet_doc=fleet_doc,
                settings=settings,
                open_client=open_client,
                warm_standby_settings=ws_settings,
                fleet_file=Path(args.fleet),
                release_file=release_file,
                signed=not skip_sig,
                tree_sha256=tree_sha,
                env=merged_env,
                scale_timeout_s=timeout,
            )

            def _check_tunnel(tick: Mapping[str, Any]) -> None:
                if reach is not None and (
                    tick.get("outcome") == actions.FAILED or tick.get("action") == "no_lease_holder"
                ):
                    reach.check()

            if once:
                tick = asyncio.run(autoscaler.reconcile_once())
                _check_tunnel(tick)
                payload = {
                    "target": "ssh",
                    "fleet": str(args.fleet),
                    "run": str(directory),
                    "once": True,
                    **tick,
                }
                results.set_data(payload)
                outcome = str(tick.get("outcome") or actions.OK)
                status, code, error_code = OUTCOMES.get(outcome, ("error", 4, "operation_failed"))
                if error_code is not None:
                    results.record_error(
                        error_code, str(tick.get("error") or outcome), stage="autoscale"
                    )
                results.set_status(status)
                if not results.json_mode():
                    print(format_autoscale_tick(tick, timestamp=fleet_autoscaling.utc_now()))
                return code

            recent_ticks: deque[dict[str, Any]] = deque(maxlen=AUTOSCALE_RECENT_TICKS)
            iterations = 0
            last_tick: dict[str, Any] | None = None

            def emit_tick(tick: dict[str, Any]) -> None:
                nonlocal iterations, last_tick
                stamp = fleet_autoscaling.utc_now()
                stamped = {"timestamp": stamp, **tick}
                iterations += 1
                last_tick = stamped
                recent_ticks.append(stamped)
                if results.json_mode():
                    print(json.dumps(stamped, sort_keys=True), flush=True)
                else:
                    print(format_autoscale_tick(tick, timestamp=stamp), flush=True)
                _check_tunnel(tick)

            asyncio.run(_run_autoscale_loop(autoscaler, on_tick=emit_tick))
            results.set_data(
                {
                    "target": "ssh",
                    "fleet": str(args.fleet),
                    "run": str(directory),
                    "once": False,
                    "iterations": iterations,
                    "last": last_tick,
                    "recent_ticks": list(recent_ticks),
                }
            )
            results.set_status("success")
            return 0
    except KeyboardInterrupt:
        results.set_status("interrupted")
        return 130
    except Unreachable as error:
        results.record_error("operation_failed", str(error), stage="autoscale")
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)


def run(args: argparse.Namespace) -> int:
    """Dispatch the selected `narwhal fleet` subcommand, log it, and return its exit code."""
    results.set_operation("fleet " + args.action)
    if args.action == "watch":
        return _watch(args)
    if args.action == "autoscale":
        return _autoscale(args)
    if args.action == "explain":
        return _explain(args)
    if args.action == "logs":
        return _logs_action(args)
    if args.action == "ask":
        return _ask_action(args)
    if args.action == "console":
        from . import console as fleet_console

        return fleet_console.run_console(args)
    context = f"fleet {args.action}"
    default_timeout = (
        max(TIMEOUT_SECONDS, float(args.deadline) + 120.0)
        if getattr(args, "wait", False) and getattr(args, "deadline", None) is not None
        else TIMEOUT_SECONDS
    )
    timeout = args.timeout or default_timeout
    started = datetime.now(UTC).isoformat()
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..deployment.pipeline.run_record import RunLocked

    tty_console = None if args.action == "status" else interactive_console(json=results.json_mode())
    try:
        _check(args)
        if not _confirm_fleet_action(args):
            results.set_status("interrupted")
            return 130
        if args.run is not None and args.action != "status":
            results.add_artifact("action_log", record.path(args.run.resolve()))
        if args.target == "kubernetes":
            document = _kubernetes(args, timeout, console=tty_console)
        elif args.target == "local":
            document = _local(args, timeout, console=tty_console)
        else:
            document = _ssh(args, timeout, console=tty_console)
    except (RunLocked, Unreachable) as error:
        results.record_error("operation_failed", str(error), stage=args.action)
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_cli.FleetRequestError as error:
        kind = "follow_timeout" if error.timeout else "operation_failed"
        results.record_error(kind, str(error), stage=args.action)
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    document = {
        "target": args.target,
        **({"fleet": str(args.fleet)} if args.fleet is not None else {}),
        "run": _run_label(args.run),
        "at": started,
        **document,
        "finished_at": datetime.now(UTC).isoformat(),
    }
    _annotate_remove(
        document,
        None if args.run is None or _remote_local(args.run) is not None else args.run.resolve(),
    )
    _print(document, console=tty_console)
    if tty_console is not None and (
        args.action in ("restart", "cordon", "restore")
        or (args.action in ("drain", "remove") and bool(getattr(args, "wait", False)))
    ):
        notify_completion(
            tty_console.file,
            title=f"narwhal fleet {args.action}",
            status=str(document.get("outcome") or "done"),
        )
    if args.action in ("restart", "cordon", "restore") and isinstance(document.get("steps"), list):
        document["steps"] = [
            {k: v for k, v in step.items() if k != "printed"} for step in document["steps"]
        ]
    if args.run is not None and args.action != "status":
        record.append(args.run.resolve(), document)
    results.set_data(document)
    status, code, error_code = OUTCOMES[str(document.get("outcome"))]
    if error_code is not None:
        if status == "error" and document.get("router") is None:
            error_code = "no_controller"
        message = document.get("error") or "the fleet differs from its fleet file"
        results.record_error(error_code, str(message), stage=args.action)
        print(f"narwhal: {context}: {message}", file=sys.stderr)
    results.set_status(status)
    return code
