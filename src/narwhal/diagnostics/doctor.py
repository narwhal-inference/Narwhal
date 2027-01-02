"""Preflight environment and manifest checks for `narwhal doctor`."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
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
        """Convert the check result to a JSON-serializable dictionary."""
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
    doctor.add_argument(
        "--fix",
        action="store_true",
        help="apply safe local file-permission and manifest remediations",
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


def _local_run_directory(run_dir: Path | None, cwd: Path) -> Path:
    """Resolve the effective local run directory relative to `cwd`."""
    if run_dir is None:
        return cwd / target_infer.LOCAL_RUN_DIR
    return run_dir if run_dir.is_absolute() else (cwd / run_dir)


def _find_manifest(target: str, fleet: Path | None, run_dir: Path | None, cwd: Path) -> Path | None:
    """Locate the active `NarwhalFleet` manifest for `target`, or return None."""
    if fleet is not None:
        return fleet
    if target == "local":
        base = _local_run_directory(run_dir, cwd)
        candidate = base / target_infer.LOCAL_FLEET_FILE
        return candidate if candidate.exists() else None
    candidate = cwd / "narwhal-fleet.yaml"
    return candidate if candidate.exists() else None


def _has_symlink_ancestor(path: Path, stop: Path) -> bool:
    """Return True when `path` or any ancestor below `stop` is a symbolic link."""
    stop_abs = Path(os.path.abspath(os.fspath(stop)))
    current = Path(os.path.abspath(os.fspath(path)))
    while True:
        if os.path.lexists(current) and current.is_symlink():
            return True
        if current == stop_abs or current.parent == current:
            return False
        current = current.parent


def _remediate_local_manifest(
    target: str,
    fleet: Path | None,
    run_dir: Path | None,
    cwd: Path,
) -> tuple[Path | None, CheckResult | None]:
    """Initialize the default local `fleet.yaml` manifest when missing under `--fix`."""
    if target != "local" or fleet is not None:
        return None, None
    local_base = _local_run_directory(run_dir, cwd)
    candidate = local_base / target_infer.LOCAL_FLEET_FILE
    if os.path.lexists(candidate):
        return None, None
    if _has_symlink_ancestor(local_base, cwd):
        return (
            None,
            CheckResult(
                "manifest",
                "fail",
                f"refusing to initialize manifest through symlinked directory: {local_base}",
                fix="Replace symlinked run directory with a regular directory.",
            ),
        )
    from ..dev import target as local_target
    from ..files import write_private

    template_name = local_target.default_template()
    template_bytes = resources.files("narwhal.dev").joinpath(template_name).read_bytes()
    sha256 = hashlib.sha256(template_bytes).hexdigest()
    wanted = {"template": template_name, "templateSha256": sha256}
    local_base.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(candidate, local_target.fleet_text(wanted))
    return candidate, None


def _discover_workspace_secret_files(
    target: str,
    run_dir: Path | None,
    cwd: Path,
) -> list[Path]:
    """List existing workspace and run-directory secrets files without following symlinks."""
    candidates: list[Path] = [
        cwd / "narwhal-fleet-secrets.yaml",
        cwd / "router-token",
    ]
    if run_dir is not None or target == "local":
        candidates.append(_local_run_directory(run_dir, cwd) / "router-token")
    if os.path.lexists(cwd) and not cwd.is_symlink() and cwd.is_dir():
        candidates.extend(
            path for path in sorted(cwd.glob("*-secrets.*")) if ".example." not in path.name
        )
    config_dir = cwd / "config"
    if os.path.lexists(config_dir) and not config_dir.is_symlink() and config_dir.is_dir():
        candidates.extend(
            path for path in sorted(config_dir.glob("*-secrets.*")) if ".example." not in path.name
        )
    unique: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        key = os.path.abspath(os.fspath(item))
        if key in seen or not os.path.lexists(item):
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _within_allowed_roots_without_symlinks(path: Path, allowed_roots: Sequence[Path]) -> bool:
    """Return True when `path` sits inside an allowed root with zero symlinked ancestors."""
    target_abs = os.path.abspath(os.fspath(path))
    parent_abs = Path(os.path.dirname(target_abs))
    for root in allowed_roots:
        root_str = os.path.abspath(os.fspath(root))
        try:
            common = os.path.commonpath([root_str, target_abs])
        except ValueError:
            continue
        if common == root_str and not _has_symlink_ancestor(parent_abs, Path(root_str)):
            return True
    return False


def _check_one_secret_file(
    sec_path: Path,
    *,
    fix: bool,
    allowed_roots: Sequence[Path] = (),
) -> CheckResult:
    """Inspect permissions on `sec_path` and apply `0600` remediation when `fix` is True."""
    try:
        st = os.lstat(sec_path)
    except OSError as exc:
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"unable to stat {sec_path}: {exc}",
            fix=f"chmod 600 {sec_path}",
        )
    if stat.S_ISLNK(st.st_mode):
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"{sec_path} is a symlink (secrets files must be regular files)",
            fix=f"Replace {sec_path} with a regular file with mode 0600.",
        )
    if not stat.S_ISREG(st.st_mode):
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"{sec_path} is not a regular file",
            fix=f"Replace {sec_path} with a regular file with mode 0600.",
        )
    mode = st.st_mode & 0o777
    if mode & 0o077 == 0:
        return CheckResult(
            "secrets_permissions",
            "pass",
            f"{sec_path} mode {oct(mode)}",
        )
    if not fix:
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"{sec_path} mode {oct(mode)} allows group or world access",
            fix=f"chmod 600 {sec_path}",
        )
    if allowed_roots and not _within_allowed_roots_without_symlinks(sec_path, allowed_roots):
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"refused to repair {sec_path} outside workspace or through symlinked directory",
            fix=f"chmod 600 {sec_path}",
        )
    expected_uid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
    if st.st_uid != expected_uid:
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"{sec_path} mode {oct(mode)} is not owned by the current user",
            fix=f"chmod 600 {sec_path}",
        )
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(sec_path, open_flags)
    except OSError as exc:
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"refused to open {sec_path} for permission repair: {exc}",
            fix=f"chmod 600 {sec_path}",
        )
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_uid != expected_uid
            or (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino)
        ):
            return CheckResult(
                "secrets_permissions",
                "fail",
                f"{sec_path} failed regular-file identity or ownership verification",
                fix=f"chmod 600 {sec_path}",
            )
        os.fchmod(fd, 0o600)
    except OSError as exc:
        return CheckResult(
            "secrets_permissions",
            "fail",
            f"unable to chmod 0600 {sec_path}: {exc}",
            fix=f"chmod 600 {sec_path}",
        )
    finally:
        os.close(fd)
    return CheckResult(
        "secrets_permissions",
        "pass",
        f"fixed {sec_path} permissions from {oct(mode)} to 0600",
    )


def _merge_secret_checks(items: Sequence[CheckResult]) -> CheckResult:
    """Combine per-file `secrets_permissions` results into one aggregate `CheckResult`."""
    if len(items) == 1:
        return items[0]
    if any(item.status == "fail" for item in items):
        overall: Status = "fail"
    elif any(item.status == "warn" for item in items):
        overall = "warn"
    else:
        overall = "pass"
    detail = "\n".join(item.detail for item in items)
    fixes = [item.fix for item in items if item.fix]
    return CheckResult(
        "secrets_permissions",
        overall,
        detail,
        fix="; ".join(fixes) if fixes else None,
    )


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
    # Report variable presence only. Never inspect or log credential values.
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
    extra_secrets: Sequence[Path] = (),
    fix: bool = False,
    allowed_roots: Sequence[Path] = (),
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
    secret_results: list[CheckResult] = []
    seen_secrets: set[str] = set()
    secrets_ref = ssh_spec.get("secretsFile") or manifest_report.get("secrets_file")
    if isinstance(secrets_ref, str) and secrets_ref and secrets_ref != "[REDACTED]":
        sec_path = Path(secrets_ref)
        if not sec_path.is_absolute() and manifest_path is not None:
            sec_path = manifest_path.parent / sec_path
        seen_secrets.add(os.path.abspath(os.fspath(sec_path)))
        if not os.path.lexists(sec_path):
            secret_results.append(
                CheckResult(
                    "secrets_permissions",
                    "warn",
                    f"secrets file not yet present: {sec_path}",
                    fix="Run narwhal deploy init to generate the secrets file.",
                )
            )
        else:
            secret_results.append(
                _check_one_secret_file(sec_path, fix=fix, allowed_roots=allowed_roots)
            )
    for candidate in extra_secrets:
        key = os.path.abspath(os.fspath(candidate))
        if key not in seen_secrets:
            seen_secrets.add(key)
            secret_results.append(
                _check_one_secret_file(candidate, fix=fix, allowed_roots=allowed_roots)
            )
    if secret_results:
        checks.append(_merge_secret_checks(secret_results))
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
    fix: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    run_cmd: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _default_run_cmd,
    environ: Mapping[str, str] = os.environ,
    disk_usage: Callable[[Path], tuple[int, int, int]] = shutil.disk_usage,
    port_free: Callable[[int], bool] = _default_port_free,
) -> list[CheckResult]:
    """Run diagnostic checks for `target` and return the results in order."""
    base = Path.cwd() if cwd is None else cwd
    remediated_manifest: Path | None = None
    remediation_failure: CheckResult | None = None
    if fix:
        remediated_manifest, remediation_failure = _remediate_local_manifest(
            target, fleet, run_dir, base
        )
    manifest_path = _find_manifest(target, fleet, run_dir, base)
    report: dict[str, Any]
    if remediation_failure is not None:
        manifest_check, report = remediation_failure, {}
    else:
        manifest_check, report = _check_manifest(manifest_path, target)
        if remediated_manifest is not None and manifest_check.status == "pass":
            manifest_check = CheckResult(
                "manifest",
                "pass",
                f"initialized valid local manifest at {remediated_manifest}",
            )
    checks = [
        _check_python(),
        _check_disk(_local_run_directory(run_dir, base) if run_dir else base, disk_usage),
        manifest_check,
        _check_credentials(environ),
    ]
    allowed_roots: list[Path] = [base]
    if run_dir is not None and not _has_symlink_ancestor(_local_run_directory(run_dir, base), base):
        allowed_roots.append(_local_run_directory(run_dir, base))
    if (
        manifest_path is not None
        and not manifest_path.parent.is_symlink()
        and not _has_symlink_ancestor(manifest_path.parent, base)
    ):
        allowed_roots.append(manifest_path.parent)
    workspace_secrets = _discover_workspace_secret_files(target, run_dir, base)
    if target == "local":
        effective_local_run = _local_run_directory(run_dir, base) if run_dir else None
        checks.extend(
            _check_local(
                effective_local_run, report, which=which, run_cmd=run_cmd, port_free=port_free
            )
        )
        if workspace_secrets:
            checks.append(
                _merge_secret_checks(
                    [
                        _check_one_secret_file(path, fix=fix, allowed_roots=allowed_roots)
                        for path in workspace_secrets
                    ]
                )
            )
    elif target == "ssh":
        checks.extend(
            _check_ssh(
                manifest_path,
                report,
                which=which,
                extra_secrets=workspace_secrets,
                fix=fix,
                allowed_roots=allowed_roots,
            )
        )
    else:
        effective_ns = namespace or (str(report["namespace"]) if report.get("namespace") else None)
        checks.extend(_check_kubernetes(namespace=effective_ns, which=which, run_cmd=run_cmd))
        if workspace_secrets:
            checks.append(
                _merge_secret_checks(
                    [
                        _check_one_secret_file(path, fix=fix, allowed_roots=allowed_roots)
                        for path in workspace_secrets
                    ]
                )
            )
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


def _coerce_status(raw: Any) -> Status:
    """Normalize `raw` into a valid `doctor` check status literal."""
    if raw == "pass":
        return "pass"
    if raw == "warn":
        return "warn"
    return "fail"


def run(args: argparse.Namespace) -> int:
    """Run `narwhal doctor` and return 0 (pass), 3 (warn), or 1 (fail)."""
    from ..fleet import remote

    results.set_operation("doctor")
    if remote_loc := remote.parse_remote_local(args.run):
        tail = ["doctor", "--target", "local", *(["--fix"] if getattr(args, "fix", False) else [])]
        try:
            code, doc, stderr = remote.run_remote_narwhal(*remote_loc, tail)
            if doc is None or not isinstance(doc.get("data"), Mapping):
                raise remote.RemoteFleetError(stderr or f"doctor failed on {remote_loc[0]}")
            exit_code, remote_status, err_code, err_msg = remote.extract_remote_error(
                code, doc, stderr
            )
            if remote_status == "invalid_input" or exit_code == 2:
                raise ValueError(err_msg)
            raw_checks = doc["data"].get("checks")
            has_checks = isinstance(raw_checks, list) and len(raw_checks) > 0
            if exit_code != 0 and not (has_checks and remote_status in ("degraded", "failed_gate")):
                if remote_status == "failed_gate" or exit_code == 1:
                    results.set_status("failed_gate")
                    results.record_error(err_code or "doctor_failed", err_msg)
                    if not results.json_mode():
                        return failure("narwhal", "doctor", RuntimeError(err_msg), 1)
                    return 1
                raise remote.RemoteFleetError(err_msg)
        except ValueError as error:
            if results.json_mode():
                raise
            return failure("narwhal", "doctor", error, 2)
        except OSError as error:
            if results.json_mode():
                raise
            return failure("narwhal", "doctor", error, 4)
        target = "local"
        checks = [
            CheckResult(
                name=str(row.get("name") or "check"),
                status=_coerce_status(row.get("status")),
                detail=str(row.get("detail") or ""),
                fix=str(row["fix"]) if row.get("fix") else None,
            )
            for row in (raw_checks or [])
            if isinstance(row, Mapping)
        ]
    else:
        try:
            target = args.target or target_infer.resolve_target(
                None, fleet=args.fleet, run=args.run
            )
            checks = run_checks(
                target=target,
                fleet=args.fleet,
                run_dir=args.run,
                namespace=args.namespace,
                fix=bool(getattr(args, "fix", False)),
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
