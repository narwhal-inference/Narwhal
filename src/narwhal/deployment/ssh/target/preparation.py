"""SSH preparation stages for host access, model staging, discovery, and images."""

from __future__ import annotations

import json
import posixpath
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.files import write_private

from ... import model_fetch, remote
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...provision import discovery, images
from ...spec import topology, warm_standby
from ...spec.hosts import SSH, Host, parallel
from ...spec.inputs import (
    node_number,
)
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


_MODEL_HOST = "python3 -c " + shlex.quote(model_fetch.HOST_SCRIPT)


def _sends(data: bytes) -> Callable[[Any], None]:

    def feed(output: Any) -> None:
        output.write(data)

    return feed


class Preparation:
    """Stage actions and live probes for SSH host preparation."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def access(self, context: StageContext) -> None:
        """Log in to a host and record its hostname."""
        host = self.deployment.host(context.instance)
        name = ssh_target.SSH(self.deployment.env, context.directory / "logs").run(
            host, "access", "management access", "hostname"
        )
        write_private(context.directory / "hostname.txt", (name + "\n").encode())

    def model_targets(self) -> list[tuple[Host, str]]:
        """Return the unique `(host, model_dir)` pairs that receive the model checkpoint."""
        targets: dict[tuple[str, str], Host] = {}
        for role in self.deployment.engines():
            host = self.deployment.owner(role)
            targets.setdefault(
                (host.id, discovery.value(self.deployment.env, node_number(role), "MODEL_DIR")),
                host,
            )
        return [(host, directory) for (_, directory), host in targets.items()]

    def model(self, context: StageContext) -> Outcome:
        """Fetch the checkpoint and stage it on every engine host."""
        found = model_fetch.source(self.deployment.env)
        assert found is not None
        expected = discovery.expected_tree(
            self.deployment.env, node_number(self.deployment.engines()[0])
        )
        tree: Path | None = None
        manifest: dict[str, Any] = {}
        if found.kind != model_fetch.HOST:
            token = self.deployment.env.get(found.token_env) if found.token_env else None
            cache = Path(
                self.deployment.env.get(model_fetch.CACHE_ENV) or model_fetch.DEFAULT_CACHE
            )
            tree, manifest = model_fetch.fetch(
                found, token, cache.resolve(), expected, announce=self.deployment.announce
            )
        login = self.deployment.ssh(context)
        sources = [found.location] if found.kind == model_fetch.HOST else []
        ssh = remote.ImageShell(
            login,
            lambda host: self.deployment.container_of(
                context, host, staging=True, writable=sources
            ),
        )
        for host, directory in self.model_targets():
            parent = posixpath.dirname(directory.rstrip("/")) or "/"
            login.run(
                host,
                context.stage,
                "create the model directory's parent",
                f"mkdir -p -- {shlex.quote(parent)}",
            )

        def stage(target: tuple[Host, str]) -> str:
            host, directory = target
            checked = json.loads(
                ssh.run(
                    host,
                    context.stage,
                    "check the staged checkpoint",
                    _MODEL_HOST,
                    feed=_sends(model_fetch.request("check", directory, expected)),
                )
            )
            if checked["status_sha256"] is not None:
                self.deployment.announce(f"model: {host.id} holds the checkpoint at {directory}")
                return str(checked["status_sha256"])
            if found.kind == model_fetch.HOST:
                head = model_fetch.request("copy", directory, expected, source=found.location)
                operation = "copy the checkpoint on the host"
            else:
                head = model_fetch.request("receive", directory, expected)
                operation = "stage the checkpoint"

            def feed(output: Any) -> None:
                output.write(head)
                if tree is not None:
                    model_fetch.send_tree(tree, manifest, output)

            staged = json.loads(ssh.run(host, context.stage, operation, _MODEL_HOST, feed=feed))
            self.deployment.announce(
                f"model: {host.id} {staged['action']} the checkpoint at {directory}"
            )
            return str(staged["status_sha256"])

        hosts: dict[str, dict[str, str]] = {}
        for (host, directory), status in parallel(ssh, stage, self.model_targets(), 4):
            hosts.setdefault(host.id, {})[directory] = status
        engines = {
            role: {
                "directory": directory,
                "status_sha256": hosts[owner.id][directory],
            }
            for role in self.deployment.engines()
            for owner, directory in [
                (
                    self.deployment.owner(role),
                    discovery.value(self.deployment.env, node_number(role), "MODEL_DIR"),
                )
            ]
        }
        staged: dict[str, Any] = {"tree_sha256": expected, "hosts": hosts, "engines": engines}
        ssh_target.write_json(context.directory / "staged.json", staged)
        return Outcome({"staged_model": staged})

    def prestage_warm_standby(
        self, context: StageContext, expected: str, tmpfs_path: str
    ) -> dict[str, str]:
        """Stage verified read-only checkpoint shards into `<tmpfs_path>/model` on engine hosts."""
        login = self.deployment.ssh(context)
        ssh = remote.ImageShell(
            login,
            lambda host: self.deployment.container_of(context, host, staging=True),
        )
        cache_dir = warm_standby.cache_model_dir(tmpfs_path)
        manifest_path = warm_standby.cache_manifest_path(tmpfs_path)
        targets = self.model_targets()
        seen_hosts: dict[str, tuple[Host, str]] = {}
        for host, model_dir in targets:
            seen_hosts.setdefault(host.id, (host, model_dir))
        for host, _ in seen_hosts.values():
            login.run(
                host,
                context.stage,
                "ensure the warm-standby tmpfs cache directory exists",
                f"mkdir -p -- {shlex.quote(tmpfs_path)}",
            )

        def stage_host(item: tuple[Host, str]) -> str:
            host, model_dir = item
            copied = json.loads(
                ssh.run(
                    host,
                    context.stage,
                    "stage verified checkpoint shards into tmpfs",
                    _MODEL_HOST,
                    feed=_sends(
                        model_fetch.request(
                            "copy",
                            cache_dir,
                            expected,
                            source=model_dir,
                            manifest_path=manifest_path,
                        )
                    ),
                )
            )
            verified = json.loads(
                ssh.run(
                    host,
                    context.stage,
                    "verify the warm-standby checkpoint cache",
                    _MODEL_HOST,
                    feed=_sends(
                        model_fetch.request(
                            "verify",
                            cache_dir,
                            expected,
                            manifest_path=manifest_path,
                        )
                    ),
                )
            )
            self.deployment.announce(
                f"model: {host.id} {copied['action']} and verified the warm-standby checkpoint "
                f"at {cache_dir}"
            )
            return str(verified["status_sha256"])

        return {
            host.id: status
            for (host, _), status in parallel(ssh, stage_host, list(seen_hosts.values()), 4)
        }

    def discover(self, context: StageContext) -> Outcome:
        """Discover the engine hosts and record the fleet topology."""
        self._check_homes(context, self.deployment.ssh(context))
        config = context.directory / "config"
        config.mkdir(mode=0o700)
        env = {
            **self.deployment.env,
            "NARWHAL_HOSTS": str(config / "hosts.local.json"),
            "NARWHAL_FLEET": str(config / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
        }
        out = (context.directory / "discovery").resolve()
        discovery.discover(
            env,
            out,
            lambda login: remote.ImageShell(
                login, lambda host: self.deployment.container_of(context, host, gpus="auto")
            ),
        )
        ws = warm_standby.from_env(self.deployment.env)
        if ws is not None and ws.tmpfs_path:
            expected = discovery.expected_tree(
                self.deployment.env, node_number(self.deployment.engines()[0])
            )
            warm_hosts = self.prestage_warm_standby(context, expected, ws.tmpfs_path)
            ssh_target.write_json(
                context.directory / "warm-standby.json",
                {
                    "tmpfs_path": ws.tmpfs_path,
                    "model_dir": warm_standby.cache_model_dir(ws.tmpfs_path),
                    "manifest_path": warm_standby.cache_manifest_path(ws.tmpfs_path),
                    "tree_sha256": expected,
                    "hosts": warm_hosts,
                },
            )
        return Outcome({"topology": topology.product(ssh_target.read_json(out / "topology.json"))})

    def _check_homes(self, context: StageContext, ssh: SSH) -> None:
        hosts = self.deployment.hosts()
        directory = shlex.quote(images.remote_dir(context.run_id))

        def write(host: Host) -> str:
            return ssh.run(
                host,
                context.stage,
                "write the host name to the run directory",
                f"umask 077 && mkdir -p {directory} && echo {shlex.quote(host.id)} "
                f"> {directory}/.host",
            )

        def read(host: Host) -> str:
            return ssh.run(
                host,
                context.stage,
                "read the host name from the run directory",
                f"cat {directory}/.host",
            )

        for _ in parallel(ssh, write, hosts, self.deployment.concurrency):
            pass
        found = {
            host.id: name
            for host, name in parallel(ssh, read, hosts, self.deployment.concurrency)
            if name != host.id
        }
        if found:
            shared = ", ".join(host.id for host in hosts if host.id in {*found, *found.values()})
            raise ValueError(
                f"the SSH user has the same home directory on these hosts: {shared}; give the "
                "user a separate home directory on each host"
            )

    def images(self, context: StageContext) -> Outcome:
        """Pull the release images on a host and record their IDs."""
        if self.deployment.release is None:
            raise ValueError(
                "the images stage needs the release manifest spec.release pins; run with "
                "--release-manifest FILE for a pre-release or air-gapped deploy"
            )
        host = self.deployment.host(context.instance)
        ssh = self.deployment.ssh(context)
        wanted = images.wanted(host, self.deployment.env, self.deployment.release)
        output = ssh.run(host, context.stage, "pull the release images", images.pull_script(wanted))
        platform, found = images.found_images(output)
        images.check(host, platform, found, wanted)
        pulled = {name: found[name] for name in sorted(wanted)}
        ssh_target.write_json(
            context.directory / images.EVIDENCE,
            {
                "host": host.id,
                "release": self.deployment.release.version,
                "platform": platform,
                "references": {name: wanted[name].reference for name in sorted(wanted)},
                "images": pulled,
            },
        )
        self.deployment.announce(
            f"images: {host.id} holds {', '.join(pulled)} of release "
            f"{self.deployment.release.version}"
        )
        return Outcome({"host_images": {"host": host.id, "images": pulled}})

    def model_staged(self, instance: str, recorded: Any) -> Any:
        """Return `recorded` when every engine host still holds the staged checkpoint."""
        ssh = self.deployment.live_image_ssh(staging=True)
        hosts = {host.id: host for host in self.deployment.hosts()}
        for host_id, directories in recorded["hosts"].items():
            if host_id not in hosts:
                return None
            for directory, status in directories.items():
                found = json.loads(
                    ssh.run(
                        hosts[host_id],
                        "model",
                        "read the staged checkpoint's file status",
                        _MODEL_HOST,
                        feed=_sends(
                            model_fetch.request("status", directory, recorded["tree_sha256"])
                        ),
                    )
                )
                if found["status_sha256"] != status:
                    return None
        return recorded

    def host_images_now(self, instance: str, recorded: Any) -> Any:
        """Return `recorded` when every recorded release image still exists on the host."""
        ids = " ".join(shlex.quote(image) for image in recorded["images"].values())
        output = self.deployment.live_ssh(instance).run(
            self.deployment.host(recorded["host"]),
            "images",
            "read the release images",
            f"for id in {ids}; do docker image inspect --format '{{{{.Id}}}}' \"$id\" "
            f"2> /dev/null || {{ {remote.REQUIRE_DOCKER}; echo missing; }}; done",
        )
        found = output.split()
        return recorded if found == list(recorded["images"].values()) else None
