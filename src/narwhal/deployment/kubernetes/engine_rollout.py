"""Rolling engine-image and Narwhal release upgrades on Kubernetes."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import functools
import hashlib
import json
import math
import re
import shlex
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from narwhal import __version__
from narwhal.contracts import canonical_digest
from narwhal.files import digest as file_digest
from narwhal.files import replace_private, write_private
from narwhal.runtime.kubernetes_api import CONFIG_MAP, JOB, POD, SERVICE, STATEFUL_SET

from ...backends import DEFAULT_BACKEND
from ...backends import load as load_backend
from ...config import EngineContract, EngineSpec
from ...config.model import attested_contract_fields
from ...engines.attestation import AttestationDocument
from ...engines.builds import NEXT, build_problem
from ...engines.validation import validation_pairs
from ...fleet import actions as fleet_actions
from ...fleet import warm_standby as fleet_warm_standby
from ...profiling import store as profile_store
from ...profiling.calibration import (
    promote_build_evidence,
    remove_build_evidence,
    write_build_evidence,
)
from ...types import Role
from .. import engine_rollout as shared_rollout
from .. import kubernetes_gate, remote
from ..attestation_contract.pod_engine import CONTAINERS
from ..capacity import cache_groups
from ..launch_engine import checkpoint as checkpoint_manifest
from ..launch_engine import engine_set
from ..launch_engine.backend import ModelFormats, cache_capture, engine_backend, launcher
from ..launch_engine.evidence import write_json
from ..launch_engine.kubernetes import API_KEY_SECRET_ENV, POD_RECORDS, SIDECAR_IMAGE_ENV
from ..launch_engine.plan import API_KEY_ENV, gpu_transport
from ..pipeline import run_record, stages, target_stages
from ..pipeline.deploy_graph import CACHE_CAPTURE
from ..pipeline.graph import INPUT, LIVE, Stage
from ..pipeline.run_record import FAILED, PASSED, TIMEOUT, key
from ..pipeline.runner.context import StageContext
from ..pipeline.runner.contract import Cancelled, Input, StageFailed, Stop
from ..pipeline.runner.run import Run
from ..pipeline.stages import StageTimeout
from ..provision import discovery
from ..provision.engine_launch import check_hardware, load_launches, profiling_limits
from ..provision.inspection_probe import SHARED
from ..spec import fleet_env, router_settings
from ..spec.fleet_resource import identity as fleet_resource
from ..spec.inputs import node_number, settings
from ..spec.role_env import (
    HELPER_DIRECTORY,
    helpers,
    read_environment,
    select_values,
    write_environment,
)
from ..spec.topology import GONE
from . import inputs as k8s_inputs
from . import jobs, placement, rollout
from . import objects as kubernetes_objects
from .graph import KUBERNETES_GRAPH
from .inputs import GPU_RESOURCE, MODEL, MODEL_VOLUME, POD_INPUTS, RUNTIME_CLASS, STATE
from .target import contexts
from .target.engines import (
    ENGINE_CONTAINER,
    IMAGE_FAILURES,
    POD_COPY,
    PUBLISH_SECONDS,
    SIDECAR_CONTAINER,
    START_SECONDS,
)
from .target.measurement import ROUTER_HOME
from .target.routers import CONTROL_SECONDS

if TYPE_CHECKING:
    from .target.deployment import KeyedRunner, KubernetesDeployment

STATE_FILE = "state.json"
RELEASE_STATE_FILE = "release-state.json"
DEFAULT_DEADLINE_S = 300.0
DEFAULT_TIMEOUT_S = 600.0
MIN_SIDECAR_ROLL_ENGINES = 3
_NODE_IMAGE = re.compile(r"NARWHAL_NODE_[0-9]+_ENGINE_IMAGE")
_FETCH = "python -m narwhal.deployment.attestation_contract.cli fetch"
_HOST_HTTP = "python -m narwhal.deployment.host_http"

ROLL_POD_PROBE = (
    SHARED
    + r"""
import os, re
from importlib.metadata import distributions

try:
    loader = subprocess.run(["/bin/sh", "-c", "command -v cat"], capture_output=True).returncode
except OSError:
    loader = 1
if loader:
    raise RuntimeError(
        "The engine image has no /bin/sh with cat, which the container needs to load its "
        "credential files before the engine starts"
    )
model = model_facts(inputs["model_dir"])
wanted = re.compile(inputs["packages"])
packages = {
    d.metadata["Name"].lower(): d.version
    for d in distributions()
    if wanted.fullmatch(d.metadata["Name"].lower())
}
environment = image_environment(
    sorted(os.environ.items()),
    tuple(inputs["environment_prefixes"]),
    {*inputs["job_environment"], *inputs["managed_environment"]},
)
print(
    json.dumps(
        {
            **model,
            "packages": packages,
            "image_environment": environment,
        }
    )
)
"""
)


@dataclass
class _RollContext(contexts.LiveContext):
    """Execution context for rolling-upgrade gate Jobs stored under `roll/`."""

    stage: str = "roll"
    instance: str = ""
    attempt: int = 1
    sub_dir: str = "roll"
    stop: Stop | None = None

    def __post_init__(self) -> None:
        self.directory = self.run_directory / self.sub_dir
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.run_id = str(run_record.read(self.run_directory)["run_id"])

    @property
    def cancelled(self) -> bool:
        """True when the fleet pass was cancelled for `discover`."""
        return bool(self.stop is not None and self.stop.cancelled("discover"))


@dataclass(frozen=True)
class _CandidateBuild:
    """Inspected candidate image, derived package, prepared launches, and engine manifests."""

    image: str
    discover_dir: Path
    prepare_dir: Path
    desired_objects: list[dict[str, Any]]
    observations: Mapping[str, Any]
    launch_products: Mapping[str, Mapping[str, str]]


def _copy_file_private(source: Path, destination: Path) -> None:
    """Copy `source` to `destination` with private file permissions."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace_private(destination, source.read_bytes())


def _copy_tree_private(source: Path, destination: Path) -> None:
    """Recursively copy files from `source` to `destination` with private permissions."""
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item in sorted(source.rglob("*")):
        rel = item.relative_to(source)
        target = destination / rel
        if item.is_dir():
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif item.is_file():
            _copy_file_private(item, target)


def _spec_payload(spec: EngineSpec, role: str) -> dict[str, Any]:
    """Serialize `spec` with `role` for router membership and pair-join APIs."""
    return {
        "iid": spec.iid,
        "url": spec.url,
        "attestation_url": spec.attestation_url,
        "role": role,
        **({"pin": True} if spec.pin else {}),
        **({"node": spec.node} if spec.node else {}),
    }


def _role_of(iid: str) -> str:
    """Convert an engine ID like `n1` into its Kubernetes pod role name `engine-1`."""
    return f"engine-{int(iid.removeprefix('n'))}"


def _read_roll_state(directory: Path) -> dict[str, Any] | None:
    """Read saved in-progress rollout state from `roll/state.json`, or return None."""
    marker = directory / "roll" / STATE_FILE
    if not marker.is_file():
        return None
    try:
        doc = placement.read_json(marker)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _write_roll_state(directory: Path, state: Mapping[str, Any]) -> None:
    """Persist in-progress rollout state atomically to `roll/state.json`."""
    marker = directory / "roll" / STATE_FILE
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace_private(marker, (json.dumps(dict(state), indent=2, sort_keys=True) + "\n").encode())


def _failed_stage_error(stage_key: str, message: str, *, timed_out: bool = False) -> StageFailed:
    """Build a `StageFailed` exception without marking the fleet's engines stopped."""
    stage_name, _, rest = stage_key.partition("[")
    instance = rest.removesuffix("]") if rest else ""
    now = time.time()
    entry = {
        "stage": stage_name,
        "instance": instance,
        "attempt": 1,
        "status": TIMEOUT if timed_out else FAILED,
        "started_at": now,
        "ended_at": now,
        "failure": {
            "message": message,
            "recovery": "fix the reported error and reconcile again",
        },
    }
    return StageFailed(stage_key, entry)


@dataclass(frozen=True)
class _RollChanges:
    """Classified Kubernetes changes eligible for rolling engine or release upgrades."""

    orig_engine_image: str
    new_engine_image: str
    orig_sidecar_image: str
    new_sidecar_image: str
    orig_fabric_image: str
    new_fabric_image: str
    revision_changed: bool

    @property
    def engine_image_changed(self) -> bool:
        """True when `spec.engines.image` differs from the recorded image."""
        return self.new_engine_image != self.orig_engine_image

    @property
    def sidecar_image_changed(self) -> bool:
        """True when the Narwhal sidecar and router image changed."""
        return self.new_sidecar_image != self.orig_sidecar_image


def _recorded_release_images(
    deployment: KubernetesDeployment, roles: Sequence[str]
) -> tuple[str, str, str, bool] | None:
    """Read `(engine_image, sidecar_image, fabric_image, has_release_file)` from stage outputs."""
    try:
        discover_dir = deployment.recorded("discover")
        first_obs = placement.read_json(discover_dir / "inspection" / f"{roles[0]}.json")
        orig_engine = str(first_obs["image_id"])
    except (OSError, ValueError, KeyError):
        return None
    orig_sidecar = ""
    orig_fabric = ""
    has_release_file = False
    release_file = discover_dir / "config" / "release.json"
    if release_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            doc = placement.read_json(release_file)
            if isinstance(doc, Mapping):
                orig_sidecar = str(doc.get("sidecar_image") or "")
                orig_fabric = str(doc.get("fabric_image") or "")
                has_release_file = bool(orig_sidecar and orig_fabric)
    if not orig_sidecar:
        with contextlib.suppress(OSError, ValueError, KeyError):
            plan_doc = placement.read_json(
                deployment.recorded("engine-prepare", roles[0]) / "launch" / "launch.json"
            )
            if isinstance(plan_doc, Mapping):
                k8s_block = plan_doc.get("kubernetes")
                if isinstance(k8s_block, Mapping) and k8s_block.get("sidecar_image"):
                    orig_sidecar = str(k8s_block["sidecar_image"])
    if not orig_sidecar:
        for stage, kind_name, container_name in (
            ("install", engine_set.STATEFULSET, SIDECAR_CONTAINER),
            ("router-start", kubernetes_objects.ROUTER_SET, kubernetes_objects.ROUTER),
        ):
            with contextlib.suppress(OSError, ValueError, KeyError):
                objects = placement.read_json(deployment.recorded(stage) / "objects.json")
                if not isinstance(objects, list):
                    continue
                for obj in objects:
                    obj_name = (
                        str((obj.get("metadata") or {}).get("name") or "")
                        if isinstance(obj, Mapping)
                        else ""
                    )
                    if (
                        isinstance(obj, Mapping)
                        and obj.get("kind") == "StatefulSet"
                        and (
                            obj_name == kind_name
                            or (
                                stage == "install"
                                and obj_name.startswith(f"{engine_set.STATEFULSET}-")
                            )
                        )
                    ):
                        containers = ((obj.get("spec") or {}).get("template") or {}).get(
                            "spec", {}
                        ).get("containers") or []
                        for entry in containers:
                            if entry.get("name") == container_name and entry.get("image"):
                                orig_sidecar = str(entry["image"])
                                break
            if orig_sidecar:
                break
    if not orig_sidecar:
        orig_sidecar = deployment.env.get(SIDECAR_IMAGE_ENV, "")
    if not orig_fabric:
        orig_fabric = deployment.env.get(fleet_resource.FABRIC_IMAGE_ENV, "")
    return orig_engine, orig_sidecar, orig_fabric, has_release_file


def _pre_release_discovery_matches(
    deployment: KubernetesDeployment,
    roles: Sequence[str],
    restored_env: Mapping[str, str],
) -> bool:
    """Verify non-image discovery inputs against recorded outputs without `release.json`."""
    try:
        discover_dir = deployment.recorded("discover")
        recorded_fleet = placement.read_json(discover_dir / "config" / "fleet.json")
        recorded_launches = placement.read_json(discover_dir / "config" / "engine-launch.json")
        recorded_sources = placement.read_json(
            discover_dir / "config" / "engine-launch.sources.json"
        )
        observations = {
            role: placement.read_json(discover_dir / "inspection" / f"{role}.json")
            for role in roles
        }
        prep_dir = deployment.recorded("engine-prepare", roles[0])
        recorded_plan = placement.read_json(prep_dir / "launch" / "launch.json")
        k8s_plan = recorded_plan.get("kubernetes") or {}
    except (OSError, ValueError, KeyError):
        return False

    topo_env = dict(deployment.topology_env())
    topo_env.update(restored_env)
    hosts = deployment.nodes.hosts()
    try:
        built_fleet, built_launches, built_sources, _ = discovery.build_records(
            hosts, topo_env, observations, discover_dir / "inspection"
        )
    except (OSError, ValueError, KeyError):
        return False
    if restored_env.get(API_KEY_SECRET_ENV):
        built_fleet.setdefault("engine", {})["engine_api_key_env"] = API_KEY_ENV
    built_fleet.setdefault("engine", {})["attestation_key_path"] = (
        f"{fleet_resource.ATTESTATION_KEY_MOUNT}/key"
    )
    for role, entry in built_launches["engines"].items():
        if entry["transfer"]["transport"] == "ucx_tcp":
            entry["transfer"]["gpu_tls"] = gpu_transport(
                role, entry["transfer"], entry["gpu_visibility_env"], pod=True
            )
    for doc in (built_fleet, recorded_fleet):
        engine_block = doc.get("engine")
        if isinstance(engine_block, dict):
            engine_block.pop("engine_api_key_env", None)
            engine_block.pop("attestation_key_path", None)
    if (
        built_fleet != recorded_fleet
        or built_launches != recorded_launches
        or built_sources != recorded_sources
    ):
        return False

    try:
        run_user, run_group = k8s_inputs.run_as(restored_env)
        side_user = k8s_inputs.sidecar_user(restored_env)
        api_secret = k8s_inputs.api_key_secret(restored_env)
        wanted_model_vol = json.loads(restored_env[MODEL_VOLUME])
    except (ValueError, KeyError):
        return False
    rdma_wanted = restored_env.get(k8s_inputs.RDMA_RESOURCE) or None
    if (
        k8s_plan.get("gpu_resource") != deployment.nodes.gpu_resource()
        or k8s_plan.get("rdma_resource") != rdma_wanted
        or k8s_plan.get("model_volume") != wanted_model_vol
        or k8s_plan.get("service_account") != restored_env.get(k8s_inputs.ENGINE_ACCOUNT, "")
        or k8s_plan.get("sidecar_user") != side_user
        or k8s_plan.get("sidecar_group") != run_group
        or k8s_plan.get("api_key_secret") != api_secret
        or (k8s_plan.get("runtime_class") or "") != restored_env.get(RUNTIME_CLASS, "")
    ):
        return False

    with contextlib.suppress(OSError, ValueError, KeyError):
        router_objs = placement.read_json(deployment.recorded("router-start") / "objects.json")
        if isinstance(router_objs, list):
            for obj in router_objs:
                if (
                    isinstance(obj, Mapping)
                    and obj.get("kind") == "StatefulSet"
                    and (obj.get("metadata") or {}).get("name") == kubernetes_objects.ROUTER_SET
                ):
                    pod_spec = ((obj.get("spec") or {}).get("template") or {}).get("spec") or {}
                    sec = pod_spec.get("securityContext") or {}
                    if sec.get("runAsUser") not in (None, run_user) or sec.get(
                        "runAsGroup"
                    ) not in (
                        None,
                        run_group,
                    ):
                        return False
                    for volume in pod_spec.get("volumes") or ():
                        pvc = (
                            volume.get("persistentVolumeClaim")
                            if isinstance(volume, Mapping)
                            else None
                        )
                        if (
                            isinstance(pvc, Mapping)
                            and volume.get("name") == "state"
                            and pvc.get("claimName") != restored_env.get(k8s_inputs.STATE_CLAIM, "")
                        ):
                            return False
    return True


def _check_roll_changes(
    deployment: KubernetesDeployment,
    record: Mapping[str, Any],
    keyed: Mapping[str, Input],
    roles: Sequence[str],
) -> _RollChanges | None:
    """Return `_RollChanges` when only engine or Narwhal release images changed."""
    salt = run_record.find_salt(deployment.directory)
    if salt is None:
        return None
    recorded_inputs = record.get("inputs") or {}
    revision_changed = False
    for name, item in keyed.items():
        if name == "discovery":
            continue
        recorded = recorded_inputs.get(name)
        if not isinstance(recorded, Mapping):
            return None
        differs = recorded.get("digest") != run_record.keyed(salt, item.digest)
        if name == "revision":
            revision_changed = differs
            continue
        if name == "router":
            continue
        if differs:
            return None

    has_state = _read_roll_state(deployment.directory) is not None
    recorded_disc = (recorded_inputs.get("discovery") or {}).get("digest")
    current_disc = run_record.keyed(salt, keyed["discovery"].digest)
    disc_changed = recorded_disc != current_disc
    if not disc_changed and not revision_changed and not has_state:
        return None
    if any(_NODE_IMAGE.fullmatch(k) for k in deployment.env):
        return None
    new_engine = deployment.env.get("NARWHAL_ENGINE_IMAGE", "")
    new_sidecar = deployment.env.get(SIDECAR_IMAGE_ENV, "")
    new_fabric = deployment.env.get(fleet_resource.FABRIC_IMAGE_ENV, "")
    if not new_engine:
        return None
    recorded_imgs = _recorded_release_images(deployment, roles)
    if recorded_imgs is None:
        return None
    orig_engine, orig_sidecar, orig_fabric, has_release_file = recorded_imgs
    restored_env = {
        **deployment.env,
        "NARWHAL_ENGINE_IMAGE": orig_engine,
        SIDECAR_IMAGE_ENV: orig_sidecar,
        fleet_resource.FABRIC_IMAGE_ENV: orig_fabric,
    }
    restored_facts = {
        name: value
        for name, value in restored_env.items()
        if k8s_inputs.fact_of(name) == "discovery"
    }
    restored_digest = run_record.keyed(salt, Input.value(restored_facts, "the fleet").digest)
    if recorded_disc is not None and restored_digest != recorded_disc:
        if has_release_file or new_sidecar == orig_sidecar:
            return None
        if not _pre_release_discovery_matches(deployment, roles, restored_env):
            return None
    return _RollChanges(
        orig_engine_image=orig_engine,
        new_engine_image=new_engine,
        orig_sidecar_image=orig_sidecar,
        new_sidecar_image=new_sidecar,
        orig_fabric_image=orig_fabric,
        new_fabric_image=new_fabric,
        revision_changed=revision_changed,
    )


def _eligible(
    deployment: KubernetesDeployment,
    keyed: Mapping[str, Input],
    *,
    until: str | None,
) -> tuple[dict[str, Any], _RollChanges] | None:
    """Return `(record, changes)` when `deployment` qualifies for a rolling upgrade."""
    if deployment.dry or until not in (None, "router-start"):
        return None
    if not (deployment.directory / run_record.RECORD).is_file():
        return None
    if fleet_warm_standby.CordonStore(deployment.directory).load():
        return None
    record = run_record.read(deployment.directory)
    if record.get("target") != "kubernetes":
        return None
    stages_map = record.get("stages") or {}
    for required in ("access", "discover", "install", "fleet-limits", "preflight", "router-start"):
        entry = stages_map.get(required)
        if not isinstance(entry, Mapping) or entry.get("status") != PASSED:
            return None
    try:
        roles = deployment.engines()
        limits_dir = deployment.recorded("fleet-limits")
        loaded_fleet = placement.read_json(limits_dir / "fleet.json")
    except (OSError, ValueError, KeyError):
        return None
    if len(roles) < 2:
        return None
    changes = _check_roll_changes(deployment, record, keyed, roles)
    if changes is None:
        return None
    has_state = _read_roll_state(deployment.directory) is not None
    if changes.engine_image_changed or has_state:
        if len(roles) < shared_rollout.MIN_ROLL_ENGINES:
            return None
        policy = (loaded_fleet.get("recovery") or {}).get("engine_restart_policy") or (
            loaded_fleet.get("engine") or {}
        ).get("restart_policy")
        wanted_settings = router_settings.read(deployment.env)
        wanted_policy = (wanted_settings.get("recovery") or {}).get("engine_restart_policy") or (
            wanted_settings.get("engine") or {}
        ).get("restart_policy")
        if policy == "whole_wave" or wanted_policy == "whole_wave":
            return None
        if any(
            entry.get("shared_device") is not None for entry in loaded_fleet.get("engines") or []
        ):
            return None
    cluster = deployment.cluster()
    sts_names = sorted({deployment.engine_stages.statefulset_name(role) for role in roles})
    for sts_name in sts_names:
        engine_sts = cluster.get(STATEFUL_SET, sts_name)
        if engine_sts is None or not kubernetes_objects.controlled(deployment.owner(), engine_sts):
            return None
    if deployment.routers._routers(cluster) is None:
        return None
    return record, changes


def _check_colocated_peer_release(deployment: KubernetesDeployment, backend_name: str) -> None:
    """Reject colocated engine nodes whose settings keep a stopped peer's GPU memory."""
    engine_launcher = launcher(backend_name)
    package = deployment.package()
    for host in deployment.nodes.hosts():
        engine_roles = [role for role in host.roles if role.startswith("engine-")]
        if len(engine_roles) < 2:
            continue
        for role in engine_roles:
            launch_path = package / host.id / f"engine-launch.{role}.json"
            if launch_path.is_file():
                record = placement.read_json(launch_path)
                if problem := engine_launcher.colocated_roll_problem(host.id, record):
                    raise shared_rollout.RollGateError(problem)
            with contextlib.suppress(OSError, ValueError):
                checked_path = deployment.recorded("engine-check", role) / "checked.json"
                if (
                    checked_path.is_file()
                    and placement.read_json(checked_path).get("peer_release") is False
                ):
                    raise shared_rollout.RollGateError(
                        f"colocated engines on {host.id} do not release a stopped peer's GPU "
                        "memory; set UCX_CUDA_IPC_CACHE to n in spec.engines.launch and reconcile "
                        "before rolling"
                    )


class _KubernetesRollDriver:
    """Kubernetes gate-Job and pod-replacement driver for rolling engine upgrades."""

    def __init__(
        self,
        deployment: KubernetesDeployment,
        record: Mapping[str, Any],
        *,
        attempt_id: str,
        roll_dir: Path,
        state_roll_dir: str,
        loaded_fleet: Mapping[str, Any],
        specs_by_id: Mapping[str, EngineSpec],
        stop: Stop | None,
    ) -> None:
        self.deployment = deployment
        self.record = record
        self.run_id = str(record["run_id"])
        self.attempt_id = attempt_id
        self.roll_dir = roll_dir
        self.state_roll_dir = state_roll_dir
        self.loaded_fleet = dict(loaded_fleet)
        self.specs_by_id = dict(specs_by_id)
        self.stop = stop
        self.limits_dir = roll_dir / "limits"
        self.limits_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._step_seq = 0
        self._profile_step = 0
        self._measured_files: list[str] = []
        self._base_initialized = False
        self._engine_objects_applied = False
        self._role_artifacts: dict[str, dict[str, Any]] = {}
        backend_name = (
            (loaded_fleet.get("engine") or {}).get("backend")
            or deployment.env.get("NARWHAL_ENGINE_BACKEND")
            or DEFAULT_BACKEND
        )
        self.backend_name = str(backend_name)
        loaded_backend = load_backend(self.backend_name)
        connector = (loaded_fleet.get("engine") or {}).get(
            "connector"
        ) or loaded_backend.default_connector
        self._switcher = loaded_backend.role_switcher(connector)
        self._concurrent = loaded_backend.connector(connector).concurrent
        self._captures_cache = cache_capture(launcher(self.backend_name)) is not None

    @property
    def engine_held(self) -> bool:
        """Return True when each engine holds its own role state."""
        return self._switcher.engine_held

    @property
    def first_token_timeout_s(self) -> float:
        """Return the fleet's first-token timeout in seconds."""
        return float((self.loaded_fleet.get("engine") or {})["first_token_timeout_s"])

    def _check_cancelled(self) -> None:
        """Raise `Cancelled` if the controller cancelled this reconciliation pass."""
        if self.stop is not None and self.stop.cancelled("discover"):
            raise Cancelled("rolling engine upgrade was cancelled")

    def _context(self, tag: str) -> StageContext:
        """Allocate a `RollContext` with a unique instance and attempt counter."""
        self._check_cancelled()
        self._step_seq += 1
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", tag).strip("-") or "step"
        return cast(
            StageContext,
            _RollContext(
                self.deployment.directory,
                stage="roll",
                instance=safe[:48],
                attempt=self._step_seq,
                sub_dir=f"roll/attempt-{self.attempt_id}/{self._step_seq:03d}-{safe[:40]}",
                stop=self.stop,
            ),
        )

    def _builds_gate(
        self,
        request: Mapping[str, Any],
        *,
        tag: str,
        evidence_dir: str | None = None,
        state: Mapping[str, bool] | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        require_control: bool = True,
    ) -> dict[str, Any]:
        """Run one `host_http builds` action in a `router-check` Job and return `result.json`."""
        ctx = self._context(f"builds-{tag}")
        urls = shlex.join(self.deployment.routers.router_urls())
        cmd_parts = [_HOST_HTTP, "builds", "--request", json.dumps(dict(request))]
        if evidence_dir is not None:
            cmd_parts += ["--evidence-dir", evidence_dir]
        script = (
            f"{_HOST_HTTP} control {CONTROL_SECONDS} {urls} >&2 || exit 1\n"
            if require_control
            else ""
        )
        script += f"exec {shlex.join(cmd_parts)} {urls}\n"
        gate_seconds = max(jobs.JOB_SECONDS["router-check"], math.ceil(timeout_s) + 60)
        result = self.deployment.gates.gate(
            ctx,
            jobs.Gate(
                "router-check",
                tag,
                ["sh", "-c", script],
                plain=True,
                seconds=gate_seconds,
                state=dict(state or {}),
            ),
        )
        found = remote.files(result.output).get("result.json")
        if found is None:
            raise jobs.GateOutputError(
                f"Job {result.name} did not return a result. Last lines: "
                f"{jobs.output_tail(result.output)}"
            )
        document = jobs.gate_json(result, found, "result")
        if not isinstance(document, dict):
            raise jobs.GateOutputError(f"Job {result.name} returned a non-object JSON result")
        return document

    def router_status_and_builds(
        self, configured_payloads: Sequence[Mapping[str, Any]], *, timeout_s: float
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Query router status and `/narwhal/engine-builds` in a `router-check` gate Job."""
        doc = self._builds_gate(
            {"verb": "status", "fleet_engines": list(configured_payloads), "timeout_s": timeout_s},
            tag="status",
            timeout_s=timeout_s,
            require_control=False,
        )
        if doc.get("error") or not isinstance(doc.get("builds"), dict):
            raise shared_rollout.RollGateError(
                str(doc.get("error") or "failed to read router build status")
            )
        return dict(doc["status"]), dict(doc["builds"])

    def _run_candidate_discovery_gate(
        self, context: StageContext, gate: jobs.Gate
    ) -> jobs.GateResult:
        """Run a 0-GPU candidate discovery Job, failing fast on `ImagePullBackOff`."""
        cluster = self.deployment.cluster(context)
        [name] = self.deployment.gates.start_gates(context, [gate])
        limit = self.deployment.limited(gate.seconds or jobs.JOB_SECONDS[gate.kind])
        deadline = self.deployment.clock() + limit
        try:
            while True:
                self._check_cancelled()
                job = cluster.get(JOB, name)
                if job is None or jobs.finished(job):
                    break
                for pod in self.deployment.gates.job_pods(cluster, job):
                    for status in (pod.get("status") or {}).get("containerStatuses") or []:
                        waiting = (status.get("state") or {}).get("waiting") or {}
                        if waiting.get("reason") in IMAGE_FAILURES:
                            cause = str(waiting.get("message") or waiting["reason"])
                            self.deployment.remove(cluster, JOB, name)
                            if gate.files:
                                self.deployment.remove(cluster, CONFIG_MAP, name)
                            raise jobs.GateFailed(
                                gate.node or "cluster",
                                f"Job {name}",
                                4,
                                cause,
                                context.directory / "logs",
                            )
                if self.deployment.clock() > deadline:
                    break
                self.deployment.pause(jobs.POLL_SECONDS)
            result = self.deployment.gates.finish_gate(context, gate, name)
        finally:
            self.deployment.remove(cluster, JOB, name)
            if gate.files:
                self.deployment.remove(cluster, CONFIG_MAP, name)
        remote.write(context.directory, result.files)
        return result

    def prepare_candidate(self, new_image: str) -> _CandidateBuild:
        """Inspect `new_image` with 0-GPU Jobs and prepare Kubernetes engine manifests."""
        env = self.deployment.topology_env()
        cand_env = {**env, "NARWHAL_ENGINE_IMAGE": new_image}
        roles = self.deployment.engines()
        by_node: dict[str, list[str]] = {}
        for role in roles:
            by_node.setdefault(self.deployment.node(role), []).append(role)
        cluster = self.deployment.cluster()
        self.deployment.nodes._nodes_hold(cluster, list(by_node))

        engine = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher()
        job_env = [API_KEY_ENV] if env.get(API_KEY_SECRET_ENV) else []
        prev_discover = self.deployment.recorded("discover")
        cand_discover = self.roll_dir / "discover"
        (cand_discover / "inspection").mkdir(mode=0o700, parents=True, exist_ok=True)
        (cand_discover / "config").mkdir(mode=0o700, parents=True, exist_ok=True)
        (cand_discover / "package").mkdir(mode=0o700, parents=True, exist_ok=True)

        node_results: dict[str, jobs.GateResult] = {}
        for node, node_roles in by_node.items():
            rep_role = node_roles[0]
            n = node_number(rep_role)
            packages = engine.image_packages
            if discovery.model_file(cand_env, n, MODEL) is not None:
                if not isinstance(engine, ModelFormats):
                    raise shared_rollout.RollGateError(
                        f"{rep_role}: this engine serves a model directory; "
                        "unset NARWHAL_MODEL_PATH"
                    )
                if engine.model_file_packages:
                    packages += "|" + engine.model_file_packages
            selected = {
                "image": new_image,
                "model_dir": MODEL,
                "run_dir": kubernetes_objects.KEEP_MOUNT,
                "environment_prefixes": engine.environment_prefixes,
                "managed_environment": sorted(engine.managed_environment),
                "job_environment": job_env,
                "packages": packages,
            }
            script = (
                "mkdir -p /tmp/narwhal-out\n"
                f"python3 {jobs.INPUT}/probe.py < {jobs.INPUT}/inputs.json "
                "> /tmp/narwhal-out/observed.json\n"
                f"python3 {jobs.INPUT}/checkpoint.py < {jobs.INPUT}/inputs.json "
                "> /tmp/narwhal-out/checkpoint.json\n"
            )
            command = [
                "python3",
                f"{jobs.INPUT}/gate.py",
                "run",
                "--return",
                "observed.json=/tmp/narwhal-out/observed.json",
                "--return",
                "checkpoint.json=/tmp/narwhal-out/checkpoint.json",
                "--return",
                f"model-config.json={MODEL}/config.json",
                "--",
                *jobs.shell(script),
            ]
            files = {
                "probe.py": ROLL_POD_PROBE.encode(),
                "checkpoint.py": Path(checkpoint_manifest.__file__).read_bytes(),
                "gate.py": Path(kubernetes_gate.__file__).read_bytes(),
                "inputs.json": json.dumps(selected).encode(),
            }
            gate = jobs.Gate(
                "discovery",
                rep_role,
                command,
                node=node,
                files=files,
                resources={},
                image=new_image,
                runtime_class=env.get(RUNTIME_CLASS) or None,
                model_volume=json.loads(env[MODEL_VOLUME]),
            )
            ctx = self._context(f"inspect-{rep_role}")
            self.deployment.announce(f"roll: inspecting candidate image on node {node}")
            node_results[node] = self._run_candidate_discovery_gate(ctx, gate)

        observations: dict[str, dict[str, Any]] = {}
        expected_digest = new_image.rpartition("@")[2]
        for role in roles:
            node = self.deployment.node(role)
            inspected = node_results[node]
            remote.write(cand_discover / "inspection" / role, inspected.files)
            prev_obs = placement.read_json(prev_discover / "inspection" / f"{role}.json")
            observed = jobs.gate_json(
                inspected, inspected.files["observed.json"], "observed.json", node
            )
            checkpoint = jobs.gate_json(
                inspected, inspected.files["checkpoint.json"], "checkpoint.json", node
            )
            status = rollout.container(inspected.pod, kubernetes_objects.GATE) or {}
            image_id = str(status.get("imageID", ""))
            if not image_id.endswith("@" + expected_digest):
                raise jobs.GateFailed(
                    node,
                    f"{role} candidate discovery",
                    1,
                    f"the Job ran image {image_id or 'unknown'}, not {new_image}",
                    inspected.log,
                )
            if observed.get("model_sha256") != prev_obs.get("model_sha256"):
                raise shared_rollout.RollGateError(
                    f"{role}: model config.json on {node} changed since discover"
                )
            expected_tree = discovery.expected_tree(cand_env, node_number(role))
            if checkpoint.get("model_tree_sha256") != expected_tree:
                raise shared_rollout.RollGateError(
                    f"{role}: checkpoint tree digest {checkpoint.get('model_tree_sha256')} differs "
                    f"from {expected_tree}"
                )
            merged = copy.deepcopy(prev_obs)
            merged.update(observed)
            merged["image_id"] = new_image
            merged["model_tree_sha256"] = checkpoint["model_tree_sha256"]
            merged["model_file_count"] = checkpoint["file_count"]
            relative = discovery.model_file(cand_env, node_number(role), MODEL)
            if relative is not None:
                c_files = {row["path"]: row["sha256"] for row in checkpoint["files"]}
                if relative not in c_files:
                    raise shared_rollout.RollGateError(
                        f"{role}: NARWHAL_MODEL_PATH does not match any file in the model volume"
                    )
                merged.update(model_file=relative, model_file_sha256=c_files[relative])
            observations[role] = merged
            write_json(cand_discover / "inspection" / f"{role}.json", merged)
            write_json(cand_discover / "inspection" / f"{role}-checkpoint.json", checkpoint)

        prev_topo_json = prev_discover / "inspection" / "topology.json"
        if prev_topo_json.is_file():
            _copy_file_private(prev_topo_json, cand_discover / "inspection" / "topology.json")
        prev_topo_env = prev_discover / "config" / placement.TOPOLOGY_ENV
        if prev_topo_env.is_file():
            _copy_file_private(prev_topo_env, cand_discover / "config" / placement.TOPOLOGY_ENV)

        hosts = self.deployment.nodes.hosts()
        try:
            fleet_doc, launches, sources, derived = discovery.build_records(
                hosts, cand_env, observations, cand_discover / "inspection"
            )
        except ValueError as error:
            raise shared_rollout.RollGateError(fleet_env.fleet_terms(str(error))) from None

        stage_env = {**cand_env, **derived}
        revision = cand_env[SIDECAR_IMAGE_ENV].rpartition("@sha256:")[2]
        if cand_env.get(API_KEY_SECRET_ENV):
            fleet_doc.setdefault("engine", {})["engine_api_key_env"] = API_KEY_ENV
        fleet_doc.setdefault("engine", {})["attestation_key_path"] = (
            f"{fleet_resource.ATTESTATION_KEY_MOUNT}/key"
        )
        engine_launcher = launcher(fleet_doc.get("engine", {}).get("backend"))
        selected_envs: dict[str, dict[str, str]] = {}
        for role in launches["engines"]:
            selected_envs[role] = select_values(
                "engine", node_number(role), fleet_doc, stage_env, by_reference=True
            )
            selected_envs[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
        for role, entry in launches["engines"].items():
            if entry["transfer"]["transport"] == "ucx_tcp":
                entry["transfer"]["gpu_tls"] = gpu_transport(
                    role, entry["transfer"], entry["gpu_visibility_env"], pod=True
                )
        write_json(cand_discover / "config" / "engine-launch.json", launches)
        records = load_launches(
            cand_discover / "config" / "engine-launch.json", list(selected_envs), selected_envs
        )
        check_hardware(fleet_doc, records)
        snapshots = {helper.name: helper.source.read_bytes() for helper in helpers(engine_launcher)}
        for helper in helpers(engine_launcher):
            for role in selected_envs:
                selected_envs[role][helper.sha256_env] = hashlib.sha256(
                    snapshots[helper.name]
                ).hexdigest()
        router_vals = select_values("router", None, fleet_doc, stage_env, by_reference=True)
        cand_package = cand_discover / "package"
        for host in hosts:
            folder = cand_package / host.id
            folder.mkdir(mode=0o700, parents=True)
            for role in host.roles:
                write_environment(folder / f".env.{role}", selected_envs[role])
                write_json(folder / f"engine-launch.{role}.json", records[role])
            for name, content in snapshots.items():
                write_private(folder / name, content)
        write_json(cand_package / "profiling-limits.json", profiling_limits(records, fleet_doc))
        resolved_fleet = copy.deepcopy(fleet_doc)
        for entry in resolved_fleet["engines"]:
            for name in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", entry.get(name, ""))
                if reference:
                    entry[name] = router_vals[reference[1]]
        write_json(cand_discover / "config" / "fleet.json", fleet_doc)
        write_json(cand_package / "fleet.json", resolved_fleet)
        write_json(cand_discover / "config" / "engine-launch.sources.json", sources)
        write_json(
            cand_discover / "config" / "release.json",
            {
                "engine_image": new_image,
                "sidecar_image": cand_env.get(SIDECAR_IMAGE_ENV, ""),
                "fabric_image": cand_env.get(fleet_resource.FABRIC_IMAGE_ENV, ""),
            },
        )
        derived_topo = (
            read_environment(prev_topo_env)
            if prev_topo_env.is_file()
            else (self.deployment.derived_topology or {})
        )
        write_environment(cand_discover / "config" / "deployment.env", {**derived_topo, **derived})

        cand_prepare = self.roll_dir / "prepare"
        launch_products: dict[str, dict[str, str]] = {}
        launch_dirs: list[Path] = []
        gpu_res = self.deployment.nodes.gpu_resource()
        pod_inputs = {
            name: self.deployment.env[name] for name in POD_INPUTS if self.deployment.env.get(name)
        }
        pod_inputs[GPU_RESOURCE] = gpu_res
        for role in roles:
            host_id = self.deployment.node(role)
            role_env = read_environment(cand_package / host_id / f".env.{role}")
            prep_files = {
                ".env": self._job_env(resolved_fleet, role_env, credential=False, extra=pod_inputs),
                f"config/engine-launch.{role}.json": (
                    cand_package / host_id / f"engine-launch.{role}.json"
                ).read_bytes(),
            }
            for helper in helpers(engine_launcher):
                prep_files[f"{HELPER_DIRECTORY}/{helper.name}"] = (
                    cand_package / host_id / helper.name
                ).read_bytes()
            prep_script = (
                "cd /tmp/narwhal-in\nset -a\n. ./.env\nset +a\n"
                "narwhal-engine prepare --backend kubernetes --out /tmp/narwhal-launch\n"
            )
            ctx = self._context(f"prepare-{role}")
            out_dir = cand_prepare / role
            out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.deployment.gates.narwhal_gate(
                ctx,
                "prepare",
                prep_script,
                {"launch/": "/tmp/narwhal-launch"},
                prep_files,
                node=host_id,
                model_volume=json.loads(self.deployment.env[MODEL_VOLUME]),
            )
            _copy_tree_private(ctx.directory / "launch", out_dir / "launch")
            launch_dir = out_dir / "launch"
            launch_dirs.append(launch_dir)
            launch_products[role] = {
                "plan_sha256": file_digest(launch_dir / "launch.json"),
                "manifests_sha256": file_digest(launch_dir / "kubernetes.json"),
            }

        values = engine_set.engine_sets(launch_dirs)
        desired_objects = kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )
        return _CandidateBuild(
            image=new_image,
            discover_dir=cand_discover,
            prepare_dir=cand_prepare,
            desired_objects=desired_objects,
            observations=observations,
            launch_products=launch_products,
        )

    def prepare_release_candidate(self) -> _CandidateBuild:
        """Reuse recorded node inspections and prepare engine manifests for a new Narwhal image."""
        env = self.deployment.topology_env()
        roles = self.deployment.engines()
        engine_image = env.get("NARWHAL_ENGINE_IMAGE", "")
        prev_discover = self.deployment.recorded("discover")
        cand_discover = self.roll_dir / "discover"
        (cand_discover / "inspection").mkdir(mode=0o700, parents=True, exist_ok=True)
        (cand_discover / "config").mkdir(mode=0o700, parents=True, exist_ok=True)
        (cand_discover / "package").mkdir(mode=0o700, parents=True, exist_ok=True)
        _copy_tree_private(prev_discover / "inspection", cand_discover / "inspection")
        prev_topo_env = prev_discover / "config" / placement.TOPOLOGY_ENV
        if prev_topo_env.is_file():
            _copy_file_private(prev_topo_env, cand_discover / "config" / placement.TOPOLOGY_ENV)
        observations: dict[str, dict[str, Any]] = {
            role: placement.read_json(cand_discover / "inspection" / f"{role}.json")
            for role in roles
        }
        hosts = self.deployment.nodes.hosts()
        try:
            fleet_doc, launches, sources, derived = discovery.build_records(
                hosts, env, observations, cand_discover / "inspection"
            )
        except ValueError as error:
            raise shared_rollout.RollGateError(fleet_env.fleet_terms(str(error))) from None

        stage_env = {**env, **derived}
        revision = env[SIDECAR_IMAGE_ENV].rpartition("@sha256:")[2]
        if env.get(API_KEY_SECRET_ENV):
            fleet_doc.setdefault("engine", {})["engine_api_key_env"] = API_KEY_ENV
        fleet_doc.setdefault("engine", {})["attestation_key_path"] = (
            f"{fleet_resource.ATTESTATION_KEY_MOUNT}/key"
        )
        engine_launcher = launcher(fleet_doc.get("engine", {}).get("backend"))
        selected_envs: dict[str, dict[str, str]] = {}
        for role in launches["engines"]:
            selected_envs[role] = select_values(
                "engine", node_number(role), fleet_doc, stage_env, by_reference=True
            )
            selected_envs[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
        for role, entry in launches["engines"].items():
            if entry["transfer"]["transport"] == "ucx_tcp":
                entry["transfer"]["gpu_tls"] = gpu_transport(
                    role, entry["transfer"], entry["gpu_visibility_env"], pod=True
                )
        write_json(cand_discover / "config" / "engine-launch.json", launches)
        records = load_launches(
            cand_discover / "config" / "engine-launch.json", list(selected_envs), selected_envs
        )
        check_hardware(fleet_doc, records)
        snapshots = {helper.name: helper.source.read_bytes() for helper in helpers(engine_launcher)}
        for helper in helpers(engine_launcher):
            for role in selected_envs:
                selected_envs[role][helper.sha256_env] = hashlib.sha256(
                    snapshots[helper.name]
                ).hexdigest()
        router_vals = select_values("router", None, fleet_doc, stage_env, by_reference=True)
        cand_package = cand_discover / "package"
        for host in hosts:
            folder = cand_package / host.id
            folder.mkdir(mode=0o700, parents=True)
            for role in host.roles:
                write_environment(folder / f".env.{role}", selected_envs[role])
                write_json(folder / f"engine-launch.{role}.json", records[role])
            for name, content in snapshots.items():
                write_private(folder / name, content)
        write_json(cand_package / "profiling-limits.json", profiling_limits(records, fleet_doc))
        resolved_fleet = copy.deepcopy(fleet_doc)
        for entry in resolved_fleet["engines"]:
            for name in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", entry.get(name, ""))
                if reference:
                    entry[name] = router_vals[reference[1]]
        write_json(cand_discover / "config" / "fleet.json", fleet_doc)
        write_json(cand_package / "fleet.json", resolved_fleet)
        write_json(cand_discover / "config" / "engine-launch.sources.json", sources)
        write_json(
            cand_discover / "config" / "release.json",
            {
                "engine_image": engine_image,
                "sidecar_image": env.get(SIDECAR_IMAGE_ENV, ""),
                "fabric_image": env.get(fleet_resource.FABRIC_IMAGE_ENV, ""),
            },
        )
        prev_topo_env = prev_discover / "config" / placement.TOPOLOGY_ENV
        derived_topo = (
            read_environment(prev_topo_env)
            if prev_topo_env.is_file()
            else (self.deployment.derived_topology or {})
        )
        write_environment(cand_discover / "config" / "deployment.env", {**derived_topo, **derived})

        cand_prepare = self.roll_dir / "prepare"
        launch_products: dict[str, dict[str, str]] = {}
        launch_dirs: list[Path] = []
        gpu_res = self.deployment.nodes.gpu_resource()
        pod_inputs = {
            name: self.deployment.env[name] for name in POD_INPUTS if self.deployment.env.get(name)
        }
        pod_inputs[GPU_RESOURCE] = gpu_res
        for role in roles:
            host_id = self.deployment.node(role)
            role_env = read_environment(cand_package / host_id / f".env.{role}")
            prep_files = {
                ".env": self._job_env(resolved_fleet, role_env, credential=False, extra=pod_inputs),
                f"config/engine-launch.{role}.json": (
                    cand_package / host_id / f"engine-launch.{role}.json"
                ).read_bytes(),
            }
            for helper in helpers(engine_launcher):
                prep_files[f"{HELPER_DIRECTORY}/{helper.name}"] = (
                    cand_package / host_id / helper.name
                ).read_bytes()
            prep_script = (
                "cd /tmp/narwhal-in\nset -a\n. ./.env\nset +a\n"
                "narwhal-engine prepare --backend kubernetes --out /tmp/narwhal-launch\n"
            )
            ctx = self._context(f"prepare-{role}")
            out_dir = cand_prepare / role
            out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.deployment.gates.narwhal_gate(
                ctx,
                "prepare",
                prep_script,
                {"launch/": "/tmp/narwhal-launch"},
                prep_files,
                node=host_id,
                model_volume=json.loads(self.deployment.env[MODEL_VOLUME]),
            )
            _copy_tree_private(ctx.directory / "launch", out_dir / "launch")
            launch_dir = out_dir / "launch"
            launch_dirs.append(launch_dir)
            launch_products[role] = {
                "plan_sha256": file_digest(launch_dir / "launch.json"),
                "manifests_sha256": file_digest(launch_dir / "kubernetes.json"),
            }

        values = engine_set.engine_sets(launch_dirs)
        desired_objects = kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )
        return _CandidateBuild(
            image=engine_image,
            discover_dir=cand_discover,
            prepare_dir=cand_prepare,
            desired_objects=desired_objects,
            observations=observations,
            launch_products=launch_products,
        )

    @staticmethod
    def _job_env(
        fleet: Mapping[str, Any],
        role_env: Mapping[str, str],
        *,
        credential: bool,
        extra: Mapping[str, str] | None = None,
    ) -> bytes:
        """Encode shell `export` lines for a candidate prepare Job without raw API keys."""
        key_name = (fleet.get("engine") or {}).get("engine_api_key_env")
        values = {**role_env, **(extra or {})}
        lines = [
            f"export {name}={shlex.quote(value)}\n"
            for name, value in sorted(values.items())
            if name not in (key_name, "NARWHAL_ENGINE_API_KEY")
        ]
        if credential and key_name:
            lines.append(
                f'export NARWHAL_ENGINE_API_KEY="${{{key_name}:?the Job has no {key_name}}}"\n'
            )
        return "".join(lines).encode()

    def _apply_candidate_engine_objects(self, candidate: _CandidateBuild) -> None:
        """Apply candidate ConfigMaps, Service, and `StatefulSet/engine` without pruning."""
        if self._engine_objects_applied:
            return
        cluster = self.deployment.cluster()
        for document in candidate.desired_objects:
            self.deployment.apply(cluster, document)
        self._engine_objects_applied = True

    def _check_cache_geometry(
        self, role: str, candidate: _CandidateBuild, layout_path: Path
    ) -> None:
        """Verify captured `layout_path` matches the running fleet's recorded cache geometry."""
        try:
            recorded_groups = placement.read_json(
                self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
            )
        except (OSError, ValueError):
            return
        prev_geom = ((recorded_groups.get("engines") or {}).get(role) or {}).get("geometry")
        if not isinstance(prev_geom, dict) or prev_geom.get("kind") != cache_groups.CACHE_LAYOUT:
            return
        host_id = self.deployment.node(role)
        launch_file = candidate.discover_dir / "package" / host_id / f"engine-launch.{role}.json"
        launch_doc = placement.read_json(launch_file)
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
            placement.read_json(layout_path),
            inputs,
            file_digest(launch_file),
        )
        if new_geom != prev_geom:
            raise shared_rollout.RollGateError(
                f"{role}: captured KV cache layout geometry differs from the running fleet"
            )

    def _prune_engine_objects(self, desired_objects: Sequence[Mapping[str, Any]]) -> None:
        """Delete obsolete engine ConfigMaps not referenced by `desired_objects` or live pods."""
        cluster = self.deployment.cluster()
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        live = [
            item
            for kind in (STATEFUL_SET, SERVICE, CONFIG_MAP)
            for item in cluster.list(kind, component)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(
            self.deployment.owner(), desired_objects, live, pods
        ):
            self.deployment.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)

    def _boot_and_verify_pod(
        self,
        *,
        role: str,
        launch_dir: Path,
        revision: str,
        tag_prefix: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, bytes], Path]:
        """Replace, pin, check, and await engine and sidecar readiness for `role`."""
        node = self.deployment.node(role)
        pod_name = self.deployment.engine_stages.pod_name(role)
        ctx = self._context(f"{tag_prefix}-{role}")
        cluster = self.deployment.cluster(ctx)
        pod = cluster.get(POD, pod_name)
        if pod is not None:
            labels = (pod.get("metadata") or {}).get("labels") or {}
            current_rev = labels.get("controller-revision-hash")
            running_now = rollout.container_identity(pod, ENGINE_CONTAINER)
            ready_now = bool((rollout.container(pod, ENGINE_CONTAINER) or {}).get("ready"))
            if current_rev != revision or running_now is None or not ready_now:
                self.deployment.announce(
                    f"roll: replacing pod {pod_name} (revision {current_rev} -> {revision})"
                )
                old_uid = pod["metadata"].get("uid")
                self.deployment.remove(cluster, POD, pod_name)
                pod = self.deployment.engine_stages._wait_pod(
                    ctx, pod_name, functools.partial(jobs.other_pod, old_uid)
                )
        else:
            pod = self.deployment.engine_stages._wait_pod(ctx, pod_name, lambda p: True)
        self.deployment.engine_stages._pin(cluster, pod, role, pod_name)

        seconds = self.deployment.limited(START_SECONDS)
        deadline = self.deployment.clock() + seconds
        engine_id: dict[str, Any] | None = None
        while engine_id is None:
            self._check_cancelled()
            pod = cluster.get(POD, pod_name)
            if pod is not None:
                running = rollout.container_identity(pod, ENGINE_CONTAINER)
                status = rollout.container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    engine_id = running
                    break
                waiting = status.get("state", {}).get("waiting") or {}
                if why := self.deployment.node_lost(cluster, node):
                    raise placement.NodeLost(
                        f"{role} cannot start: node {node} {why}"
                        + ("" if why != GONE else "; " + self.deployment.nodes.node_gone(node))
                    )
                if ended := jobs.disrupted(pod):
                    self.deployment.announce(f"roll[{role}]: {ended}; pinning replacement")
                    self.deployment.remove(cluster, POD, pod_name)
                    pod = self.deployment.engine_stages._wait_pod(
                        ctx, pod_name, functools.partial(jobs.other_pod, pod["metadata"]["uid"])
                    )
                    self.deployment.engine_stages._pin(cluster, pod, role, pod_name)
                    continue
                cause = jobs.never_runs(pod, scheduled=True) or jobs.refused_check(pod)
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise jobs.GateFailed(node, f"{role} start", 4, cause, ctx.directory / "logs")
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    node,
                    f"{role} start",
                    124,
                    f"the engine container did not become ready within {seconds:g}s",
                    ctx.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)

        assert pod is not None
        actual_node = pod.get("spec", {}).get("nodeName", "")
        if actual_node != node:
            raise jobs.GateFailed(
                actual_node or "cluster",
                f"{role} placement",
                1,
                f"the scheduler placed {role} on {actual_node}, expected {node}",
                ctx.directory / "logs",
            )
        pod_uid = str(pod["metadata"]["uid"])
        launch_files = {
            path.relative_to(launch_dir).as_posix(): path.read_bytes()
            for path in sorted(launch_dir.rglob("*"))
            if path.is_file()
        }
        check_ctx = self._context(f"{tag_prefix}-check-{role}")
        work = "/tmp/narwhal-check"
        check_script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {START_SECONDS}\n"
            f"cp -R /tmp/narwhal-in {work}\n"
            f"narwhal-engine check --run {work} --pod-evidence {POD_COPY}\n"
        )
        check_res = self.deployment.gates.narwhal_gate(
            check_ctx,
            "engine-check",
            check_script,
            {"checked.json": f"{work}/checked.json", f"{POD_RECORDS}/": f"{work}/{POD_RECORDS}"},
            launch_files,
        )
        checked_text = (check_ctx.directory / "checked.json").read_text()
        checked = jobs.gate_json(check_res, checked_text, "checked.json", node)
        if not isinstance(checked, dict) or checked.get("pod_uid") != pod_uid:
            raise jobs.GateFailed(
                node,
                f"{role} check",
                1,
                f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, "
                f"not to pod {pod_uid}",
                check_res.log,
            )
        self.deployment.engine_stages._give_check(cluster, role, pod_uid, checked_text, pod_name)

        sidecar_id: dict[str, Any] | None = None
        sidecar_deadline = self.deployment.clock() + self.deployment.limited(START_SECONDS)
        while sidecar_id is None:
            self._check_cancelled()
            pod = cluster.get(POD, pod_name) or {}
            if pod.get("metadata", {}).get("uid") != pod_uid:
                raise jobs.GateFailed(
                    node,
                    f"{role} sidecar",
                    4,
                    f"pod {pod_name} changed during rollout",
                    ctx.directory,
                )
            sid = rollout.container_identity(pod, SIDECAR_CONTAINER)
            if sid is not None and (rollout.container(pod, SIDECAR_CONTAINER) or {}).get("ready"):
                sidecar_id = sid
                break
            if self.deployment.clock() > sidecar_deadline:
                raise jobs.GateFailed(
                    node,
                    f"{role} sidecar",
                    124,
                    "the attestation sidecar did not become ready",
                    ctx.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        sidecar_identity = {"pod": pod_name, "pod_uid": pod_uid, "node": node, **sidecar_id}
        return pod, engine_id, sidecar_identity, launch_files, check_ctx.directory

    def restore_original_pods(
        self,
        missing_members: Sequence[str],
        specs_by_id: Mapping[str, EngineSpec],
        current_contract: EngineContract,
    ) -> None:
        """Restore engine StatefulSets to the recorded image and rejoin any removed pods."""
        roles = self.deployment.engines()
        launch_dirs = [
            self.deployment.recorded("engine-prepare", role) / "launch" for role in roles
        ]
        values = engine_set.engine_sets(launch_dirs)
        original_objects = kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )
        cluster = self.deployment.cluster()
        for document in original_objects:
            self.deployment.apply(cluster, document)
        if missing_members:
            ctx = self._context("revert-sts")
            revisions: dict[str, str] = {}
            for iid in missing_members:
                role = _role_of(iid)
                sts_name = self.deployment.engine_stages.statefulset_name(role)
                if sts_name not in revisions:
                    statefulset = self.deployment.engine_stages._observed_engines(ctx, sts_name)
                    revisions[sts_name] = str(
                        (statefulset.get("status") or {}).get("updateRevision") or ""
                    )
                launch_dir = self.deployment.recorded("engine-prepare", role) / "launch"
                self._boot_and_verify_pod(
                    role=role,
                    launch_dir=launch_dir,
                    revision=revisions[sts_name],
                    tag_prefix="revert",
                )
                join_doc = self._builds_gate(
                    {
                        "verb": "join",
                        "entry": _spec_payload(specs_by_id[iid], specs_by_id[iid].role.value),
                        "timeout_s": DEFAULT_TIMEOUT_S,
                    },
                    tag=f"revert-join-{iid}",
                )
                if join_doc.get("outcome") != fleet_actions.OK:
                    raise shared_rollout.RollGateError(
                        f"{iid} revert join refused: {join_doc.get('error')}"
                    )
        self._prune_engine_objects(original_objects)

    def relaunch_pod(
        self,
        iid: str,
        *,
        candidate: _CandidateBuild,
        current_contract: EngineContract,
        expected_next: EngineContract | None,
        allow_same_contract: bool = False,
    ) -> EngineContract:
        """Replace one engine pod on the candidate image and return its attested contract."""
        role = _role_of(iid)
        node = self.deployment.node(role)
        self._apply_candidate_engine_objects(candidate)
        sts_ctx = self._context(f"relaunch-sts-{role}")
        sts_name = self.deployment.engine_stages.statefulset_name(role)
        statefulset = self.deployment.engine_stages._observed_engines(sts_ctx, sts_name)
        revision = str((statefulset.get("status") or {}).get("updateRevision") or "")
        launch_dir = candidate.prepare_dir / role / "launch"
        pod, engine_id, sidecar_identity, launch_files, check_dir = self._boot_and_verify_pod(
            role=role,
            launch_dir=launch_dir,
            revision=revision,
            tag_prefix="relaunch",
        )
        pod_uid = str(pod["metadata"]["uid"])
        role_dir = self.roll_dir / "engines" / role
        role_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(
            role_dir / "pod.json",
            {"metadata": pod["metadata"], "status": pod.get("status", {})},
        )
        engine_identity = {
            "pod": str(pod["metadata"]["name"]),
            "pod_uid": pod_uid,
            "node": node,
            "plan_sha256": candidate.launch_products[role]["plan_sha256"],
            **engine_id,
        }
        _copy_file_private(check_dir / "checked.json", role_dir / "checked.json")
        if (check_dir / POD_RECORDS).is_dir():
            _copy_tree_private(check_dir / POD_RECORDS, role_dir / POD_RECORDS)

        container_q = shlex.quote(engine_identity["container_id"])
        launch_bytes = (launch_dir / "launch.json").read_bytes()
        cache_geometry: Any = None
        if self._captures_cache and target_stages.capable(self.deployment.env, CACHE_CAPTURE):
            cache_ctx = self._context(f"cache-{role}")
            pub_script = (
                f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --published {container_q} "
                f"--seconds {PUBLISH_SECONDS}\n"
                f"python -c {shlex.quote(placement.PUBLISHED)} "
                f"{POD_COPY}/{CONTAINERS}/{container_q} /tmp/narwhal-published\n"
            )
            self.deployment.gates.narwhal_gate(
                cache_ctx,
                "pod-evidence",
                pub_script,
                {"published/": "/tmp/narwhal-published"},
                {"launch.json": launch_bytes},
            )
            src_layout = cache_ctx.directory / "published" / "cache-layout.json"
            if not src_layout.is_file():
                raise shared_rollout.RollGateError(
                    f"{role}: sidecar attestation did not publish cache-layout.json"
                )
            _copy_file_private(src_layout, role_dir / "cache-layout.json")
            self._check_cache_geometry(role, candidate, role_dir / "cache-layout.json")
            cache_geometry = cache_groups.geometry_digest(role_dir / "cache-layout.json")

        attest_ctx = self._context(f"attest-{role}")
        attest_script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --published {container_q} "
            f"--seconds {PUBLISH_SECONDS}\n"
            f"python -c {shlex.quote(placement.PUBLISHED)} "
            f"{POD_COPY}/{CONTAINERS}/{container_q} /tmp/narwhal-published\n"
        )
        self.deployment.gates.narwhal_gate(
            attest_ctx,
            "pod-evidence",
            attest_script,
            {"attestation/": "/tmp/narwhal-published"},
            {"launch.json": launch_bytes},
        )
        _copy_tree_private(attest_ctx.directory / "attestation", role_dir / "attestation")

        verify_ctx = self._context(f"verify-{role}")
        verify_files = {f"launch/{name}": data for name, data in launch_files.items()}
        verify_files["launch/checked.json"] = (role_dir / "checked.json").read_bytes()
        verify_script = (
            "mkdir -p /tmp/narwhal-checks /tmp/narwhal-verify\n"
            f"{_FETCH} --run /tmp/narwhal-in/launch --into {POD_COPY} --published {container_q} "
            f"--seconds {PUBLISH_SECONDS}\n"
            "out=$(python -m narwhal.deployment.attestation_contract.cli verify "
            f"--run /tmp/narwhal-in/launch --pod-evidence {POD_COPY} --into /tmp/narwhal-checks)\n"
            "printf '%s\\n' \"$out\" >&2\n"
            'cp -R "${out##*captures in }"/. /tmp/narwhal-verify/\n'
        )
        self.deployment.gates.narwhal_gate(
            verify_ctx,
            "sidecar-verify",
            verify_script,
            {"verify/": "/tmp/narwhal-verify"},
            verify_files,
            service_account=True,
        )
        _copy_tree_private(verify_ctx.directory / "verify", role_dir / "verify")

        attest_path = role_dir / "attestation" / "engine-attestation.json"
        doc = AttestationDocument.load(attest_path)
        contract = doc.contract
        if allow_same_contract:
            if contract != current_contract:
                raise shared_rollout.RollGateError(
                    f"{iid}: attested build {contract.fingerprint()} differs from current build "
                    f"{current_contract.fingerprint()}"
                )
        else:
            if problem := build_problem(
                current_contract, contract, attested_contract_fields(self.backend_name)
            ):
                raise shared_rollout.RollGateError(f"{iid}: {problem}")
            if expected_next is not None and contract != expected_next:
                raise shared_rollout.RollGateError(
                    f"{iid}: attested build {contract.fingerprint()} differs from accepted next "
                    f"build {expected_next.fingerprint()}"
                )
        attest_outcome = target_stages.attestation_outcome(attest_path, role)
        self._role_artifacts[role] = {
            "role_dir": str(role_dir.relative_to(self.deployment.directory)),
            "engine_identity": engine_identity,
            "sidecar_identity": sidecar_identity,
            "attestation_products": dict(attest_outcome.products),
            **({"cache_geometry": cache_geometry} if cache_geometry is not None else {}),
        }
        return contract

    def seed_limits_from(self, source_dir: Path, state_source_dir: str) -> None:
        """Seed local `roll/limits` and state-PVC staging files from `source_dir`."""
        for name in target_stages.LIMITS_FILES:
            src = source_dir / name
            if src.is_file():
                _copy_file_private(src, self.limits_dir / name)
        local_samples = self.limits_dir / "profiles.samples.json"
        src_samples = source_dir / "profiles.samples.json"
        if src_samples.is_file():
            raw_samples = placement.read_json(src_samples)
            if isinstance(raw_samples, dict) and isinstance(raw_samples.get("sources"), list):
                profile_store.flatten_samples(
                    source_dir / "profiles.json", src_samples, local_samples
                )
        ctx = self._context("seed-state")
        copies = "".join(
            f"cp -f {shlex.quote(f'{state_source_dir}/{name}')} "
            f"{shlex.quote(f'{self.state_roll_dir}/{name}')}\n"
            for name in target_stages.LIMITS_FILES
            if (source_dir / name).is_file()
        )
        base_profiles = f"{self.state_roll_dir}/base-profiles.json"
        base_samples = f"{self.state_roll_dir}/base-profiles.samples.json"
        flatten_if_needed = (
            "python -c "
            + shlex.quote(
                "import json, sys; from pathlib import Path; "
                "from narwhal.profiling.store import flatten_samples; "
                "p, s, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]); "
                "raw = json.loads(s.read_text()) if s.is_file() else {}; "
                "isinstance(raw.get('sources'), list) and flatten_samples(p, s, out)"
            )
            + f" {shlex.quote(f'{state_source_dir}/profiles.json')}"
            + f" {shlex.quote(f'{state_source_dir}/profiles.samples.json')}"
            + f" {shlex.quote(f'{self.state_roll_dir}/profiles.samples.json')}\n"
        )
        script = (
            f"mkdir -p {shlex.quote(self.state_roll_dir)}\n"
            + copies
            + flatten_if_needed
            + f"cp -f {shlex.quote(f'{self.state_roll_dir}/profiles.json')} "
            f"{shlex.quote(base_profiles)}\n"
            + f"cp -f {shlex.quote(f'{self.state_roll_dir}/profiles.samples.json')} "
            f"{shlex.quote(base_samples)}\n"
        )
        state_mounts = {
            jobs.on_state(self.state_roll_dir): True,
            jobs.on_state(state_source_dir): False,
        }
        self.deployment.gates.narwhal_gate(ctx, "state", script, {}, state=state_mounts)
        self._base_initialized = True

    def snapshot_limits(self) -> dict[str, bytes]:
        """Snapshot local and state-PVC rolling profile and calibration files for rollback."""
        names = [
            name
            for name in ("profiles.json", "profiles.samples.json", "first-token-calibration.json")
            if (self.limits_dir / name).is_file()
        ]
        snapshot = {name: (self.limits_dir / name).read_bytes() for name in names}
        if names:
            snap_dir = f"{self.state_roll_dir}/.snapshot"
            script = f"mkdir -p {shlex.quote(snap_dir)}\n" + "".join(
                f"cp -f {shlex.quote(f'{self.state_roll_dir}/{name}')} "
                f"{shlex.quote(f'{snap_dir}/{name}')}\n"
                for name in names
            )
            self.deployment.gates.narwhal_gate(
                self._context("snapshot-state"),
                "state",
                script,
                {},
                state={jobs.on_state(self.state_roll_dir): True},
            )
        return snapshot

    def restore_limits_and_push(self, snapshot: Mapping[str, bytes]) -> None:
        """Restore `snapshot` into local and state-PVC directories and push back to routers."""
        if not snapshot:
            return
        for name, data in snapshot.items():
            replace_private(self.limits_dir / name, data)
        snap_dir = f"{self.state_roll_dir}/.snapshot"
        script = "".join(
            f"if [ -f {shlex.quote(f'{snap_dir}/{name}')} ]; then "
            f"cp -f {shlex.quote(f'{snap_dir}/{name}')} "
            f"{shlex.quote(f'{self.state_roll_dir}/{name}')}; fi\n"
            for name in sorted(snapshot)
        )
        self.deployment.gates.narwhal_gate(
            self._context("restore-state"),
            "state",
            script,
            {},
            state={jobs.on_state(self.state_roll_dir): True},
        )
        self.push_evidence_to_routers(tag="restore")

    def push_evidence_to_routers(self, *, tag: str) -> None:
        """Upload current `state_roll_dir` profiles and calibration to every router pod."""
        self._builds_gate(
            {"verb": "evidence", "timeout_s": DEFAULT_TIMEOUT_S},
            tag=f"evidence-{tag}",
            evidence_dir=self.state_roll_dir,
            state={jobs.on_state(self.state_roll_dir): False},
            require_control=False,
        )

    def _subset_fleet_doc(
        self,
        specs: Sequence[EngineSpec],
        contract: EngineContract,
        *,
        profiles_path: str | None = None,
    ) -> dict[str, Any]:
        """Build a fleet document scoped to `specs` and `contract`."""
        doc = json.loads(json.dumps(self.loaded_fleet))
        doc["engine_contract"] = contract.fields()
        doc["engines"] = [_spec_payload(spec, spec.role.value) for spec in specs]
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
        candidate: _CandidateBuild,
        next_contract: EngineContract,
        copy_from: Sequence[str] | None = None,
        paired_peer: str | None = None,
        router_url: str,
    ) -> bool:
        """Profile `iids` in a `profile` gate Job and merge results into `state_roll_dir`."""
        copy_sources = list(dict.fromkeys(copy_from or ()))
        is_copy = bool(copy_sources) and self._concurrent and len(iids) == 1 and paired_peer is None
        self._profile_step += 1
        step_num = self._profile_step
        tag = f"{'-'.join(iids)}-{step_num}"
        measured_path = f"{self.state_roll_dir}/measured-{tag}.json"
        measured_samples_path = f"{self.state_roll_dir}/measured-{tag}.samples.json"
        full_fleet_doc = self._subset_fleet_doc(
            list(self.specs_by_id.values()),
            next_contract,
            profiles_path=f"{self.state_roll_dir}/profiles.json",
        )
        gate_files: dict[str, bytes] = {
            "full-fleet.json": (json.dumps(full_fleet_doc, indent=2) + "\n").encode()
        }
        full_fleet_state = f"{self.state_roll_dir}/full-fleet-{tag}.json"
        setup_lines = [
            f"mkdir -p {shlex.quote(self.state_roll_dir)}",
            f"cp /tmp/narwhal-in/full-fleet.json {shlex.quote(full_fleet_state)}",
        ]
        if is_copy:
            target_iid = iids[0]
            cur_profiles = self.limits_dir / "profiles.json"
            cur_samples = self.limits_dir / "profiles.samples.json"
            filtered = placement.read_json(cur_profiles)
            filtered["profiles"] = [
                row for row in filtered.get("profiles") or [] if row.get("iid") != target_iid
            ]
            raw_samples = placement.read_json(cur_samples)
            copy_src_path = f"{self.state_roll_dir}/copy-source-{tag}.json"
            copy_samples_path = f"{self.state_roll_dir}/copy-source-{tag}.samples.json"
            copy_fleet_path = f"{self.state_roll_dir}/copy-fleet-{tag}.json"
            copy_fleet_doc = self._subset_fleet_doc(
                list(self.specs_by_id.values()), next_contract, profiles_path=copy_src_path
            )
            gate_files["copy-source.json"] = (json.dumps(filtered, indent=2) + "\n").encode()
            if isinstance(raw_samples, dict) and isinstance(raw_samples.get("engines"), dict):
                gate_files["copy-source.samples.json"] = cur_samples.read_bytes()
            else:
                copy_samples_doc = {
                    "method_version": profile_store.METHOD_VERSION,
                    "sources": [
                        {
                            "profiles": "profiles.json",
                            "profiles_sha256": file_digest(cur_profiles),
                            "samples": "profiles.samples.json",
                            "samples_sha256": file_digest(cur_samples),
                        }
                    ],
                }
                gate_files["copy-source.samples.json"] = (
                    json.dumps(copy_samples_doc, indent=2) + "\n"
                ).encode()
            gate_files["copy-fleet.json"] = (json.dumps(copy_fleet_doc, indent=2) + "\n").encode()
            setup_lines += [
                f"cp /tmp/narwhal-in/copy-source.json {shlex.quote(copy_src_path)}",
                f"cp /tmp/narwhal-in/copy-source.samples.json {shlex.quote(copy_samples_path)}",
                f"cp /tmp/narwhal-in/copy-fleet.json {shlex.quote(copy_fleet_path)}",
            ]
            clean = f"rm -f {shlex.quote(measured_path)} {shlex.quote(measured_samples_path)}"
            attempts = [
                f"( {clean} && "
                + shlex.join(
                    [
                        "narwhal-profile",
                        "--fleet",
                        copy_fleet_path,
                        "--copy-from",
                        src_iid,
                        "--only",
                        target_iid,
                        "--out",
                        measured_path,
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
            step_fleet_path = f"{self.state_roll_dir}/step-fleet-{tag}.json"
            step_limits_path = f"{self.state_roll_dir}/step-limits-{tag}.json"
            step_fleet_doc = self._subset_fleet_doc(
                step_specs, next_contract, profiles_path=measured_path
            )
            all_limits = placement.read_json(
                candidate.discover_dir / "package" / "profiling-limits.json"
            )
            step_limits = {
                **all_limits,
                "engines": {
                    iid: all_limits["engines"][iid]
                    for iid in step_iids
                    if iid in (all_limits.get("engines") or {})
                },
            }
            gate_files["step-fleet.json"] = (json.dumps(step_fleet_doc, indent=2) + "\n").encode()
            gate_files["step-limits.json"] = (json.dumps(step_limits, indent=2) + "\n").encode()
            setup_lines += [
                f"cp /tmp/narwhal-in/step-fleet.json {shlex.quote(step_fleet_path)}",
                f"cp /tmp/narwhal-in/step-limits.json {shlex.quote(step_limits_path)}",
            ]
            values = settings(self.deployment.env)
            args = [
                arg
                for arg in target_stages.profile_args(
                    values, step_fleet_path, step_limits_path, self.backend_name
                )
                if arg != "--no-router"
            ]
            args += ["--router-url", router_url]
            for iid in iids:
                args += ["--only", iid]
            profile_cmd = shlex.join(args)

        self._measured_files.append(measured_path)
        merged_tmp = f"{self.state_roll_dir}/.profiles-merged-{step_num}.json"
        merged_samples_tmp = merged_tmp.removesuffix(".json") + ".samples.json"
        merge_args = [
            "narwhal-profile",
            "--fleet",
            f"{self.state_roll_dir}/full-fleet-{tag}.json",
            "--merge",
            f"{self.state_roll_dir}/base-profiles.json",
        ]
        for item in self._measured_files:
            merge_args += ["--merge", item]
        merge_args += ["--out", merged_tmp]
        live_profiles = f"{self.state_roll_dir}/profiles.json"
        live_samples = f"{self.state_roll_dir}/profiles.samples.json"
        flatten_cmd = (
            "python -c "
            + shlex.quote(
                "import sys; from pathlib import Path; "
                "from narwhal.profiling.store import flatten_samples; "
                "flatten_samples(Path(sys.argv[1]), Path(sys.argv[2]))"
            )
            + f" {shlex.quote(merged_tmp)} {shlex.quote(merged_samples_tmp)}"
        )
        script = (
            "\n".join(setup_lines)
            + "\n"
            + f"{profile_cmd}\n"
            + f"{shlex.join(merge_args)}\n"
            + f"{flatten_cmd}\n"
            + f"mv -f {shlex.quote(merged_tmp)} {shlex.quote(live_profiles)}\n"
            + f"mv -f {shlex.quote(merged_samples_tmp)} {shlex.quote(live_samples)}\n"
        )
        ctx = self._context(f"profile-{tag}")
        try:
            self.deployment.gates.narwhal_gate(
                ctx,
                "profile",
                script,
                {"profiles.json": live_profiles, "profiles.samples.json": live_samples},
                gate_files,
                state={jobs.on_state(self.state_roll_dir): True},
            )
        except (jobs.GateFailed, jobs.GateOutputError):
            self._measured_files.pop()
            if is_copy:
                return False
            raise
        _copy_file_private(ctx.directory / "profiles.json", self.limits_dir / "profiles.json")
        _copy_file_private(
            ctx.directory / "profiles.samples.json", self.limits_dir / "profiles.samples.json"
        )
        return True

    def calibrate_step(
        self,
        specs: Sequence[EngineSpec],
        *,
        next_contract: EngineContract,
        router_url: str,
        step_name: str,
        base_cal_state: str | None = None,
        pairs_with: str | None = None,
        final: bool = True,
    ) -> tuple[str, float | None]:
        """Run one calibration step in a `calibrate` gate Job and push evidence when `final`."""
        values = settings(self.deployment.env)
        cal_fleet_doc = self._subset_fleet_doc(specs, next_contract)
        state_fleet = f"{self.state_roll_dir}/cal-fleet-{step_name}.json"
        state_out = f"{self.state_roll_dir}/cal-out-{step_name}.json"
        args = target_stages.calibrate_args(values, state_fleet, state_out, base_cal_state)
        args += ["--router-url", router_url]
        if pairs_with is not None:
            args += ["--pairs-with", pairs_with]
        run_line = (
            shlex.join(args) if final else f"{shlex.join(args)} || test -f {shlex.quote(state_out)}"
        )
        script = (
            f"mkdir -p {shlex.quote(self.state_roll_dir)}\n"
            f"cp /tmp/narwhal-in/fleet.json {shlex.quote(state_fleet)}\n"
            f"rm -f {shlex.quote(state_out)}\n"
            f"{run_line}\n"
        )
        ctx = self._context(f"calibrate-{step_name}")
        self.deployment.gates.narwhal_gate(
            ctx,
            "calibrate",
            script,
            {"calibration.json": state_out},
            {"fleet.json": (json.dumps(cal_fleet_doc, indent=2) + "\n").encode()},
            state={jobs.on_state(self.state_roll_dir): True},
        )
        local_cal = ctx.directory / "calibration.json"
        if not local_cal.is_file():
            raise shared_rollout.RollGateError(f"calibration {step_name} wrote no artifact")
        doc = placement.read_json(local_cal)
        if not final:
            return state_out, None
        if doc.get("status") != "complete":
            raise shared_rollout.RollGateError(f"next build calibration {step_name} is incomplete")
        candidate_s = float(doc["candidate_deadline_s"])
        limit_s = self.first_token_timeout_s
        if candidate_s >= limit_s:
            raise shared_rollout.RollGateError(
                f"next build calibration candidate {candidate_s:g}s is not below "
                f"engine.first_token_timeout_s {limit_s:g}s"
            )
        cal_target = self.limits_dir / "first-token-calibration.json"
        write_build_evidence(cal_target, doc)
        # Merge builds.<fp> on the state volume so ConfigMaps stay under 1 MiB.
        merge_script = (
            "python -c "
            + shlex.quote(
                "import json, sys; from pathlib import Path; "
                "from narwhal.profiling.calibration import write_build_evidence; "
                "write_build_evidence(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()))"
            )
            + f" {shlex.quote(f'{self.state_roll_dir}/first-token-calibration.json')}"
            + f" {shlex.quote(state_out)}\n"
        )
        merge_ctx = self._context(f"cal-merge-{step_name}")
        self.deployment.gates.narwhal_gate(
            merge_ctx,
            "state",
            merge_script,
            {},
            state={jobs.on_state(self.state_roll_dir): True},
        )
        self.push_evidence_to_routers(tag=step_name)
        return state_out, candidate_s

    def prepare_peer_readmit(self, iid: str, *, target_role: str, force: bool = False) -> None:
        """Switch an engine-held peer to the opposite role so router readmission refreshes it."""
        spec = self.specs_by_id[iid]
        if not self.engine_held or (not force and spec.pin and target_role == "prefill"):
            return
        opposite = "decode" if target_role == "prefill" else "prefill"
        code = (
            "import asyncio, os, sys, httpx\n"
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
                self.backend_name,
                connector,
                iid,
                spec.url,
                spec.attestation_url,
                opposite,
                key_env,
            ]
        )
        ctx = self._context(f"peer-role-{iid}")
        self.deployment.gates.narwhal_gate(ctx, "profile", f"{cmd}\n", {})

    def prune_engine_configmaps(self, candidate: _CandidateBuild) -> None:
        """Delete obsolete engine ConfigMaps after every pod runs the candidate revision."""
        self._prune_engine_objects(candidate.desired_objects)

    def copy_promoted_limits_to_state(self, limits_dir: Path, state_limits_dir: str) -> None:
        """Copy promoted `fleet.json`, profiles, and calibration into `state_limits_dir`."""
        fleet_bytes = (limits_dir / "fleet.json").read_bytes()
        files = {name: (limits_dir / name).read_bytes() for name in target_stages.LIMITS_FILES}
        pins = "".join(
            f"{hashlib.sha256(files[name]).hexdigest()}  {state_limits_dir}/{name}\n"
            for name in sorted(files)
        )
        copies = " ".join(shlex.quote(f"{state_limits_dir}/{name}") for name in sorted(files))
        script = (
            f"mkdir -p {shlex.quote(state_limits_dir)}\n"
            f"cp /tmp/narwhal-in/fleet.json {shlex.quote(f'{state_limits_dir}/fleet.json')}\n"
            + "".join(
                f"cp {shlex.quote(f'{self.state_roll_dir}/{name}')} "
                f"{shlex.quote(f'{state_limits_dir}/{name}')}\n"
                for name in target_stages.LIMITS_FILES[1:]
            )
            + f"sha256sum --check --strict --quiet <<'EOF'\n{pins}EOF\nchmod 644 {copies}\n"
        )
        ctx = self._context("promote-limits")
        self.deployment.gates.narwhal_gate(
            ctx,
            "state",
            script,
            {"state/fleet.json": f"{state_limits_dir}/fleet.json"},
            {"fleet.json": fleet_bytes},
            state={
                jobs.on_state(state_limits_dir): True,
                jobs.on_state(self.state_roll_dir): False,
            },
        )


def _next_attempt_dir(directory: Path, entry: Mapping[str, Any]) -> tuple[int, str, Path]:
    """Allocate the next attempt directory for a stage entry in `directory`."""
    stage = str(entry["stage"])
    instance = str(entry["instance"])
    parts = (stage, instance) if instance else (stage,)
    base = Path("stages", *parts)
    existing = [
        int(path.name.removeprefix("attempt-"))
        for path in (directory / base).glob("attempt-*")
        if path.name.removeprefix("attempt-").isdecimal()
    ]
    attempt = max(int(entry.get("attempt", 0)), max(existing, default=0)) + 1
    relative = base / f"attempt-{attempt}"
    target = directory / relative
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    return attempt, str(relative), target


def _advance_entry(
    entry: dict[str, Any],
    attempt: int,
    relative: str,
    *,
    products: Mapping[str, Any] | None = None,
    processes: list[dict[str, Any]] | None = None,
    now: float,
) -> None:
    """Advance one `run.json` stage entry to a passed attempt."""
    entry["attempt"] = attempt
    entry["directory"] = relative
    entry["status"] = PASSED
    entry["failure"] = None
    entry["invalidation"] = None
    entry["started_at"] = now
    entry["ended_at"] = now
    entry["reasons"] = ["rolled spec.engines.image"]
    entry["reused"] = None
    if products is not None:
        entry["products"] = json.loads(json.dumps(dict(products)))
    if processes is not None:
        entry["processes"] = json.loads(json.dumps(processes))


def _recompute_digests(
    run: Run,
    spec: Stage,
    instance: str,
    previous_digests: Mapping[str, str],
    updated_inputs: Mapping[str, Input],
) -> dict[str, str]:
    """Recompute recorded `input_digests` for `spec` after promoting a rolling upgrade."""
    updated: dict[str, str] = {}
    for fact, rerun in run.graph.reruns_of(spec.name):
        if fact.kind == INPUT:
            if fact.name in updated_inputs:
                updated[fact.name] = run.keyed_digest(
                    updated_inputs[fact.name].digest_for(spec.scope, instance)
                )
            elif fact.name in previous_digests:
                updated[fact.name] = previous_digests[fact.name]
            else:
                recorded_input = (run.record.get("inputs") or {}).get(fact.name)
                if isinstance(recorded_input, Mapping) and isinstance(
                    recorded_input.get("digest"), str
                ):
                    updated[fact.name] = recorded_input["digest"]
            continue
        for source in run.freshness._sources(fact, rerun, spec, instance):
            fact_key = key(fact.name, source)
            if fact_key not in run.values:
                if fact_key in previous_digests:
                    updated[fact_key] = previous_digests[fact_key]
                continue
            updated[fact_key] = canonical_digest(
                run.freshness._fact_value(fact, run.values[fact_key], spec, instance)
            )
    return updated


def _adopt_promoted_into_run_record(
    runner: KeyedRunner,
    driver: _KubernetesRollDriver,
    candidate: _CandidateBuild,
    keyed: Mapping[str, Input],
    next_contract: EngineContract,
    role_artifacts: Mapping[str, Mapping[str, Any]],
) -> None:
    """Advance `discover` through `preflight` in `run.json` so `super().run` runs `router-start`."""
    from .target import deployment as kubernetes_target

    deployment = runner.deployment
    directory = deployment.directory
    record = run_record.read(directory)
    salt = run_record.salt(directory)
    now = time.time()
    stages_map: dict[str, dict[str, Any]] = record["stages"]
    roles = deployment.engines()
    contract_fields = next_contract.fields()

    updated_inputs: dict[str, Input] = {"discovery": keyed["discovery"]}
    if "revision" in keyed:
        updated_inputs["revision"] = keyed["revision"]
    for name, item in updated_inputs.items():
        record.setdefault("inputs", {})[name] = {
            "digest": run_record.keyed(salt, item.digest),
            "source": item.source,
        }

    discover_entry = stages_map["discover"]
    attempt, rel, dest = _next_attempt_dir(directory, discover_entry)
    _copy_tree_private(candidate.discover_dir, dest)
    _advance_entry(discover_entry, attempt, rel, now=now)

    for role in roles:
        meta = role_artifacts[role]
        role_dir = directory / str(meta["role_dir"])

        prep_entry = stages_map.get(key("engine-prepare", role))
        if prep_entry is not None and prep_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, prep_entry)
            _copy_tree_private(candidate.prepare_dir / role / "launch", dest / "launch")
            _advance_entry(
                prep_entry,
                attempt,
                rel,
                products={"launch": dict(candidate.launch_products[role])},
                now=now,
            )

        start_entry = stages_map.get(key("engine-start", role))
        if start_entry is not None and start_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, start_entry)
            _copy_file_private(role_dir / "pod.json", dest / "pod.json")
            identity = dict(meta["engine_identity"])
            _advance_entry(
                start_entry,
                attempt,
                rel,
                products={"engine_identity": identity},
                processes=[{"name": role, "host": identity["node"], **identity}],
                now=now,
            )

        check_entry = stages_map.get(key("engine-check", role))
        if check_entry is not None and check_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, check_entry)
            _copy_file_private(role_dir / "checked.json", dest / "checked.json")
            if (role_dir / POD_RECORDS).is_dir():
                _copy_tree_private(role_dir / POD_RECORDS, dest / POD_RECORDS)
            _advance_entry(check_entry, attempt, rel, now=now)

        cache_entry = stages_map.get(key("cache-capture", role))
        if cache_entry is not None and cache_entry.get("status") == PASSED:
            layout_src = role_dir / "cache-layout.json"
            if layout_src.is_file() and meta.get("cache_geometry") is not None:
                attempt, rel, dest = _next_attempt_dir(directory, cache_entry)
                _copy_file_private(layout_src, dest / "cache-layout.json")
                _advance_entry(
                    cache_entry,
                    attempt,
                    rel,
                    products={"cache_geometry": meta["cache_geometry"]},
                    now=now,
                )

        attest_entry = stages_map.get(key("attest-capture", role))
        if attest_entry is not None and attest_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, attest_entry)
            _copy_tree_private(role_dir / "attestation", dest / "attestation")
            _advance_entry(
                attest_entry, attempt, rel, products=meta["attestation_products"], now=now
            )

        sidecar_entry = stages_map.get(key("sidecar-start", role))
        if sidecar_entry is not None and sidecar_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, sidecar_entry)
            sid = dict(meta["sidecar_identity"])
            _advance_entry(
                sidecar_entry,
                attempt,
                rel,
                products={"sidecar_identity": sid},
                processes=[{"name": f"{role}-sidecar", "host": sid["node"], **sid}],
                now=now,
            )

        verify_entry = stages_map.get(key("sidecar-verify", role))
        if verify_entry is not None and verify_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, verify_entry)
            _copy_tree_private(role_dir / "verify", dest / "verify")
            _advance_entry(verify_entry, attempt, rel, now=now)

    install_entry = stages_map.get("install")
    if install_entry is not None and install_entry.get("status") == PASSED:
        attempt, rel, dest = _next_attempt_dir(directory, install_entry)
        write_json(dest / "objects.json", kubernetes_target.redacted(candidate.desired_objects))
        set_names = [
            str((doc.get("metadata") or {}).get("name") or "")
            for doc in candidate.desired_objects
            if doc.get("kind") == "StatefulSet"
        ]
        if len(set_names) == 1:
            sts = deployment.cluster().get(STATEFUL_SET, set_names[0]) or {}
            write_json(dest / "statefulset.json", sts.get("status", {}))
        else:
            statuses = {
                name: (deployment.cluster().get(STATEFUL_SET, name) or {}).get("status", {})
                for name in sorted(set_names)
            }
            write_json(dest / "statefulset.json", statuses)
        _advance_entry(install_entry, attempt, rel, now=now)

    _advance_cache_groups_and_transfers(
        directory, deployment, stages_map, discover_entry, roles, now=now
    )

    fin_entry = stages_map.get("finalize-fleet")
    if fin_entry is not None and fin_entry.get("status") == PASSED:
        base_fleet = placement.read_json(
            directory / discover_entry["directory"] / "package" / "fleet.json"
        )
        base_fleet["engine_contract"] = contract_fields
        attempt, rel, dest = _next_attempt_dir(directory, fin_entry)
        (dest / "host").mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(dest / "host" / "fleet.json", base_fleet)
        _advance_entry(fin_entry, attempt, rel, now=now)

    profile_entry = stages_map.get("profile")
    if profile_entry is not None and profile_entry.get("status") == PASSED:
        prev_pf = directory / profile_entry["directory"] / "host" / "fleet.json"
        pf_doc = (
            placement.read_json(prev_pf)
            if prev_pf.is_file()
            else copy.deepcopy(driver.loaded_fleet)
        )
        pf_doc["engine_contract"] = contract_fields
        attempt, rel, dest = _next_attempt_dir(directory, profile_entry)
        host_dir = dest / "host"
        host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(host_dir / "fleet.json", pf_doc)
        _copy_file_private(driver.limits_dir / "profiles.json", host_dir / "profiles.json")
        _copy_file_private(
            driver.limits_dir / "profiles.samples.json", host_dir / "profiles.samples.json"
        )
        _advance_entry(profile_entry, attempt, rel, now=now)

    cal_entry = stages_map.get("calibrate")
    if cal_entry is not None and cal_entry.get("status") == PASSED:
        prev_cf = directory / cal_entry["directory"] / "host" / "fleet.json"
        cf_doc = (
            placement.read_json(prev_cf)
            if prev_cf.is_file()
            else copy.deepcopy(driver.loaded_fleet)
        )
        cf_doc["engine_contract"] = contract_fields
        attempt, rel, dest = _next_attempt_dir(directory, cal_entry)
        host_dir = dest / "host"
        host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(host_dir / "fleet.json", cf_doc)
        _copy_file_private(
            driver.limits_dir / "first-token-calibration.json",
            host_dir / "first-token-calibration.json",
        )
        _advance_entry(cal_entry, attempt, rel, now=now)

    limits_entry = stages_map["fleet-limits"]
    lim_attempt, lim_rel, lim_dest = _next_attempt_dir(directory, limits_entry)
    state_limits_dir = f"{STATE}/deploy/{driver.run_id}/{lim_rel}"
    promoted_fleet = copy.deepcopy(driver.loaded_fleet)
    promoted_fleet["engine_contract"] = contract_fields
    promoted_fleet.setdefault("engine", {})["first_token_calibration_path"] = (
        f"{state_limits_dir}/first-token-calibration.json"
    )
    promoted_fleet.setdefault("profiles", {})["path"] = f"{state_limits_dir}/profiles.json"
    promoted_fleet.setdefault("recovery", {})["state_path"] = f"{ROUTER_HOME}/router-state.json"
    write_json(lim_dest / "fleet.json", promoted_fleet)
    for name in target_stages.LIMITS_FILES[1:]:
        _copy_file_private(driver.limits_dir / name, lim_dest / name)
    driver.copy_promoted_limits_to_state(lim_dest, state_limits_dir)
    _advance_entry(limits_entry, lim_attempt, lim_rel, now=now)

    # Write intermediate record so Topology can read updated discover/cache-groups directories.
    run_record.write(directory, record)
    deployment.derived_topology = None

    order = KUBERNETES_GRAPH.order()
    dry_run = Run(runner, keyed, None, order, dry=True)
    dry_run.record = record
    dry_run._key(record, salt)
    model_idx = order.index("model")
    discover_idx = order.index("discover")
    router_idx = order.index("router-start")
    for stage_idx, stage_name in enumerate(order):
        spec = KUBERNETES_GRAPH.stages[stage_name]
        try:
            instances = dry_run.instances_of(spec)
        except (ValueError, KeyError, OSError):
            continue
        for instance in instances:
            stage_key = key(stage_name, instance)
            entry = stages_map.get(stage_key)
            if entry is None or entry.get("status") != PASSED:
                continue
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            if stage_idx < router_idx:
                entry["definition"] = KUBERNETES_GRAPH.definition(spec.name)
            if stage_idx == model_idx:
                entry["input_digests"] = _recompute_digests(
                    dry_run, spec, instance, entry.get("input_digests") or {}, updated_inputs
                )
                continue
            if stage_idx < discover_idx or stage_idx >= router_idx:
                continue
            attempt_dir = directory / entry["directory"]
            live = {
                (directory / rel_live).resolve()
                for rel_live in (entry.get("live_outputs") or ())
                if isinstance(rel_live, str)
            }
            entry["outputs"] = dry_run.outputs(attempt_dir, live)
            entry["input_digests"] = _recompute_digests(
                dry_run, spec, instance, entry.get("input_digests") or {}, updated_inputs
            )
            observed = dict(entry.get("observed_at") or {})
            for fact in spec.produces:
                if KUBERNETES_GRAPH.facts[fact].kind == LIVE and fact in (
                    "engine_identity",
                    "sidecar_identity",
                ):
                    observed[fact] = runner.clock()
            entry["observed_at"] = observed

    record["narwhal_version"] = __version__
    record["revision"] = runner.revision
    record["graph_sha256"] = KUBERNETES_GRAPH.digest()
    record["updated_at"] = now
    run_record.write(directory, record)


def _execute_rollout(
    runner: KeyedRunner,
    record: Mapping[str, Any],
    keyed: Mapping[str, Input],
    *,
    orig_image: str,
    new_image: str,
    stop: Stop | None,
) -> None:
    """Execute the full Kubernetes rolling engine upgrade and advance `run.json`."""
    deployment = runner.deployment
    directory = deployment.directory
    limits_dir = deployment.recorded("fleet-limits")
    loaded_fleet = placement.read_json(limits_dir / "fleet.json")
    specs_list = [
        EngineSpec(
            iid=str(entry["iid"]),
            url=str(entry["url"]),
            role=Role(str(entry.get("role", "decode"))),
            pin=bool(entry.get("pin", False)),
            attestation_url=str(entry.get("attestation_url", "")),
            node=str(entry.get("node", "")),
        )
        for entry in loaded_fleet["engines"]
    ]
    configured_order = [spec.iid for spec in specs_list]
    specs_by_id = {spec.iid: spec for spec in specs_list}

    saved_state = _read_roll_state(directory)
    attempt_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    roll_dir = directory / "roll" / f"attempt-{attempt_id}"
    roll_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_id = str(record["run_id"])
    state_roll_dir = f"{STATE}/deploy/{run_id}/roll/attempt-{attempt_id}"

    driver = _KubernetesRollDriver(
        deployment,
        record,
        attempt_id=attempt_id,
        roll_dir=roll_dir,
        state_roll_dir=state_roll_dir,
        loaded_fleet=loaded_fleet,
        specs_by_id=specs_by_id,
        stop=stop,
    )
    _check_colocated_peer_release(deployment, driver.backend_name)

    configured_payloads = [
        _spec_payload(specs_by_id[iid], specs_by_id[iid].role.value) for iid in configured_order
    ]
    status_doc, builds_doc = driver.router_status_and_builds(
        configured_payloads, timeout_s=DEFAULT_TIMEOUT_S
    )
    router_url = str(status_doc["router"])
    membership = status_doc.get("membership") or {}
    if (status_doc.get("wave") or {}).get("active") or (membership.get("wave") or {}).get("active"):
        raise shared_rollout.RollGateError("a whole-wave restart is active on the router")
    rows = membership.get("engines") or []

    current_entry = builds_doc.get("current")
    if not isinstance(current_entry, dict) or not isinstance(current_entry.get("contract"), dict):
        raise shared_rollout.RollGateError("the router has no complete current engine_contract")
    current_contract = EngineContract(**current_entry["contract"])
    next_entry = builds_doc.get("next")
    engine_builds_map = builds_doc.get("engines") or {}

    if next_entry is not None:
        drained_peers = [
            (str(row["engine"]), str(row["role"]))
            for row in rows
            if engine_builds_map.get(str(row["engine"])) == NEXT
            and row.get("state") in ("draining", "drained", "deadline_exceeded", "blocked")
            and not row.get("leaving")
            and not row.get("relaunch")
        ]
        if drained_peers:
            for peer_id, peer_role in drained_peers:
                deployment.announce(f"roll: readmitting calibration peer {peer_id}")
                if driver.engine_held and not (specs_by_id[peer_id].pin and peer_role == "prefill"):
                    driver.prepare_peer_readmit(peer_id, target_role=peer_role)
                res = driver._builds_gate(
                    {"verb": "readmit_peer", "engine": peer_id, "timeout_s": DEFAULT_TIMEOUT_S},
                    tag=f"readmit-{peer_id}",
                )
                if res.get("outcome") != fleet_actions.OK:
                    raise shared_rollout.RollGateError(
                        f"failed to readmit peer {peer_id}: {res.get('error')}"
                    )
            status_doc, builds_doc = driver.router_status_and_builds(
                configured_payloads, timeout_s=DEFAULT_TIMEOUT_S
            )
            router_url = str(status_doc["router"])
            rows = (status_doc.get("membership") or {}).get("engines") or []
            engine_builds_map = builds_doc.get("engines") or {}

    member_ids = [str(row["engine"]) for row in rows]
    non_active = [
        f"{row['engine']} ({row['state']})"
        for row in rows
        if row.get("state") != "active" or not row.get("accepts_new")
    ]
    if non_active:
        raise shared_rollout.RollGateError(
            "every member engine must be active in placement before rolling: "
            + ", ".join(non_active)
        )
    live_roles = {str(row["engine"]): str(row["role"]) for row in rows}
    configured_set = set(configured_order)
    extra_members = [iid for iid in member_ids if iid not in configured_set]
    missing_members = [iid for iid in configured_order if iid not in set(member_ids)]
    if extra_members or (next_entry is None and len(missing_members) > 2):
        raise shared_rollout.RollGateError(
            f"router membership ({', '.join(member_ids)}) differs from the fleet file; "
            "run narwhal fleet reset first"
        )

    if next_entry is None and new_image == orig_image:
        deployment.announce(f"roll: reverting interrupted rollout back to {orig_image}")
        driver.restore_original_pods(missing_members, specs_by_id, current_contract)
        (directory / "roll" / STATE_FILE).unlink(missing_ok=True)
        return

    candidate = driver.prepare_candidate(new_image)
    cand_digest = new_image.rpartition("@")[2]
    if (
        saved_state is not None
        and saved_state.get("image") == new_image
        and isinstance(saved_state.get("role_artifacts"), Mapping)
    ):
        for saved_role, saved_meta in saved_state["role_artifacts"].items():
            if isinstance(saved_meta, Mapping):
                driver._role_artifacts[str(saved_role)] = dict(saved_meta)

    def _finalize_promoted(promoted_contract: EngineContract) -> None:
        """Finalize calibration, prune ConfigMaps, and advance `run.json` after promotion."""
        cal_target = driver.limits_dir / "first-token-calibration.json"
        if cal_target.is_file():
            cal_doc = placement.read_json(cal_target)
            if promoted_contract.fingerprint() in (cal_doc.get("builds") or {}):
                promote_build_evidence(cal_target, promoted_contract.fingerprint())
        promote_cal_script = (
            "python -c "
            + shlex.quote(
                "import json, sys; from pathlib import Path; "
                "from narwhal.profiling.calibration import promote_build_evidence; "
                "p = Path(sys.argv[1]); fp = sys.argv[2]; "
                "doc = json.loads(p.read_text()) if p.is_file() else {}; "
                "fp in (doc.get('builds') or {}) and promote_build_evidence(p, fp)"
            )
            + f" {shlex.quote(f'{state_roll_dir}/first-token-calibration.json')}"
            + f" {shlex.quote(promoted_contract.fingerprint())}\n"
        )
        deployment.gates.narwhal_gate(
            driver._context("promote-cal"),
            "state",
            promote_cal_script,
            {},
            state={jobs.on_state(state_roll_dir): True},
        )
        driver.prune_engine_configmaps(candidate)
        _adopt_promoted_into_run_record(
            runner, driver, candidate, keyed, promoted_contract, driver._role_artifacts
        )
        (directory / "roll" / STATE_FILE).unlink(missing_ok=True)

    if next_entry is not None:
        accepted_contract = EngineContract(**next_entry["contract"])
        if accepted_contract.image_digest != cand_digest:
            raise shared_rollout.RollGateError(
                "the router already has another accepted next build; finish or withdraw it "
                "before rolling to a third image"
            )
        plan = shared_rollout.plan_resumed_order(
            configured_order,
            specs_by_id,
            live_roles,
            engine_builds_map,
            absent_from_router=missing_members,
            command_name="rolling spec.engines.image",
        )
    else:
        accepted_contract = None
        if current_contract.image_digest == cand_digest and not missing_members:
            if (
                saved_state is not None
                and saved_state.get("image") == new_image
                and isinstance(saved_state.get("limits_dir"), str)
                and isinstance(saved_state.get("state_roll_dir"), str)
                and (directory / saved_state["limits_dir"] / "profiles.json").is_file()
                and set(driver._role_artifacts) >= set(deployment.engines())
            ):
                driver.seed_limits_from(
                    directory / saved_state["limits_dir"], str(saved_state["state_roll_dir"])
                )
                _finalize_promoted(current_contract)
                return
            raise shared_rollout.RollGateError(f"every engine already runs {new_image}")
        plan = shared_rollout.plan_fresh_order(
            configured_order,
            specs_by_id,
            live_roles,
            absent_from_router=missing_members,
            command_name="rolling spec.engines.image",
        )

    seed_local = limits_dir
    seed_state = f"{STATE}/deploy/{run_id}/{limits_dir.relative_to(directory).as_posix()}"
    if (
        next_entry is not None
        and saved_state is not None
        and saved_state.get("image") == new_image
        and isinstance(saved_state.get("limits_dir"), str)
        and isinstance(saved_state.get("state_roll_dir"), str)
        and (directory / saved_state["limits_dir"] / "profiles.json").is_file()
    ):
        seed_local = directory / saved_state["limits_dir"]
        seed_state = str(saved_state["state_roll_dir"])
    driver.seed_limits_from(seed_local, seed_state)

    current_members = set(member_ids)
    upgraded_iids = [
        iid for iid in plan.order if engine_builds_map.get(iid) == NEXT and iid in current_members
    ]
    upgraded_roles = {iid: live_roles[iid] for iid in upgraded_iids}
    next_contract: EngineContract | None = accepted_contract
    latest_next_cal_state: str | None = None
    if next_contract is not None and (driver.limits_dir / "first-token-calibration.json").is_file():
        existing_cal = placement.read_json(driver.limits_dir / "first-token-calibration.json")
        part = (existing_cal.get("builds") or {}).get(next_contract.fingerprint())
        if isinstance(part, dict):
            seed_cal = f"{state_roll_dir}/resumed-base-cal.json"
            extract_script = (
                "python -c "
                + shlex.quote(
                    "import json, sys; from pathlib import Path; "
                    "doc = json.loads(Path(sys.argv[1]).read_text()); "
                    "text = json.dumps(doc['builds'][sys.argv[2]], indent=2) + '\\n'; "
                    "Path(sys.argv[3]).write_text(text)"
                )
                + f" {shlex.quote(f'{state_roll_dir}/first-token-calibration.json')}"
                + f" {shlex.quote(next_contract.fingerprint())}"
                + f" {shlex.quote(seed_cal)}\n"
            )
            driver.deployment.gates.narwhal_gate(
                driver._context("seed-resumed-cal"),
                "state",
                extract_script,
                {},
                state={jobs.on_state(state_roll_dir): True},
            )
            latest_next_cal_state = seed_cal

    def persist_progress() -> None:
        _write_roll_state(
            directory,
            {
                "orig_image": orig_image,
                "image": new_image,
                "attempt_id": attempt_id,
                "limits_dir": str(driver.limits_dir.relative_to(directory)),
                "state_roll_dir": state_roll_dir,
                "next_contract": next_contract.fields() if next_contract is not None else None,
                "role_artifacts": driver._role_artifacts,
            },
        )

    if plan.first_prefill is not None and plan.first_decode is not None:
        first_p, first_d = plan.first_prefill, plan.first_decode
        pre_pair_snapshot = driver.snapshot_limits()
        accepted_on_router = False
        try:
            for idx, iid in enumerate((first_p, first_d)):
                if iid in current_members:
                    deployment.announce(f"roll: draining and removing {iid} for next build pair")
                    leave_doc = driver._builds_gate(
                        {
                            "verb": "leave",
                            "engine": iid,
                            "deadline_s": DEFAULT_DEADLINE_S,
                            "wait": True,
                            "timeout_s": DEFAULT_TIMEOUT_S,
                        },
                        tag=f"leave-{iid}",
                    )
                    if leave_doc.get("outcome") != fleet_actions.OK:
                        raise shared_rollout.RollGateError(f"{iid}: {leave_doc.get('error')}")
                    current_members.discard(iid)
                contract = driver.relaunch_pod(
                    iid,
                    candidate=candidate,
                    current_contract=current_contract,
                    expected_next=next_contract,
                )
                if idx == 0:
                    next_contract = contract
                persist_progress()

            assert next_contract is not None
            deployment.announce(
                f"roll: profiling {first_p} and {first_d} on build {next_contract.fingerprint()}"
            )
            driver.profile_and_merge(
                (first_p, first_d),
                candidate=candidate,
                next_contract=next_contract,
                copy_from=None,
                router_url=router_url,
            )
            deployment.announce(f"roll: calibrating first pair {first_p} <-> {first_d}")
            pair_specs = [
                dataclasses.replace(specs_by_id[first_p], role=Role.PREFILL),
                dataclasses.replace(specs_by_id[first_d], role=Role.DECODE),
            ]
            latest_next_cal_state, _ = driver.calibrate_step(
                pair_specs,
                next_contract=next_contract,
                router_url=router_url,
                step_name=f"pair-{first_p}-{first_d}",
                final=True,
            )
            accept_doc = driver._builds_gate(
                {
                    "verb": "accept",
                    "contract": next_contract.fields(),
                    "engines": list(plan.order),
                    "timeout_s": DEFAULT_TIMEOUT_S,
                },
                tag="accept",
            )
            if accept_doc.get("outcome") != fleet_actions.OK:
                raise shared_rollout.RollGateError(
                    f"accept next build refused: {accept_doc.get('error')}"
                )
            accepted_on_router = True
            deployment.announce(f"roll: joining {first_p} (prefill) and {first_d} (decode)")
            pair_doc = driver._builds_gate(
                {
                    "verb": "pair",
                    "prefill": _spec_payload(specs_by_id[first_p], "prefill"),
                    "decode": _spec_payload(specs_by_id[first_d], "decode"),
                    "timeout_s": DEFAULT_TIMEOUT_S,
                },
                tag="pair",
            )
            if pair_doc.get("outcome") != fleet_actions.OK:
                raise shared_rollout.RollGateError(
                    f"first pair join refused: {pair_doc.get('error')}"
                )
            current_members.update((first_p, first_d))
            upgraded_iids.extend((first_p, first_d))
            upgraded_roles[first_p] = "prefill"
            upgraded_roles[first_d] = "decode"
            persist_progress()
        except Exception:
            persist_progress()
            if next_contract is not None:
                cal_file = driver.limits_dir / "first-token-calibration.json"
                if cal_file.is_file():
                    with contextlib.suppress(Exception):
                        remove_build_evidence(cal_file, next_contract.fingerprint())
            with contextlib.suppress(Exception):
                driver.restore_limits_and_push(pre_pair_snapshot)
            if accepted_on_router:
                with contextlib.suppress(Exception):
                    driver._builds_gate({"verb": "withdraw", "timeout_s": 60.0}, tag="withdraw")
            raise

    assert next_contract is not None
    status_doc, builds_doc = driver.router_status_and_builds(
        configured_payloads, timeout_s=DEFAULT_TIMEOUT_S
    )
    router_url = str(status_doc["router"])
    for row in (status_doc.get("membership") or {}).get("engines") or []:
        if row.get("role"):
            live_roles[str(row["engine"])] = str(row["role"])
    for iid in upgraded_iids:
        if iid in live_roles:
            upgraded_roles[iid] = live_roles[iid]

    unupgraded = [iid for iid in plan.later if iid not in set(upgraded_iids)]
    absent_now = [iid for iid in unupgraded if iid not in current_members]
    ordered_later, refreshed_targets = shared_rollout.order_remaining_current(
        unupgraded,
        specs_by_id,
        live_roles,
        upgraded_roles,
        absent_from_router=absent_now,
    )
    phase2_targets = {**plan.target_roles, **refreshed_targets}

    for iid in ordered_later:
        target_role = phase2_targets[iid]
        step_snapshot = driver.snapshot_limits()
        active_peer_drained: tuple[str, str, bool] | None = None
        try:
            if iid in current_members:
                deployment.announce(f"roll: draining and removing {iid}")
                leave_doc = driver._builds_gate(
                    {
                        "verb": "leave",
                        "engine": iid,
                        "deadline_s": DEFAULT_DEADLINE_S,
                        "wait": True,
                        "timeout_s": DEFAULT_TIMEOUT_S,
                    },
                    tag=f"leave-{iid}",
                )
                if leave_doc.get("outcome") != fleet_actions.OK:
                    raise shared_rollout.RollGateError(f"{iid}: {leave_doc.get('error')}")
                current_members.discard(iid)

            driver.relaunch_pod(
                iid,
                candidate=candidate,
                current_contract=current_contract,
                expected_next=next_contract,
            )
            persist_progress()
            copy_sources = tuple(
                [peer for peer in upgraded_iids if upgraded_roles.get(peer) == target_role]
                + [peer for peer in upgraded_iids if upgraded_roles.get(peer) != target_role]
            )
            profiled = driver.profile_and_merge(
                (iid,),
                candidate=candidate,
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
                    raise shared_rollout.RollGateError(
                        f"{iid}: profile copy failed and no upgraded peer is available"
                    )
                peers.sort(key=lambda peer: upgraded_roles[peer] != "decode")

            cal_cursor = latest_next_cal_state
            for peer_idx, peer in enumerate(peers):
                peer_role = upgraded_roles[peer]
                is_last_peer = peer_idx == len(peers) - 1
                drain_doc = driver._builds_gate(
                    {
                        "verb": "drain",
                        "engines": [peer],
                        "deadline_s": DEFAULT_DEADLINE_S,
                        "wait": True,
                        "timeout_s": DEFAULT_TIMEOUT_S,
                    },
                    tag=f"drain-{peer}",
                )
                if drain_doc.get("outcome") != fleet_actions.OK:
                    raise shared_rollout.RollGateError(
                        f"failed to drain peer {peer} for calibration: {drain_doc.get('error')}"
                    )
                paired_with_peer = False
                active_peer_drained = (peer, peer_role, False)
                if not profiled:
                    deployment.announce(f"roll: profiling {iid} paired with drained peer {peer}")
                    paired_with_peer = True
                    active_peer_drained = (peer, peer_role, True)
                    driver.profile_and_merge(
                        (iid,),
                        candidate=candidate,
                        next_contract=next_contract,
                        copy_from=None,
                        paired_peer=peer,
                        router_url=router_url,
                    )
                    profiled = True
                cal_cursor, _ = driver.calibrate_step(
                    proposed_specs,
                    next_contract=next_contract,
                    router_url=router_url,
                    step_name=f"{iid}-{peer}-{uuid.uuid4().hex[:4]}",
                    base_cal_state=cal_cursor,
                    pairs_with=None if is_last_peer else peer,
                    final=is_last_peer,
                )
                if driver.engine_held and (
                    paired_with_peer or not (specs_by_id[peer].pin and peer_role == "prefill")
                ):
                    driver.prepare_peer_readmit(peer, target_role=peer_role, force=paired_with_peer)
                readmit_doc = driver._builds_gate(
                    {"verb": "readmit_peer", "engine": peer, "timeout_s": DEFAULT_TIMEOUT_S},
                    tag=f"readmit-{peer}",
                )
                if readmit_doc.get("outcome") != fleet_actions.OK:
                    raise shared_rollout.RollGateError(
                        f"failed to readmit calibrated peer {peer}: {readmit_doc.get('error')}"
                    )
                active_peer_drained = None

            latest_next_cal_state = cal_cursor
            deployment.announce(f"roll: joining {iid} ({target_role}) on next build")
            join_doc = driver._builds_gate(
                {
                    "verb": "join",
                    "entry": _spec_payload(specs_by_id[iid], target_role),
                    "timeout_s": DEFAULT_TIMEOUT_S,
                },
                tag=f"join-{iid}",
            )
            if join_doc.get("outcome") != fleet_actions.OK:
                raise shared_rollout.RollGateError(f"{iid} join refused: {join_doc.get('error')}")
            current_members.add(iid)
            upgraded_iids.append(iid)
            upgraded_roles[iid] = target_role
            persist_progress()
        except Exception:
            persist_progress()
            if active_peer_drained is not None:
                peer_id, peer_role, paired_with_peer = active_peer_drained
                if driver.engine_held and (
                    paired_with_peer or not (specs_by_id[peer_id].pin and peer_role == "prefill")
                ):
                    with contextlib.suppress(Exception):
                        driver.prepare_peer_readmit(
                            peer_id, target_role=peer_role, force=paired_with_peer
                        )
                with contextlib.suppress(Exception):
                    driver._builds_gate(
                        {"verb": "readmit_peer", "engine": peer_id, "timeout_s": 120.0},
                        tag=f"recover-{peer_id}",
                    )
            with contextlib.suppress(Exception):
                driver.restore_limits_and_push(step_snapshot)
            raise

    deployment.announce(f"roll: promoting build {next_contract.fingerprint()}")
    promote_doc = driver._builds_gate(
        {"verb": "promote", "timeout_s": DEFAULT_TIMEOUT_S}, tag="promote"
    )
    if promote_doc.get("outcome") != fleet_actions.OK:
        raise shared_rollout.RollGateError(f"build promotion refused: {promote_doc.get('error')}")
    persist_progress()
    _finalize_promoted(next_contract)


def _plan_sidecar_roll(
    configured_order: Sequence[str],
    specs_by_id: Mapping[str, EngineSpec],
    live_roles: Mapping[str, str],
) -> list[tuple[str, str]] | None:
    """Plan `(iid, join_role)` steps that keep a live `(prefill, decode)` pair at every step."""
    remaining = list(configured_order)
    roles = dict(live_roles)
    steps: list[tuple[str, str]] = []
    while remaining:
        prefills = [iid for iid, role in roles.items() if role == "prefill"]
        decodes = [iid for iid, role in roles.items() if role == "decode"]
        chosen: str | None = None
        for iid in remaining:
            if (roles.get(iid) == "prefill" and len(prefills) <= 1) or (
                roles.get(iid) == "decode" and len(decodes) <= 1
            ):
                continue
            chosen = iid
            break
        if chosen is None:
            return None
        remaining.remove(chosen)
        spec = specs_by_id[chosen]
        other_roles = {k: v for k, v in roles.items() if k != chosen}
        rem_prefills = sum(v == "prefill" for v in other_roles.values())
        rem_decodes = sum(v == "decode" for v in other_roles.values())
        need_prefill = any(other_roles.get(other) == "prefill" for other in remaining)
        need_decode = any(other_roles.get(other) == "decode" for other in remaining)
        if spec.pin:
            join_role = spec.role.value
        elif rem_prefills <= 1 and need_prefill:
            join_role = "prefill"
        elif rem_decodes <= 1 and need_decode:
            join_role = "decode"
        else:
            join_role = roles.get(chosen, spec.role.value)
        roles[chosen] = join_role
        steps.append((chosen, join_role))
    return steps


def _can_roll_sidecars(
    loaded_fleet: Mapping[str, Any],
    specs_list: Sequence[EngineSpec],
    deployment: KubernetesDeployment,
) -> bool:
    """Return True when individual engine pods can leave and rejoin for a sidecar upgrade."""
    if len(specs_list) < MIN_SIDECAR_ROLL_ENGINES:
        return False
    policy = (loaded_fleet.get("recovery") or {}).get("engine_restart_policy") or (
        loaded_fleet.get("engine") or {}
    ).get("restart_policy")
    wanted_settings = router_settings.read(deployment.env)
    wanted_policy = (wanted_settings.get("recovery") or {}).get("engine_restart_policy") or (
        wanted_settings.get("engine") or {}
    ).get("restart_policy")
    if policy == "whole_wave" or wanted_policy == "whole_wave":
        return False
    if any(entry.get("shared_device") is not None for entry in loaded_fleet.get("engines") or []):
        return False
    prefill_capable = sum(not spec.pin or spec.role is Role.PREFILL for spec in specs_list)
    decode_capable = sum(not spec.pin or spec.role is Role.DECODE for spec in specs_list)
    return prefill_capable >= 2 and decode_capable >= 2


def _advance_cache_groups_and_transfers(
    directory: Path,
    deployment: KubernetesDeployment,
    stages_map: dict[str, dict[str, Any]],
    discover_entry: Mapping[str, Any],
    roles: Sequence[str],
    *,
    now: float,
    reason: str | None = None,
) -> None:
    """Refresh `transfer-measure` launch hashes and re-derive `cache-groups` against `discover`."""
    groups_entry = stages_map.get("cache-groups")
    if groups_entry is None or groups_entry.get("status") != PASSED:
        return
    launch_cfg = directory / discover_entry["directory"] / "config" / "engine-launch.json"
    package_dir = directory / discover_entry["directory"] / "package"
    if not (launch_cfg.is_file() and package_dir.is_dir()):
        return
    layouts: dict[str, Path] = {}
    transfers: dict[str, Path] = {}
    for role in roles:
        c_entry = stages_map.get(key("cache-capture", role))
        if c_entry is not None and c_entry.get("status") == PASSED:
            c_path = directory / c_entry["directory"] / "cache-layout.json"
            if c_path.is_file():
                layouts[role] = c_path
        t_entry = stages_map.get(key("transfer-measure", role))
        if t_entry is not None and t_entry.get("status") == PASSED:
            t_path = directory / t_entry["directory"] / "transfer" / "transfer.json"
            if t_path.is_file():
                pkg_launch = package_dir / deployment.node(role) / f"engine-launch.{role}.json"
                t_attempt, t_rel, t_dest = _next_attempt_dir(directory, t_entry)
                _copy_tree_private(directory / t_entry["directory"], t_dest)
                t_out = t_dest / "transfer" / "transfer.json"
                if pkg_launch.is_file():
                    t_doc = placement.read_json(t_out)
                    t_doc["launch_config_sha256"] = file_digest(pkg_launch)
                    replace_private(t_out, (json.dumps(t_doc, indent=2) + "\n").encode())
                _advance_entry(t_entry, t_attempt, t_rel, now=now)
                if reason is not None:
                    t_entry["reasons"] = [reason]
                transfers[role] = t_out
    attempt, rel, dest = _next_attempt_dir(directory, groups_entry)
    cache_groups.derive(launch_cfg, layouts, transfers, package_dir, dest)
    _advance_entry(groups_entry, attempt, rel, now=now)
    if reason is not None:
        groups_entry["reasons"] = [reason]


def _adopt_release_into_run_record(
    runner: KeyedRunner,
    keyed: Mapping[str, Input],
    *,
    candidate: _CandidateBuild | None = None,
    role_artifacts: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Advance pre-router stages in `run.json` after a Kubernetes Narwhal release rollout."""
    from .target import deployment as kubernetes_target

    deployment = runner.deployment
    directory = deployment.directory
    record = run_record.read(directory)
    salt = run_record.salt(directory)
    now = time.time()
    stages_map: dict[str, dict[str, Any]] = record["stages"]
    roles = deployment.engines()

    updated_inputs: dict[str, Input] = {"discovery": keyed["discovery"]}
    if "revision" in keyed:
        updated_inputs["revision"] = keyed["revision"]
    for name, item in updated_inputs.items():
        record.setdefault("inputs", {})[name] = {
            "digest": run_record.keyed(salt, item.digest),
            "source": item.source,
        }

    discover_entry = stages_map["discover"]
    prev_discover = directory / discover_entry["directory"]
    attempt, rel, dest = _next_attempt_dir(directory, discover_entry)
    if candidate is not None:
        _copy_tree_private(candidate.discover_dir, dest)
    else:
        _copy_tree_private(prev_discover, dest)
        replace_private(
            dest / "config" / "release.json",
            (
                json.dumps(
                    {
                        "engine_image": deployment.env.get("NARWHAL_ENGINE_IMAGE", ""),
                        "sidecar_image": deployment.env.get(SIDECAR_IMAGE_ENV, ""),
                        "fabric_image": deployment.env.get(fleet_resource.FABRIC_IMAGE_ENV, ""),
                    },
                    indent=2,
                )
                + "\n"
            ).encode(),
        )
    _advance_entry(discover_entry, attempt, rel, now=now)
    discover_entry["reasons"] = ["rolled Narwhal release"]

    if candidate is not None and role_artifacts is not None:
        for role in roles:
            meta = role_artifacts.get(role)
            if meta is None:
                continue
            role_dir = directory / str(meta["role_dir"])

            prep_entry = stages_map.get(key("engine-prepare", role))
            if prep_entry is not None and prep_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, prep_entry)
                _copy_tree_private(candidate.prepare_dir / role / "launch", dest / "launch")
                _advance_entry(
                    prep_entry,
                    attempt,
                    rel,
                    products={"launch": dict(candidate.launch_products[role])},
                    now=now,
                )
                prep_entry["reasons"] = ["rolled Narwhal release"]

            start_entry = stages_map.get(key("engine-start", role))
            if start_entry is not None and start_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, start_entry)
                _copy_file_private(role_dir / "pod.json", dest / "pod.json")
                identity = dict(meta["engine_identity"])
                _advance_entry(
                    start_entry,
                    attempt,
                    rel,
                    products={"engine_identity": identity},
                    processes=[{"name": role, "host": identity["node"], **identity}],
                    now=now,
                )
                start_entry["reasons"] = ["rolled Narwhal release"]

            check_entry = stages_map.get(key("engine-check", role))
            if check_entry is not None and check_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, check_entry)
                _copy_file_private(role_dir / "checked.json", dest / "checked.json")
                if (role_dir / POD_RECORDS).is_dir():
                    _copy_tree_private(role_dir / POD_RECORDS, dest / POD_RECORDS)
                _advance_entry(check_entry, attempt, rel, now=now)
                check_entry["reasons"] = ["rolled Narwhal release"]

            cache_entry = stages_map.get(key("cache-capture", role))
            if cache_entry is not None and cache_entry.get("status") == PASSED:
                layout_src = role_dir / "cache-layout.json"
                if layout_src.is_file() and meta.get("cache_geometry") is not None:
                    attempt, rel, dest = _next_attempt_dir(directory, cache_entry)
                    _copy_file_private(layout_src, dest / "cache-layout.json")
                    _advance_entry(
                        cache_entry,
                        attempt,
                        rel,
                        products={"cache_geometry": meta["cache_geometry"]},
                        now=now,
                    )
                    cache_entry["reasons"] = ["rolled Narwhal release"]

            attest_entry = stages_map.get(key("attest-capture", role))
            if attest_entry is not None and attest_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, attest_entry)
                _copy_tree_private(role_dir / "attestation", dest / "attestation")
                _advance_entry(
                    attest_entry, attempt, rel, products=meta["attestation_products"], now=now
                )
                attest_entry["reasons"] = ["rolled Narwhal release"]

            sidecar_entry = stages_map.get(key("sidecar-start", role))
            if sidecar_entry is not None and sidecar_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, sidecar_entry)
                sid = dict(meta["sidecar_identity"])
                _advance_entry(
                    sidecar_entry,
                    attempt,
                    rel,
                    products={"sidecar_identity": sid},
                    processes=[{"name": f"{role}-sidecar", "host": sid["node"], **sid}],
                    now=now,
                )
                sidecar_entry["reasons"] = ["rolled Narwhal release"]

            verify_entry = stages_map.get(key("sidecar-verify", role))
            if verify_entry is not None and verify_entry.get("status") == PASSED:
                attempt, rel, dest = _next_attempt_dir(directory, verify_entry)
                _copy_tree_private(role_dir / "verify", dest / "verify")
                _advance_entry(verify_entry, attempt, rel, now=now)
                verify_entry["reasons"] = ["rolled Narwhal release"]

        install_entry = stages_map.get("install")
        if install_entry is not None and install_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, install_entry)
            write_json(dest / "objects.json", kubernetes_target.redacted(candidate.desired_objects))
            set_names = [
                str((doc.get("metadata") or {}).get("name") or "")
                for doc in candidate.desired_objects
                if doc.get("kind") == "StatefulSet"
            ]
            if len(set_names) == 1:
                sts = deployment.cluster().get(STATEFUL_SET, set_names[0]) or {}
                write_json(dest / "statefulset.json", sts.get("status", {}))
            else:
                statuses = {
                    name: (deployment.cluster().get(STATEFUL_SET, name) or {}).get("status", {})
                    for name in sorted(set_names)
                }
                write_json(dest / "statefulset.json", statuses)
            _advance_entry(install_entry, attempt, rel, now=now)
            install_entry["reasons"] = ["rolled Narwhal release"]

        _advance_cache_groups_and_transfers(
            directory,
            deployment,
            stages_map,
            discover_entry,
            roles,
            now=now,
            reason="rolled Narwhal release",
        )

    run_record.write(directory, record)
    deployment.derived_topology = None

    order = KUBERNETES_GRAPH.order()
    dry_run = Run(runner, keyed, None, order, dry=True)
    dry_run.record = record
    dry_run._key(record, salt)
    model_idx = order.index("model")
    discover_idx = order.index("discover")
    router_idx = order.index("router-start")
    for stage_idx, stage_name in enumerate(order):
        spec = KUBERNETES_GRAPH.stages[stage_name]
        try:
            instances = dry_run.instances_of(spec)
        except (ValueError, KeyError, OSError):
            continue
        for instance in instances:
            stage_key = key(stage_name, instance)
            entry = stages_map.get(stage_key)
            if entry is None or entry.get("status") != PASSED:
                continue
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            if stage_idx < router_idx:
                entry["definition"] = KUBERNETES_GRAPH.definition(spec.name)
            if stage_idx == model_idx:
                entry["input_digests"] = _recompute_digests(
                    dry_run, spec, instance, entry.get("input_digests") or {}, updated_inputs
                )
                continue
            if stage_idx < discover_idx or stage_idx >= router_idx:
                continue
            attempt_dir = directory / entry["directory"]
            live = {
                (directory / rel_live).resolve()
                for rel_live in (entry.get("live_outputs") or ())
                if isinstance(rel_live, str)
            }
            entry["outputs"] = dry_run.outputs(attempt_dir, live)
            entry["input_digests"] = _recompute_digests(
                dry_run, spec, instance, entry.get("input_digests") or {}, updated_inputs
            )
            if candidate is not None:
                observed = dict(entry.get("observed_at") or {})
                for fact in spec.produces:
                    if KUBERNETES_GRAPH.facts[fact].kind == LIVE and fact in (
                        "engine_identity",
                        "sidecar_identity",
                    ):
                        observed[fact] = runner.clock()
                entry["observed_at"] = observed

    record["narwhal_version"] = __version__
    record["revision"] = runner.revision
    record["graph_sha256"] = KUBERNETES_GRAPH.digest()
    record["updated_at"] = now
    run_record.write(directory, record)


def _execute_release_rollout(
    runner: KeyedRunner,
    record: Mapping[str, Any],
    keyed: Mapping[str, Input],
    *,
    changes: _RollChanges,
    stop: Stop | None,
) -> None:
    """Roll Narwhal release changes on Kubernetes while keeping the fleet serving."""
    deployment = runner.deployment
    directory = deployment.directory
    limits_dir = deployment.recorded("fleet-limits")
    loaded_fleet = placement.read_json(limits_dir / "fleet.json")
    specs_list = [
        EngineSpec(
            iid=str(entry["iid"]),
            url=str(entry["url"]),
            role=Role(str(entry.get("role", "decode"))),
            pin=bool(entry.get("pin", False)),
            attestation_url=str(entry.get("attestation_url", "")),
            node=str(entry.get("node", "")),
        )
        for entry in loaded_fleet["engines"]
    ]
    configured_order = [spec.iid for spec in specs_list]
    specs_by_id = {spec.iid: spec for spec in specs_list}

    if not changes.sidecar_image_changed or not _can_roll_sidecars(
        loaded_fleet, specs_list, deployment
    ):
        if changes.sidecar_image_changed:
            deployment.announce(
                "roll: keeping existing engine pods running during Narwhal release upgrade; "
                "rolling router pair and HAProxy"
            )
        else:
            deployment.announce("roll: advancing release metadata and rolling router pair")
        _adopt_release_into_run_record(runner, keyed)
        return

    attempt_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    roll_dir = directory / "roll" / f"attempt-{attempt_id}"
    roll_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_id = str(record["run_id"])
    state_roll_dir = f"{STATE}/deploy/{run_id}/roll/attempt-{attempt_id}"
    driver = _KubernetesRollDriver(
        deployment,
        record,
        attempt_id=attempt_id,
        roll_dir=roll_dir,
        state_roll_dir=state_roll_dir,
        loaded_fleet=loaded_fleet,
        specs_by_id=specs_by_id,
        stop=stop,
    )
    _check_colocated_peer_release(deployment, driver.backend_name)

    configured_payloads = [
        _spec_payload(specs_by_id[iid], specs_by_id[iid].role.value) for iid in configured_order
    ]
    marker = directory / "roll" / RELEASE_STATE_FILE
    in_progress: str | None = None
    in_progress_role: str | None = None
    has_saved_release_state = False
    if marker.is_file():
        with contextlib.suppress(OSError, ValueError):
            saved = placement.read_json(marker)
            if (
                isinstance(saved, Mapping)
                and saved.get("sidecar_image") == changes.new_sidecar_image
            ):
                has_saved_release_state = True
                if isinstance(saved.get("role_artifacts"), Mapping):
                    for saved_role, saved_meta in saved["role_artifacts"].items():
                        if isinstance(saved_meta, Mapping):
                            driver._role_artifacts[str(saved_role)] = dict(saved_meta)
                if isinstance(saved.get("in_progress"), str):
                    in_progress = saved["in_progress"]
                if isinstance(saved.get("target_role"), str):
                    in_progress_role = saved["target_role"]

    def _persist_release_state(
        active_iid: str | None = None, active_role: str | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "sidecar_image": changes.new_sidecar_image,
            "role_artifacts": driver._role_artifacts,
        }
        if active_iid is not None:
            payload["in_progress"] = active_iid
        if active_role is not None:
            payload["target_role"] = active_role
        replace_private(marker, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode())

    def _query_live_state() -> tuple[EngineContract, list[str], dict[str, str]]:
        status_doc, builds_doc = driver.router_status_and_builds(
            configured_payloads, timeout_s=DEFAULT_TIMEOUT_S
        )
        membership = status_doc.get("membership") or {}
        if (status_doc.get("wave") or {}).get("active") or (membership.get("wave") or {}).get(
            "active"
        ):
            raise shared_rollout.RollGateError("a whole-wave restart is active on the router")
        if builds_doc.get("next") is not None:
            raise shared_rollout.RollGateError(
                "the router has an active next engine build; finish or withdraw it before rolling "
                "the Narwhal release"
            )
        current_entry = builds_doc.get("current")
        if not isinstance(current_entry, dict) or not isinstance(
            current_entry.get("contract"), dict
        ):
            raise shared_rollout.RollGateError("the router has no complete current engine_contract")
        rows = membership.get("engines") or []
        non_active = [
            f"{row['engine']} ({row['state']})"
            for row in rows
            if row.get("state") != "active" or not row.get("accepts_new")
        ]
        if non_active:
            raise shared_rollout.RollGateError(
                "every member engine must be active in placement before rolling: "
                + ", ".join(non_active)
            )
        m_ids = [str(row["engine"]) for row in rows]
        l_roles = {str(row["engine"]): str(row["role"]) for row in rows}
        return EngineContract(**current_entry["contract"]), m_ids, l_roles

    current_contract, member_ids, live_roles = _query_live_state()
    extra_members = set(member_ids) - set(configured_order)
    missing_members = [iid for iid in configured_order if iid not in member_ids]
    resumable_missing = (
        len(missing_members) == 1
        and not extra_members
        and (in_progress == missing_members[0] or (has_saved_release_state and in_progress is None))
    )
    if extra_members or (missing_members and not resumable_missing):
        raise shared_rollout.RollGateError(
            f"router membership ({', '.join(member_ids)}) differs from the fleet file; "
            "run narwhal fleet reset first"
        )

    if (
        not missing_members
        and not driver._role_artifacts
        and _plan_sidecar_roll(configured_order, specs_by_id, live_roles) is None
    ):
        deployment.announce(
            "roll: keeping existing engine pods running because no single-engine order "
            "preserves a live prefill-decode pair; rolling router pair and HAProxy"
        )
        _adopt_release_into_run_record(runner, keyed)
        return

    candidate = driver.prepare_release_candidate()
    driver._apply_candidate_engine_objects(candidate)
    sts_ctx = driver._context("release-sts")
    sts_names = sorted(
        {deployment.engine_stages.statefulset_name(_role_of(iid)) for iid in configured_order}
    )
    revisions = {
        sts_name: str(
            (deployment.engine_stages._observed_engines(sts_ctx, sts_name).get("status") or {}).get(
                "updateRevision"
            )
            or ""
        )
        for sts_name in sts_names
    }
    cluster = deployment.cluster()

    def _pod_updated(iid: str) -> bool:
        role = _role_of(iid)
        if role not in driver._role_artifacts:
            return False
        pod_name = deployment.engine_stages.pod_name(role)
        sts_name = deployment.engine_stages.statefulset_name(role)
        pod = cluster.get(POD, pod_name)
        if pod is None:
            return False
        held_rev = (pod.get("metadata") or {}).get("labels", {}).get("controller-revision-hash")
        sidecar_ok = (rollout.container(pod, SIDECAR_CONTAINER) or {}).get("ready")
        engine_ok = (rollout.container(pod, ENGINE_CONTAINER) or {}).get("ready")
        return bool(held_rev == revisions[sts_name] and sidecar_ok and engine_ok)

    if missing_members:
        absent = missing_members[0]
        spec = specs_by_id[absent]
        remaining_after = [
            iid
            for iid in configured_order
            if iid != absent and not (iid in member_ids and _pod_updated(iid))
        ]
        prefills = sum(role == "prefill" for role in live_roles.values())
        decodes = sum(role == "decode" for role in live_roles.values())
        if spec.pin:
            join_role = spec.role.value
        elif prefills == 0 or (
            prefills == 1 and any(live_roles.get(other) == "prefill" for other in remaining_after)
        ):
            join_role = "prefill"
        elif decodes == 0 or (
            decodes == 1 and any(live_roles.get(other) == "decode" for other in remaining_after)
        ):
            join_role = "decode"
        else:
            join_role = in_progress_role or spec.role.value
        deployment.announce(f"roll: resuming {absent} replacement for Narwhal release upgrade")
        _persist_release_state(absent, join_role)
        if not _pod_updated(absent):
            driver.relaunch_pod(
                absent,
                candidate=candidate,
                current_contract=current_contract,
                expected_next=None,
                allow_same_contract=True,
            )
        join_doc = driver._builds_gate(
            {
                "verb": "join",
                "entry": _spec_payload(spec, join_role),
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            tag=f"join-{absent}",
        )
        if join_doc.get("outcome") != fleet_actions.OK:
            raise shared_rollout.RollGateError(f"{absent} join refused: {join_doc.get('error')}")
        _persist_release_state()
        current_contract, member_ids, live_roles = _query_live_state()

    first_pass = True
    while True:
        if not first_pass:
            current_contract, member_ids, live_roles = _query_live_state()
        first_pass = False
        if set(member_ids) != set(configured_order):
            raise shared_rollout.RollGateError(
                f"router membership ({', '.join(member_ids)}) differs from the fleet file; "
                "run narwhal fleet reset first"
            )
        remaining = [
            iid for iid in configured_order if not (iid in member_ids and _pod_updated(iid))
        ]
        if not remaining:
            break
        dynamic_plan = _plan_sidecar_roll(remaining, specs_by_id, live_roles)
        if dynamic_plan is None:
            raise shared_rollout.RollGateError(
                "current live roles leave no redundant engine to drain without losing a prefill "
                f"or decode role (remaining: {', '.join(remaining)})"
            )
        iid, target_role = dynamic_plan[0]
        deployment.announce(f"roll: draining and replacing {iid} for Narwhal release upgrade")
        _persist_release_state(iid, target_role)
        leave_doc = driver._builds_gate(
            {
                "verb": "leave",
                "engine": iid,
                "deadline_s": DEFAULT_DEADLINE_S,
                "wait": True,
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            tag=f"leave-{iid}",
        )
        if leave_doc.get("outcome") != fleet_actions.OK:
            raise shared_rollout.RollGateError(f"{iid}: {leave_doc.get('error')}")
        driver.relaunch_pod(
            iid,
            candidate=candidate,
            current_contract=current_contract,
            expected_next=None,
            allow_same_contract=True,
        )
        join_doc = driver._builds_gate(
            {
                "verb": "join",
                "entry": _spec_payload(specs_by_id[iid], target_role),
                "timeout_s": DEFAULT_TIMEOUT_S,
            },
            tag=f"join-{iid}",
        )
        if join_doc.get("outcome") != fleet_actions.OK:
            raise shared_rollout.RollGateError(f"{iid} join refused: {join_doc.get('error')}")
        _persist_release_state()

    driver.prune_engine_configmaps(candidate)
    _adopt_release_into_run_record(
        runner, keyed, candidate=candidate, role_artifacts=driver._role_artifacts
    )
    marker.unlink(missing_ok=True)


def maybe_roll_engines(
    runner: KeyedRunner,
    keyed: Mapping[str, Input],
    *,
    until: str | None = None,
    stop: Stop | None = None,
) -> str:
    """Roll fleet-wide `spec.engines.image` or Narwhal release changes and return status."""
    deployment = runner.deployment
    eligible = _eligible(deployment, keyed, until=until)
    if eligible is None:
        return "skipped"
    record, changes = eligible
    with run_record.locked(deployment.directory), stages.cancellation():
        try:
            if changes.engine_image_changed or _read_roll_state(deployment.directory) is not None:
                _execute_rollout(
                    runner,
                    record,
                    keyed,
                    orig_image=changes.orig_engine_image,
                    new_image=changes.new_engine_image,
                    stop=stop,
                )
            else:
                _execute_release_rollout(
                    runner,
                    record,
                    keyed,
                    changes=changes,
                    stop=stop,
                )
        except Cancelled:
            return "cancelled"
        except StageTimeout as exc:
            raise _failed_stage_error("discover", str(exc), timed_out=True) from exc
        except (
            shared_rollout.RollGateError,
            jobs.GateFailed,
            jobs.GateOutputError,
            ValueError,
        ) as exc:
            jobs.name_fields(exc)
            raise _failed_stage_error("discover", str(exc)) from exc
    return "completed"
