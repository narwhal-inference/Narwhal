"""Rolling engine-image and Narwhal release upgrades on SSH hosts (`narwhal deploy roll`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import re
import shlex
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from narwhal.contracts import canonical_digest
from narwhal.files import digest as file_digest
from narwhal.files import replace_private, write_private

from ... import command_results as results
from ...backends import DEFAULT_BACKEND
from ...backends import load as load_backend
from ...config import EngineContract, EngineSpec
from ...config.model import attested_contract_fields
from ...engines.attestation import AttestationDocument
from ...engines.builds import NEXT, build_problem
from ...engines.validation import validation_pairs
from ...fleet import actions
from ...fleet import cli as fleet_cli
from ...fleet import record as action_record
from ...fleet.routers import NoController, RouterClient
from ...profiling import store as profile_store
from ...profiling.calibration import (
    promote_build_evidence,
    remove_build_evidence,
    write_build_evidence,
)
from ...runtime.control_token import ROUTER_TOKEN_ENV, headers, read_token
from ...terminal.activity_view import notify_completion
from ...types import Role
from .. import engine_rollout as _engine_rollout
from .. import remote
from ..attestation_contract.capture import PUBLISHED
from ..capacity import cache_groups
from ..kubernetes.fleet import MAX_DEADLINE_SECONDS
from ..launch_engine.backend import cache_capture, launcher
from ..pipeline import progress, run_record, supervision, target_stages
from ..pipeline.command_rows import default_run, invalid
from ..pipeline.commands import RemoteError, RemoteTimeout, stage_limit
from ..pipeline.deploy_graph import ROUTER
from ..pipeline.run_record import PASSED, key
from ..pipeline.runner.contract import Decision, check_directory
from ..provision import discovery, images
from ..spec import fleet_spec, router_settings
from ..spec.hosts import SSH, Host
from ..spec.inputs import RELEASE, InputError, node_number, settings
from ..spec.role_env import (
    ATTESTATION_KEY_PATH,
    env_file,
    helpers,
    read_environment,
    write_environment,
)
from . import inputs as ssh_inputs
from . import release_rollout
from .target import deployment as stage_run
from .target.engines import START_MARGIN_SECONDS

DEFAULT_DEADLINE_S = 300.0
DEFAULT_TIMEOUT_S = 600.0
MIN_ROLL_ENGINES = _engine_rollout.MIN_ROLL_ENGINES
MIN_STOP_AFTER = 2
READMIT_POLL_S = 1.0
PROMOTED_FILE = "promoted.json"
IN_PROGRESS_FILE = "in_progress.json"
_ENV_REF = re.compile(r"\$\{([^}]+)\}")
_NODE_IMAGE = re.compile(r"NARWHAL_NODE_[0-9]+_ENGINE_IMAGE")
_PUBLISHED_ATTEMPT = (
    "import sys; from pathlib import Path; "
    "from narwhal.deployment.attestation_contract.capture import published_attempt; "
    "print(published_attempt(Path(sys.argv[1])))"
)
_SSH_ERRORS = (
    remote.StepFailed,
    RemoteError,
    RemoteTimeout,
    supervision.SupervisionError,
    OSError,
    ValueError,
)


RollGateError = _engine_rollout.RollGateError


class RollTransportError(RuntimeError):
    """Router or SSH reachability failure during `narwhal deploy roll`."""


@dataclasses.dataclass(frozen=True)
class CandidatePackage:
    """Inspected candidate engine image and derived per-host role files."""

    image: str
    image_id: str
    roles_dir: Path | None = None
    launches: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    observations: Mapping[str, Any] = dataclasses.field(default_factory=dict)


RollOrder = _engine_rollout.RollOrder


def _expand(raw: str, values: Mapping[str, str]) -> str:
    return _ENV_REF.sub(lambda match: values.get(match[1], match[0]), raw)


def _gate_failed(message: str, data: Mapping[str, Any] | None = None) -> int:
    if data is not None:
        results.set_data(dict(data))
    results.record_error("gate_failed", message, stage="roll")
    results.set_status("failed_gate")
    if not results.json_mode():
        print(f"narwhal: deploy roll: {message}", file=sys.stderr)
    return 1


def _operation_failed(message: str, data: Mapping[str, Any] | None = None) -> int:
    if data is not None:
        results.set_data(dict(data))
    results.record_error("operation_failed", message, stage="roll")
    results.set_status("error")
    if not results.json_mode():
        print(f"narwhal: deploy roll: {message}", file=sys.stderr)
    return 4


@contextlib.contextmanager
def open_router_client(
    stage_env: Mapping[str, str],
    urls: Sequence[str],
    token: str,
    timeout_s: float,
    logs: Path,
) -> Iterator[RouterClient]:
    """Forward SSH sockets to the fleet's routers and yield a `RouterClient`."""
    try:
        with fleet_cli.forwarded(stage_env, logs) as reach:
            yield RouterClient(
                urls,
                timeout_s=timeout_s,
                headers=headers(token),
                sockets=reach.sockets,
            )
    except fleet_cli.Unreachable as error:
        raise RollTransportError(str(error)) from None


def _check_only_image_changed(
    directory: Path,
    record: Mapping[str, Any],
    env: Mapping[str, str],
    discover_dir: Path,
    engine_roles: Sequence[str],
) -> str:
    """Verify that only `spec.engines.image` changed, and return the previous image."""
    secret = run_record.find_salt(directory)
    if secret is None:
        raise ValueError(f"{directory} has no run salt; run narwhal deploy run first")
    current_inputs = ssh_inputs.inputs(env)
    recorded_inputs = record.get("inputs") or {}
    changed = [
        name
        for name, item in current_inputs.items()
        if name not in ("discovery", "trial")
        and name in recorded_inputs
        and recorded_inputs[name].get("digest") != run_record.keyed(secret, item.digest)
    ]
    if changed:
        raise RollGateError(
            "only spec.engines.image may change for narwhal deploy roll, and "
            f"{', '.join(sorted(changed))} changed; run narwhal deploy run instead"
        )
    wanted_images = {
        discovery.value(env, node_number(role), "ENGINE_IMAGE") for role in engine_roles
    }
    if len(wanted_images) != 1 or any(_NODE_IMAGE.fullmatch(k) for k in env):
        raise RollGateError(
            "only spec.engines.image may change for narwhal deploy roll; set one fleet-wide "
            "spec.engines.image"
        )
    inputs_file = discover_dir / "discovery" / f"{engine_roles[0]}-inputs.json"
    orig_image = str(stage_run.read_json(inputs_file)["image"])
    restored_env = {**env, "NARWHAL_ENGINE_IMAGE": orig_image}
    restored_discovery = ssh_inputs.inputs(restored_env)["discovery"]
    expected = (recorded_inputs.get("discovery") or {}).get("digest")
    if expected is not None and run_record.keyed(secret, restored_discovery.digest) != expected:
        raise RollGateError(
            "only spec.engines.image may change for narwhal deploy roll; run narwhal deploy run "
            "to apply other engine or launch changes"
        )
    return orig_image


def _previous_image(directory: Path, orig_image: str, current_contract: EngineContract) -> str:
    promoted_path = directory / "roll" / "promoted.json"
    if promoted_path.is_file():
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            promoted = stage_run.read_json(promoted_path)
            if promoted.get("contract_fingerprint") == current_contract.fingerprint():
                return str(promoted["image"])
    return orig_image


def _check_colocated_peer_release(
    deployment: stage_run.Deployment, roles_dir: Path, backend_name: str
) -> None:
    """Reject colocated SSH hosts whose launch settings retain a stopped peer's GPU memory."""
    engine_launcher = launcher(backend_name)
    for host in deployment.hosts():
        engine_roles = [role for role in host.roles if role.startswith("engine-")]
        if len(engine_roles) < 2:
            continue
        for role in engine_roles:
            launch_path = roles_dir / host.id / f"engine-launch.{role}.json"
            if launch_path.is_file():
                record = stage_run.read_json(launch_path)
                if problem := engine_launcher.colocated_roll_problem(host.id, record):
                    raise RollGateError(problem)
            with contextlib.suppress(stage_run.Unpassed, OSError, ValueError):
                checked_path = deployment.recorded("engine-check", role) / "checked.json"
                if (
                    checked_path.is_file()
                    and stage_run.read_json(checked_path).get("peer_release") is False
                ):
                    raise RollGateError(
                        f"colocated engines on {host.id} do not release a stopped CUDA IPC "
                        "peer's GPU memory (UCX 1.22 or later with UCX_CUDA_IPC_CACHE=n is "
                        "required); set UCX_CUDA_IPC_CACHE to n in the spec.engines.launch entry "
                        "NARWHAL_ENGINE_ENV and run narwhal deploy run before rolling"
                    )


_steps_preserve_split_pair = _engine_rollout.steps_preserve_split_pair
_order_remaining_current = _engine_rollout.order_remaining_current
_plan_fresh_order = _engine_rollout.plan_fresh_order
_plan_resumed_order = _engine_rollout.plan_resumed_order


class SSHHostDriver:
    """Remote SSH engine-host and router-host operations for `narwhal deploy roll`."""

    def __init__(
        self,
        deployment: stage_run.Deployment,
        record: Mapping[str, Any],
        stage_env: Mapping[str, str],
        remote_dir: str,
        roll_dir: Path,
        attempt_id: str,
        specs_by_id: Mapping[str, EngineSpec],
        loaded_fleet: Mapping[str, Any],
        *,
        discovery_input: Mapping[str, Any] | None = None,
        images_dirs: Mapping[str, Path] | None = None,
    ) -> None:
        self.deployment = deployment
        self.record = record
        self.stage_env = dict(stage_env)
        self.remote_dir = remote_dir
        self.roll_dir = roll_dir
        self.attempt_id = attempt_id
        self.specs_by_id = dict(specs_by_id)
        self.loaded_fleet = dict(loaded_fleet)
        self._images_dirs = dict(images_dirs) if images_dirs else {}
        self.run_id = str(record["run_id"])
        self.hosts = deployment.hosts()
        self.ssh = SSH(self.stage_env, roll_dir / "logs")
        self.limits_dir = deployment.recorded("fleet-limits")
        limits_rel = self.limits_dir.relative_to(deployment.directory)
        self.remote_limits = f"runs/deploy/{self.run_id}/{limits_rel}"
        self.remote_roll = f"runs/deploy/{self.run_id}/roll/attempt-{attempt_id}"
        backend_name = (
            (loaded_fleet.get("engine") or {}).get("backend")
            or stage_env.get("NARWHAL_ENGINE_BACKEND")
            or DEFAULT_BACKEND
        )
        self.backend_name = str(backend_name)
        loaded_backend = load_backend(self.backend_name)
        connector = (loaded_fleet.get("engine") or {}).get(
            "connector"
        ) or loaded_backend.default_connector
        self._switcher = loaded_backend.role_switcher(connector)
        self._concurrent = loaded_backend.connector(connector).concurrent
        self._captures_cache = cache_capture(launcher(backend_name)) is not None
        self._measured_files: list[str] = []
        self._profile_step = 0
        self._base_initialized = False
        self._current_fp = "current"
        self._rolled_roles: dict[str, dict[str, Any]] = {}
        self._candidate_meta: dict[str, str] = {}
        self._last_boot: dict[str, dict[str, Any]] = {}
        self._active_image_id: str | None = None
        if discovery_input is not None:
            self._discovery_input: dict[str, Any] | None = dict(discovery_input)
        else:
            try:
                disc = ssh_inputs.inputs(deployment.env)["discovery"]
                self._discovery_input = {
                    "digest": disc.digest,
                    "source": disc.source,
                    "instances": dict(disc.instances),
                }
            except (InputError, KeyError, ValueError, OSError):
                self._discovery_input = None

    def _promoted_path(self) -> Path:
        return self.deployment.directory / "roll" / PROMOTED_FILE

    def _in_progress_path(self) -> Path:
        return self.deployment.directory / "roll" / IN_PROGRESS_FILE

    def _load_in_progress(self, image_id: str) -> dict[str, dict[str, Any]]:
        path = self._in_progress_path()
        if not path.is_file():
            return {}
        try:
            doc = stage_run.read_json(path)
        except (OSError, ValueError):
            return {}
        if not isinstance(doc, Mapping) or doc.get("image_id") != image_id:
            return {}
        engines = doc.get("engines")
        if not isinstance(engines, Mapping):
            return {}
        return {
            str(role): dict(info) for role, info in engines.items() if isinstance(info, Mapping)
        }

    def _save_in_progress(self, image_id: str, engines: Mapping[str, Any]) -> None:
        path = self._in_progress_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {"image_id": image_id, "engines": dict(engines)}
        replace_private(path, (json.dumps(payload, indent=2) + "\n").encode())

    @property
    def engine_held(self) -> bool:
        """True when each engine holds its own role state."""
        return self._switcher.engine_held

    @property
    def first_token_timeout_s(self) -> float:
        """First-token timeout in seconds from the router's fleet file."""
        return float((self.loaded_fleet.get("engine") or {})["first_token_timeout_s"])

    def _role_of(self, iid: str) -> str:
        return f"engine-{int(iid.removeprefix('n'))}"

    def _router_hosts(self) -> list[Host]:
        return [
            self.deployment.host(host_id)
            for host_id in stage_run.Topology(self.deployment).instances(ROUTER)
        ]

    def _primary_host(self) -> Host:
        return self.deployment.host(self.deployment.primary())

    def _container(self, host: Host, *, gpus: str | None = None) -> remote.Container:
        if host.id in self._images_dirs:
            return self.deployment.container(
                self._images_dirs[host.id], self.remote_dir, host, gpus=gpus
            )
        return self.deployment.live_container(host, gpus=gpus)

    def _image_shell(self, *, gpus: str | None = None) -> remote.ImageShell:
        return remote.ImageShell(
            self.ssh,
            lambda host: self._container(host, gpus=gpus),
        )

    def _run_host_step(
        self,
        host: Host,
        role: str | None,
        operation: str,
        command: str,
        out_dir: Path,
        *,
        stage: str = "roll",
        returns: Mapping[str, str] | None = None,
        on_failure: str = "",
        gpus: str | None = None,
    ) -> str:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        grouped = f"{{ {command}; }}"
        return remote.run(
            self.ssh,
            remote.Step(
                host,
                stage,
                operation,
                self.remote_dir,
                role,
                grouped,
                None,
                returns,
                on_failure,
                self._container(host, gpus=gpus),
            ),
            out_dir,
        )

    def prepare_candidate(self, new_image: str) -> CandidatePackage:
        """Pull and inspect `new_image` on engine hosts and run a pre-drain runtime check."""
        try:
            engine_hosts = [h for h in self.hosts if any(r.startswith("engine-") for r in h.roles)]
            quoted = shlex.quote(new_image)
            pull_cmd = (
                "set -eu\n"
                f"if ! id=$(docker image inspect --format '{{{{.Id}}}}' {quoted} "
                "2>/dev/null); then\n"
                f"  docker pull --quiet {quoted} >/dev/null\n"
                f"  id=$(docker image inspect --format '{{{{.Id}}}}' {quoted})\n"
                "fi\n"
                "printf '%s\\n' \"$id\"\n"
            )
            pulled_ids: set[str] = set()
            for host in engine_hosts:
                image_id = self.ssh.run(
                    host, "images", "pull the next engine image", pull_cmd
                ).strip()
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                    raise RollGateError(f"{host.id}: docker reported invalid image ID {image_id!r}")
                pulled_ids.add(image_id)
            if len(pulled_ids) != 1:
                raise RollGateError(
                    "engine hosts resolved different image IDs for spec.engines.image"
                )
            image_id = next(iter(pulled_ids))

            discover_dir = self.deployment.recorded("discover")
            cand_disc = self.roll_dir / "discovery"
            cand_disc.mkdir(mode=0o700, parents=True, exist_ok=True)
            shell = self._image_shell(gpus="auto")
            observations: dict[str, Any] = {}
            probe_cache: dict[tuple[str, str], dict[str, Any]] = {}
            for role in self.deployment.engines():
                host = self.deployment.owner(role)
                prev_inputs = stage_run.read_json(
                    discover_dir / "discovery" / f"{role}-inputs.json"
                )
                prev_obs = stage_run.read_json(discover_dir / "discovery" / f"{role}.json")
                probe_inputs = {**prev_inputs, "image": new_image}
                payload = cand_disc / f"{role}-inputs.json"
                write_private(payload, json.dumps(probe_inputs).encode())
                cache_key = (host.id, canonical_digest(probe_inputs))
                if cache_key not in probe_cache:
                    probe_cache[cache_key] = json.loads(
                        shell.run(
                            host,
                            "discover",
                            f"inspect {role} candidate image",
                            "python3 -c " + shlex.quote(discovery.PROBE),
                            payload=payload,
                        )
                    )
                observed = dict(probe_cache[cache_key])
                if observed.get("model_sha256") != prev_obs.get("model_sha256"):
                    raise RollGateError(
                        f"{role}: model config.json on {host.id} changed since discover"
                    )
                for copied in (
                    "model_tree_sha256",
                    "model_file_count",
                    "model_file",
                    "model_file_sha256",
                ):
                    if copied in prev_obs:
                        observed[copied] = prev_obs[copied]
                write_private(
                    cand_disc / f"{role}.json", (json.dumps(observed, indent=2) + "\n").encode()
                )
                observations[role] = observed

            cand_env = {**self.stage_env, "NARWHAL_ENGINE_IMAGE": new_image}
            try:
                fleet_doc, launches_doc, _, derived = discovery.build_records(
                    self.hosts, cand_env, observations, cand_disc
                )
            except ValueError as error:
                raise RollGateError(fleet_spec.terms(str(error))) from None

            cand_cfg = self.roll_dir / "config"
            cand_cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
            fleet_doc.setdefault("engine", {})["attestation_key_path"] = ATTESTATION_KEY_PATH
            write_private(
                cand_cfg / "fleet.json", (json.dumps(fleet_doc, indent=2) + "\n").encode()
            )
            write_private(
                cand_cfg / "engine-launch.local.json",
                (json.dumps(launches_doc, indent=2) + "\n").encode(),
            )
            write_private(
                cand_cfg / "hosts.local.json",
                (discover_dir / "config" / "hosts.local.json").read_bytes(),
            )
            write_environment(cand_cfg / "deployment.env", derived)
            for copied_name in ("manifest.json", "topology.json"):
                src = discover_dir / "discovery" / copied_name
                if src.is_file():
                    replace_private(cand_disc / copied_name, src.read_bytes())
            cand_stage_env = {
                **cand_env,
                **derived,
                "NARWHAL_HOSTS": str(cand_cfg / "hosts.local.json"),
                "NARWHAL_FLEET": str(cand_cfg / "fleet.json"),
                "NARWHAL_LAUNCH_CONFIG": str(cand_cfg / "engine-launch.local.json"),
            }
            cand_roles = self.roll_dir / "roles"
            images.write_roles(self.hosts, cand_stage_env, cand_roles, self.stage_env[RELEASE[1]])
            if self.roll_dir.is_relative_to(self.deployment.directory):
                self._candidate_meta = {
                    "attempt_id": self.attempt_id,
                    "roll_dir": str(self.roll_dir.relative_to(self.deployment.directory)),
                    "config_dir": str(cand_cfg.relative_to(self.deployment.directory)),
                    "discovery_dir": str(cand_disc.relative_to(self.deployment.directory)),
                    "roles_dir": str(cand_roles.relative_to(self.deployment.directory)),
                }

            colocated_roles = [
                role
                for host in engine_hosts
                if sum(r.startswith("engine-") for r in host.roles) >= 2
                for role in host.roles
                if role.startswith("engine-")
            ]
            first_role = colocated_roles[0] if colocated_roles else self.deployment.engines()[0]
            first_host = self.deployment.owner(first_role)
            staging = f"{self.remote_roll}/precheck/{first_role}"
            for name in (f".env.{first_role}", f"engine-launch.{first_role}.json"):
                remote.replace(
                    self.ssh,
                    first_host,
                    "roles",
                    cand_roles / first_host.id / name,
                    f"{self.remote_dir}/{staging}/{name}",
                )
            for helper in helpers(launcher(self.backend_name)):
                remote.replace(
                    self.ssh,
                    first_host,
                    "roles",
                    cand_roles / first_host.id / helper.name,
                    f"{self.remote_dir}/{images.target(helper.name)}",
                )
            cfg_path = shlex.quote(f"{staging}/engine-launch.{first_role}.json")
            precheck_cmd = (
                f"set +x && . ./{shlex.quote(staging)}/.env.{first_role} && "
                f"NARWHAL_ENGINE_LAUNCH_CONFIG={cfg_path} "
                f"narwhal-engine prepare --out {shlex.quote(f'{staging}/launch')} && "
                f"narwhal-engine check --run {shlex.quote(f'{staging}/launch')}"
            )
            self._run_host_step(
                first_host,
                None,
                f"precheck {first_role} candidate image",
                precheck_cmd,
                self.roll_dir / "precheck",
                stage="engine-check",
                returns={"checked.json": f"{staging}/launch/checked.json"},
            )
            checked_file = self.roll_dir / "precheck" / "checked.json"
            if (
                checked_file.is_file()
                and colocated_roles
                and stage_run.read_json(checked_file).get("peer_release") is False
            ):
                raise RollGateError(
                    f"{first_role}: candidate image {new_image} does not release a stopped CUDA "
                    "IPC peer's GPU memory (UCX 1.22 or later with UCX_CUDA_IPC_CACHE=n is "
                    "required)"
                )
        except RollGateError:
            raise
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None

        return CandidatePackage(
            image=new_image,
            image_id=image_id,
            roles_dir=cand_roles,
            launches=launches_doc["engines"],
            observations=observations,
        )

    def snapshot_router_files(self) -> dict[str, bytes]:
        """Read and return the current router profile and calibration file bytes."""
        names = ("profiles.json", "profiles.samples.json", "first-token-calibration.json")
        return {name: (self.limits_dir / name).read_bytes() for name in names}

    def restore_router_files(self, snapshot: Mapping[str, bytes]) -> None:
        """Restore the local and router-host profile and calibration files."""
        for name, content in snapshot.items():
            local = self.limits_dir / name
            replace_private(local, content)
            for router_host in self._router_hosts():
                remote.replace(
                    self.ssh,
                    router_host,
                    "fleet-limits",
                    local,
                    f"{self.remote_dir}/{self.remote_limits}/{name}",
                )

    def promote_router_files(
        self, next_contract: EngineContract, new_image: str, image_id: str
    ) -> None:
        """Promote the next build in local and router-host calibration and fleet files."""
        try:
            cal_target = self.limits_dir / "first-token-calibration.json"
            if cal_target.is_file():
                promote_build_evidence(cal_target, next_contract.fingerprint())
            fleet_target = self.limits_dir / "fleet.json"
            fleet_doc = stage_run.read_json(fleet_target)
            fleet_doc["engine_contract"] = next_contract.fields()
            replace_private(fleet_target, (json.dumps(fleet_doc, indent=2) + "\n").encode())
            self.loaded_fleet = fleet_doc
            cand_roles = self.roll_dir / "roles"
            for router_host in self._router_hosts():
                for name, local in (
                    ("first-token-calibration.json", cal_target),
                    ("fleet.json", fleet_target),
                ):
                    if local.is_file():
                        remote.replace(
                            self.ssh,
                            router_host,
                            "fleet-limits",
                            local,
                            f"{self.remote_dir}/{self.remote_limits}/{name}",
                        )
                host_roles = cand_roles / router_host.id
                for src_name, dest_rel in (
                    ("fleet.local.json", "runs/deployment/fleet.json"),
                    ("profiling-limits.json", "runs/deployment/profiling-limits.json"),
                ):
                    src = host_roles / src_name
                    if src.is_file():
                        remote.replace(
                            self.ssh,
                            router_host,
                            "roles",
                            src,
                            f"{self.remote_dir}/{dest_rel}",
                        )
            merged_engines = self._load_in_progress(image_id)
            merged_engines.update(self._rolled_roles)
            promoted_meta = self._promoted_path()
            promoted_meta.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            promoted_doc: dict[str, Any] = {
                "image": new_image,
                "image_id": image_id,
                "contract_fingerprint": next_contract.fingerprint(),
                "contract": next_contract.fields(),
                "limits_dir": (
                    str(self.limits_dir.relative_to(self.deployment.directory))
                    if self.limits_dir.is_relative_to(self.deployment.directory)
                    else str(self.limits_dir)
                ),
            }
            if self._discovery_input is not None:
                promoted_doc["discovery_input"] = dict(self._discovery_input)
            if self._candidate_meta:
                promoted_doc["candidate"] = dict(self._candidate_meta)
            if merged_engines:
                promoted_doc["engines"] = merged_engines
            replace_private(
                promoted_meta,
                (json.dumps(promoted_doc, indent=2) + "\n").encode(),
            )
            self._in_progress_path().unlink(missing_ok=True)
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None

    def _stop_role_processes(self, role: str, host: Host) -> None:
        node = node_number(role)
        sidecar = f"sidecar-{node}"
        units = self.deployment.supervised.supervisor(self.ssh, host, "sidecar-start", self.run_id)
        units.discard(sidecar)
        self.deployment.teardown.remove_launched(
            self.ssh, host, self.remote_dir, self.record, role, remove=True
        )

    def _backup_role_files(self, role: str, host: Host, current_fp: str) -> None:
        backup = f"runs/deploy/{self.run_id}/roll/backup-{current_fp}/{role}"
        role_env_rel = env_file(role)
        launch_cfg_rel = f"config/engine-launch.{role}.json"
        saved_launch = shlex.quote(f"{backup}/engine-launch.{role}.json")
        script = (
            f"cd {shlex.quote(self.remote_dir)} && umask 077 && "
            f"if ! test -f {shlex.quote(backup)}/saved; then "
            f"mkdir -p {shlex.quote(backup)} && "
            f"cp -f {shlex.quote(role_env_rel)} {shlex.quote(f'{backup}/.env.{role}')} && "
            f"cp -f {shlex.quote(launch_cfg_rel)} {saved_launch} && "
            f": > {shlex.quote(backup)}/saved; fi && "
            f"cat {shlex.quote(f'{backup}/.env.{role}')}"
        )
        saved_env_text = self.ssh.run(host, "roles", f"back up {role} files", script)
        if saved_env_text.strip():
            backup_root = self.deployment.directory / "roll" / f"backup-{current_fp}"
            local_backup = backup_root / host.id / f".env.{role}"
            local_backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            replace_private(local_backup, saved_env_text.encode())

    def _restore_role_files(self, role: str, host: Host, current_fp: str) -> dict[str, str]:
        backup = f"runs/deploy/{self.run_id}/roll/backup-{current_fp}/{role}"
        role_env_rel = env_file(role)
        launch_cfg_rel = f"config/engine-launch.{role}.json"
        saved_launch = shlex.quote(f"{backup}/engine-launch.{role}.json")
        script = (
            f"cd {shlex.quote(self.remote_dir)} && "
            f"cp -f {shlex.quote(f'{backup}/.env.{role}')} {shlex.quote(role_env_rel)} && "
            f"cp -f {saved_launch} {shlex.quote(launch_cfg_rel)}"
        )
        self.ssh.run(host, "roles", f"restore {role} files", script)
        local_backup = (
            self.deployment.directory / "roll" / f"backup-{current_fp}" / host.id / f".env.{role}"
        )
        if local_backup.is_file():
            return read_environment(local_backup)
        _, _, roles_dir = self.deployment.recorded_package()
        return self.deployment.role_env(roles_dir, role)

    def _start_sidecar(
        self, role: str, host: Host, launch_rel: str, env_values: Mapping[str, str]
    ) -> dict[str, Any] | None:
        node = node_number(role)
        name = f"sidecar-{node}"
        url = env_values.get(f"NARWHAL_NODE_{node}_ATTESTATION_URL", "")
        if not url:
            raise RollGateError(f"{role}: missing attestation URL in role environment")
        units = self.deployment.supervised.supervisor(self.ssh, host, "sidecar-start", self.run_id)
        home = self.deployment.supervised.home(self.ssh, host, "sidecar-start")
        root = f"{home}/{self.remote_dir}"
        work = f"{root}/{self.remote_roll}/sidecars/{role}"
        credential_root = f"{root}/{remote.CREDENTIAL_ROOT}"
        hidden = remote.hidden_directories(root, self.run_id)
        self.ssh.run(
            host,
            "sidecar-start",
            "create sidecar directory",
            f"(umask 077 && mkdir -p {shlex.join([work, *hidden])})",
        )
        container = self._container(host)
        environment_file = f"{work}/{name}.env"
        credential_directory = f"{credential_root}/{name}"
        secret_names = set()
        if (self.loaded_fleet.get("engine") or {}).get("engine_api_key_env"):
            secret_names.add(str(self.loaded_fleet["engine"]["engine_api_key_env"]))
        secret_names.add(ROUTER_TOKEN_ENV)
        credentials = {k: v for k, v in env_values.items() if k in secret_names}
        argv = (
            "python",
            "-m",
            "narwhal.deployment.attestation_contract.cli",
            "serve",
            "--run",
            f"{root}/{launch_rel}",
            "--key-file",
            f"{root}/{ATTESTATION_KEY_PATH}",
        )
        command = remote.supervised_argv(
            container,
            units.name(name),
            self.run_id,
            argv,
            home,
            environment_file,
            supervision.STOP_GRACE_SECONDS,
            hidden,
            credential_directory,
            [k for k, v in credentials.items() if v],
            (f"{root}/{launch_rel}",),
        )
        spec = supervision.ProcessSpec(
            name,
            command,
            Path(root),
            Path(f"{work}/{name}.log"),
            {k: v for k, v in env_values.items() if k not in secret_names},
            supervision.STOP_GRACE_SECONDS,
            credentials,
        )
        started = units.start(
            spec,
            environment_file=environment_file,
            credential_directory=credential_directory,
        )
        shell = self._image_shell()
        self.deployment.supervised.wait(
            shell, host, "sidecar-start", url, stage_run.HEALTH_SECONDS, self.remote_dir
        )
        if started is not None and hasattr(started, "record"):
            return {"host": host.id, **started.record()}
        return None

    def _boot_role(
        self,
        role: str,
        host: Host,
        tag: str,
        env_values: Mapping[str, str],
        *,
        candidate: CandidatePackage | None = None,
    ) -> AttestationDocument:
        launch_rel = (
            f"{images.launches(self.run_id, role)}/attempt-roll-{self.attempt_id}-{tag}/launch"
        )
        work_rel = f"{self.remote_roll}/engines/{role}-{tag}"
        local_dir = self.roll_dir / "engines" / f"{role}-{tag}"
        ready_s = max(1, int(stage_limit(self.stage_env, "engine-start")) - START_MARGIN_SECONDS)
        quoted_launch = shlex.quote(launch_rel)
        quoted_work = shlex.quote(work_rel)

        self._run_host_step(
            host,
            role,
            f"prepare and check {role}",
            f"narwhal-engine prepare --out {quoted_launch} && "
            f"narwhal-engine check --run {quoted_launch}",
            local_dir / "prepare",
            stage="engine-check",
            returns={
                "launch.json": f"{launch_rel}/launch.json",
                "checked.json": f"{launch_rel}/checked.json",
            },
        )
        cleanup = (
            f"if test -e {quoted_launch}/container.id; then "
            f"cid=$(cat {quoted_launch}/container.id); "
            f"mkdir -p {quoted_work}; "
            f"narwhal-engine logs --run {quoted_launch} > {quoted_work}/engine.log 2>&1 || true; "
            f'docker rm --force "$cid" > /dev/null 2>&1 || true; fi'
        )
        self._run_host_step(
            host,
            role,
            f"start and probe {role}",
            f"narwhal-engine start --run {quoted_launch} --ready-seconds {ready_s} "
            "--replace-unrecorded && "
            f"narwhal-engine probe --run {quoted_launch} --out {quoted_work}/probe",
            local_dir / "start",
            stage="engine-start",
            returns={"container-start.json": f"{launch_rel}/container-start.json"},
            on_failure=cleanup,
        )
        if self._captures_cache:
            self._run_host_step(
                host,
                role,
                f"capture {role} cache layout",
                f"narwhal-engine capture-cache --run {quoted_launch}",
                local_dir / "cache",
                stage="cache-capture",
                returns={"cache-layout.json": f"{launch_rel}/cache-layout.json"},
            )
            if candidate is not None and candidate.roles_dir is not None:
                self._check_cache_geometry(
                    role,
                    host,
                    local_dir / "cache" / "cache-layout.json",
                    candidate,
                )
        cli = "python -m narwhal.deployment.attestation_contract.cli"
        published = f'"$(python -c {shlex.quote(_PUBLISHED_ATTEMPT)} {quoted_launch})"'
        self._run_host_step(
            host,
            role,
            f"capture {role} attestation",
            f"{cli} capture --run {quoted_launch} && mkdir -p {quoted_work} && "
            f"cp -R {published} {quoted_work}/attestation",
            local_dir / "attest",
            stage="attest-capture",
            returns={
                PUBLISHED: f"{launch_rel}/{PUBLISHED}",
                "attestation/": f"{work_rel}/attestation",
            },
        )
        doc = AttestationDocument.load(
            local_dir / "attest" / "attestation" / "engine-attestation.json"
        )
        sidecar_identity = self._start_sidecar(role, host, launch_rel, env_values)
        self._run_host_step(
            host,
            role,
            f"verify {role} sidecar",
            f"{cli} verify --run {quoted_launch}",
            local_dir / "verify",
            stage="sidecar-verify",
        )
        start_doc = stage_run.read_json(local_dir / "start" / "container-start.json")
        engine_identity = {
            "host": host.id,
            "container_id": start_doc["container_id"],
            "started_at": start_doc["started_at"],
        }
        attest_path = local_dir / "attest" / "attestation" / "engine-attestation.json"
        attest_products = (
            dict(target_stages.attestation_outcome(attest_path, role).products)
            if doc.launch is not None
            else None
        )
        cache_file = local_dir / "cache" / "cache-layout.json"
        cache_geom = (
            cache_groups.geometry_digest(cache_file)
            if self._captures_cache and cache_file.is_file()
            else None
        )
        rel_local = (
            str(local_dir.relative_to(self.deployment.directory))
            if local_dir.is_relative_to(self.deployment.directory)
            else str(local_dir)
        )
        self._last_boot[role] = {
            "host": host.id,
            "launch_rel": launch_rel,
            "local_dir": rel_local,
            "plan_sha256": file_digest(local_dir / "prepare" / "launch.json"),
            "engine_identity": engine_identity,
            "sidecar_identity": sidecar_identity,
            "cache_geometry": cache_geom,
            "attestation_products": attest_products,
        }
        return doc

    def _check_cache_geometry(
        self,
        role: str,
        host: Host,
        layout_path: Path,
        candidate: CandidatePackage,
    ) -> None:
        if key("cache-groups", "") not in self.record["stages"]:
            return
        groups_entry = self.record["stages"][key("cache-groups", "")]
        if groups_entry["status"] != PASSED:
            return
        recorded_groups = stage_run.read_json(
            self.deployment.directory / groups_entry["directory"] / cache_groups.EVIDENCE
        )
        prev_geom = ((recorded_groups.get("engines") or {}).get(role) or {}).get("geometry")
        if not isinstance(prev_geom, dict) or prev_geom.get("kind") != cache_groups.CACHE_LAYOUT:
            return
        assert candidate.roles_dir is not None
        launch_file = candidate.roles_dir / host.id / f"engine-launch.{role}.json"
        launch_doc = candidate.launches[role]
        obs = candidate.observations[role]
        inputs = {
            "image_id": obs["image_id"],
            "model_config_sha256": obs["model_sha256"],
            "accelerator": launch_doc["accelerator"],
            "tensor_parallel_size": launch_doc["tensor_parallel_size"],
            **(
                {"data_parallel_size": launch_doc["data_parallel_size"]}
                if launch_doc.get("data_parallel_size", 1) != 1
                else {}
            ),
            "gpu_visibility_env": launch_doc["gpu_visibility_env"],
            "runtime": launch_doc["runtime"],
            "transport": launch_doc["transfer"]["transport"],
        }
        new_geom = cache_groups.layout_geometry(
            role,
            stage_run.read_json(layout_path),
            inputs,
            file_digest(launch_file),
        )
        if new_geom != prev_geom:
            raise RollGateError(
                f"{role}: captured KV cache layout geometry differs from the running fleet"
            )

    def relaunch_engine(
        self,
        iid: str,
        *,
        candidate: CandidatePackage,
        current_contract: EngineContract,
        expected_next: EngineContract | None,
    ) -> EngineContract:
        """Stop an engine outside membership, start the candidate image, and check its contract."""
        assert candidate.roles_dir is not None
        role = self._role_of(iid)
        host = self.deployment.owner(role)
        self._current_fp = current_contract.fingerprint()
        self._promoted_path().unlink(missing_ok=True)
        self._active_image_id = candidate.image_id
        merged = self._load_in_progress(candidate.image_id)
        merged.update(self._rolled_roles)
        self._save_in_progress(candidate.image_id, merged)
        try:
            self._stop_role_processes(role, host)
            self._backup_role_files(role, host, self._current_fp)
            for name in (f".env.{role}", f"engine-launch.{role}.json"):
                remote.replace(
                    self.ssh,
                    host,
                    "roles",
                    candidate.roles_dir / host.id / name,
                    f"{self.remote_dir}/{images.target(name)}",
                )
            env_values = read_environment(candidate.roles_dir / host.id / f".env.{role}")
            doc = self._boot_role(
                role,
                host,
                f"next-{uuid.uuid4().hex[:6]}",
                env_values,
                candidate=candidate,
            )
        except RollGateError:
            raise
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None
        attested = attested_contract_fields(self.backend_name or "")
        if problem := build_problem(current_contract, doc.contract, attested):
            raise RollGateError(f"{iid}: {problem}")
        if expected_next is not None and doc.contract != expected_next:
            raise RollGateError(
                f"{iid} attests build {doc.contract.fingerprint()}, "
                f"expected {expected_next.fingerprint()}"
            )
        if role in self._last_boot:
            self._rolled_roles[role] = dict(self._last_boot[role])
            merged = self._load_in_progress(candidate.image_id)
            merged.update(self._rolled_roles)
            self._save_in_progress(candidate.image_id, merged)
        return doc.contract

    def rollback_engine(self, iid: str) -> None:
        """Stop a candidate engine, restore its previous role files, and boot `current`."""
        role = self._role_of(iid)
        host = self.deployment.owner(role)
        self._rolled_roles.pop(role, None)
        if self._active_image_id is not None:
            merged = self._load_in_progress(self._active_image_id)
            if merged.pop(role, None) is not None:
                self._save_in_progress(self._active_image_id, merged)
        try:
            self._stop_role_processes(role, host)
            env_values = self._restore_role_files(role, host, self._current_fp)
            self._boot_role(role, host, f"rb-{uuid.uuid4().hex[:6]}", env_values)
        except RollGateError:
            raise
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None

    def stop_engine(self, iid: str) -> None:
        """Stop a failed engine and its sidecar without restarting it."""
        role = self._role_of(iid)
        host = self.deployment.owner(role)
        self._rolled_roles.pop(role, None)
        if self._active_image_id is not None:
            merged = self._load_in_progress(self._active_image_id)
            if merged.pop(role, None) is not None:
                self._save_in_progress(self._active_image_id, merged)
        with contextlib.suppress(*_SSH_ERRORS):
            self._stop_role_processes(role, host)

    def _ensure_base_profiles(self) -> None:
        if self._base_initialized:
            return
        primary = self._primary_host()
        base_dir = f"{self.remote_limits}/roll-{self.attempt_id}"
        base_profiles_name = f".base-profiles-roll-{self.attempt_id}.json"
        base_samples_name = f".base-profiles-roll-{self.attempt_id}.samples.json"
        base_profiles = f"{self.remote_limits}/{base_profiles_name}"
        base_samples = f"{self.remote_limits}/{base_samples_name}"
        script = (
            f"cd {shlex.quote(self.remote_dir)} && umask 077 && "
            f"mkdir -p {shlex.quote(base_dir)} && "
            f"cp -f {shlex.quote(f'{self.remote_limits}/profiles.json')} "
            f"{shlex.quote(base_profiles)} && "
            f"cp -f {shlex.quote(f'{self.remote_limits}/profiles.samples.json')} "
            f"{shlex.quote(base_samples)}"
        )
        self.ssh.run(primary, "fleet-limits", "save pre-roll profiles", script)
        (self.limits_dir / f"roll-{self.attempt_id}").mkdir(mode=0o700, parents=True, exist_ok=True)
        replace_private(
            self.limits_dir / base_profiles_name,
            (self.limits_dir / "profiles.json").read_bytes(),
        )
        replace_private(
            self.limits_dir / base_samples_name,
            (self.limits_dir / "profiles.samples.json").read_bytes(),
        )
        for host in self._router_hosts():
            if host.id != primary.id:
                for name in (base_profiles_name, base_samples_name):
                    remote.replace(
                        self.ssh,
                        host,
                        "fleet-limits",
                        self.limits_dir / name,
                        f"{self.remote_dir}/{self.remote_limits}/{name}",
                    )
        self._base_initialized = True

    def _subset_fleet_doc(
        self,
        specs: Sequence[EngineSpec],
        contract: EngineContract,
        *,
        profiles_path: str | None = None,
    ) -> dict[str, Any]:
        doc = json.loads(json.dumps(self.loaded_fleet))
        doc["engine_contract"] = contract.fields()
        doc["engines"] = [
            {
                "iid": spec.iid,
                "url": spec.url,
                "attestation_url": spec.attestation_url,
                "role": spec.role.value,
                **({"pin": True} if spec.pin else {}),
                **({"node": spec.node} if spec.node else {}),
            }
            for spec in specs
        ]
        if len(specs) < len(self.loaded_fleet.get("engines") or ()):
            controller = doc.get("controller")
            if isinstance(controller, dict):
                controller["min_prefill"] = 1
                controller["min_decode"] = 1
                controller.pop("opening_prefill", None)
        if profiles_path is not None:
            doc.setdefault("profiles", {})["path"] = profiles_path
        return doc

    def profile_and_merge(
        self,
        iids: Sequence[str],
        *,
        next_contract: EngineContract,
        copy_from: str | Sequence[str] | None = None,
        paired_peer: str | None = None,
        router_url: str,
    ) -> bool:
        """Profile `iids` on the primary router host and merge into `profiles.json`."""
        if isinstance(copy_from, str):
            copy_sources = [copy_from]
        elif copy_from is not None:
            copy_sources = list(dict.fromkeys(copy_from))
        else:
            copy_sources = []
        is_copy_attempt = (
            bool(copy_sources) and self._concurrent and len(iids) == 1 and paired_peer is None
        )
        added_measured = False
        try:
            self._ensure_base_profiles()
            primary = self._primary_host()
            router_role = self.deployment.router_role(primary.id)
            values = settings(self.deployment.env)
            self._profile_step += 1
            step_num = self._profile_step
            tag = f"{'-'.join(iids)}-{step_num}"
            base_dir = f"{self.remote_limits}/roll-{self.attempt_id}"
            measured_name = f"measured-{tag}.json"
            measured_samples_name = f"measured-{tag}.samples.json"
            measured_rel = f"{base_dir}/{measured_name}"
            measured_samples_rel = f"{base_dir}/{measured_samples_name}"
            local_step = self.roll_dir / "profile" / tag
            local_step.mkdir(mode=0o700, parents=True, exist_ok=True)

            all_specs = [self.specs_by_id[iid] for iid in self.specs_by_id]
            full_fleet_doc = self._subset_fleet_doc(
                all_specs,
                next_contract,
                profiles_path=f"{self.remote_limits}/profiles.json",
            )
            full_fleet_local = local_step / "full-fleet.json"
            write_private(full_fleet_local, (json.dumps(full_fleet_doc, indent=2) + "\n").encode())
            remote_full_fleet = f"{base_dir}/full-fleet-{tag}.json"
            remote.replace(
                self.ssh,
                primary,
                "fleet-limits",
                full_fleet_local,
                f"{self.remote_dir}/{remote_full_fleet}",
            )

            if is_copy_attempt:
                target_iid = iids[0]
                cur_profiles = self.limits_dir / "profiles.json"
                cur_samples = self.limits_dir / "profiles.samples.json"
                filtered_profiles = stage_run.read_json(cur_profiles)
                filtered_profiles["profiles"] = [
                    row
                    for row in filtered_profiles.get("profiles") or []
                    if row.get("iid") != target_iid
                ]
                copy_src_local = local_step / "copy-source.json"
                copy_samples_local = local_step / "copy-source.samples.json"
                write_private(
                    copy_src_local, (json.dumps(filtered_profiles, indent=2) + "\n").encode()
                )
                raw_samples = stage_run.read_json(cur_samples)
                if isinstance(raw_samples, dict) and isinstance(raw_samples.get("engines"), dict):
                    write_private(copy_samples_local, cur_samples.read_bytes())
                else:
                    copy_samples_doc = {
                        "method_version": profile_store.METHOD_VERSION,
                        "sources": [
                            {
                                "profiles": "../profiles.json",
                                "profiles_sha256": file_digest(cur_profiles),
                                "samples": "../profiles.samples.json",
                                "samples_sha256": file_digest(cur_samples),
                            }
                        ],
                    }
                    write_private(
                        copy_samples_local,
                        (json.dumps(copy_samples_doc, indent=2) + "\n").encode(),
                    )
                remote_copy_src = f"{base_dir}/copy-source-{tag}.json"
                remote_copy_samples = f"{base_dir}/copy-source-{tag}.samples.json"
                copy_fleet_doc = self._subset_fleet_doc(
                    all_specs,
                    next_contract,
                    profiles_path=remote_copy_src,
                )
                copy_fleet_local = local_step / "copy-fleet.json"
                write_private(
                    copy_fleet_local, (json.dumps(copy_fleet_doc, indent=2) + "\n").encode()
                )
                remote_copy_fleet = f"{base_dir}/copy-fleet-{tag}.json"
                for local_path, remote_rel in (
                    (copy_src_local, remote_copy_src),
                    (copy_samples_local, remote_copy_samples),
                    (copy_fleet_local, remote_copy_fleet),
                ):
                    remote.replace(
                        self.ssh,
                        primary,
                        "fleet-limits",
                        local_path,
                        f"{self.remote_dir}/{remote_rel}",
                    )
                if len(copy_sources) == 1:
                    profile_cmd = shlex.join(
                        [
                            "narwhal-profile",
                            "--fleet",
                            remote_copy_fleet,
                            "--copy-from",
                            copy_sources[0],
                            "--only",
                            target_iid,
                            "--out",
                            measured_rel,
                        ]
                    )
                else:
                    clean_partial = (
                        f"rm -f {shlex.quote(measured_rel)} {shlex.quote(measured_samples_rel)}"
                    )
                    attempts = [
                        f"( {clean_partial} && "
                        + shlex.join(
                            [
                                "narwhal-profile",
                                "--fleet",
                                remote_copy_fleet,
                                "--copy-from",
                                src_iid,
                                "--only",
                                target_iid,
                                "--out",
                                measured_rel,
                            ]
                        )
                        + " )"
                        for src_iid in copy_sources
                    ]
                    profile_cmd = "( " + " || ".join(attempts) + " )"
            else:
                step_iids = list(iids)
                if paired_peer is not None and paired_peer not in step_iids:
                    step_iids.append(paired_peer)
                step_specs = [self.specs_by_id[iid] for iid in step_iids]
                step_fleet_doc = self._subset_fleet_doc(
                    step_specs,
                    next_contract,
                    profiles_path=measured_rel,
                )
                step_fleet_local = local_step / "step-fleet.json"
                write_private(
                    step_fleet_local, (json.dumps(step_fleet_doc, indent=2) + "\n").encode()
                )
                remote_step_fleet = f"{base_dir}/step-fleet-{tag}.json"
                remote.replace(
                    self.ssh,
                    primary,
                    "fleet-limits",
                    step_fleet_local,
                    f"{self.remote_dir}/{remote_step_fleet}",
                )
                _, _, roles_dir = self.deployment.recorded_package()
                all_limits = stage_run.read_json(roles_dir / primary.id / "profiling-limits.json")
                step_limits = {
                    **all_limits,
                    "engines": {
                        iid: all_limits["engines"][iid]
                        for iid in step_iids
                        if iid in (all_limits.get("engines") or {})
                    },
                }
                step_limits_local = local_step / "step-limits.json"
                write_private(
                    step_limits_local, (json.dumps(step_limits, indent=2) + "\n").encode()
                )
                remote_step_limits = f"{base_dir}/step-limits-{tag}.json"
                remote.replace(
                    self.ssh,
                    primary,
                    "fleet-limits",
                    step_limits_local,
                    f"{self.remote_dir}/{remote_step_limits}",
                )
                args = [
                    arg
                    for arg in target_stages.profile_args(
                        values, remote_step_fleet, remote_step_limits, self.backend_name
                    )
                    if arg != "--no-router"
                ]
                args += ["--router-url", router_url]
                for iid in iids:
                    args += ["--only", iid]
                profile_cmd = shlex.join(args)

            self._measured_files.append(measured_rel)
            added_measured = True
            merged_tmp = f"{self.remote_limits}/.profiles-roll-{self.attempt_id}-{step_num}.json"
            merged_samples_tmp = merged_tmp.removesuffix(".json") + ".samples.json"
            merge_args = [
                "narwhal-profile",
                "--fleet",
                remote_full_fleet,
                "--merge",
                f"{self.remote_limits}/.base-profiles-roll-{self.attempt_id}.json",
            ]
            for item in self._measured_files:
                merge_args += ["--merge", item]
            merge_args += ["--out", merged_tmp]
            live_profiles = shlex.quote(f"{self.remote_limits}/profiles.json")
            live_samples = shlex.quote(f"{self.remote_limits}/profiles.samples.json")
            flatten_cmd = (
                "python -c "
                + shlex.quote(
                    "import sys; from pathlib import Path; "
                    "from narwhal.profiling.store import flatten_samples; "
                    "flatten_samples(Path(sys.argv[1]), Path(sys.argv[2]))"
                )
                + f" {shlex.quote(merged_tmp)} {shlex.quote(merged_samples_tmp)}"
            )
            combined = (
                f"{profile_cmd} && {shlex.join(merge_args)} && {flatten_cmd} && "
                f"mv -f {shlex.quote(merged_tmp)} {live_profiles} && "
                f"mv -f {shlex.quote(merged_samples_tmp)} {live_samples}"
            )
            self._run_host_step(
                primary,
                router_role,
                f"profile {', '.join(iids)}",
                combined,
                local_step / "out",
                stage="profile",
                returns={
                    "profiles.json": f"{self.remote_limits}/profiles.json",
                    "profiles.samples.json": f"{self.remote_limits}/profiles.samples.json",
                    f"measured/{measured_name}": measured_rel,
                    f"measured/{measured_samples_name}": measured_samples_rel,
                },
            )
            local_roll_sub = self.limits_dir / f"roll-{self.attempt_id}"
            local_roll_sub.mkdir(mode=0o700, parents=True, exist_ok=True)
            for m_name in (measured_name, measured_samples_name):
                returned_m = local_step / "out" / "measured" / m_name
                if returned_m.is_file():
                    replace_private(local_roll_sub / m_name, returned_m.read_bytes())
                    for host in self._router_hosts():
                        if host.id != primary.id:
                            remote.replace(
                                self.ssh,
                                host,
                                "fleet-limits",
                                local_roll_sub / m_name,
                                f"{self.remote_dir}/{base_dir}/{m_name}",
                            )
            for name in ("profiles.json", "profiles.samples.json"):
                returned = local_step / "out" / name
                replace_private(self.limits_dir / name, returned.read_bytes())
                for host in self._router_hosts():
                    if host.id != primary.id:
                        remote.replace(
                            self.ssh,
                            host,
                            "fleet-limits",
                            self.limits_dir / name,
                            f"{self.remote_dir}/{self.remote_limits}/{name}",
                        )
            return True
        except remote.StepFailed as error:
            if added_measured:
                self._measured_files.pop()
            if is_copy_attempt:
                return False
            raise RollGateError(str(error)) from None
        except RollGateError:
            if added_measured:
                self._measured_files.pop()
            raise
        except _SSH_ERRORS as error:
            if added_measured:
                self._measured_files.pop()
            raise RollGateError(str(error)) from None

    def _run_calibration(
        self,
        specs: Sequence[EngineSpec],
        *,
        next_contract: EngineContract,
        router_url: str,
        step_name: str,
        base_cal: Path | None = None,
        pairs_with: str | None = None,
        final: bool = True,
    ) -> tuple[Path, float | None]:
        try:
            primary = self._primary_host()
            router_role = self.deployment.router_role(primary.id)
            values = settings(self.deployment.env)
            local_step = self.roll_dir / "calibrate" / step_name
            local_step.mkdir(mode=0o700, parents=True, exist_ok=True)
            base_dir = f"{self.remote_limits}/roll-{self.attempt_id}"

            cal_fleet_doc = self._subset_fleet_doc(specs, next_contract)
            cal_fleet_local = local_step / "fleet.json"
            write_private(cal_fleet_local, (json.dumps(cal_fleet_doc, indent=2) + "\n").encode())
            remote_fleet = f"{base_dir}/cal-fleet-{step_name}.json"
            remote.replace(
                self.ssh,
                primary,
                "fleet-limits",
                cal_fleet_local,
                f"{self.remote_dir}/{remote_fleet}",
            )

            remote_base: str | None = None
            if base_cal is not None:
                remote_base = f"{base_dir}/cal-base-{step_name}.json"
                remote.replace(
                    self.ssh,
                    primary,
                    "fleet-limits",
                    base_cal,
                    f"{self.remote_dir}/{remote_base}",
                )
            remote_out = f"{base_dir}/cal-out-{step_name}.json"
            args = target_stages.calibrate_args(values, remote_fleet, remote_out, remote_base)
            args += ["--router-url", router_url]
            if pairs_with is not None:
                args += ["--pairs-with", pairs_with]
            try:
                self._run_host_step(
                    primary,
                    router_role,
                    f"calibrate {step_name}",
                    shlex.join(args),
                    local_step / "out",
                    stage="calibrate",
                    returns={"calibration.json": remote_out},
                )
            except _SSH_ERRORS as error:
                if not final and (local_step / "out" / "calibration.json").is_file():
                    pass
                else:
                    raise RollGateError(str(error)) from None

            local_cal = local_step / "out" / "calibration.json"
            if not local_cal.is_file():
                raise RollGateError(f"calibration {step_name} wrote no calibration artifact")
            doc = stage_run.read_json(local_cal)
            if not final:
                return local_cal, None
            if doc.get("status") != "complete":
                raise RollGateError(f"next build calibration {step_name} is incomplete")
            candidate_s = float(doc["candidate_deadline_s"])
            limit_s = self.first_token_timeout_s
            if candidate_s >= limit_s:
                raise RollGateError(
                    f"next build calibration candidate {candidate_s:g}s is not below "
                    f"engine.first_token_timeout_s {limit_s:g}s"
                )
            cal_target = self.limits_dir / "first-token-calibration.json"
            write_build_evidence(cal_target, doc)
            for host in self._router_hosts():
                remote.replace(
                    self.ssh,
                    host,
                    "fleet-limits",
                    cal_target,
                    f"{self.remote_dir}/{self.remote_limits}/first-token-calibration.json",
                )
            return local_cal, candidate_s
        except RollGateError:
            raise
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None

    def calibrate_pair(
        self,
        pair_iids: tuple[str, str],
        *,
        next_contract: EngineContract,
        router_url: str,
    ) -> tuple[Path, float]:
        """Calibrate the first `(prefill, decode)` pair of the next build."""
        specs = [
            dataclasses.replace(self.specs_by_id[pair_iids[0]], role=Role.PREFILL),
            dataclasses.replace(self.specs_by_id[pair_iids[1]], role=Role.DECODE),
        ]
        out, candidate_s = self._run_calibration(
            specs,
            next_contract=next_contract,
            router_url=router_url,
            step_name=f"pair-{pair_iids[0]}-{pair_iids[1]}",
            final=True,
        )
        assert candidate_s is not None
        return out, candidate_s

    def calibrate_peer_step(
        self,
        upgraded_specs: Sequence[EngineSpec],
        *,
        base_cal: Path | None,
        pairs_with: str | None,
        final: bool,
        next_contract: EngineContract,
        router_url: str,
    ) -> tuple[Path, float | None]:
        """Run one incremental `--pairs-with` calibration step for a joining engine."""
        tag = f"{upgraded_specs[-1].iid}-{pairs_with or 'final'}-{uuid.uuid4().hex[:4]}"
        return self._run_calibration(
            upgraded_specs,
            next_contract=next_contract,
            router_url=router_url,
            step_name=tag,
            base_cal=base_cal,
            pairs_with=pairs_with,
            final=final,
        )

    def prepare_peer_readmit(self, iid: str, *, target_role: str, force: bool = False) -> None:
        """Switch an engine-held peer to the opposite role so router readmission refreshes it."""
        spec = self.specs_by_id[iid]
        if not self.engine_held or (not force and spec.pin and target_role == "prefill"):
            return
        primary = self._primary_host()
        router_role = self.deployment.router_role(primary.id)
        opposite = "decode" if target_role == "prefill" else "prefill"
        code = (
            "import asyncio, json, os, sys, httpx\n"
            "from narwhal.backends import DEFAULT_BACKEND, load as load_backend\n"
            "from narwhal.engines.attestation import attested_launches\n"
            "from narwhal.config import EngineSpec\n"
            "from narwhal.types import Role\n"
            "backend_name, connector, iid, url, attest_url, role_name, key_env = sys.argv[1:8]\n"
            "backend = load_backend(backend_name or DEFAULT_BACKEND)\n"
            "switcher = backend.role_switcher(connector or backend.default_connector)\n"
            "token = os.environ.get(key_env, '') if key_env else ''\n"
            "headers = {'Authorization': f'Bearer {token}'} if token else {}\n"
            "async def main():\n"
            "    spec = EngineSpec(iid=iid, url=url, attestation_url=attest_url)\n"
            "    launches = await attested_launches([spec], timeout_s=30.0)\n"
            "    async with httpx.AsyncClient(timeout=60.0, headers=headers) as client:\n"
            "        await switcher.switch(client, url, Role(role_name), launches.get(iid))\n"
            "asyncio.run(main())\n"
        )
        engine_section = self.loaded_fleet.get("engine") or {}
        key_env = str(engine_section.get("engine_api_key_env") or "")
        connector = str(engine_section.get("connector") or "")
        cmd = shlex.join(
            [
                "python",
                "-c",
                code,
                str(self.backend_name or ""),
                connector,
                iid,
                spec.url,
                spec.attestation_url,
                opposite,
                key_env,
            ]
        )
        try:
            self._run_host_step(
                primary,
                router_role,
                f"prepare {iid} role before readmit",
                cmd,
                self.roll_dir / "peer-role" / f"{iid}-{uuid.uuid4().hex[:4]}",
                stage="roll",
            )
        except _SSH_ERRORS as error:
            raise RollGateError(str(error)) from None


def _spec_payload(spec: EngineSpec, role: str) -> dict[str, Any]:
    return {
        "iid": spec.iid,
        "url": spec.url,
        "attestation_url": spec.attestation_url,
        "role": role,
        **({"pin": True} if spec.pin else {}),
        **({"node": spec.node} if spec.node else {}),
    }


async def _wait_peer_readmitted(
    client: RouterClient,
    iid: str,
    *,
    timeout_s: float,
) -> None:
    deadline = time.monotonic() + timeout_s
    last_error = ""
    while True:
        remaining = max(1.0, deadline - time.monotonic())
        doc = await actions.readmit(client, [iid], timeout_s=remaining)
        if doc["outcome"] == actions.OK:
            try:
                life = await actions.lifecycle(
                    client, time.monotonic() + min(remaining, actions.READ_SECONDS)
                )
            except actions.FleetError as error:
                raise RollTransportError(str(error)) from None
            rec = (life.get("engines") or {}).get(iid) or {}
            if rec.get("state") == "active" and rec.get("accepts_new"):
                return
            last_error = f"{iid} state is {rec.get('state')}"
        else:
            last_error = str(doc.get("error") or "readmission refused")
            if "refresh its transfer state" not in last_error or time.monotonic() >= deadline:
                raise RollGateError(f"failed to readmit calibrated peer {iid}: {last_error}")
        if time.monotonic() >= deadline:
            raise RollGateError(f"peer {iid} did not return to placement: {last_error}")
        await asyncio.sleep(min(READMIT_POLL_S, max(0.0, deadline - time.monotonic())))


async def _await_existing_drain(
    client: RouterClient,
    iid: str,
    *,
    timeout_s: float,
) -> None:
    deadline = time.monotonic() + timeout_s
    last_state = "draining"
    while True:
        remaining = max(1.0, deadline - time.monotonic())
        try:
            life = await actions.lifecycle(
                client, time.monotonic() + min(remaining, actions.READ_SECONDS)
            )
        except actions.FleetError as error:
            raise RollTransportError(str(error)) from None
        rec = (life.get("engines") or {}).get(iid) or {}
        last_state = str(rec.get("state") or "")
        if last_state in ("drained", "deadline_exceeded", "blocked"):
            return
        if time.monotonic() >= deadline:
            raise RollGateError(
                f"calibration peer {iid} remained {last_state or 'draining'} after {timeout_s:g} s"
            )
        await asyncio.sleep(min(READMIT_POLL_S, max(0.0, deadline - time.monotonic())))


async def _drain_peer(
    client: RouterClient,
    iid: str,
    *,
    deadline_s: float,
    timeout_s: float,
) -> None:
    doc = await actions.drain(
        client,
        [iid],
        deadline_s=deadline_s,
        wait=True,
        timeout_s=timeout_s,
    )
    if doc["outcome"] == actions.FAILED:
        raise RollTransportError(str(doc.get("error")))
    if doc["outcome"] != actions.OK:
        raise RollGateError(f"failed to drain peer {iid} for calibration: {doc.get('error')}")


async def _rejoin_current(
    client: RouterClient,
    specs: Sequence[tuple[EngineSpec, str]],
    *,
    timeout_s: float,
) -> list[str]:
    failures: list[str] = []
    for spec, role in specs:
        doc = await actions.join_engine(
            client,
            _spec_payload(spec, role),
            timeout_s=timeout_s,
        )
        if doc["outcome"] != actions.OK:
            failures.append(f"{spec.iid}: {doc.get('error')}")
    return failures


def _hold_roll_stage(view: progress.View | None, stage_name: str) -> None:
    """Mark every remaining unrun instance of `stage_name` as held in `view`."""
    if view is None or stage_name not in view.rows:
        return
    row = view.rows[stage_name]
    row.reached = True
    if not row.instances:
        view.decided(Decision(f"{stage_name}[hold]", False, ()))
        return
    for inst_name, inst in list(row.instances.items()):
        if inst.state == progress.PENDING:
            view.decided(Decision(key(stage_name, inst_name), False, ()))


async def _execute_rollout(
    client: RouterClient,
    driver: Any,
    *,
    new_image: str,
    orig_image: str,
    configured_order: Sequence[str],
    specs_by_id: Mapping[str, EngineSpec],
    deadline_s: float,
    timeout_s: float,
    stop_after: int | None,
    announce: Any,
    view: progress.View | None = None,
) -> dict[str, Any]:
    if view is not None and "router-precheck" in view.rows:
        pre_row = view.rows["router-precheck"]
        if pre_row.state != progress.DONE:
            pre_insts = list(pre_row.instances) or ["router"]
            view.stage("router-precheck", pre_insts)
            for inst in pre_insts:
                if pre_row.instances[inst].state == progress.PENDING:
                    view.started("router-precheck", inst, 1)
        view.activity("checking router status and active engine builds")
    read_deadline = time.monotonic() + min(timeout_s, actions.READ_SECONDS)
    configured_payloads = [
        _spec_payload(specs_by_id[iid], specs_by_id[iid].role.value) for iid in configured_order
    ]
    status_doc = await actions.status(client, configured_payloads, timeout_s=timeout_s)
    if status_doc["outcome"] == actions.FAILED or not status_doc.get("router"):
        raise RollTransportError(str(status_doc.get("error") or "no router controls the fleet"))
    router_url = str(status_doc["router"])
    membership = status_doc.get("membership") or {}
    if membership.get("wave", {}).get("active"):
        raise RollGateError("a whole-wave restart is active on the router")
    rows = membership.get("engines") or []

    try:
        builds_doc = await actions.engine_builds(client, read_deadline)
    except actions.FleetError as error:
        raise RollTransportError(str(error)) from None
    current_entry = builds_doc.get("current")
    if not isinstance(current_entry, dict) or not isinstance(current_entry.get("contract"), dict):
        raise RollGateError("the router has no complete current engine_contract")
    current_contract = EngineContract(**current_entry["contract"])
    next_entry = builds_doc.get("next")
    engine_builds_map = builds_doc.get("engines") or {}

    if next_entry is not None:
        drained_peers = [
            (str(row["engine"]), str(row["role"]), str(row.get("state")))
            for row in rows
            if engine_builds_map.get(str(row["engine"])) == NEXT
            and row.get("state") in ("draining", "drained", "deadline_exceeded", "blocked")
            and not row.get("leaving")
            and not row.get("relaunch")
        ]
        if drained_peers:
            for peer_id, peer_role, peer_state in drained_peers:
                announce(f"roll: readmitting calibration peer {peer_id} ({peer_state})")
                if peer_state == "draining":
                    await _await_existing_drain(client, peer_id, timeout_s=timeout_s)
                if driver.engine_held and not (specs_by_id[peer_id].pin and peer_role == "prefill"):
                    driver.prepare_peer_readmit(peer_id, target_role=peer_role)
                await _wait_peer_readmitted(client, peer_id, timeout_s=timeout_s)
            status_doc = await actions.status(client, configured_payloads, timeout_s=timeout_s)
            if status_doc["outcome"] == actions.FAILED or not status_doc.get("router"):
                raise RollTransportError(
                    str(status_doc.get("error") or "no router controls the fleet")
                )
            rows = (status_doc.get("membership") or {}).get("engines") or []

    member_ids = [str(row["engine"]) for row in rows]
    non_active = [
        f"{row['engine']} ({row['state']})"
        for row in rows
        if row.get("state") != "active" or not row.get("accepts_new")
    ]
    if non_active:
        raise RollGateError(
            f"every member engine must be active in placement before rolling: "
            f"{', '.join(non_active)}"
        )
    live_roles = {str(row["engine"]): str(row["role"]) for row in rows}

    configured_set = set(configured_order)
    extra_members = [iid for iid in member_ids if iid not in configured_set]
    missing_members = [iid for iid in configured_order if iid not in set(member_ids)]
    if extra_members or (next_entry is None and len(missing_members) > 2):
        raise RollGateError(
            f"router membership ({', '.join(member_ids)}) differs from the fleet file; "
            "run narwhal fleet reset first"
        )
    if view is not None and "router-precheck" in view.rows:
        for inst in list(view.rows["router-precheck"].instances):
            view.passed("router-precheck", inst)

    if view is not None and "candidate-inspect" in view.rows:
        cand_insts = list(view.rows["candidate-inspect"].instances) or ["candidate"]
        view.stage("candidate-inspect", cand_insts)
        for inst in cand_insts:
            view.started("candidate-inspect", inst, 1)
        view.activity(f"pulling and checking candidate image {new_image}")
    try:
        candidate = driver.prepare_candidate(new_image)
    except BaseException:
        if view is not None and "candidate-inspect" in view.rows:
            first_inst = next(iter(view.rows["candidate-inspect"].instances), "candidate")
            view.ended("candidate-inspect", first_inst, "failed")
        raise
    if view is not None and "candidate-inspect" in view.rows:
        for inst in list(view.rows["candidate-inspect"].instances):
            view.passed("candidate-inspect", inst)
    if next_entry is None and current_contract.image_digest == candidate.image_id:
        raise RollGateError(f"every engine already runs {new_image} ({candidate.image_id})")
    if next_entry is not None:
        accepted_contract = EngineContract(**next_entry["contract"])
        if accepted_contract.image_digest != candidate.image_id:
            raise RollGateError(
                "the router already has another accepted next build; finish or withdraw it "
                "before rolling to a third image"
            )
        plan = _plan_resumed_order(
            configured_order,
            specs_by_id,
            live_roles,
            engine_builds_map,
            absent_from_router=missing_members,
        )
    else:
        accepted_contract = None
        plan = _plan_fresh_order(
            configured_order,
            specs_by_id,
            live_roles,
            absent_from_router=missing_members,
        )

    current_members = set(member_ids)
    steps: list[dict[str, Any]] = []
    rolled_back: list[str] = []
    upgraded_iids: list[str] = [
        iid
        for iid in plan.order
        if (builds_doc.get("engines") or {}).get(iid) == NEXT and iid in current_members
    ]
    upgraded_roles: dict[str, str] = {iid: live_roles[iid] for iid in upgraded_iids}
    next_contract: EngineContract | None = accepted_contract
    latest_next_cal: Path | None = None

    if next_contract is not None and hasattr(driver, "limits_dir"):
        cal_file = driver.limits_dir / "first-token-calibration.json"
        if cal_file.is_file():
            existing_cal = stage_run.read_json(cal_file)
            part = (existing_cal.get("builds") or {}).get(next_contract.fingerprint())
            if isinstance(part, dict):
                seed = driver.roll_dir / "resumed-base-cal.json"
                seed.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_private(seed, (json.dumps(part, indent=2) + "\n").encode())
                latest_next_cal = seed

    if plan.first_prefill is not None and plan.first_decode is not None:
        first_p, first_d = plan.first_prefill, plan.first_decode
        if view is not None:
            for canary_stage in ("canary-drain", "canary-upgrade", "canary-profile"):
                view.reset_instances(canary_stage, [first_p, first_d], reached=False)
            view.stage("canary-drain", [first_p, first_d])
        pre_pair_snapshot = driver.snapshot_router_files()
        left_for_pair: list[tuple[str, str]] = []
        accepted_on_router = False
        active_canary: tuple[str, str] = ("canary-drain", first_p)
        try:
            for idx, iid in enumerate((first_p, first_d)):
                prev_role = live_roles.get(iid, specs_by_id[iid].role.value)
                active_canary = ("canary-drain", iid)
                if view is not None:
                    view.stage("canary-drain", [first_p, first_d])
                    view.started("canary-drain", iid, 1)
                if iid in current_members:
                    announce(
                        f"roll: draining and removing {iid} ({prev_role}) for the next build pair"
                    )
                    leave_doc = await actions.leave_engine(
                        client, iid, deadline_s=deadline_s, timeout_s=timeout_s
                    )
                    if leave_doc["outcome"] == actions.FAILED:
                        raise RollTransportError(str(leave_doc.get("error")))
                    if leave_doc["outcome"] != actions.OK:
                        raise RollGateError(f"{iid}: {leave_doc.get('error')}")
                    current_members.discard(iid)
                else:
                    announce(f"roll: relaunching absent engine {iid} ({prev_role}) for next pair")
                if view is not None:
                    view.passed("canary-drain", iid)
                left_for_pair.append((iid, prev_role))
                active_canary = ("canary-upgrade", iid)
                if view is not None:
                    view.stage("canary-upgrade", [first_p, first_d])
                    view.started("canary-upgrade", iid, 1)
                contract = driver.relaunch_engine(
                    iid,
                    candidate=candidate,
                    current_contract=current_contract,
                    expected_next=next_contract,
                )
                if view is not None:
                    view.passed("canary-upgrade", iid)
                if idx == 0:
                    next_contract = contract
                steps.append({"engine": iid, "phase": "pair_relaunch", "outcome": "ok"})

            assert next_contract is not None
            active_canary = ("canary-profile", first_p)
            if view is not None:
                view.stage("canary-profile", [first_p, first_d])
                view.started("canary-profile", first_p, 1)
                view.started("canary-profile", first_d, 1)
            announce(
                f"roll: profiling {first_p} and {first_d} on build {next_contract.fingerprint()}"
            )
            driver.profile_and_merge(
                (first_p, first_d),
                next_contract=next_contract,
                copy_from=None,
                router_url=router_url,
            )
            if view is not None:
                view.passed("canary-profile", first_p)
                view.passed("canary-profile", first_d)
                view.stage("canary-calibrate", ["pair"])
                view.started("canary-calibrate", "pair", 1)
            active_canary = ("canary-calibrate", "pair")
            announce(f"roll: calibrating first pair {first_p} <-> {first_d}")
            latest_next_cal, candidate_s = driver.calibrate_pair(
                (first_p, first_d),
                next_contract=next_contract,
                router_url=router_url,
            )
            accept_doc = await actions.accept_build(
                client,
                next_contract.fields(),
                list(plan.order),
                timeout_s=timeout_s,
            )
            if accept_doc["outcome"] == actions.FAILED:
                raise RollTransportError(str(accept_doc.get("error")))
            if accept_doc["outcome"] != actions.OK:
                raise RollGateError(f"accept next build refused: {accept_doc.get('error')}")
            accepted_on_router = True

            announce(f"roll: joining {first_p} (prefill) and {first_d} (decode) on next build")
            pair_doc = await actions.join_pair(
                client,
                _spec_payload(specs_by_id[first_p], "prefill"),
                _spec_payload(specs_by_id[first_d], "decode"),
                timeout_s=timeout_s,
            )
            if pair_doc["outcome"] == actions.FAILED:
                raise RollTransportError(str(pair_doc.get("error")))
            if pair_doc["outcome"] != actions.OK:
                raise RollGateError(f"first pair join refused: {pair_doc.get('error')}")
            if view is not None:
                view.passed("canary-calibrate", "pair")

            current_members.update((first_p, first_d))
            upgraded_iids.extend((first_p, first_d))
            upgraded_roles[first_p] = "prefill"
            upgraded_roles[first_d] = "decode"
            steps.append(
                {
                    "engines": [first_p, first_d],
                    "phase": "pair_join",
                    "candidate_deadline_s": candidate_s,
                    "outcome": "ok",
                }
            )
        except (RollGateError, RollTransportError, *_SSH_ERRORS) as failure:
            if view is not None and active_canary[0] in view.rows:
                view.ended(active_canary[0], active_canary[1], "failed")
            if isinstance(failure, RollTransportError):
                raise
            announce(f"roll: first pair failed ({failure}); rolling back to current build")
            with contextlib.suppress(*_SSH_ERRORS):
                driver.restore_router_files(pre_pair_snapshot)
            if hasattr(driver, "limits_dir") and next_contract is not None:
                cal_file = driver.limits_dir / "first-token-calibration.json"
                if cal_file.is_file():
                    with contextlib.suppress(*_SSH_ERRORS):
                        remove_build_evidence(cal_file, next_contract.fingerprint())
            if accepted_on_router:
                await actions.withdraw_build(client, timeout_s=timeout_s)
            rejoin_specs: list[tuple[EngineSpec, str]] = []
            rollback_errors: list[str] = []
            for iid, prev_role in left_for_pair:
                try:
                    driver.rollback_engine(iid)
                except (RollGateError, *_SSH_ERRORS) as rb_error:
                    rollback_errors.append(f"{iid}: {rb_error}")
                else:
                    rolled_back.append(iid)
                    rejoin_specs.append((specs_by_id[iid], prev_role))
            rejoin_errors = await _rejoin_current(client, rejoin_specs, timeout_s=timeout_s)
            reason = str(failure)
            all_rb_errors = [*rollback_errors, *rejoin_errors]
            if all_rb_errors:
                reason += f" (rollback errors: {'; '.join(all_rb_errors)})"
            raise RollGateError(reason) from None
    elif view is not None:
        for canary_stage in (
            "canary-drain",
            "canary-upgrade",
            "canary-profile",
            "canary-calibrate",
        ):
            _hold_roll_stage(view, canary_stage)

    assert next_contract is not None

    if stop_after is not None and len(upgraded_iids) >= stop_after:
        _hold_roll_stage(view, "remaining-engines")
        _hold_roll_stage(view, "build-promote")
        return {
            "previous_image": orig_image,
            "image": new_image,
            "image_id": candidate.image_id,
            "current_build": current_contract.fingerprint(),
            "next_build": next_contract.fingerprint(),
            "order": list(plan.order),
            "replaced": list(upgraded_iids),
            "rolled_back": rolled_back,
            "promoted": False,
            "stopped_after": stop_after,
            "steps": steps,
        }

    refreshed_status = await actions.status(
        client,
        [_spec_payload(specs_by_id[iid], specs_by_id[iid].role.value) for iid in configured_order],
        timeout_s=timeout_s,
    )
    for row in (refreshed_status.get("membership") or {}).get("engines") or []:
        if row.get("role"):
            live_roles[str(row["engine"])] = str(row["role"])
    for iid in upgraded_iids:
        if iid in live_roles:
            upgraded_roles[iid] = live_roles[iid]

    unupgraded = [iid for iid in plan.later if iid not in set(upgraded_iids)]
    absent_now = [iid for iid in unupgraded if iid not in current_members]
    ordered_later, refreshed_targets = _order_remaining_current(
        unupgraded,
        specs_by_id,
        live_roles,
        upgraded_roles,
        absent_from_router=absent_now,
    )
    remaining_current = list(ordered_later)
    phase2_targets = {**plan.target_roles, **refreshed_targets}
    full_order = [*upgraded_iids, *remaining_current]
    if view is not None and "remaining-engines" in view.rows:
        if remaining_current:
            view.reset_instances("remaining-engines", remaining_current, reached=True)
        else:
            _hold_roll_stage(view, "remaining-engines")
    for index, iid in enumerate(list(remaining_current)):
        target_role = phase2_targets[iid]
        prev_role = live_roles.get(iid, specs_by_id[iid].role.value)
        step_snapshot = driver.snapshot_router_files()
        already_left = iid not in current_members
        left_router = already_left
        active_peer_drained: tuple[str, str, bool] | None = None
        if view is not None and "remaining-engines" in view.rows:
            view.started("remaining-engines", iid, 1)
        try:
            if not already_left:
                announce(f"roll: draining and removing {iid} ({prev_role})")
                leave_doc = await actions.leave_engine(
                    client, iid, deadline_s=deadline_s, timeout_s=timeout_s
                )
                if leave_doc["outcome"] == actions.FAILED:
                    raise RollTransportError(str(leave_doc.get("error")))
                if leave_doc["outcome"] != actions.OK:
                    raise RollGateError(f"{iid}: {leave_doc.get('error')}")
                current_members.discard(iid)
                left_router = True
            else:
                announce(f"roll: relaunching absent engine {iid} ({target_role})")

            driver.relaunch_engine(
                iid,
                candidate=candidate,
                current_contract=current_contract,
                expected_next=next_contract,
            )
            copy_sources = tuple(
                [peer for peer in upgraded_iids if upgraded_roles.get(peer) == target_role]
                + [peer for peer in upgraded_iids if upgraded_roles.get(peer) != target_role]
            )
            profiled = driver.profile_and_merge(
                (iid,),
                next_contract=next_contract,
                copy_from=copy_sources,
                router_url=router_url,
            )

            joining_spec = dataclasses.replace(specs_by_id[iid], role=Role(target_role))
            proposed_specs = [
                *[
                    dataclasses.replace(specs_by_id[peer], role=Role(upgraded_roles[peer]))
                    for peer in upgraded_iids
                ],
                joining_spec,
            ]
            cal_cursor = latest_next_cal
            peers = [
                peer
                for peer in upgraded_iids
                if validation_pairs(
                    [
                        dataclasses.replace(specs_by_id[peer], role=Role(upgraded_roles[peer])),
                        joining_spec,
                    ],
                    mesh=True,
                )
            ]
            if not profiled:
                if not peers:
                    raise RollGateError(
                        f"{iid}: profile copy failed and no upgraded peer is available for "
                        "paired profiling"
                    )
                peers.sort(key=lambda peer: upgraded_roles[peer] != "decode")
            for peer_idx, peer in enumerate(peers):
                peer_role = upgraded_roles[peer]
                is_last_peer = peer_idx == len(peers) - 1
                await _drain_peer(client, peer, deadline_s=deadline_s, timeout_s=timeout_s)
                paired_with_peer = False
                active_peer_drained = (peer, peer_role, False)
                if not profiled:
                    announce(f"roll: profiling {iid} paired with drained peer {peer}")
                    paired_with_peer = True
                    active_peer_drained = (peer, peer_role, True)
                    driver.profile_and_merge(
                        (iid,),
                        next_contract=next_contract,
                        copy_from=None,
                        paired_peer=peer,
                        router_url=router_url,
                    )
                    profiled = True
                cal_cursor, _ = driver.calibrate_peer_step(
                    proposed_specs,
                    base_cal=cal_cursor,
                    pairs_with=None if is_last_peer else peer,
                    final=is_last_peer,
                    next_contract=next_contract,
                    router_url=router_url,
                )
                if driver.engine_held and (
                    paired_with_peer or not (specs_by_id[peer].pin and peer_role == "prefill")
                ):
                    extra_kw = {"force": True} if paired_with_peer else {}
                    driver.prepare_peer_readmit(peer, target_role=peer_role, **extra_kw)
                await _wait_peer_readmitted(client, peer, timeout_s=timeout_s)
                active_peer_drained = None

            latest_next_cal = cal_cursor
            announce(f"roll: joining {iid} ({target_role}) on next build")
            join_doc = await actions.join_engine(
                client,
                _spec_payload(specs_by_id[iid], target_role),
                timeout_s=timeout_s,
            )
            if join_doc["outcome"] == actions.FAILED:
                raise RollTransportError(str(join_doc.get("error")))
            if join_doc["outcome"] != actions.OK:
                raise RollGateError(f"{iid} join refused: {join_doc.get('error')}")

            current_members.add(iid)
            upgraded_iids.append(iid)
            upgraded_roles[iid] = target_role
            steps.append({"engine": iid, "role": target_role, "phase": "join", "outcome": "ok"})
            if view is not None and "remaining-engines" in view.rows:
                view.passed("remaining-engines", iid)
        except (RollGateError, RollTransportError, *_SSH_ERRORS) as failure:
            if view is not None and "remaining-engines" in view.rows:
                view.ended("remaining-engines", iid, "failed")
            if isinstance(failure, RollTransportError):
                raise
            if active_peer_drained is not None:
                peer_id, peer_role, paired_with_peer = active_peer_drained
                if driver.engine_held and (
                    paired_with_peer or not (specs_by_id[peer_id].pin and peer_role == "prefill")
                ):
                    extra_kw = {"force": True} if paired_with_peer else {}
                    with contextlib.suppress(Exception):
                        driver.prepare_peer_readmit(peer_id, target_role=peer_role, **extra_kw)
                with contextlib.suppress(Exception):
                    await _wait_peer_readmitted(client, peer_id, timeout_s=timeout_s)
            with contextlib.suppress(*_SSH_ERRORS):
                driver.restore_router_files(step_snapshot)
            if left_router:
                still_on_current = [
                    other for other in remaining_current[index + 1 :] if other in current_members
                ]
                can_rejoin_current = (
                    not already_left
                    and bool(still_on_current)
                    and (
                        not specs_by_id[iid].pin
                        or any(live_roles.get(other) != prev_role for other in still_on_current)
                    )
                )
                if can_rejoin_current:
                    try:
                        driver.rollback_engine(iid)
                    except (RollGateError, *_SSH_ERRORS):
                        driver.stop_engine(iid)
                    else:
                        errors = await _rejoin_current(
                            client, [(specs_by_id[iid], prev_role)], timeout_s=timeout_s
                        )
                        if not errors:
                            current_members.add(iid)
                            rolled_back.append(iid)
                        else:
                            driver.stop_engine(iid)
                else:
                    driver.stop_engine(iid)
            if isinstance(failure, RollGateError):
                raise
            raise RollGateError(str(failure)) from None

        if (
            stop_after is not None
            and len(upgraded_iids) >= stop_after
            and len(upgraded_iids) < len(full_order)
        ):
            _hold_roll_stage(view, "remaining-engines")
            _hold_roll_stage(view, "build-promote")
            return {
                "previous_image": orig_image,
                "image": new_image,
                "image_id": candidate.image_id,
                "current_build": current_contract.fingerprint(),
                "next_build": next_contract.fingerprint(),
                "order": full_order,
                "replaced": list(upgraded_iids),
                "rolled_back": rolled_back,
                "promoted": False,
                "stopped_after": stop_after,
                "steps": steps,
            }

    if view is not None and "build-promote" in view.rows:
        view.stage("build-promote", ["router"])
        view.started("build-promote", "router", 1)
    announce(f"roll: promoting build {next_contract.fingerprint()}")
    try:
        promote_doc = await actions.promote_build(client, timeout_s=timeout_s)
        if promote_doc["outcome"] == actions.FAILED:
            raise RollTransportError(str(promote_doc.get("error")))
        if promote_doc["outcome"] != actions.OK:
            raise RollGateError(f"build promotion refused: {promote_doc.get('error')}")
        if hasattr(driver, "promote_router_files"):
            driver.promote_router_files(next_contract, new_image, candidate.image_id)
    except BaseException:
        if view is not None and "build-promote" in view.rows:
            view.ended("build-promote", "router", "failed")
        raise
    if view is not None and "build-promote" in view.rows:
        view.passed("build-promote", "router")
    steps.append({"phase": "promote", "build": next_contract.fingerprint(), "outcome": "ok"})
    return {
        "previous_image": orig_image,
        "image": new_image,
        "image_id": candidate.image_id,
        "current_build": next_contract.fingerprint(),
        "next_build": None,
        "order": full_order,
        "replaced": list(upgraded_iids),
        "rolled_back": rolled_back,
        "promoted": True,
        "stopped_after": stop_after,
        "steps": steps,
    }


def _load_release_for_roll(args: argparse.Namespace, env: Mapping[str, str]) -> Any:
    """Resolve and verify the pinned release manifest for a release rollout."""
    loaded_manifest = getattr(args, "release_loaded", None)
    if loaded_manifest is not None:
        return loaded_manifest
    fleet_path = getattr(args, "fleet", None)
    if fleet_path is None:
        return None
    skipped = bool(getattr(args, "skip_signature_check", False))
    try:
        loaded = fleet_spec.load(
            Path(fleet_path),
            target="ssh",
            environ=os.environ,
            manifest=True,
            release=getattr(args, "release", None),
            release_file=getattr(args, "release_manifest", None),
            signed=not skipped,
        )
    except (InputError, ValueError) as error:
        problems = getattr(error, "problems", None) or [str(error)]
        raise RollGateError("; ".join(fleet_spec.terms(problem) for problem in problems)) from None
    return loaded.release


def roll_command(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Execute `narwhal deploy roll` on an SSH deployment run directory."""
    if getattr(args, "target", "ssh") != "ssh":
        invalid("roll", ["--target: deploy roll supports ssh and kubernetes targets only"])
        return 2
    stop_after = getattr(args, "stop_after", None)
    if stop_after is not None and stop_after < MIN_STOP_AFTER:
        invalid(
            "roll",
            [
                f"--stop-after must be at least {MIN_STOP_AFTER} so the next build has a "
                "prefill and a decode engine"
            ],
        )
        return 2
    deadline_s = float(getattr(args, "deadline", None) or DEFAULT_DEADLINE_S)
    if deadline_s > MAX_DEADLINE_SECONDS:
        invalid("roll", [f"--deadline must be at most {MAX_DEADLINE_SECONDS:g} seconds"])
        return 2
    timeout_s = float(getattr(args, "timeout", None) or DEFAULT_TIMEOUT_S)
    allow_outage = bool(getattr(args, "allow_outage", False))

    if args.run is None:
        args.run = default_run(args)
    directory = args.run.resolve()
    try:
        check_directory(directory)
    except ValueError as error:
        invalid("roll", [str(error)])
        return 2
    if not (directory / run_record.RECORD).is_file():
        invalid(
            "roll",
            [f"{directory} has no run record; deploy the fleet first with narwhal deploy run"],
        )
        return 2
    try:
        ssh_inputs.inputs(env)
    except InputError as error:
        invalid("roll", [fleet_spec.terms(problem) for problem in error.problems])
        return 2

    started_at = datetime.now(UTC).isoformat()
    with run_record.locked(directory):
        record = run_record.read(directory)
        if record["target"] != "ssh":
            invalid("roll", [f"{directory} is a {record['target']} run, not an SSH run"])
            return 2

        deployment = stage_run.Deployment(
            directory, env, release=getattr(args, "release_loaded", None)
        )
        try:
            discover_dir = deployment.recorded("discover")
            limits_dir = deployment.recorded("fleet-limits")
            deployment.recorded("router-start", deployment.primary())
            if ssh_inputs.paired(env):
                deployment.recorded("router-start", deployment.owner("standby-router").id)
            for host in deployment.hosts():
                deployment.recorded("images", host.id)
                deployment.recorded("roles", host.id)
        except stage_run.Unpassed as error:
            invalid("roll", [f"{error}; run narwhal deploy run first"])
            return 2

        loaded_fleet = stage_run.read_json(limits_dir / "fleet.json")
        engine_roles = deployment.engines()
        current_contract_doc = loaded_fleet.get("engine_contract")
        inputs_file = discover_dir / "discovery" / f"{engine_roles[0]}-inputs.json"
        base_recorded_image = str(stage_run.read_json(inputs_file)["image"])
        effective_orig_image = (
            _previous_image(directory, base_recorded_image, EngineContract(**current_contract_doc))
            if isinstance(current_contract_doc, dict)
            else base_recorded_image
        )
        try:
            changes = release_rollout.classify_changes(
                directory,
                record,
                env,
                discover_dir,
                engine_roles,
                effective_orig_image=effective_orig_image,
            )
        except RollGateError as error:
            return _gate_failed(str(error), {"run": str(directory)})

        if changes.release_changed and not changes.engine_image_changed and stop_after is not None:
            invalid(
                "roll",
                ["--stop-after applies only when rolling spec.engines.image"],
            )
            return 2

        stage_env, remote_dir, roles_dir = deployment.recorded_package()
        if changes.engine_image_changed or not changes.release_changed:
            policy = (loaded_fleet.get("recovery") or {}).get("engine_restart_policy") or (
                loaded_fleet.get("engine") or {}
            ).get("restart_policy")
            wanted_settings = router_settings.read(env)
            wanted_policy = (wanted_settings.get("recovery") or {}).get(
                "engine_restart_policy"
            ) or (wanted_settings.get("engine") or {}).get("restart_policy")
            if policy == "whole_wave" or wanted_policy == "whole_wave":
                return _gate_failed(
                    "engine_restart_policy whole_wave changes engines only as one wave; set "
                    "individual restart policy before rolling",
                    {"run": str(directory)},
                )
            if any(
                entry.get("shared_device") is not None
                for entry in loaded_fleet.get("engines") or []
            ):
                return _gate_failed(
                    "engines in a shared-device group cannot leave or join one at a time",
                    {"run": str(directory)},
                )
            backend_name = str(
                (loaded_fleet.get("engine") or {}).get("backend")
                or stage_env.get("NARWHAL_ENGINE_BACKEND")
                or DEFAULT_BACKEND
            )
            try:
                _check_colocated_peer_release(deployment, roles_dir, backend_name)
            except RollGateError as error:
                return _gate_failed(str(error), {"run": str(directory)})

        urls = release_rollout.router_urls(env)
        if allow_outage and (not changes.release_changed or len(urls) >= 2):
            invalid(
                "roll",
                ["--allow-outage applies to single-router SSH release upgrades only"],
            )
            return 2
        if changes.release_changed and len(urls) < 2 and not allow_outage:
            return _gate_failed(
                "upgrading a single router stops serving requests until it starts again; "
                "pass --allow-outage to accept the outage",
                {"run": str(directory)},
            )
        if changes.release_changed and deployment.release is None:
            try:
                deployment.release = _load_release_for_roll(args, env)
            except RollGateError as error:
                return _gate_failed(str(error), {"run": str(directory)})
            doc_images = (getattr(args, "fleet_document", None) or {}).get("spec", {}).get(
                "images"
            ) or {}
            if (
                ssh_inputs.paired(env)
                and "haproxy" not in doc_images
                and deployment.release is not None
            ):
                env = {**env, "NARWHAL_HAPROXY_IMAGE": deployment.release.reference("haproxy")}
                deployment.env = env

        router_env = deployment.role_env(roles_dir, "router")
        expanded_env = {**stage_env, **router_env}
        specs_list = [
            EngineSpec(
                iid=str(entry["iid"]),
                url=_expand(str(entry["url"]), expanded_env),
                role=Role(str(entry.get("role", "decode"))),
                pin=bool(entry.get("pin", False)),
                attestation_url=_expand(str(entry.get("attestation_url", "")), expanded_env),
                node=str(entry.get("node", "")),
            )
            for entry in loaded_fleet["engines"]
        ]
        configured_order = [spec.iid for spec in specs_list]
        specs_by_id = {spec.iid: spec for spec in specs_list}

        attempt_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        roll_dir = directory / "roll" / f"attempt-{attempt_id}"
        roll_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        token = read_token({ROUTER_TOKEN_ENV: env.get(ROUTER_TOKEN_ENV, "")})
        new_image = changes.new_image
        orig_image = changes.orig_image
        results.add_artifact("action_log", action_record.path(directory))

        console = progress.terminal(results.json_mode())
        view: progress.View | None = None
        engine_roll = bool(changes.engine_image_changed or not changes.release_changed)
        paired_routers = len(urls) >= 2
        host_ids = [host.id for host in deployment.hosts()]
        if console is not None:
            fleet_name = env.get("NARWHAL_FLEET_NAME", "")
            chips: list[str] = [progress.counted(len(specs_list), "engine")]
            if changes.release_changed and env.get(RELEASE[0]):
                chips.append(f"release {env[RELEASE[0]]}")
            if engine_roll:
                chips.append("engine roll")
            view = progress.View(
                console,
                title=f"narwhal deploy roll{'  ' + fleet_name if fleet_name else ''}",
                frameless=True,
                heading=progress.Heading(
                    fleet=fleet_name or str(directory.name),
                    release=(f"release {env[RELEASE[0]]}" if env.get(RELEASE[0]) else "ssh"),
                    hosts=", ".join(host_ids),
                    chips=tuple(chips),
                    address=urls[0] if urls else "",
                    serving="router-precheck",
                ),
            )
            r_stages, r_instances = progress.roll_stages(
                engine_roll=engine_roll,
                release_roll=changes.release_changed,
                paired_routers=paired_routers,
                host_ids=host_ids,
                engine_ids=configured_order,
                engine_roles=engine_roles,
            )
            view.begin(
                r_stages,
                {"run_id": str(record.get("run_id", "")), "stages": {}},
                r_instances,
            )

        def roll_announce(line: str) -> None:
            if view is None:
                deployment.announce(line)
                return
            clean = line.removeprefix("roll: ").strip()
            view.activity(clean)
            if "pulled " in clean and "release-images" in view.rows:
                host_tok = clean.split()[0]
                if host_tok in view.rows["release-images"].instances:
                    view.passed("release-images", host_tok)
            elif clean.startswith("upgrading ") and " attestation sidecar " in clean:
                role_tok = clean.removeprefix("upgrading ").split()[0]
                if (
                    "sidecar-upgrade" in view.rows
                    and role_tok in view.rows["sidecar-upgrade"].instances
                ):
                    for prev_r, inst in view.rows["sidecar-upgrade"].instances.items():
                        if prev_r != role_tok and inst.state == progress.ACTIVE:
                            view.passed("sidecar-upgrade", prev_r)
                    view.started("sidecar-upgrade", role_tok, 1)
            elif clean.startswith("upgrading standby router") and "router-upgrade" in view.rows:
                if "standby-router" in view.rows["router-upgrade"].instances:
                    view.started("router-upgrade", "standby-router", 1)
            elif clean.startswith("failing over to ") and "router-upgrade" in view.rows:
                if "standby-router" in view.rows["router-upgrade"].instances:
                    view.passed("router-upgrade", "standby-router")
                if "router" in view.rows["router-upgrade"].instances:
                    view.started("router-upgrade", "router", 1)
            elif (
                clean.startswith("upgrading single router")
                and "router-upgrade" in view.rows
                and "router" in view.rows["router-upgrade"].instances
            ):
                view.started("router-upgrade", "router", 1)

        failed_stage_key = "roll"

        async def _run_all(client: RouterClient) -> dict[str, Any]:
            nonlocal failed_stage_key
            if len(urls) >= 2:
                failed_stage_key = "router-precheck"
                if view is not None and "router-precheck" in view.rows:
                    view.stage("router-precheck", ["primary", "standby"])
                    view.started("router-precheck", "primary", 1)
                    view.started("router-precheck", "standby", 1)
                before_doc = await actions.status(
                    client, None, timeout_s=min(timeout_s, actions.READ_SECONDS)
                )
                refusal, _ = release_rollout.precheck_router_pair(
                    before_doc,
                    urls,
                    release_changed=changes.release_changed,
                    allow_outage=allow_outage,
                )
                if refusal:
                    if view is not None and "router-precheck" in view.rows:
                        view.ended("router-precheck", "standby", "failed")
                    raise RollGateError(refusal)
                if view is not None and "router-precheck" in view.rows:
                    view.passed("router-precheck", "primary")
                    view.passed("router-precheck", "standby")

            pulled_by_host: dict[str, dict[str, Any]] = {}
            images_dirs: dict[str, Path] = {}
            if changes.release_changed:
                failed_stage_key = "release-images"
                if view is not None and "release-images" in view.rows:
                    img_insts = list(view.rows["release-images"].instances)
                    view.stage("release-images", img_insts)
                    for h_id in img_insts:
                        view.started("release-images", h_id, 1)
                roll_ssh = SSH({**stage_env, **env}, roll_dir / "logs")
                try:
                    pulled_by_host = release_rollout.pull_release_images(
                        deployment, roll_dir, roll_ssh, announce=roll_announce
                    )
                except BaseException:
                    if view is not None and "release-images" in view.rows:
                        first_unsettled = next(
                            (
                                h_id
                                for h_id, inst in view.rows["release-images"].instances.items()
                                if inst.state != progress.DONE
                            ),
                            host_ids[0] if host_ids else "hosts",
                        )
                        view.ended("release-images", first_unsettled, "failed")
                    raise
                if view is not None and "release-images" in view.rows:
                    for h_id in list(view.rows["release-images"].instances):
                        view.passed("release-images", h_id)
                images_dirs = {
                    host_id: Path(info["directory"]) for host_id, info in pulled_by_host.items()
                }
            else:
                roll_ssh = SSH({**stage_env, **env}, roll_dir / "logs")

            engine_summary: dict[str, Any] | None = None
            sidecar_identities: dict[str, dict[str, Any]] = {}
            if changes.engine_image_changed or not changes.release_changed:
                failed_stage_key = "engine-roll"
                driver = SSHHostDriver(
                    deployment,
                    record,
                    stage_env,
                    remote_dir,
                    roll_dir,
                    attempt_id,
                    specs_by_id,
                    loaded_fleet,
                    images_dirs=images_dirs,
                )
                engine_summary = await _execute_rollout(
                    client,
                    driver,
                    new_image=new_image,
                    orig_image=orig_image,
                    configured_order=configured_order,
                    specs_by_id=specs_by_id,
                    deadline_s=deadline_s,
                    timeout_s=timeout_s,
                    stop_after=stop_after,
                    announce=roll_announce,
                    view=view,
                )
                if not changes.release_changed or not engine_summary["promoted"]:
                    for rel_stage in (
                        "witness-upgrade",
                        "router-upgrade",
                        "load-balancer",
                    ):
                        _hold_roll_stage(view, rel_stage)
                    return engine_summary
            else:
                failed_stage_key = "sidecar-upgrade"
                if view is not None and "sidecar-upgrade" in view.rows:
                    view.stage("sidecar-upgrade", list(view.rows["sidecar-upgrade"].instances))
                try:
                    sidecar_identities = release_rollout.roll_sidecars(
                        deployment,
                        record,
                        stage_env,
                        remote_dir,
                        roll_dir,
                        attempt_id,
                        loaded_fleet,
                        pulled_by_host,
                        roll_ssh,
                        announce=roll_announce,
                    )
                except BaseException:
                    if view is not None and "sidecar-upgrade" in view.rows:
                        bad_role = next(
                            (
                                r
                                for r, inst in view.rows["sidecar-upgrade"].instances.items()
                                if inst.state != progress.DONE
                            ),
                            engine_roles[0] if engine_roles else "sidecars",
                        )
                        view.ended("sidecar-upgrade", bad_role, "failed")
                    raise
                if view is not None and "sidecar-upgrade" in view.rows:
                    for r in list(view.rows["sidecar-upgrade"].instances):
                        view.passed("sidecar-upgrade", r)

            witness_identity: dict[str, Any] | None = None
            witness_evidence: dict[str, Any] | None = None
            if len(urls) >= 2:
                failed_stage_key = "witness-upgrade"
                if view is not None and "witness-upgrade" in view.rows:
                    view.stage("witness-upgrade", ["witness"])
                    view.started("witness-upgrade", "witness", 1)
                try:
                    witness_identity, witness_evidence = release_rollout.roll_witness(
                        deployment,
                        record,
                        remote_dir,
                        roll_dir,
                        attempt_id,
                        loaded_fleet,
                        pulled_by_host,
                        roll_ssh,
                        announce=roll_announce,
                    )
                except BaseException:
                    if view is not None and "witness-upgrade" in view.rows:
                        view.ended("witness-upgrade", "witness", "failed")
                    raise
                if view is not None and "witness-upgrade" in view.rows:
                    view.passed("witness-upgrade", "witness")

            failed_stage_key = "router-upgrade"
            if view is not None and "router-upgrade" in view.rows:
                r_insts = list(view.rows["router-upgrade"].instances)
                view.stage("router-upgrade", r_insts)
                view.started("router-upgrade", r_insts[0], 1)
            try:
                router_result = await release_rollout.roll_routers(
                    client,
                    deployment,
                    record,
                    remote_dir,
                    roll_dir,
                    attempt_id,
                    loaded_fleet,
                    pulled_by_host,
                    roll_ssh,
                    allow_outage=allow_outage,
                    timeout_s=timeout_s,
                    announce=roll_announce,
                )
            except BaseException:
                if view is not None and "router-upgrade" in view.rows:
                    bad_r = next(
                        (
                            r
                            for r, inst in view.rows["router-upgrade"].instances.items()
                            if inst.state != progress.DONE
                        ),
                        "router",
                    )
                    view.ended("router-upgrade", bad_r, "failed")
                raise
            if view is not None and "router-upgrade" in view.rows:
                for r in list(view.rows["router-upgrade"].instances):
                    view.passed("router-upgrade", r)

            lb_identity: dict[str, Any] | None = None
            if len(urls) >= 2:
                failed_stage_key = "load-balancer"
                if view is not None and "load-balancer" in view.rows:
                    view.stage("load-balancer", ["haproxy"])
                    view.started("load-balancer", "haproxy", 1)
                try:
                    lb_identity = release_rollout.roll_load_balancer(
                        deployment,
                        record,
                        remote_dir,
                        roll_dir,
                        attempt_id,
                        pulled_by_host,
                        roll_ssh,
                        announce=roll_announce,
                    )
                except BaseException:
                    if view is not None and "load-balancer" in view.rows:
                        view.ended("load-balancer", "haproxy", "failed")
                    raise
                if view is not None and "load-balancer" in view.rows:
                    view.passed("load-balancer", "haproxy")

            release_rollout.adopt_release_rollout(
                deployment,
                env,
                pulled_by_host=pulled_by_host,
                sidecar_identities=sidecar_identities,
                witness_identity=witness_identity,
                witness_evidence=witness_evidence,
                router_result=router_result,
                lb_identity=lb_identity,
                roll_dir=roll_dir,
            )
            base: dict[str, Any] = (
                dict(engine_summary)
                if engine_summary is not None
                else {
                    "previous_image": orig_image,
                    "image": new_image,
                    "image_id": None,
                    "current_build": (
                        EngineContract(**current_contract_doc).fingerprint()
                        if isinstance(current_contract_doc, dict)
                        else None
                    ),
                    "next_build": None,
                    "order": [],
                    "replaced": [],
                    "rolled_back": [],
                    "promoted": True,
                    "stopped_after": None,
                    "steps": [],
                }
            )
            return {
                **base,
                "release": env.get(RELEASE[0]),
                "sidecars": sorted(sidecar_identities),
                "routers": router_result["order"],
                "router": router_result["router"],
                "shadowing": router_result["shadowing"],
                "load_balancer": lb_identity["host"] if lb_identity is not None else None,
            }

        try:
            with (
                view.shown() if view is not None else contextlib.nullcontext(),
                open_router_client(
                    {**stage_env, **env},
                    urls,
                    token,
                    timeout_s,
                    roll_dir / "logs" / "router",
                ) as client,
            ):
                summary = asyncio.run(_run_all(client))
        except (RollTransportError, NoController, actions.FleetError) as error:
            action_record.append(
                directory,
                {
                    "target": "ssh",
                    "run": str(directory),
                    "action": "roll",
                    "outcome": actions.FAILED,
                    "image": new_image,
                    "error": str(error),
                    "at": started_at,
                    "finished_at": datetime.now(UTC).isoformat(),
                },
            )
            if view is not None:
                view.failed(
                    progress.Failure(
                        key=failed_stage_key,
                        status="error",
                        cause=str(error),
                        log="",
                        evidence=str(roll_dir),
                        recovery=(
                            "Check SSH and router reachability, then rerun narwhal deploy roll."
                        ),
                    )
                )
                notify_completion(view.console.file, title="narwhal deploy roll", status="failed")
                results.set_data({"run": str(directory)})
                results.record_error("operation_failed", str(error), stage="roll")
                results.set_status("error")
                if not sys.stderr.isatty():
                    print(f"narwhal: deploy roll: {error}", file=sys.stderr)
                return 4
            return _operation_failed(str(error), {"run": str(directory)})
        except RollGateError as error:
            action_record.append(
                directory,
                {
                    "target": "ssh",
                    "run": str(directory),
                    "action": "roll",
                    "outcome": actions.REFUSED,
                    "image": new_image,
                    "error": str(error),
                    "at": started_at,
                    "finished_at": datetime.now(UTC).isoformat(),
                },
            )
            if view is not None:
                view.failed(
                    progress.Failure(
                        key=failed_stage_key,
                        status="failed_gate",
                        cause=str(error),
                        log="",
                        evidence=str(roll_dir),
                        recovery="Repair the reported gate failure and rerun narwhal deploy roll.",
                    )
                )
                notify_completion(view.console.file, title="narwhal deploy roll", status="failed")
                results.set_data({"run": str(directory)})
                results.record_error("gate_failed", str(error), stage="roll")
                results.set_status("failed_gate")
                if not sys.stderr.isatty():
                    print(f"narwhal: deploy roll: {error}", file=sys.stderr)
                return 1
            return _gate_failed(str(error), {"run": str(directory)})

        data = {"run": str(directory), **summary}
        action_record.append(
            directory,
            {
                "target": "ssh",
                "run": str(directory),
                "action": "roll",
                "outcome": actions.OK,
                "image": new_image,
                "image_id": summary.get("image_id"),
                "release": summary.get("release"),
                "replaced": summary["replaced"],
                "rolled_back": summary["rolled_back"],
                "routers": summary.get("routers", []),
                "promoted": summary["promoted"],
                "at": started_at,
                "finished_at": datetime.now(UTC).isoformat(),
            },
        )
        results.set_data(data)
        if view is not None:
            facts: list[tuple[str, str]] = []
            if summary.get("release"):
                title = f"Rolled fleet to release {summary['release']}"
                facts.append(("Release", str(summary["release"])))
                if summary["replaced"]:
                    facts.append(("Engines", f"{len(summary['replaced'])} upgraded"))
                elif summary.get("sidecars"):
                    facts.append(("Sidecars", f"{len(summary['sidecars'])} upgraded"))
                if summary.get("routers"):
                    facts.append(("Routers", ", ".join(str(r) for r in summary["routers"])))
            elif summary["promoted"]:
                title = f"Promoted build {summary['current_build']}"
                facts.append(("Image", str(new_image)))
                facts.append(("Build", str(summary["current_build"])))
                facts.append(("Engines", f"{len(summary['replaced'])} upgraded"))
            else:
                title = (
                    f"Rolled {len(summary['replaced'])} of {len(summary['order'])} engines "
                    "(paused before promotion)"
                )
                facts.append(("Image", str(new_image)))
                facts.append(
                    ("Builds", f"next {summary['next_build']} alongside {summary['current_build']}")
                )
                facts.append(
                    ("Upgraded", f"{len(summary['replaced'])}/{len(summary['order'])} engines")
                )
            facts.append(("Run", str(directory)))
            next_cmds = (
                (f"narwhal deploy roll --run {directory}  # resume and promote rollout",)
                if not summary["promoted"]
                else (f"narwhal fleet status --run {directory}  # inspect fleet membership",)
            )
            view.succeeded(title, facts, next_cmds)
            notify_completion(view.console.file, title="narwhal deploy roll", status="done")
            return 0
        if summary.get("release"):
            engines_part = (
                f"{len(summary['replaced'])} engines and "
                if summary["replaced"]
                else (f"{len(summary.get('sidecars') or ())} sidecars and ")
            )
            print(
                f"Rolled {engines_part}{len(summary.get('routers') or ())} router(s) to "
                f"release {summary['release']}."
            )
        elif summary["promoted"]:
            print(
                f"Rolled {len(summary['replaced'])} engines to {new_image} and promoted build "
                f"{summary['current_build']}."
            )
        else:
            print(
                f"Rolled {len(summary['replaced'])} of {len(summary['order'])} engines to "
                f"{new_image}; next build {summary['next_build']} serves alongside "
                f"{summary['current_build']}."
            )
        return 0
