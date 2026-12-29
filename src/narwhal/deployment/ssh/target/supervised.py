"""Lifecycle and health checks for supervised containers in SSH deployments."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ....runtime.lease import holder_router
from ... import remote
from ...pipeline import supervision
from ...pipeline.commands import RemoteError, RemoteTimeout
from ...pipeline.deploy_graph import (
    ENGINE,
    ROUTER,
)
from ...pipeline.run_record import PASSED
from ...pipeline.run_record import key as run_key
from ...pipeline.runner.context import StageContext
from ...provision import images
from ...remote import ImageShell
from ...spec.hosts import ROUTER_ROLES, SSH, Host
from ...spec.inputs import node_number
from ...spec.role_env import credential_names, read_environment
from ..inputs import paired
from . import deployment as ssh_target
from . import membership

if TYPE_CHECKING:
    from .deployment import Deployment


def _container_of(process: Mapping[str, Any], run_id: str) -> str:
    if process.get("container"):
        return str(process["container"])
    if process.get("name") == "load-balancer":
        return f"narwhal-{run_id}-load-balancer"
    return str(process.get("container_id", ""))[:12]


def stranded_note(process: Mapping[str, Any], run_id: str) -> str:
    """Format a cleanup note for a container on a host omitted from the fleet."""
    name = str(process["name"]).replace("-", " ")
    container = shlex.quote(_container_of(process, run_id))
    return (
        f"the {name} that the run started on {process['host']} may still run there, and the fleet "
        f"file no longer names that host; run `docker stop {container} && docker rm {container}` "
        "on it to stop the process"
    )


class Supervised:
    """Container supervision, health polling, and stale-process cleanup for an SSH run."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def supervisor(self, ssh: SSH, host: Host, stage: str, run_id: str) -> supervision.Containers:
        """Create a `Containers` supervisor for `run_id` on `host`."""
        return supervision.Containers(run_id, remote.SSHRunner(ssh, host, stage))

    @staticmethod
    def home(ssh: SSH, host: Host, stage: str) -> str:
        """Return the SSH user's home directory path on `host`."""
        return ssh.run(host, stage, "home directory", "cd && pwd")

    def supervise(
        self,
        context: StageContext,
        host: Host,
        name: str,
        argv: Sequence[str],
        environment: Mapping[str, str],
        checks: Sequence[tuple[str, int]],
        stop_timeout_s: int = supervision.STOP_GRACE_SECONDS,
        launch: str = "",
    ) -> supervision.DockerContainer:
        """Start a supervised container on a host and wait for its health checks."""
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        home = self.home(ssh, host, context.stage)
        root = f"{home}/{remote_dir}"
        work = f"{root}/{self.deployment.remote(context)}"
        credential_root = f"{root}/{remote.CREDENTIAL_ROOT}"
        hidden = remote.hidden_directories(root, context.run_id)
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"(umask 077 && mkdir -p {shlex.join([work, *hidden])})",
        )
        container = self.deployment.container_of(context, host)
        environment_file = f"{work}/{name}.env"
        credential_directory = f"{credential_root}/{name}"
        secret = credential_names(ssh_target.read_json(Path(env["NARWHAL_FLEET"])))
        credentials = {key: value for key, value in environment.items() if key in secret}
        command = remote.supervised_argv(
            container,
            units.name(name),
            context.run_id,
            tuple(part.replace("{root}", root) for part in argv),
            home,
            environment_file,
            stop_timeout_s,
            hidden,
            credential_directory,
            [key for key, value in credentials.items() if value],
            (f"{root}/{launch}",) if launch else (),
        )
        spec = supervision.ProcessSpec(
            name,
            command,
            Path(root),
            Path(f"{work}/{name}.log"),
            {key: value for key, value in environment.items() if key not in secret},
            stop_timeout_s,
            credentials,
        )
        started = units.start(
            spec, environment_file=environment_file, credential_directory=credential_directory
        )
        try:
            shell = self.deployment.image_ssh(context, env)
            for url, seconds in checks:
                self.wait(shell, host, context.stage, url, seconds, remote_dir)
        except BaseException as error:
            with contextlib.suppress(supervision.SupervisionError, OSError, ValueError):
                units.halt(name)
            error.add_note(f"{name} output on {host.id}: docker logs {units.name(name)}")
            raise
        return started

    def stop_moved(self, context: StageContext, ssh: SSH, owner: Host) -> None:
        """Stop containers from the previous attempt on hosts that relinquished the role."""
        hosts = {host.id: host for host in self.deployment.hosts()}
        for record in (context.previous or {}).get("processes", []):
            earlier = hosts.get(str(record.get("host", "")))
            if earlier is None:
                self.deployment.announce(
                    f"{context.stage}: {stranded_note(record, context.run_id)}"
                )
                continue
            if earlier.id == owner.id:
                continue
            self._stop_recorded(
                context, ssh, earlier, record, f"which the fleet moved to {owner.id}"
            )

    def _stop_recorded(
        self, context: StageContext, ssh: SSH, host: Host, record: Mapping[str, Any], why: str
    ) -> None:
        name = str(record["name"])
        if "kind" in record:
            units = self.supervisor(ssh, host, context.stage, context.run_id)
            stopped = False
            with contextlib.suppress(supervision.IdentityMismatch):
                stopped = units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
            stopped = units.discard(name) or stopped
            self.remove_credentials(context, ssh, host, name)
        else:
            stopped = (
                self.deployment.engine_stages.remove_container(
                    ssh, host, context.stage, record, name
                )
                is not None
            )
        if stopped:
            self.deployment.announce(f"{context.stage}: stopped the {name} on {host.id}, {why}")

    def remove_credentials(self, context: StageContext, ssh: SSH, host: Host, name: str) -> None:
        """Delete the remote credential directory for `name` on `host`."""
        run = f"{self.home(ssh, host, context.stage)}/{images.remote_dir(context.run_id)}"
        directory = f"{run}/{remote.CREDENTIAL_ROOT}/{name}"
        ssh.run(
            host,
            context.stage,
            f"remove the credentials of the {name}",
            f"rm -rf -- {shlex.quote(directory)}",
        )

    def stop_former_routers(self, context: StageContext, ssh: SSH) -> None:
        """Stop routers, load balancers, and witnesses omitted from the current fleet."""
        from ...pipeline import run_record

        routers = {
            host.id
            for host in self.deployment.hosts()
            if any(role in ROUTER_ROLES for role in host.roles)
        }
        paired_now = paired(self.deployment.env)
        left: dict[str, list[tuple[str, str]]] = {}
        processes: dict[str, list[Mapping[str, Any]]] = {}
        for entry in run_record.read(self.deployment.directory)["stages"].values():
            if entry["scope"] == ROUTER and entry["instance"] not in routers:
                group = f"router {entry['instance']}"
            elif entry["stage"] in ("load-balancer", "witness-start") and not paired_now:
                group = entry["stage"]
            else:
                continue
            left.setdefault(group, []).append((entry["stage"], entry["instance"]))
            if entry["stage"] in (context.stage, "load-balancer", "witness-start"):
                processes.setdefault(group, []).extend(entry.get("processes", []))
        hosts = {host.id: host for host in self.deployment.hosts()}
        for group in sorted(left, key=lambda name: name != "load-balancer"):
            reached = True
            for record in processes.get(group, []):
                host = hosts.get(str(record.get("host", "")))
                if host is None:
                    reached = False
                    continue
                why = (
                    "which is no longer a router host"
                    if group.startswith("router")
                    else "which the fleet no longer runs"
                )
                self._stop_recorded(context, ssh, host, record, why)
            if reached:
                for stage, instance in left[group]:
                    context.forget(stage, instance)

    def stop_former_engines(self, context: StageContext, ssh: SSH) -> None:
        """Stop all engines before a full restart when the fleet file removes one."""
        from ...pipeline import run_record

        record = run_record.read(self.deployment.directory)
        hosts = {host.id: host for host in self.deployment.hosts()}
        stages: dict[str, list[dict[str, Any]]] = {}
        for entry in record["stages"].values():
            if entry["scope"] == ENGINE:
                stages.setdefault(entry["instance"], []).append(entry)
        used = {
            role: {
                str(found["host"])
                for entry in entries
                for found in (*entry["processes"], entry["products"].get("launch"))
                if found
            }
            for role, entries in stages.items()
        }
        current = self.deployment.engines()
        former = [role for role in used if role not in current and used[role] <= hosts.keys()]
        router_passed = any(
            entry["stage"] == "router-start"
            and (
                entry["status"] == PASSED
                or membership.usable_router_previous(self.deployment, str(entry["instance"]), entry)
                is not None
            )
            for entry in record["stages"].values()
        )
        if router_passed and len(context.held_instances("engine-inspect")) >= 2:
            return
        remote_dir = images.remote_dir(context.run_id)
        present = any(
            self.deployment.teardown.remove_launched(
                ssh, hosts[name], remote_dir, record, role, remove=False
            )
            for role in former
            for name in used[role]
        )
        # Stop removed engines last so a retry after a failure still sees them.
        remaining = [role for role in used if role not in former] if present else []
        for role in (*sorted(remaining, key=node_number), *sorted(former, key=node_number)):
            why = (
                "before restarting"
                if role in current
                else f"because {role} is not in the fleet file"
            )
            for host in (hosts[name] for name in sorted(used[role] & hosts.keys())):
                self._stop_engine(context, ssh, host, record, role, why)
        for role in former:
            for entry in stages[role]:
                context.forget(entry["stage"], role)

    def _recorded_hosts(self) -> tuple[dict[str, Host], dict[str, str]]:
        discover_root = self.deployment.directory / "stages" / "discover"
        found_hosts: dict[str, Host] = {}
        merged_env: dict[str, str] = {}
        if discover_root.is_dir():
            attempts = sorted(
                (
                    (int(path.name.removeprefix("attempt-")), path)
                    for path in discover_root.glob("attempt-*")
                    if path.name.removeprefix("attempt-").isdecimal()
                ),
                reverse=True,
            )
            for _, directory in attempts:
                env_file = directory / "config" / "deployment.env"
                if env_file.is_file():
                    for k, v in read_environment(env_file).items():
                        merged_env.setdefault(k, v)
                hosts_file = directory / "config" / "hosts.local.json"
                if hosts_file.is_file():
                    raw = ssh_target.read_json(hosts_file)
                    for item in raw.get("hosts", []) if isinstance(raw, Mapping) else []:
                        if isinstance(item, Mapping) and item.get("id") not in found_hosts:
                            found_hosts[str(item["id"])] = Host(
                                str(item["id"]),
                                str(item["ssh_env"]),
                                item.get("password_env"),
                                tuple(item.get("roles") or ()),
                            )
        merged_env.update(self.deployment.env)
        return found_hosts, merged_env

    def _announce_stranded_role(
        self,
        context: StageContext,
        entries: Sequence[Mapping[str, Any]],
        host_id: str,
    ) -> None:
        for entry in entries:
            for process in entry.get("processes", []):
                if str(process.get("host", "")) == host_id:
                    self.deployment.announce(
                        f"{context.stage}: {stranded_note(process, context.run_id)}"
                    )

    def stop_removed_engines(self, context: StageContext, ssh: SSH) -> None:
        """Stop and forget engines removed from the fleet file without stopping kept engines."""
        from ...pipeline import run_record

        record = run_record.read(self.deployment.directory)
        hosts = {host.id: host for host in self.deployment.hosts()}
        stages: dict[str, list[dict[str, Any]]] = {}
        for entry in record["stages"].values():
            if entry["scope"] == ENGINE:
                stages.setdefault(entry["instance"], []).append(entry)
        used = {
            role: {
                str(found["host"])
                for entry in entries
                for found in (*entry["processes"], entry["products"].get("launch"))
                if found
            }
            for role, entries in stages.items()
        }
        current = set(self.deployment.engines())
        former = [role for role in used if role not in current]
        if not former:
            return
        recorded_hosts: dict[str, Host] = {}
        merged_env: dict[str, str] = {}
        if any(not (used[role] <= hosts.keys()) for role in former):
            recorded_hosts, merged_env = self._recorded_hosts()
        for role in sorted(former, key=node_number):
            why = f"because {role} is not in the fleet file"
            for name in sorted(used[role]):
                if name in hosts:
                    self._stop_engine(context, ssh, hosts[name], record, role, why)
                    continue
                former_host = recorded_hosts.get(name)
                can_reach = (
                    former_host is not None
                    and bool(merged_env.get(former_host.ssh_env))
                    and (
                        former_host.password_env is None
                        or bool(merged_env.get(former_host.password_env))
                    )
                )
                if not can_reach or former_host is None:
                    self._announce_stranded_role(context, stages[role], name)
                    continue
                try:
                    former_ssh = self.deployment.ssh(context, merged_env)
                    self._stop_engine(context, former_ssh, former_host, record, role, why)
                except (
                    RemoteError,
                    RemoteTimeout,
                    supervision.SupervisionError,
                    OSError,
                    ValueError,
                ):
                    self._announce_stranded_role(context, stages[role], name)
            for entry in stages[role]:
                context.forget(entry["stage"], role)

    def _stop_engine(
        self,
        context: StageContext,
        ssh: SSH,
        host: Host,
        record: Mapping[str, Any],
        role: str,
        why: str,
    ) -> None:
        sidecar = f"sidecar-{node_number(role)}"
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        stopped = units.discard(sidecar)
        self.remove_credentials(context, ssh, host, sidecar)
        started = record["stages"].get(run_key("engine-start", role)) or {}
        removed = [
            self.deployment.engine_stages.remove_container(ssh, host, context.stage, process, role)
            for process in started.get("processes", [])
            if process["host"] == host.id
        ]
        remote_dir = images.remote_dir(context.run_id)
        left = self.deployment.teardown.remove_launched(ssh, host, remote_dir, record, role)
        names = [role] * (any(removed) or bool(left)) + [sidecar] * stopped
        if names:
            self.deployment.announce(
                f"{context.stage}: stopped {' and '.join(names)} on {host.id} {why}"
            )

    @staticmethod
    def stop_earlier(context: StageContext, units: supervision.Containers, name: str) -> bool:
        """Stop and discard `name` from the previous attempt and return True if stopped."""
        stopped = False
        for record in (context.previous or {}).get("processes", []):
            if record.get("name") == name:
                with contextlib.suppress(supervision.IdentityMismatch):
                    stopped |= units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
        return units.discard(name) or stopped

    @staticmethod
    def holds(lease: Mapping[str, Any], host: Host) -> bool:
        """Return True when the router on `host` holds `lease`."""
        return holder_router(str(lease.get("holder") or "")) == host.id

    @staticmethod
    def wait(
        shell: ImageShell, host: Host, stage: str, url: str, seconds: int, remote_dir: str
    ) -> None:
        """Poll `url` from `host` until it responds within `seconds`."""
        shell.run(
            host,
            stage,
            f"wait for {url}",
            ssh_target.host_http(remote_dir, "wait", url, str(seconds)),
        )
