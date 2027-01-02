"""Service-preset port mapping and active-forward table rendering for `narwhal deploy tunnel`."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..terminal.console import render_console

SERVICE_NAMES = ("router", "grafana", "prometheus", "witness")
SERVICE_CHOICES = (*SERVICE_NAMES, "all")
DEFAULT_PORTS: dict[str, int] = {
    "router": 8000,
    "grafana": 3000,
    "prometheus": 9090,
    "witness": 8470,
}
SSH_ROLES: dict[str, tuple[str, ...]] = {
    "router": ("load-balancer", "router"),
    "grafana": ("router",),
    "prometheus": ("router",),
    "witness": ("witness", "router"),
}
K8S_TARGETS: dict[str, tuple[str, int]] = {
    "router": ("svc/haproxy", 8000),
    "grafana": ("svc/grafana", 3000),
    "prometheus": ("svc/prometheus", 9090),
}


@dataclass(frozen=True)
class ForwardEntry:
    """Loopback port-forward entry resolved for one service."""

    service: str
    local_port: int
    preferred_port: int
    remote_port: int
    remote_target: str
    reassigned: bool
    remote_address: str = "127.0.0.1"

    @property
    def local_url(self) -> str:
        """Loopback HTTP URL for this port forward."""
        return f"http://127.0.0.1:{self.local_port}"


def parse_services(raw: Sequence[str], *, target: str = "ssh") -> list[str]:
    """Parse and deduplicate service preset names from `--service` arguments."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item in raw:
        for part in item.split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name not in SERVICE_CHOICES:
                choices = ", ".join(SERVICE_CHOICES)
                raise ValueError(f"--service: unknown service {name!r}; choose from {choices}")
            if target == "kubernetes" and name == "witness":
                raise ValueError("Kubernetes fleets use Lease objects and run no witness service")
            if name == "all":
                expanded: Sequence[str] = (
                    tuple(K8S_TARGETS) if target == "kubernetes" else SERVICE_NAMES
                )
            else:
                expanded = (name,)
            for svc in expanded:
                if svc not in seen:
                    seen.add(svc)
                    ordered.append(svc)
    return ordered


def pick_local_port(preferred: int) -> tuple[int, bool]:
    """Choose `preferred` on loopback when free, or fall back to an ephemeral port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return preferred, False
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1]), True


def _format_ssh_host(host: str) -> str:
    """Format `host` as an address token for an `ssh -L` forward specification."""
    raw = host.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    lower = raw.lower()
    if lower in ("localhost", "0.0.0.0"):
        return "127.0.0.1"
    if lower == "::":
        return "[::1]"
    if ":" in raw:
        return f"[{raw}]"
    return raw


def _parse_url_endpoint(value: str | None) -> tuple[str | None, int | None]:
    if not value:
        return None, None
    parsed = urlsplit(value.strip())
    host = _format_ssh_host(parsed.hostname) if parsed.hostname else None
    try:
        port = parsed.port
    except ValueError:
        port = None
    return host, port


def _parse_host_port(value: str | None) -> tuple[str | None, int | None]:
    if not value:
        return None, None
    raw = value.strip()
    if not raw:
        return None, None
    host_part = raw
    port_text = ""
    if raw.startswith("["):
        end = raw.find("]")
        if end > 0:
            host_part = raw[1:end]
            rest = raw[end + 1 :]
            if rest.startswith(":"):
                port_text = rest[1:]
    elif raw.count(":") == 1:
        host_part, port_text = raw.split(":", 1)
    host = _format_ssh_host(host_part) if host_part.strip() else None
    port: int | None = None
    if port_text:
        try:
            parsed_port = int(port_text)
        except ValueError:
            parsed_port = 0
        if 1 <= parsed_port <= 65535:
            port = parsed_port
    return host, port


def _ssh_service_endpoint(svc: str, env: Mapping[str, str]) -> tuple[str, int]:
    """Resolve the remote `(host_token, port)` endpoint for SSH service preset `svc`."""
    if svc == "router":
        url = env.get("NARWHAL_LOAD_BALANCER_URL") or env.get("NARWHAL_ROUTER_URL")
        host, port = _parse_url_endpoint(url)
        return host or "127.0.0.1", port or DEFAULT_PORTS["router"]
    if svc == "witness":
        host, port = _parse_url_endpoint(env.get("NARWHAL_WITNESS_URL"))
        return host or "127.0.0.1", port or DEFAULT_PORTS["witness"]
    if svc == "grafana":
        raw = (env.get("NARWHAL_GRAFANA_BIND_ADDRESS") or "").strip()
        return (_format_ssh_host(raw) if raw else "127.0.0.1"), DEFAULT_PORTS["grafana"]
    if svc == "prometheus":
        host, port = _parse_host_port(env.get("NARWHAL_PROMETHEUS_LISTEN_ADDRESS"))
        return host or "127.0.0.1", port or DEFAULT_PORTS["prometheus"]
    return "127.0.0.1", DEFAULT_PORTS[svc]


def resolve_ssh_forwards(
    services: Sequence[str],
    explicit: Sequence[tuple[int, int]],
    hosts: Sequence[Any],
    env: Mapping[str, str],
    *,
    default_role: str = "router",
    remote_address: str | None = None,
    port_picker: Callable[[int], tuple[int, bool]] = pick_local_port,
) -> list[tuple[Any, ForwardEntry]]:
    """Resolve `(Host, ForwardEntry)` pairs for SSH service presets and `--forward` ports."""
    resolved: list[tuple[Any, ForwardEntry]] = []
    by_role = {role: host for host in hosts for role in host.roles}
    for svc in services:
        host = next((by_role[r] for r in SSH_ROLES[svc] if r in by_role), None)
        if host is None:
            continue
        default_addr, remote_port = _ssh_service_endpoint(svc, env)
        target_addr = remote_address if remote_address is not None else default_addr
        local_port, reassigned = port_picker(remote_port)
        resolved.append(
            (
                host,
                ForwardEntry(
                    service=svc,
                    local_port=local_port,
                    preferred_port=remote_port,
                    remote_port=remote_port,
                    remote_target=f"{host.id}:{target_addr}:{remote_port}",
                    reassigned=reassigned,
                    remote_address=target_addr,
                ),
            )
        )
    if explicit:
        if default_role not in by_role:
            raise ValueError(f"Select a role from the inventory, not {default_role}")
        host = by_role[default_role]
        explicit_addr = remote_address if remote_address is not None else "127.0.0.1"
        for req_local, remote_port in explicit:
            if req_local == 0:
                local_port, reassigned = port_picker(remote_port)
                preferred = remote_port
            else:
                local_port, reassigned, preferred = req_local, False, req_local
            resolved.append(
                (
                    host,
                    ForwardEntry(
                        service=f"{default_role}:{remote_port}",
                        local_port=local_port,
                        preferred_port=preferred,
                        remote_port=remote_port,
                        remote_target=f"{host.id}:{explicit_addr}:{remote_port}",
                        reassigned=reassigned,
                        remote_address=explicit_addr,
                    ),
                )
            )
    if not resolved:
        raise ValueError("no matching host role found for the requested --service presets")
    return resolved


def resolve_k8s_forwards(
    namespace: str,
    services: Sequence[str],
    explicit: Sequence[tuple[int, int]],
    *,
    port_picker: Callable[[int], tuple[int, bool]] = pick_local_port,
) -> list[ForwardEntry]:
    """Resolve `ForwardEntry` targets for Kubernetes service presets and `--forward` ports."""
    entries: list[ForwardEntry] = []
    for svc in services:
        resource, remote_port = K8S_TARGETS[svc]
        local_port, reassigned = port_picker(remote_port)
        entries.append(
            ForwardEntry(
                service=svc,
                local_port=local_port,
                preferred_port=remote_port,
                remote_port=remote_port,
                remote_target=f"{namespace}/{resource}:{remote_port}",
                reassigned=reassigned,
            )
        )
    for req_local, remote_port in explicit:
        if req_local == 0:
            local_port, reassigned = port_picker(remote_port)
            preferred = remote_port
        else:
            local_port, reassigned, preferred = req_local, False, req_local
        entries.append(
            ForwardEntry(
                service=f"haproxy:{remote_port}",
                local_port=local_port,
                preferred_port=preferred,
                remote_port=remote_port,
                remote_target=f"{namespace}/svc/haproxy:{remote_port}",
                reassigned=reassigned,
            )
        )
    return entries


def render_forwards(entries: Sequence[ForwardEntry]) -> None:
    """Print an Active Port Forwards table with reassigned-port notes."""
    console = render_console()
    muted = bool(console.no_color)
    table = Table(box=None, pad_edge=False, padding=(0, 1, 0, 0), show_header=True)
    table.add_column("Service", overflow="fold")
    table.add_column("Local URL", overflow="fold")
    table.add_column("Remote", overflow="fold")
    table.add_column("Status", overflow="fold")
    for entry in entries:
        status = f"reassigned from :{entry.preferred_port}" if entry.reassigned else "active"
        style = "" if muted else ("yellow" if entry.reassigned else "green")
        table.add_row(
            entry.service,
            entry.local_url,
            entry.remote_target,
            Text(status, style=style),
        )
    panel = Panel(
        table,
        title="Active Port Forwards",
        subtitle=Text("Press Ctrl+C to close forwards"),
        border_style="blue" if not muted else "none",
        padding=(0, 1),
    )
    console.print(panel)


def run_kubernetes_tunnels(
    namespace: str,
    entries: Sequence[ForwardEntry],
    *,
    kubectl: str | None = None,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> int:
    """Run kubectl port-forward processes for all entries until interrupted."""
    binary = kubectl or os.environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl")
    if not binary:
        raise RuntimeError("kubectl is not installed")
    render_forwards(entries)
    procs: list[subprocess.Popen[str]] = []
    try:
        for entry in entries:
            resource = entry.remote_target.split("/", 1)[1].rsplit(":", 1)[0]
            argv = [
                binary,
                "-n",
                namespace,
                "port-forward",
                resource,
                f"{entry.local_port}:{entry.remote_port}",
            ]
            procs.append(popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True))
        while procs:
            remaining: list[subprocess.Popen[str]] = []
            for proc in procs:
                rc = proc.poll()
                if rc is None:
                    remaining.append(proc)
                    continue
                if rc != 0:
                    raise RuntimeError(f"kubectl port-forward exited {rc}")
            if not remaining:
                break
            procs = remaining
            time.sleep(0.05)
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=3)
                if proc.poll() is None:
                    proc.kill()
            if (stderr := getattr(proc, "stderr", None)) is not None:
                with contextlib.suppress(OSError, ValueError):
                    stderr.close()


@dataclass
class BackgroundTunnel:
    """Running port-forward child process with loopback endpoint metadata and cleanup."""

    tunnel_id: str
    target: str
    entry: ForwardEntry
    process: subprocess.Popen[str]
    cleanup: Callable[[], None] | None = None

    @property
    def active(self) -> bool:
        """Whether the underlying tunnel subprocess is still running."""
        return self.process.poll() is None

    def to_dict(self) -> dict[str, Any]:
        """Serializable tunnel status dictionary for the UI and structured tools."""
        alive = self.active
        status = (
            (f"reassigned from :{self.entry.preferred_port}" if self.entry.reassigned else "active")
            if alive
            else "closed"
        )
        return {
            "id": self.tunnel_id,
            "target": self.target,
            "service": self.entry.service,
            "local_port": self.entry.local_port,
            "local_url": self.entry.local_url,
            "remote_port": self.entry.remote_port,
            "remote_target": self.entry.remote_target,
            "reassigned": self.entry.reassigned,
            "active": alive,
            "status": status,
        }

    def close(self) -> None:
        """Terminate the port-forward subprocess and run any associated cleanup."""
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        finally:
            if (stderr := getattr(self.process, "stderr", None)) is not None:
                with contextlib.suppress(OSError, ValueError):
                    stderr.close()
            if self.cleanup is not None:
                with contextlib.suppress(OSError):
                    self.cleanup()


def wait_local_port(
    process: subprocess.Popen[str],
    local_port: int,
    *,
    timeout_s: float = 5.0,
) -> None:
    """Wait until `127.0.0.1:local_port` accepts TCP connections or `process` exits."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            detail = ""
            if (stderr := getattr(process, "stderr", None)) is not None:
                with contextlib.suppress(OSError, ValueError):
                    detail = stderr.read().strip()
                    stderr.close()
            suffix = f": {detail}" if detail else f" (exit status {process.returncode})"
            raise RuntimeError(f"tunnel exited before opening 127.0.0.1:{local_port}{suffix}")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            if probe.connect_ex(("127.0.0.1", local_port)) == 0:
                return
        time.sleep(0.03)
    if process.poll() is None:
        process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=2)
        if process.poll() is None:
            process.kill()
            with contextlib.suppress(OSError):
                process.wait(timeout=1)
    if (stderr := getattr(process, "stderr", None)) is not None:
        with contextlib.suppress(OSError, ValueError):
            stderr.close()
    raise RuntimeError(f"timed out waiting for tunnel listener on 127.0.0.1:{local_port}")


def start_direct_ssh_tunnel(
    tunnel_id: str,
    host: str,
    entry: ForwardEntry,
    *,
    ssh_command: Sequence[str] = ("ssh",),
    env: Mapping[str, str] | None = None,
    ready_timeout_s: float = 5.0,
) -> BackgroundTunnel:
    """Spawn a background `ssh -N -T -L` forward to `host` and verify loopback readiness."""
    forward_spec = f"127.0.0.1:{entry.local_port}:{entry.remote_address}:{entry.remote_port}"
    argv = [
        *ssh_command,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-L",
        forward_spec,
        host,
    ]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=None if env is None else dict(env),
        start_new_session=True,
    )
    wait_local_port(proc, entry.local_port, timeout_s=ready_timeout_s)
    return BackgroundTunnel(tunnel_id=tunnel_id, target="ssh", entry=entry, process=proc)
