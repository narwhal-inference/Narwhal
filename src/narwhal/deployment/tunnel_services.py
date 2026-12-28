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
        """Loopback HTTP URL for the local listener of this forward."""
        return f"http://127.0.0.1:{self.local_port}"


def parse_services(raw: Sequence[str], *, target: str = "ssh") -> list[str]:
    """Ordered, unique service names expanded from `--service` flags."""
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
    """Loopback `(port, reassigned)` pair using `preferred` if free, or an ephemeral port."""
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
    """Host token formatted from `host` for an `ssh -L` forward specification."""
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
    """Remote `(host_token, port)` pair configured for SSH service preset `svc`."""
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
    """Pairs of `(Host, ForwardEntry)` resolved from service presets and `--forward` ports."""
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
        for local_port, remote_port in explicit:
            resolved.append(
                (
                    host,
                    ForwardEntry(
                        service=f"{default_role}:{remote_port}",
                        local_port=local_port,
                        preferred_port=local_port,
                        remote_port=remote_port,
                        remote_target=f"{host.id}:{explicit_addr}:{remote_port}",
                        reassigned=False,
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
    """`ForwardEntry` list resolved for Kubernetes service presets and `--forward` ports."""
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
    for local_port, remote_port in explicit:
        entries.append(
            ForwardEntry(
                service=f"haproxy:{remote_port}",
                local_port=local_port,
                preferred_port=local_port,
                remote_port=remote_port,
                remote_target=f"{namespace}/svc/haproxy:{remote_port}",
                reassigned=False,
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
