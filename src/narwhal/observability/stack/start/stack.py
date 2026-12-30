"""Docker Compose runner and secret staging for the monitoring stack."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from narwhal.files import write_private
from narwhal.observability.stack.artifacts import MOUNTS, STATE
from narwhal.observability.stack.make_targets import DEFAULT_FLEET

from .services import (
    COMMAND_TIMEOUT_S,
    Container,
    Service,
    StartupError,
    configured_listener,
    configured_services,
    loopback,
    parse_prometheus_listener,
    renderer_listener,
    stack_services,
)
from .services import (
    RENDERER_PORT as _RENDERER_PORT,
)

BASE = Path(__file__).resolve().parents[1]
COMPOSE_FILE = BASE / "compose.yml"
RENDERER_PORT = _RENDERER_PORT
RENDERER_TOKEN = MOUNTS.parent / "renderer-token"
ADMIN_PASSWORD = "grafana-admin-password"
ADMIN_PASSWORD_MOUNT = Path("mounts") / "grafana-secrets"
PROMETHEUS_CONFIG = (
    MOUNTS / "prometheus" / "prometheus.yml",
    MOUNTS / "prometheus" / "prometheus-alerts.yml",
)
COMPOSE_UP_TIMEOUT_S = 300.0
PROJECT_PREFIX = "narwhal-observability-"
PROJECT_LABEL = "com.docker.compose.project"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
LISTED_LABELS = (PROJECT_LABEL, WORKING_DIR_LABEL)


def project_name(fleet: str) -> str:
    """Derive the Docker Compose project name for `fleet`."""
    name = re.sub(r"[^a-z0-9_-]", "-", fleet.lower())
    if name != fleet:
        name += "-" + hashlib.sha256(fleet.encode()).hexdigest()[:8]
    return PROJECT_PREFIX + name


class Stack(Protocol):
    """Monitoring stack operations required during startup."""

    def retire_others(self) -> None:
        """Remove containers from other Compose projects that used this state directory."""
        ...

    def up(self) -> None:
        """Start all monitoring stack services."""
        ...

    def container(self, service: str) -> Container | None:
        """Inspect and return the container for `service`, or None when absent."""
        ...

    def protect_grafana(self) -> None:
        """Set the Grafana admin password."""
        ...

    def grafana_headers(self) -> dict[str, str]:
        """Return HTTP authorization headers for the Grafana admin account."""
        ...


Runner = Callable[..., subprocess.CompletedProcess[str]]


def _local(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)


def compose_problem(runner: Callable[[Sequence[str]], Any] = _local) -> str | None:
    """Return an error message if Docker Compose v2 is unavailable, or None."""
    result = runner(["docker", "compose", "version"])
    if result.returncode == 0:
        return None
    lines = [line for line in (result.stderr or result.stdout or "").splitlines() if line.strip()]
    answer = lines[0].strip() if lines else f"exit {result.returncode}"
    return (
        f"docker compose version failed ({answer}); the monitoring stack needs Docker Compose "
        "v2: install the Docker Compose plugin, the docker-compose-plugin package"
    )


class ComposeStack:
    """Monitoring stack for one fleet managed as a Docker Compose project."""

    def __init__(
        self,
        runner: Runner = subprocess.run,
        env: Mapping[str, str] | None = None,
        token_path: Path = RENDERER_TOKEN,
        prometheus_config: Sequence[Path] = PROMETHEUS_CONFIG,
        fleet: str = DEFAULT_FLEET,
        *,
        create_secrets: bool = True,
    ) -> None:
        self._runner = runner
        self.fleet = fleet
        self.project = project_name(fleet)
        self._prometheus_config = prometheus_config
        self._compose_env = dict(os.environ if env is None else env)
        prometheus, grafana = configured_services(self._compose_env)
        self._services: tuple[Service, ...] = stack_services((prometheus, grafana))
        self._compose_env["NARWHAL_PROMETHEUS_URL"] = prometheus.listener.url
        self._compose_env["NARWHAL_GRAFANA_URL"] = grafana.listener.url
        self._compose_env["NARWHAL_GRAFANA_ANONYMOUS"] = (
            "true" if loopback(grafana.listener.host) else "false"
        )
        self._compose_env["NARWHAL_RENDERER_ADDRESS"] = renderer_listener(grafana.listener).display
        if create_secrets:
            token_value = renderer_token(token_path)
        else:
            token_value = (
                token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else "unused"
            )
            if not token_value:
                token_value = "unused"
        self._compose_env["NARWHAL_RENDERER_TOKEN"] = token_value
        self._password_path = token_path.parent / ADMIN_PASSWORD
        self._password_mount = token_path.parent / ADMIN_PASSWORD_MOUNT
        project_dir = STATE.resolve() if (create_secrets or STATE.exists()) else BASE
        self._prefix = [
            "docker",
            "compose",
            "--project-name",
            self.project,
            "--project-directory",
            str(project_dir),
            "-f",
            str(COMPOSE_FILE),
        ]

    def _run(
        self,
        *args: str,
        timeout_s: float = COMMAND_TIMEOUT_S,
    ) -> subprocess.CompletedProcess[str]:
        return self._runner(
            [*self._prefix, *args],
            check=True,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            env=self._compose_env,
        )

    def retire_others(self) -> None:
        """Remove containers from other Compose projects that used this state directory."""
        directory = str(STATE.resolve())
        listed = self._runner(
            [
                "docker",
                "ps",
                "--all",
                "--filter",
                f"label={WORKING_DIR_LABEL}",
                "--format",
                "\t".join(["{{.ID}}", *(f'{{{{.Label "{label}"}}}}' for label in LISTED_LABELS)]),
            ],
            check=True,
            text=True,
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
        )
        retired = {}
        for line in listed.stdout.splitlines():
            cid, _, rest = line.strip().partition("\t")
            project, _, working_dir = rest.partition("\t")
            if not cid or project == self.project:
                continue
            if working_dir == directory:
                retired[cid] = (project, working_dir)
        if not retired:
            return
        self._runner(
            ["docker", "rm", "--force", *retired],
            check=True,
            text=True,
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
        )
        for project, working_dir in sorted(set(retired.values())):
            print(
                f"removed the containers of Compose project {project}, which ran this stack "
                f"from {working_dir}. Its volumes stay.",
                file=sys.stderr,
            )

    def up(self) -> None:
        """Stage secrets and start the Compose services with the current configuration digest."""
        stage_admin_password(self._password_path, self._password_mount)
        self._compose_env["NARWHAL_PROMETHEUS_CONFIG_DIGEST"] = config_digest(
            self._prometheus_config
        )
        result = self._run("up", "-d", timeout_s=COMPOSE_UP_TIMEOUT_S)
        if result.stdout:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)

    def protect_grafana(self) -> None:
        """Reset the Grafana admin password to the stored secret."""
        self._runner(
            [
                *self._prefix,
                "exec",
                "-T",
                "grafana",
                "grafana",
                "cli",
                "admin",
                "reset-admin-password",
                "--password-from-stdin",
            ],
            check=True,
            text=True,
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
            env=self._compose_env,
            input=admin_password(self._password_path) + "\n",
        )

    def grafana_headers(self) -> dict[str, str]:
        """Build the HTTP Basic authorization header for the Grafana admin account."""
        login = f"admin:{admin_password(self._password_path)}".encode()
        return {"Authorization": "Basic " + base64.b64encode(login).decode()}

    def container(self, service: str) -> Container | None:
        """Inspect and return the Docker `Container` for `service`, or None when absent."""
        result = self._run("ps", "--all", "--quiet", service)
        ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not ids:
            return None
        if len(ids) != 1:
            raise StartupError(f"Compose returned {len(ids)} containers for {service}")
        cid = ids[0]
        inspected = self._runner(
            ["docker", "inspect", cid],
            check=True,
            text=True,
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
        )
        documents = json.loads(inspected.stdout)
        if len(documents) != 1:
            raise StartupError(f"Docker returned an invalid inspection for {service}")
        document = documents[0]
        state = document.get("State", {})
        config = document.get("Config", {})
        return Container(
            cid=cid,
            image=str(config.get("Image", "")),
            status=str(state.get("Status", "unknown")),
            restarting=bool(state.get("Restarting", False)),
            listener=configured_listener(config, service),
        )

    def status(self) -> dict[str, Any]:
        """Inspect all monitoring services and return structured stack status data."""
        rows: list[dict[str, Any]] = []
        absent_count = 0
        running_count = 0
        for service in self._services:
            found = self.container(service.name)
            listener = service.listener
            if found is not None and found.listener:
                try:
                    listener = parse_prometheus_listener(found.listener)
                except StartupError:
                    listener = service.listener
            if found is None:
                absent_count += 1
                svc_state = "stopped"
            elif found.restarting:
                svc_state = "restarting"
            elif found.status == "running":
                running_count += 1
                svc_state = "running"
            else:
                svc_state = found.status or "stopped"
            rows.append(
                {
                    "service": service.name,
                    "label": service.label,
                    "state": svc_state,
                    "container_id": None if found is None else found.cid[:12],
                    "image": None if found is None else found.image,
                    "restarting": False if found is None else found.restarting,
                    "listener": listener.display,
                    "port": listener.port,
                    "url": listener.url,
                }
            )
        total = len(self._services)
        if running_count == total:
            overall = "running"
        elif absent_count == total:
            overall = "stopped"
        else:
            overall = "degraded"
        return {
            "fleet": self.fleet,
            "project": self.project,
            "status": overall,
            "services": rows,
        }

    def down(self, *, volumes: bool = False) -> None:
        """Stop and remove the monitoring stack containers and optional named volumes."""
        args = ("down", "--volumes") if volumes else ("down",)
        self._run(*args, timeout_s=COMMAND_TIMEOUT_S)


def config_digest(paths: Sequence[Path]) -> str:
    """Compute the SHA-256 hex digest across `paths`, or return `""` when none exist."""
    if not any(path.exists() for path in paths):
        return ""
    digest = hashlib.sha256()
    for path in paths:
        data = path.read_bytes() if path.exists() else b""
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def renderer_token(path: Path) -> str:
    """Load or generate the shared token file for the Grafana image renderer."""
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(path, secrets.token_hex(32))
    return path.read_text().strip()


def admin_password(path: Path) -> str:
    """Load or generate the Grafana admin password stored at `path`."""
    return renderer_token(path)


def stage_admin_password(path: Path, mount: Path) -> None:
    """Write the Grafana admin password into the mounted container secret directory."""
    password = admin_password(path)
    mount.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if mount.is_symlink():
        raise ValueError(f"Monitoring mount directory must be a real directory: {mount}")
    mount.mkdir(mode=0o755, exist_ok=True)
    mount.chmod(0o755)
    target = mount / ADMIN_PASSWORD
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as output:
        os.fchmod(output.fileno(), 0o644)
        output.write(password)
    os.replace(temporary, target)
