"""Preflight environment and manifest checks for `narwhal doctor`."""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import platform
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO

from rich import box
from rich.table import Table
from rich.text import Text

import narwhal

from .. import command_results as results
from ..cli_support import documentation, failure
from ..config import manifest as fleet_manifest
from ..deployment import target_infer
from ..redaction import Redactor
from ..terminal.console import chip, render_console

MIN_PYTHON = (3, 11, 4)
ROUTER_TOKEN_ENV = "NARWHAL_ROUTER_TOKEN"  # noqa: S105
HF_TOKEN_ENV = "HF_TOKEN"  # noqa: S105
CRD_NAME = "narwhalfleets.narwhal-inference.com"
DEFAULT_LOCAL_PORT = 18000
PASS_DISK_BYTES = 10 * 1024**3
WARN_DISK_BYTES = 2 * 1024**3
DESCRIPTION = "Check workstation prerequisites, manifests, permissions, and cluster readiness."

Status = Literal["pass", "warn", "fail"]


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one diagnostic check in `narwhal doctor`."""

    name: str
    status: Status
    detail: str
    fix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable dictionary for this check result."""
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "fix": self.fix,
        }


def add_commands(commands: Any) -> None:
    """Register `narwhal doctor` on the root parser."""
    doctor = commands.add_parser(
        "doctor",
        help="Check workstation prerequisites, manifests, permissions, and cluster readiness",
        description=DESCRIPTION,
        epilog=documentation("reference/cli/narwhal.md"),
    )
    results.add_format(doctor)
    doctor.add_argument(
        "--target",
        choices=("ssh", "kubernetes", "local"),
        default=None,
        help="deployment target to check: ssh, kubernetes, or local (default: inferred)",
    )
    doctor.add_argument(
        "--fleet",
        type=Path,
        metavar="FILE",
        help="NarwhalFleet YAML manifest to check offline",
    )
    doctor.add_argument(
        "--run",
        type=Path,
        metavar="DIR",
        help="run directory for local or deployment checks",
    )
    doctor.add_argument(
        "--namespace",
        metavar="NAME",
        help="Kubernetes namespace to check with --target kubernetes",
    )


def _default_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _default_run_cmd(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        list(argv),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def _find_manifest(target: str, fleet: Path | None, run_dir: Path | None, cwd: Path) -> Path | None:
    if fleet is not None:
        return fleet
    if target == "local":
        base = run_dir or (cwd / target_infer.LOCAL_RUN_DIR)
        candidate = base / target_infer.LOCAL_FLEET_FILE
        return candidate if candidate.exists() else None
    candidate = cwd / "narwhal-fleet.yaml"
    return candidate if candidate.exists() else None


def _check_python() -> CheckResult:
    ver = sys.version_info[:3]
    text = f"Python {ver[0]}.{ver[1]}.{ver[2]}, narwhal-inference {narwhal.__version__}"
    if ver >= MIN_PYTHON:
        return CheckResult("python", "pass", text)
    wanted = ".".join(str(part) for part in MIN_PYTHON)
    return CheckResult(
        "python",
        "fail",
        f"{text} (requires >= {wanted})",
        fix=f"Install Python {wanted} or newer and recreate the virtual environment.",
    )


def _check_disk(path: Path, disk_usage: Callable[[Path], tuple[int, int, int]]) -> CheckResult:
    probe = path if path.exists() else path.parent
    if not probe.exists():
        probe = Path.cwd()
    try:
        _, _, free = disk_usage(probe)
    except OSError as exc:
        return CheckResult("disk_space", "warn", f"unable to inspect disk space: {exc}")
    gib = free / (1024**3)
    if free >= PASS_DISK_BYTES:
        return CheckResult("disk_space", "pass", f"{gib:.1f} GiB free at {probe}")
    if free >= WARN_DISK_BYTES:
        return CheckResult(
            "disk_space",
            "warn",
            f"{gib:.1f} GiB free at {probe} (recommend >= 10 GiB)",
            fix=f"Free disk space under {probe} before downloading models or images.",
        )
    return CheckResult(
        "disk_space",
        "fail",
        f"{gib:.1f} GiB free at {probe} (below 2 GiB minimum)",
        fix=f"Free at least 2 GiB under {probe} before continuing.",
    )


def _check_credentials(environ: Mapping[str, str]) -> CheckResult:
    # Report variable presence only, and never inspect or log credential values.
    hf_state = "set" if bool(environ.get(HF_TOKEN_ENV)) else "unset"
    rt_state = "set" if bool(environ.get(ROUTER_TOKEN_ENV)) else "unset"
    return CheckResult(
        "credentials_env",
        "pass",
        f"{HF_TOKEN_ENV}={hf_state}\n{ROUTER_TOKEN_ENV}={rt_state}",
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _check_manifest(manifest_path: Path | None, target: str) -> tuple[CheckResult, dict[str, Any]]:
    if manifest_path is None:
        return (
            CheckResult(
                "manifest",
                "warn",
                "no fleet manifest found in workspace",
                fix="narwhal deploy init",
            ),
            {},
        )
    if not manifest_path.is_file():
        return (
            CheckResult(
                "manifest",
                "fail",
                f"manifest file not found: {manifest_path}",
                fix="narwhal deploy init",
            ),
            {},
        )
    try:
        report = fleet_manifest.inspect_manifest(manifest_path)
    except Exception as exc:
        return (
            CheckResult(
                "manifest",
                "fail",
                Redactor().text(f"{manifest_path}: {exc}"),
                fix=f"narwhal config validate --fleet {manifest_path}",
            ),
            {},
        )
    spec = _read_manifest_spec(manifest_path)
    local_spec = _mapping(spec.get("local"))
    metadata = _mapping(_mapping(report.get("settings")).get("metadata"))
    enriched = dict(report)
    if isinstance(local_spec.get("portBase"), int):
        enriched["port_base"] = local_spec["portBase"]
    if isinstance(local_spec.get("template"), str):
        enriched["local_template"] = local_spec["template"]
    ns_value = metadata.get("namespace")
    if isinstance(ns_value, str) and ns_value.strip():
        enriched["namespace"] = ns_value.strip()
    return (
        CheckResult("manifest", "pass", f"valid {report.get('target', target)} manifest"),
        enriched,
    )


def _check_local(
    run_dir: Path | None,
    manifest_report: Mapping[str, Any],
    *,
    which: Callable[[str], str | None],
    run_cmd: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    port_free: Callable[[int], bool],
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    port_base = int(manifest_report.get("port_base") or DEFAULT_LOCAL_PORT)
    running = run_dir is not None and (run_dir / "lifecycle.json").is_file()
    if port_free(port_base) or running:
        checks.append(
            CheckResult(
                "loopback_ports",
                "pass",
                f"127.0.0.1:{port_base} ready" + (" (active run)" if running else " (free)"),
            )
        )
    else:
        checks.append(
            CheckResult(
                "loopback_ports",
                "warn",
                f"127.0.0.1:{port_base} is already in use",
                fix=f"narwhal deploy init --target local --port-base {port_base + 1000}",
            )
        )
    if which("nvidia-smi"):
        proc = run_cmd(["nvidia-smi", "-L"])
        if proc.returncode == 0 and proc.stdout.strip():
            count = len([line for line in proc.stdout.splitlines() if line.strip()])
            checks.append(CheckResult("accelerator", "pass", f"{count} GPU device(s) visible"))
        else:
            checks.append(
                CheckResult(
                    "accelerator",
                    "warn",
                    "nvidia-smi found but no GPU responded",
                    fix="Verify GPU drivers or run with --accelerator none for CPU.",
                )
            )
    elif platform.system() == "Darwin" and platform.machine() == "arm64":
        checks.append(CheckResult("accelerator", "pass", "Apple Silicon workstation detected"))
    else:
        checks.append(
            CheckResult(
                "accelerator",
                "warn",
                "CPU-only workstation detected",
                fix="Use --accelerator none for local CPU runs.",
            )
        )
    from ..dev import target as local_target

    installed = local_target.installed()
    selected_name = local_target.default_template()
    local_spec = manifest_report.get("local_template")
    if isinstance(local_spec, str) and local_spec in installed:
        selected_name = local_spec
    runtime = installed.get(selected_name, {}).get("runtime") or {}
    packages = runtime.get("expected_packages") or {}
    missing: list[str] = []
    for pkg in packages:
        try:
            importlib.metadata.version(str(pkg))
        except importlib.metadata.PackageNotFoundError:
            missing.append(str(pkg))
    if missing:
        unique = ", ".join(sorted(set(missing)))
        checks.append(
            CheckResult(
                "local_packages",
                "warn",
                f"optional template packages missing: {unique}",
                fix="Direct binary templates run without these packages.",
            )
        )
    else:
        checks.append(CheckResult("local_packages", "pass", "template runtime packages present"))
    return checks


def _check_ssh(
    manifest_path: Path | None,
    manifest_report: Mapping[str, Any],
    *,
    which: Callable[[str], str | None],
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if which("ssh"):
        checks.append(CheckResult("ssh_client", "pass", "ssh client available"))
    else:
        checks.append(
            CheckResult(
                "ssh_client",
                "fail",
                "ssh client not found on PATH",
                fix="Install OpenSSH client before deploying to SSH hosts.",
            )
        )
    if which("cosign"):
        checks.append(CheckResult("cosign", "pass", "cosign available"))
    else:
        checks.append(
            CheckResult(
                "cosign",
                "warn",
                "cosign not found on PATH",
                fix="Install cosign to verify signed release manifests.",
            )
        )
    raw_spec = _read_manifest_spec(manifest_path) if manifest_path else {}
    ssh_spec = _mapping(raw_spec.get("ssh"))
    known_hosts = ssh_spec.get("knownHosts")
    if isinstance(known_hosts, str) and known_hosts:
        kh_path = Path(known_hosts)
        if not kh_path.is_absolute() and manifest_path is not None:
            kh_path = manifest_path.parent / kh_path
        if kh_path.is_file() and kh_path.stat().st_size > 0:
            checks.append(CheckResult("known_hosts", "pass", f"found {kh_path}"))
        else:
            checks.append(
                CheckResult(
                    "known_hosts",
                    "fail",
                    f"known_hosts file missing or empty: {kh_path}",
                    fix=f"ssh-keyscan -H <host> >> {kh_path}",
                )
            )
    secrets_ref = ssh_spec.get("secretsFile") or manifest_report.get("secrets_file")
    if isinstance(secrets_ref, str) and secrets_ref and secrets_ref != "[REDACTED]":
        sec_path = Path(secrets_ref)
        if not sec_path.is_absolute() and manifest_path is not None:
            sec_path = manifest_path.parent / sec_path
        if not sec_path.exists():
            checks.append(
                CheckResult(
                    "secrets_permissions",
                    "warn",
                    f"secrets file not yet present: {sec_path}",
                    fix="Run narwhal deploy init to generate the secrets file.",
                )
            )
        else:
            mode = sec_path.stat().st_mode & 0o777
            if mode & 0o077 == 0:
                checks.append(
                    CheckResult(
                        "secrets_permissions",
                        "pass",
                        f"{sec_path} mode {oct(mode)}",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        "secrets_permissions",
                        "fail",
                        f"{sec_path} mode {oct(mode)} allows group or world access",
                        fix=f"chmod 600 {sec_path}",
                    )
                )
    return checks


def _read_manifest_spec(path: Path) -> Mapping[str, Any]:
    import yaml

    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    if isinstance(loaded, Mapping) and isinstance(loaded.get("spec"), Mapping):
        return loaded["spec"]
    return {}


def _check_kubernetes(
    *,
    namespace: str | None = None,
    which: Callable[[str], str | None],
    run_cmd: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    kubectl = which("kubectl")
    if not kubectl:
        checks.append(
            CheckResult(
                "kubectl",
                "fail",
                "kubectl not found on PATH",
                fix="Install kubectl and configure a cluster context.",
            )
        )
        return checks
    checks.append(CheckResult("kubectl", "pass", "kubectl available"))
    proc = run_cmd([kubectl, "get", "crd", CRD_NAME])
    if proc.returncode == 0:
        checks.append(CheckResult("cluster_crd", "pass", f"CRD {CRD_NAME} installed"))
    else:
        detail = Redactor().text(
            (proc.stderr or proc.stdout or "cluster unavailable").strip().splitlines()[0]
        )
        checks.append(
            CheckResult(
                "cluster_crd",
                "warn",
                f"CRD {CRD_NAME} not confirmed: {detail}",
                fix="Install the Narwhal Helm chart or check your kubeconfig context.",
            )
        )
    if namespace:
        ns_proc = run_cmd([kubectl, "-n", namespace, "get", "narwhalfleets"])
        if ns_proc.returncode == 0:
            checks.append(
                CheckResult(
                    "cluster_namespace",
                    "pass",
                    f"readable narwhalfleets in namespace {namespace}",
                )
            )
        else:
            detail = Redactor().text(
                (ns_proc.stderr or ns_proc.stdout or "namespace check failed")
                .strip()
                .splitlines()[0]
            )
            checks.append(
                CheckResult(
                    "cluster_namespace",
                    "warn",
                    f"namespace {namespace} not confirmed: {detail}",
                    fix=f"Verify namespace {namespace} exists and RBAC allows get narwhalfleets.",
                )
            )
    return checks


def run_checks(
    *,
    target: str,
    fleet: Path | None = None,
    run_dir: Path | None = None,
    namespace: str | None = None,
    cwd: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run_cmd: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _default_run_cmd,
    environ: Mapping[str, str] = os.environ,
    disk_usage: Callable[[Path], tuple[int, int, int]] = shutil.disk_usage,
    port_free: Callable[[int], bool] = _default_port_free,
) -> list[CheckResult]:
    """Run diagnostic checks for `target` and return ordered `CheckResult` items."""
    base = Path.cwd() if cwd is None else cwd
    manifest_path = _find_manifest(target, fleet, run_dir, base)
    manifest_check, report = _check_manifest(manifest_path, target)
    checks = [
        _check_python(),
        _check_disk(run_dir or base, disk_usage),
        manifest_check,
        _check_credentials(environ),
    ]
    if target == "local":
        checks.extend(
            _check_local(run_dir, report, which=which, run_cmd=run_cmd, port_free=port_free)
        )
    elif target == "ssh":
        checks.extend(_check_ssh(manifest_path, report, which=which))
    else:
        effective_ns = namespace or (str(report["namespace"]) if report.get("namespace") else None)
        checks.extend(_check_kubernetes(namespace=effective_ns, which=which, run_cmd=run_cmd))
    return checks


def render_report(
    target: str, checks: Sequence[CheckResult], *, file: TextIO | None = None
) -> None:
    """Print diagnostic check results and fix commands as a Rich table."""
    console = render_console(file=file)
    muted = bool(console.no_color)
    table = Table(
        title=f"narwhal doctor ({target})",
        title_justify="left",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        padding=(0, 1, 0, 0),
        expand=True,
    )
    table.add_column("Check", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail", overflow="fold")
    colors = {"pass": "green", "warn": "yellow", "fail": "red"}
    redactor = Redactor()
    for item in checks:
        detail_text = item.detail if item.name == "credentials_env" else redactor.text(item.detail)
        detail = Text(detail_text)
        if item.fix:
            detail.append("\nFix: ", style="" if muted else "bold yellow")
            detail.append(redactor.text(item.fix), style="" if muted else "bright_cyan")
        table.add_row(
            item.name,
            Text(*chip(item.status.upper(), colors[item.status], no_color=muted)),
            detail,
        )
    console.print(table)


def run(args: argparse.Namespace) -> int:
    """Run `narwhal doctor` and return 0 (pass), 3 (warn), or 1 (fail)."""
    results.set_operation("doctor")
    try:
        target = args.target or target_infer.resolve_target(None, fleet=args.fleet, run=args.run)
        checks = run_checks(
            target=target,
            fleet=args.fleet,
            run_dir=args.run,
            namespace=args.namespace,
        )
    except ValueError as error:
        if results.json_mode():
            raise
        return failure("narwhal", "doctor", error, 2)
    counts = {
        "pass": sum(item.status == "pass" for item in checks),
        "warn": sum(item.status == "warn" for item in checks),
        "fail": sum(item.status == "fail" for item in checks),
    }
    results.set_data(
        {
            "target": target,
            "counts": counts,
            "checks": [item.as_dict() for item in checks],
        }
    )
    if not results.json_mode():
        render_report(target, checks)
    if counts["fail"] > 0:
        results.set_status("failed_gate")
        results.record_error("doctor_failed", f"{counts['fail']} preflight check(s) failed")
        return 1
    if counts["warn"] > 0:
        results.set_status("degraded")
        return 3
    results.set_status("success")
    return 0
