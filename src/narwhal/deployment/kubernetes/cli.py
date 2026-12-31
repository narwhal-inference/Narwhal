"""Workstation session for applying, following, querying, and exporting a Kubernetes fleet."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

import httpx

from narwhal.files import replace_private
from narwhal.runtime.kubernetes_api import (
    POD,
    Conflict,
    Kind,
    KubernetesError,
    LogTooLarge,
    Unavailable,
)

from ...fleet.routers import NoController
from ..launch_engine.evidence import write_json
from ..launch_engine.kubernetes import MODEL_VOLUME_SOURCES, SIDECAR_IMAGE_ENV
from ..pipeline import run_record
from ..pipeline.runner.contract import Decision, check_directory, stage_result
from ..spec import fleet_env as spec_fleet_env
from ..spec import release_manifest
from ..spec.fleet_env import VolumePolicy
from ..spec.fleet_resource import identity as fleet_resource
from ..spec.fleet_resource.identity import (
    API_VERSION,
    CLI_MANAGER,
    FABRIC_IMAGE_ENV,
    HAPROXY_IMAGE_ENV,
    KIND,
    NAME,
    READY,
    REQUESTED_AT,
    STAGES,
    STALLED,
    STOPPED,
    stage_condition,
)
from ..spec.inputs import InputError
from . import cluster, jobs, placement, rollout
from . import export as kubernetes_export
from . import fleet as kubernetes_fleet
from . import inputs as k8s_inputs
from .cluster import Cluster, KubectlCluster
from .graph import KUBERNETES_GRAPH
from .target import credentials, gate_runs
from .target import deployment as target
from .target.deployment import FLEET, KubernetesDeployment

FLEET_FILE = "kubernetes-fleet.json"
KUBECTL_LOGS = "kubectl"
LIVE_LOGS = "live"
LOCAL_ONLY = (FLEET_FILE, "kubernetes-export.json", run_record.LOCK, KUBECTL_LOGS, LIVE_LOGS)
NEVER_EXPORTED = (
    run_record.LOCK,
    run_record.SALT,
    credentials.CREDENTIAL_FILE,
    "controller-key-check.json",
)
RUNS = "runs"
DEFAULT_STATE_CLAIM = "narwhal-state"
# Placeholder controller values let the workstation validate a fleet locally.
_ENGINE_ACCOUNT = "narwhal-engine"
_NARWHAL_IMAGE = "narwhal@sha256:" + "0" * 64
_HOST_IMAGE = "narwhal-host@sha256:" + "0" * 64
_ENGINE_IMAGE = "engine@sha256:" + "0" * 64
_PLACEHOLDER_UID = "00000000-0000-4000-8000-000000000000"

EXPORT_LOG_BYTES = kubernetes_export.EXPORT_LOG_BYTES
EXPORT_RESERVE = kubernetes_export.EXPORT_RESERVE
EXPORT_SECONDS = kubernetes_export.EXPORT_SECONDS
EXPORT_WAIT_SECONDS = EXPORT_SECONDS + 2 * gate_runs.GRACE_SECONDS
REPLACED_SECONDS = 30.0
REPLACED = "another request replaced this one before the controller took it"
EXPORT_ROUNDS = 32
SUMMARY = kubernetes_export.SUMMARY
TEMPORARY = kubernetes_export.TEMPORARY
EXPORT_FILE = "kubernetes-export.json"

_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic
POLL_SECONDS = 5.0
UNREACHABLE_SECONDS = 300.0
JOB_POLL_SECONDS = 1.0
FOLLOW_SECONDS = 24 * 3600
STOP_SECONDS = 900

FLEET_RULES: tuple[dict[str, Any], ...] = (
    {
        "apiGroups": [fleet_resource.GROUP],
        "resources": [fleet_resource.PLURAL],
        "verbs": ["get", "create", "patch", "delete"],
    },
)
WORKSTATION_RULES: tuple[dict[str, Any], ...] = (
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
)

_INPUT_STALLS = ("InputRefused", "NameRefused", "RouterStorageImmutable")
STAGE_FAILED = "StageFailed"

_CONFLICT = re.compile(
    r'conflict with "([^"]+)"(?: with subresource "[^"]+")?(?: using [^:\s]+)?: (\.?[^\s;]+)'
)
_CONFLICTS = re.compile(
    r'conflicts with "([^"]+)"(?: with subresource "[^"]+")?(?: using [^:\s]+)?:((?:\s+- \S+)+)'
)


class ExportError(ValueError):
    """Exception raised when cluster evidence export fails."""

    pass


class ExportBusy(ExportError):
    """Exception raised when another fleet export Job preempts this request."""

    pass


class FleetRequestError(RuntimeError):
    """Exception raised when a fleet request fails or times out."""

    def __init__(self, message: str, *, timeout: bool = False) -> None:
        super().__init__(message)
        self.timeout = timeout


class FleetConflict(RuntimeError):
    """Exception raised when other field managers own fields in a server-side apply."""

    def __init__(self, message: str, fields: Sequence[tuple[str, str]]) -> None:
        super().__init__(message)
        self.fields = list(fields)


class Workstation(Cluster, Protocol):
    """Workstation cluster client protocol with server-side apply and object annotation."""

    def apply_fleet(self, fleet: Mapping[str, Any], *, dry_run: bool) -> dict[str, Any]:
        """Apply the fleet with server-side apply as the CLI field manager."""
        ...

    def annotate(self, kind: Kind, name: str, annotations: Mapping[str, str]) -> dict[str, Any]:
        """Set metadata annotations on a Kubernetes object."""
        ...


class KubectlWorkstation(KubectlCluster):
    """Workstation cluster client backed by `kubectl`."""

    def _run(self, argv: list[str], data: str | None, timeout: float, *, write: bool) -> str:
        """Run `kubectl` and map apply or validation failures to typed errors."""
        result, log = self._call(
            argv, None if data is None else data.encode(), timeout, write=write
        )
        stdout = result.stdout.decode(errors="replace")
        if not result.returncode:
            return stdout
        cause = result.stderr.decode(errors="replace") or stdout
        if "Apply failed with" in cause:
            raise Conflict(409, "Conflict", " ".join(cause.split("Please review")[0].split()))
        if " is invalid" in cause:
            raise KubernetesError(422, "Invalid", cause.strip().removeprefix("Error from server"))
        raise cluster.kubectl_error(argv, result.returncode, cause, log, write=write)

    def log(self, pod: str, container: str) -> bytes:
        """Read container log bytes from a pod."""
        context = ["--context", self.context] if self.context else []
        argv = [self.kubectl_path, "logs", *context, "--namespace", self.namespace]
        argv += [f"pod/{pod}", "--container", container, f"--limit-bytes={cluster.LOG_BYTES + 1}"]
        result, log = self._call(argv, None, 120, write=False)
        if result.returncode:
            cause = result.stderr.decode(errors="replace")
            raise cluster.kubectl_error(argv, result.returncode, cause, log, write=False)
        if len(result.stdout) > cluster.LOG_BYTES:
            raise LogTooLarge(
                0, "LogTooLarge", f"pod {pod} logged more than {cluster.LOG_BYTES} bytes"
            )
        return result.stdout

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        """Fetch a named object, including managed fields for a fleet, or return None."""
        if kind != FLEET:
            return super().get(kind, name)
        output = self.kubectl(
            "get",
            self._resource(kind),
            name,
            "--ignore-not-found",
            "--show-managed-fields",
            "--output",
            "json",
        )
        return json.loads(output) if output.strip() else None

    def apply_fleet(self, fleet: Mapping[str, Any], *, dry_run: bool) -> dict[str, Any]:
        """Apply the fleet with server-side apply as the CLI field manager."""
        args = ["apply", "--server-side", f"--field-manager={CLI_MANAGER}"]
        if dry_run:
            args.append("--dry-run=server")
        output = self.kubectl(
            *args,
            "--filename",
            "-",
            "--show-managed-fields",
            "--output",
            "json",
            data=json.dumps(fleet),
            write=True,
        )
        return dict(json.loads(output))

    def annotate(self, kind: Kind, name: str, annotations: Mapping[str, str]) -> dict[str, Any]:
        """Set metadata annotations on a Kubernetes object."""
        output = self.kubectl(
            "patch",
            self._resource(kind),
            name,
            "--type",
            "merge",
            f"--field-manager={CLI_MANAGER}",
            "--patch",
            json.dumps({"metadata": {"annotations": dict(annotations)}}),
            "--output",
            "json",
            write=True,
        )
        return dict(json.loads(output))


Connect = Callable[[Mapping[str, str], Path], Workstation]
connect: Connect = KubectlWorkstation


@dataclass(frozen=True)
class Built:
    """Validated fleet manifest ready to apply and any ignored spec fields."""

    fleet: dict[str, Any]
    dropped: tuple[str, ...] = ()


_FLEET_UID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _reuse_from(spec: dict[str, Any], uid: str) -> list[str]:
    """Set `spec.reuseFrom` from `--reuse-from` and return any validation errors."""
    if not re.fullmatch(_FLEET_UID, uid):
        return [
            f"--reuse-from {uid}: with --target kubernetes, name an earlier fleet's UID from "
            "status.previousRuns"
        ]
    if spec.get("reuseFrom") not in (None, uid):
        return [f"--reuse-from {uid} differs from the fleet file's spec.reuseFrom"]
    spec["reuseFrom"] = uid
    return []


def prepare(
    document: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    until: str | None = None,
    reuse_from: str | None = None,
) -> Built:
    """Build and validate a fleet manifest from the fleet document and CLI options."""
    problems: list[str] = []
    if until is not None and until not in STAGES:
        problems.append(f"--until {until}: the Kubernetes stage graph has no stage {until}")
    fleet = json.loads(json.dumps(document))
    spec = fleet.setdefault("spec", {})
    if until is not None:
        spec["until"] = until
    if reuse_from is not None:
        problems.extend(_reuse_from(spec, reuse_from))
    spec["stopped"] = False
    if not problems:
        problems.extend(_derived_problems(fleet, env))
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    return Built(fleet, ("spec.ssh",) if "ssh" in spec else ())


def permissive(fleets: Sequence[Mapping[str, Any]]) -> VolumePolicy:
    """Build a volume policy that permits every model volume in `fleets`."""
    prefixes, servers, drivers, exports = [], [], [], []
    for fleet in fleets:
        engines = (fleet.get("spec") or {}).get("engines") or {}
        if isinstance(engines, Mapping):
            ws = engines.get("warmStandby")
            if isinstance(ws, Mapping) and ws.get("tmpfsPath"):
                ws_path = str(ws["tmpfsPath"])
                if spec_fleet_env.normalized(ws_path):
                    prefixes.append(ws_path)
        source = engines.get("modelVolume") or {} if isinstance(engines, Mapping) else {}
        if not isinstance(source, Mapping):
            continue
        for kind, settings in source.items():
            settings = settings if isinstance(settings, Mapping) else {}
            if kind == "hostPath" and spec_fleet_env.normalized(str(settings.get("path", ""))):
                prefixes.append(str(settings["path"]))
            elif kind == "nfs":
                servers.append(str(settings.get("server", "")))
                if spec_fleet_env.normalized(str(settings.get("path", ""))):
                    exports.append(str(settings["path"]))
            elif kind == "csi":
                drivers.append(str(settings.get("driver", "")))
    return VolumePolicy(
        MODEL_VOLUME_SOURCES, tuple(prefixes), tuple(servers), tuple(drivers), tuple(exports)
    )


def fleet_env(
    fleet: Mapping[str, Any], env: Mapping[str, str], policy: VolumePolicy
) -> dict[str, str]:
    """Derive the fleet environment with placeholder controller settings."""
    stored = {
        **dict(fleet),
        "metadata": {
            **dict(fleet.get("metadata") or {}),
            "uid": (fleet.get("metadata") or {}).get("uid") or _PLACEHOLDER_UID,
        },
    }
    claim = env.get(target.STATE_CLAIM) or DEFAULT_STATE_CLAIM
    found = spec_fleet_env.spec_env(stored, state_claim=claim, policy=policy)
    found[target.ENGINE_ACCOUNT] = _ENGINE_ACCOUNT
    found[SIDECAR_IMAGE_ENV] = _NARWHAL_IMAGE
    found.setdefault(HAPROXY_IMAGE_ENV, release_manifest.HAPROXY_IMAGE)
    found.setdefault(FABRIC_IMAGE_ENV, _HOST_IMAGE)
    rollout.controller_defaults(found, {k8s_inputs.engine_backend_name(found): _ENGINE_IMAGE})
    return found


def _derived_problems(fleet: Mapping[str, Any], env: Mapping[str, str]) -> list[str]:
    """Validate inputs derived from the fleet manifest and return any errors."""
    problems: list[str] = []
    try:
        derived = fleet_env(fleet, env, permissive([fleet]))
    except ValueError as error:
        return [str(error)]
    for name, value in env.items():
        address = re.fullmatch(r"NARWHAL_NODE_[1-9][0-9]*_(ATTESTATION_)?URL", name)
        if address and derived.get(name, value) != value:
            problems.append(
                f"{name}: the fleet serves this engine at {derived[name]}; unset it or set "
                "it to that"
            )
    try:
        k8s_inputs.inputs(derived, policy=permissive([fleet]))
    except InputError as error:
        problems.extend(error.problems)
    return problems


def spec_managers(fleet: Mapping[str, Any] | None) -> list[str]:
    """List non-CLI field managers that own fields under `spec` on the fleet."""
    found = []
    for entry in ((fleet or {}).get("metadata") or {}).get("managedFields") or []:
        if entry.get("subresource"):
            continue
        if "f:spec" not in (entry.get("fieldsV1") or {}):
            continue
        if entry.get("manager") == CLI_MANAGER and entry.get("operation") == "Apply":
            continue
        name = str(entry.get("manager") or "an unnamed manager")
        if entry.get("operation") != "Apply":
            name += f" ({entry.get('operation')})"
        found.append(name)
    return sorted(set(found))


def conflicts(error: KubernetesError) -> list[tuple[str, str]]:
    """Parse `(manager, field_path)` pairs from a server-side apply conflict error."""
    found = [(manager, path) for manager, path in _CONFLICT.findall(error.message)]
    for manager, paths in _CONFLICTS.findall(error.message):
        found += [(manager, path) for path in re.findall(r"- (\S+)", paths)]
    return found


def conditions(fleet: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index fleet status conditions by condition type."""
    status = (fleet or {}).get("status") or {}
    return {str(item.get("type")): dict(item) for item in status.get("conditions") or []}


def summary(fleet: Mapping[str, Any]) -> dict[str, Any]:
    """Build a status summary of fleet identity, stage, engines, and conditions."""
    metadata = fleet.get("metadata") or {}
    status = fleet.get("status") or {}
    found = conditions(fleet)
    return {
        "namespace": metadata.get("namespace"),
        "name": metadata.get("name"),
        "uid": metadata.get("uid"),
        "generation": metadata.get("generation"),
        "observed_generation": status.get("observedGeneration"),
        "stage": status.get("stage"),
        "engines": status.get("engines"),
        "serving": bool(status.get("serving")),
        "conditions": [
            {key: found[kind].get(key) for key in ("type", "status", "reason", "message")}
            for kind in fleet_resource.CONDITIONS
            if kind in found
        ],
    }


def _true(found: Mapping[str, Mapping[str, Any]], kind: str) -> bool:
    """Return True when condition `kind` has status `"True"`."""
    return (found.get(kind) or {}).get("status") == "True"


def _current(fleet: Mapping[str, Any]) -> bool:
    """Return True when the controller has observed the current fleet generation."""
    generation = int((fleet.get("metadata") or {}).get("generation") or 0)
    observed = int(((fleet.get("status") or {}).get("observedGeneration")) or 0)
    return observed >= generation


@dataclass(frozen=True)
class Followed:
    """Follow outcome with terminal state, latest fleet snapshot, and any stall condition."""

    outcome: str
    fleet: dict[str, Any] | None
    stall: dict[str, Any] | None = None


@dataclass
class Exported:
    """File and Job counters from a cluster evidence export."""

    files: int = 0
    rounds: int = 0
    large: list[str] = field(default_factory=list)
    unnamed: int = 0
    more: bool = False

    def data(self) -> dict[str, Any]:
        """Format export counters for CLI result output."""
        return {
            "files": self.files,
            "jobs": self.rounds,
            "too_large": list(self.large),
            "unnamed": self.unnamed,
            "complete": not self.more,
        }


def _now() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Session:
    """Workstation session bound to a local run directory and one cluster fleet."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        announce: Callable[[str], None] | None = None,
        logs: Path | None = None,
    ) -> None:
        self.directory = directory
        self.env = dict(env)
        if logs is None:
            started = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            logs = directory / KUBECTL_LOGS / f"{started}-{os.getpid()}"
        self.ws: Workstation = connect(self.env, logs)
        self.announce = announce or (lambda line: print(line, flush=True))
        self.sleep: Callable[[float], None] = _sleep
        self.clock: Callable[[], float] = _clock

    def binding(self) -> dict[str, Any] | None:
        """Read the bound fleet metadata from the run directory, or return None."""
        path = self.directory / FLEET_FILE
        if not path.is_file():
            return None
        found = json.loads(path.read_text())
        if not isinstance(found, dict) or not k8s_inputs.UID.fullmatch(str(found.get("uid", ""))):
            raise ValueError(f"{path} names no fleet; start a new run directory")
        return found

    def check_target(self) -> None:
        """Reject a run directory created for a non-Kubernetes target."""
        if (self.directory / run_record.RECORD).is_file() and self.binding() is None:
            record = run_record.read(self.directory)
            raise ValueError(
                f"{self.directory} holds a {record['target']} run that follows no "
                f"{KIND}; start a new run directory"
            )

    def check_bound(self, live: Mapping[str, Any] | None) -> None:
        """Reject a live fleet whose namespace or UID mismatches the bound run directory."""
        bound = self.binding()
        if bound is None:
            return
        namespace = self.env.get(target.NAMESPACE)
        if bound.get("namespace") != namespace:
            raise ValueError(
                f"{self.directory} follows the {KIND} in {bound.get('namespace')}, not in "
                f"{namespace}; load the environment the run used"
            )
        uid = ((live or {}).get("metadata") or {}).get("uid")
        if uid != bound["uid"]:
            found = f"holds the fleet {uid}" if live is not None else "holds no fleet"
            raise ValueError(
                f"{self.directory} follows the fleet {bound['uid']}, and {namespace} now "
                f"{found}; start a new run directory"
            )

    def bind(self, live: Mapping[str, Any]) -> None:
        """Bind the run directory to the live fleet identity."""
        if self.binding() is not None:
            return
        metadata = live["metadata"]
        document = {
            "namespace": metadata["namespace"],
            "name": metadata["name"],
            "uid": metadata["uid"],
            "context": self.env.get(k8s_inputs.CONTEXT, ""),
        }
        write_json(self.directory / FLEET_FILE, document)

    def live(self) -> dict[str, Any] | None:
        """Fetch the live NarwhalFleet in the configured namespace, or return None."""
        return self.ws.get(FLEET, NAME)

    def apply(self, fleet: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        """Apply the fleet and raise `FleetConflict` when other managers own target fields."""
        try:
            return self.ws.apply_fleet(fleet, dry_run=dry_run)
        except Conflict as error:
            found = conflicts(error)
            if not found:
                raise
            fields = ", ".join(f"{path} ({manager})" for manager, path in found)
            raise FleetConflict(
                f"other field managers own fields this apply sets: {fields}; change them "
                "through those managers, or remove their fields from the fleet",
                found,
            ) from None

    def retry(self, live: Mapping[str, Any]) -> str | None:
        """Annotate a stage-stalled fleet for retry and return its stall timestamp."""
        stall = conditions(live).get(STALLED) or {}
        if stall.get("status") != "True" or stall.get("reason") != STAGE_FAILED:
            return None
        self.ws.annotate(FLEET, NAME, {REQUESTED_AT: _now()})
        self.announce(f"The fleet was stalled: {stall.get('message')}; it runs again.")
        return str(stall.get("lastTransitionTime") or "")

    def stop(self, live: Mapping[str, Any]) -> dict[str, Any]:
        """Set `spec.stopped` to `True` on the live fleet through server-side apply."""
        spec = dict(live.get("spec") or {})
        spec["stopped"] = True
        fleet = {
            "apiVersion": API_VERSION,
            "kind": KIND,
            "metadata": {"name": NAME, "namespace": live["metadata"]["namespace"]},
            "spec": spec,
        }
        return self.apply(fleet)

    def delete(self, uid: str) -> bool:
        """Delete the fleet matching `uid` and return True when it existed."""
        return self.ws.delete(FLEET, NAME, uid=uid)

    def follow(
        self,
        *,
        uid: str,
        stopped: bool,
        timeout_s: float,
        stale_stall: str | None = None,
        on_update: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> Followed:
        """Poll the fleet until it reaches ready, stopped, stalled, gone, or timeout."""
        deadline = self.clock() + timeout_s
        shown: dict[str, tuple[Any, ...]] = {}
        exported: tuple[Any, ...] | None = None
        unreachable: float | None = None
        while True:
            try:
                live = self.live()
            except Unavailable as error:
                now = self.clock()
                if unreachable is None:
                    unreachable = now
                    self.announce(f"The cluster did not answer: {error}; still following.")
                if now - unreachable >= UNREACHABLE_SECONDS or now >= deadline:
                    raise
                self.sleep(POLL_SECONDS)
                continue
            unreachable = None
            if live is None or (live.get("metadata") or {}).get("uid") != uid:
                return Followed("gone", live)
            if on_update is not None:
                on_update(live)
            status = live.get("status") or {}
            found = conditions(live)
            self._progress(status, found, shown)
            passed = tuple(
                sorted(
                    (stage, count.get("lastPassedTime"), count.get("passed"))
                    for stage, count in (status.get("stages") or {}).items()
                )
            )
            if passed and passed != exported:
                exported = passed
                self._export_quietly()
            if _current(live):
                if stopped and _true(found, STOPPED):
                    return Followed("stopped", live)
                if not stopped and _true(found, READY):
                    return Followed("ready", live)
                stall = found.get(STALLED) or {}
                if (
                    not stopped
                    and stall.get("status") == "True"
                    and (
                        stale_stall is None
                        or stall.get("lastTransitionTime") != stale_stall
                        or stall.get("reason") != STAGE_FAILED
                    )
                ):
                    return Followed("stalled", live, stall)
            if self.clock() >= deadline:
                return Followed("timeout", live)
            self.sleep(POLL_SECONDS)

    def _progress(
        self,
        status: Mapping[str, Any],
        found: Mapping[str, Mapping[str, Any]],
        shown: dict[str, tuple[Any, ...]],
    ) -> None:
        """Announce each deployment stage whose status condition or pass count changed."""
        counts = status.get("stages") or {}
        for stage in STAGES:
            condition = found.get(stage_condition(stage))
            if condition is None:
                continue
            count = counts.get(stage) or {}
            state = (condition.get("reason"), count.get("passed", 0), count.get("total", 0))
            if shown.get(stage) == state:
                continue
            shown[stage] = state
            reason, passed, total = state
            self.announce(f"{stage}: {str(reason).lower()} ({passed}/{total} passed)")

    def _export_quietly(self) -> None:
        """Export evidence into the run directory and announce recoverable errors."""
        try:
            self.export()
        except (ExportError, KubernetesError, OSError) as error:
            self.announce(f"Evidence not copied yet: {error}")

    def fleet_request(
        self,
        verb: str,
        engines: Sequence[str],
        deadline_s: float | None,
        timeout_s: float,
        entry: Mapping[str, Any] | None = None,
        wave: bool = False,
        role: str | None = None,
        allow_outage: bool = False,
        wait: bool = False,
        node: str | None = None,
        group: str | None = None,
        all_engines: bool = False,
    ) -> tuple[kubernetes_fleet.Request, dict[str, Any]]:
        """Send a fleet request to the controller and return the request and result."""
        deadline = self.clock() + (timeout_s + 30.0 if wait else timeout_s)
        while True:
            request = kubernetes_fleet.Request(
                uuid.uuid4().hex,
                verb,
                tuple(engines),
                deadline_s,
                entry,
                wave=wave,
                role=role,
                allow_outage=allow_outage,
                wait=wait,
                timeout_s=timeout_s if wait else None,
                node=node,
                group=group,
                all_engines=all_engines,
            )
            self.ws.annotate(FLEET, NAME, {kubernetes_fleet.FLEET_REQUEST: request.value()})
            answer = self._fleet_answer(request.nonce, deadline)
            if answer.get("error") not in (kubernetes_fleet.RUNNING, REPLACED):
                break
            if self.clock() >= deadline:
                raise FleetRequestError(
                    f"another fleet request ran for longer than {timeout_s:g} s; try again later",
                    timeout=True,
                )
            self.sleep(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        if answer.get("error"):
            error = str(answer["error"])
            if kubernetes_fleet.stale_controller_error(
                verb, error, wave=wave, role=role, wait=wait
            ):
                label = (
                    "drain --wave --wait"
                    if verb == "drain" and wave and wait
                    else "drain --wave"
                    if verb == "drain" and wave
                    else f"{verb} --wait"
                    if wait
                    else "restart --role"
                    if verb == "restart" and role is not None
                    else verb
                )
                release = kubernetes_fleet.required_controller_release(
                    verb, wave=wave, role=role, wait=wait
                )
                raise FleetRequestError(
                    f"the fleet controller does not support {label} ({error}); upgrade the "
                    f"narwhal chart and its CRD to release {release} "
                    "or newer"
                )
            if error.startswith("the fleet file has no engine "):
                raise ValueError(error)
            raise FleetRequestError(f"the controller ran no request: {error}")
        try:
            document = json.loads(answer["result"])
        except (KeyError, TypeError, ValueError):
            raise FleetRequestError("the controller's answer holds no result document") from None
        if not isinstance(document, dict):
            raise FleetRequestError("the controller's answer holds no result document")
        return request, document

    def _fleet_answer(self, nonce: str, deadline: float) -> dict[str, Any]:
        """Wait for and return the completed status entry for fleet request `nonce`."""
        replaced = None
        while True:
            live = self.live()
            if live is None:
                raise FleetRequestError(f"the {KIND} is gone")
            entries = (live.get("status") or {}).get("fleetRequests") or []
            for entry in entries:
                if entry.get("nonce") == nonce and not kubernetes_fleet.in_flight(entry):
                    return dict(entry)
            replaced = self._replaced(
                live, kubernetes_fleet.FLEET_REQUEST, nonce, entries, replaced
            )
            if replaced is not None and self.clock() - replaced >= REPLACED_SECONDS:
                return {"nonce": nonce, "error": REPLACED}
            if self.clock() >= deadline:
                raise FleetRequestError(
                    "the controller did not answer the request in time; it may still run it, "
                    "and narwhal fleet status reports the fleet",
                    timeout=True,
                )
            self.sleep(JOB_POLL_SECONDS)

    def held(self, uid: str) -> dict[str, list[int]]:
        """Read exported attempt numbers in the run directory grouped by stage."""
        path = self.directory / EXPORT_FILE
        if not path.is_file():
            return {}
        found = json.loads(path.read_text())
        held = found.get("held") if isinstance(found, dict) and found.get("uid") == uid else None
        if not isinstance(held, dict):
            return {}
        return {str(name): [int(n) for n in numbers] for name, numbers in held.items()}

    def _save_held(self, uid: str, held: Mapping[str, list[int]]) -> None:
        """Record exported attempt numbers in the run directory."""
        path = self.directory / EXPORT_FILE
        if path.is_symlink():
            raise ExportError(f"{path} is not a regular file of the run")
        replace_private(
            path, json.dumps({"uid": uid, "held": {k: sorted(v) for k, v in held.items()}})
        )

    def export(self) -> Exported:
        """Export the cluster run record and finished stage attempts to the run directory."""
        check_directory(self.directory)
        live = self.live()
        if live is None:
            raise ExportError(f"{self.env.get(target.NAMESPACE)} holds no {KIND}")
        self.check_bound(live)
        if not (live.get("status") or {}).get("stages"):
            return Exported()
        uid = live["metadata"]["uid"]
        held = self.held(uid)
        after = ""
        done = Exported()
        while done.rounds < EXPORT_ROUNDS:
            request = kubernetes_export.Request(uuid.uuid4().hex, held, after)
            files, report = self._export_round(request)
            done.rounds += 1
            self._write(files)
            done.files += len(files)
            done.large = sorted({*done.large, *report["large"]})
            done.unnamed = int(report["unnamed"])
            done.more = bool(report["more"])
            for attempt in report["complete"]:
                parent, _, number = attempt.rpartition("/attempt-")
                held.setdefault(parent, [])
                if int(number) not in held[parent]:
                    held[parent].append(int(number))
            after = str(report["last"]) if report["deferred"] else ""
            self._save_held(uid, held)
            if not done.more:
                break
        if done.files:
            try:
                run_record.read(self.directory)
            except ValueError as error:
                raise ExportError(f"the mirrored run record is not valid: {error}") from None
        return done

    def _export_round(
        self, request: kubernetes_export.Request
    ) -> tuple[dict[str, bytes], dict[str, Any]]:
        """Run one export Job and return its exported files and summary report."""
        deadline = self.clock() + EXPORT_WAIT_SECONDS
        while True:
            try:
                value = request.value()
            except ValueError as error:
                raise ExportError(str(error)) from None
            self.ws.annotate(FLEET, NAME, {kubernetes_export.EXPORT_REQUEST: value})
            try:
                answer = self._answer(request.nonce)
                break
            except ExportBusy:
                if self.clock() >= deadline:
                    raise ExportError(
                        f"another export Job of the {KIND} ran for longer than "
                        f"{EXPORT_WAIT_SECONDS} s; try again later"
                    ) from None
            self.sleep(kubernetes_export.EXPORT_INTERVAL_SECONDS)
            request = dataclasses.replace(request, nonce=uuid.uuid4().hex)
        name = str(answer["job"])
        log = self._job_log(answer)
        output = log.decode(errors="replace")
        try:
            files = jobs.gate_files(output)
        except ValueError as error:
            raise ExportError(f"export Job {name}: {error}") from None
        reports = [line for line in output.splitlines() if line.startswith(SUMMARY)]
        try:
            report = json.loads(reports[-1][len(SUMMARY) :])
            report = {
                "more": bool(report["more"]),
                "large": [str(item) for item in report["large"]],
                "unnamed": int(report["unnamed"]),
                "deferred": bool(report["deferred"]),
                "complete": [str(item) for item in report["complete"]],
                "last": str(report["last"]),
            }
        except (IndexError, ValueError, KeyError, TypeError):
            raise ExportError(f"export Job {name} reported no summary") from None
        for attempt in report["complete"]:
            parent, _, number = attempt.rpartition("/attempt-")
            if not kubernetes_export.INSTANCE_DIRECTORY.fullmatch(parent) or not number.isdigit():
                raise ExportError(f"export Job {name} reported {attempt!r} as an attempt")
        if report["last"] and not kubernetes_export.safe_path(report["last"]):
            raise ExportError(f"export Job {name} reported {report['last']!r} as a file")
        for path in files:
            if not exportable(path):
                raise ExportError(f"export Job {name} returned {path}, which no export writes")
        return files, report

    def _answer(self, nonce: str) -> dict[str, Any]:
        """Wait for and return the completed status entry for export request `nonce`."""
        deadline = self.clock() + EXPORT_WAIT_SECONDS
        replaced = None
        while True:
            live = self.live()
            if live is None:
                raise ExportError(f"the {KIND} is gone")
            entries = (live.get("status") or {}).get("exports") or []
            for entry in entries:
                if entry.get("nonce") != nonce:
                    continue
                if entry.get("error") == kubernetes_export.RUNNING:
                    raise ExportBusy(entry["error"])
                if entry.get("error"):
                    raise ExportError(f"the controller exported nothing: {entry['error']}")
                if all(entry.get(key) for key in ("job", "uid", "pod", "sha256")):
                    return dict(entry)
            replaced = self._replaced(
                live, kubernetes_export.EXPORT_REQUEST, nonce, entries, replaced
            )
            if replaced is not None and self.clock() - replaced >= REPLACED_SECONDS:
                raise ExportBusy(REPLACED)
            if self.clock() >= deadline:
                raise ExportError(
                    f"the controller finished no export in {EXPORT_WAIT_SECONDS} s; see its log"
                )
            self.sleep(JOB_POLL_SECONDS)

    def _replaced(
        self,
        live: Mapping[str, Any],
        annotation: str,
        nonce: str,
        entries: Sequence[Mapping[str, Any]],
        since: float | None,
    ) -> float | None:
        """Return the monotonic timestamp when `nonce` vanished from the fleet, or None."""
        value = ((live.get("metadata") or {}).get("annotations") or {}).get(annotation)
        try:
            held = json.loads(value).get("nonce") if isinstance(value, str) else None
        except (ValueError, AttributeError):
            held = None
        if held == nonce or any(entry.get("nonce") == nonce for entry in entries):
            return None
        return self.clock() if since is None else since

    def _job_log(self, answer: Mapping[str, Any]) -> bytes:
        """Read export Job log bytes and check their size and SHA-256 digest."""
        name, pod_name = str(answer["job"]), str(answer["pod"])
        pod = self.ws.get(POD, pod_name) or {}
        metadata = pod.get("metadata") or {}
        if (
            not any(
                reference.get("kind") == "Job"
                and reference.get("uid") == answer["uid"]
                and reference.get("controller") is True
                for reference in metadata.get("ownerReferences") or []
            )
            or (metadata.get("labels") or {}).get(gate_runs.JOB_NAME_LABEL) != name
        ):
            raise ExportError(f"pod {pod_name} is not the pod of export Job {name}")
        log = self.ws.log(pod_name, kubernetes_export.EXPORT)
        if len(log) > EXPORT_LOG_BYTES:
            raise ExportError(f"export Job {name} logged more than {EXPORT_LOG_BYTES} bytes")
        if len(log) != answer.get("size") or hashlib.sha256(log).hexdigest() != answer["sha256"]:
            raise ExportError(
                f"pod {pod_name}'s log differs from the one the controller read; nothing of "
                "it is imported"
            )
        return log

    def _write(self, files: Mapping[str, bytes]) -> None:
        """Write exported files into the run directory without replacing existing evidence."""
        check_directory(self.directory)
        for name in files:
            if not exportable(name):
                raise ExportError(f"{name} is no file an export writes")
        for name in sorted(files, key=lambda item: (item == run_record.RECORD, item)):
            parts = name.split("/")
            here = self.directory
            for part in parts[:-1]:
                here = here / part
                if here.is_symlink() or (here.exists() and not here.is_dir()):
                    raise ExportError(f"{here} is not a directory of the run")
                here.mkdir(mode=0o700, exist_ok=True)
            path = here / parts[-1]
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ExportError(f"{path} is not a regular file of the run")
            if path.exists() and name != run_record.RECORD:
                if path.read_bytes() == files[name]:
                    continue
                raise ExportError(f"{path} holds other evidence; an export never replaces it")
            replace_private(path, files[name])

    def deployment(self, fleet: Mapping[str, Any]) -> KubernetesDeployment:
        """Build a read-only `KubernetesDeployment` bound to this session."""
        env = fleet_env(fleet, self.env, permissive([fleet]))
        for name in (k8s_inputs.CONTEXT, k8s_inputs.KUBECTL):
            if self.env.get(name):
                env[name] = self.env[name]
        deployment = KubernetesDeployment(
            self.directory,
            env,
            dry=True,
            cluster=lambda _env, _logs: self.ws,
        )
        deployment.announce = self.announce
        return deployment

    def plan(
        self, fleet: Mapping[str, Any], live: Mapping[str, Any] | None, *, until: str
    ) -> tuple[list[Decision], list[str]]:
        """Compute stage execution decisions through `until` and planning notes."""
        order = STAGES[: STAGES.index(until) + 1]
        record = None
        if (self.directory / run_record.RECORD).is_file():
            record = run_record.read(self.directory)
        notes: list[str] = []
        reruns: dict[str, list[str]] = {}
        policy = permissive([fleet, live] if live is not None else [fleet])
        planned = fleet_env(_stored(fleet, live), self.env, policy)
        if live is None:
            changed = ["the namespace holds no fleet yet"]
        else:
            try:
                before = k8s_inputs.inputs(fleet_env(live, self.env, policy), policy=policy)
            except (InputError, ValueError):
                before = {}
            after = k8s_inputs.inputs(planned, policy=policy)
            changed = []
            for name, value in after.items():
                if name in before and before[name].digest == value.digest:
                    continue
                for rerun in KUBERNETES_GRAPH.reruns(name):
                    reruns.setdefault(rerun.stage, []).append(f"{name} changed")
            release = ((fleet.get("spec") or {}).get("release") or {}).get("version")
            if record and release and record.get("narwhal_version") != release:
                for rerun in KUBERNETES_GRAPH.reruns("revision"):
                    reruns.setdefault(rerun.stage, []).append("release changed")
            if not _current(live):
                notes.append(
                    "the controller has not started a pass for the fleet's latest edit; the "
                    "plan compares with the run record of its last pass"
                )
        entries = list((record or {}).get("stages", {}).values()) if live is not None else []
        entries = [entry for entry in entries if not run_record.departed(entry)]
        decisions = []
        recorded = {entry["stage"] for entry in entries}
        for position, stage in enumerate(order):
            found = [entry for entry in entries if entry["stage"] == stage]
            capability = KUBERNETES_GRAPH.stages[stage].capability
            if not found and capability and not target.capable(planned, capability):
                continue
            if not found and recorded & set(STAGES[position + 1 :]):
                continue
            keys = [run_record.key(stage, entry["instance"]) for entry in found] or [stage]
            for index, name in enumerate(keys):
                reasons = list(changed or reruns.get(stage, []))
                if not found:
                    reasons = reasons or ["it has not run"]
                elif found[index]["status"] != run_record.PASSED:
                    reasons.append(f"its last attempt is {found[index]['status']}")
                decisions.append(Decision(name, bool(reasons), tuple(reasons)))
        engines = ((fleet.get("spec") or {}).get("engines") or {}).get("nodes") or []
        placed = {f"engine-{n}": str(entry.get("node", "")) for n, entry in enumerate(engines, 1)}
        if not placed:
            placed = placement.recorded_engine_nodes(self.directory)
        if note := placement.node_loss_note(placed):
            notes.append(note)
        if source := (fleet.get("spec") or {}).get("reuseFrom"):
            notes.append(
                f"the controller compares profile and calibrate with the run directory of fleet "
                f"{source} and copies their evidence while every input they depend on matches; "
                "the cluster keeps the salt their digests are keyed under, so only that pass "
                "decides it"
            )
        if record is not None:
            notes.append(
                f"the plan reads the run record mirrored in {self.directory}, which narwhal "
                "deploy status copies again; a stage that reruns can change what it produces "
                "and rerun the stages after it, and the controller checks the live pods and "
                "routes on each pass"
            )
        return decisions, notes


def _stored(fleet: Mapping[str, Any], live: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of `fleet` with metadata from `live` when present."""
    if live is None:
        return dict(fleet)
    return {**dict(fleet), "metadata": dict(live.get("metadata") or {})}


def failure_of(directory: Path) -> tuple[str, dict[str, Any]] | None:
    """Return the first failed or timed-out stage name and record entry, or None."""
    if not (directory / run_record.RECORD).is_file():
        return None
    record = run_record.read(directory)
    for name, entry in record["stages"].items():
        if entry["status"] in (run_record.FAILED, run_record.TIMEOUT) and entry["failure"]:
            return name, entry
    return None


def exportable(name: str) -> bool:
    """Return True when an export can write `name` into the run directory."""
    if not kubernetes_export.safe_path(name):
        return False
    parts = name.split("/")
    reserved = {item.lower() for item in (*LOCAL_ONLY, *NEVER_EXPORTED)}
    if parts[0].lower() in reserved:
        return False
    if any(re.fullmatch(TEMPORARY, part) for part in parts):
        return False
    return name == run_record.RECORD or (
        len(parts) > 3 and parts[0] == "stages" and any(p.startswith("attempt-") for p in parts)
    )


def input_stall(stall: Mapping[str, Any]) -> bool:
    """Return True when `stall` reports that the controller refused fleet inputs."""
    return str(stall.get("reason") or "") in _INPUT_STALLS


def stall_result(stall: Mapping[str, Any], failed: Any) -> tuple[str, str, int]:
    """Return the CLI status, error code, and exit code for a stalled fleet."""
    reason = str(stall.get("reason") or "")
    if input_stall(stall):
        return "invalid_input", "invalid_input", 2
    if reason == STAGE_FAILED and failed is not None:
        _, entry = failed
        return stage_result(entry)
    return "error", "operation_failed", 4


@contextlib.contextmanager
def locked(directory: Path) -> Iterator[None]:
    """Acquire and hold the exclusive lock on the run directory."""
    with run_record.locked(directory):
        yield


WATCH_POLL_SECONDS = 0.5


class KubernetesWatchReader:
    """Stream reader for controller-published watch samples in `narwhal fleet watch`."""

    def __init__(
        self,
        session: Session,
        *,
        interval_s: float = 1.0,
        once: bool = False,
        timeout_s: float = 600.0,
        ttl_s: float | None = None,
    ) -> None:
        self.session = session
        self.interval_s = interval_s
        self.once = once
        self.timeout_s = timeout_s
        default_ttl = min(
            kubernetes_fleet.WATCH_MAX_TTL_SECONDS,
            max(kubernetes_fleet.WATCH_TTL_SECONDS, interval_s * 4 + 15.0),
        )
        self.ttl_s = default_ttl if ttl_s is None else ttl_s
        self.samples: int | None = 2 if once else None
        self._renew_after_s = max(0.5, self.ttl_s * 0.5)
        self._url = ""
        self._nonces: list[str] = []
        self._last_renewed = 0.0
        self._last_job = ""
        self._last_seq = 0
        self._sample_at: float | None = None
        self._buffer: deque[dict[str, Any]] = deque()
        self._ever_answered = False
        self._closed = False

    @property
    def url(self) -> str:
        """Base URL of the most recent responding router."""
        return self._url

    @property
    def sample_at(self) -> float | None:
        """Router scrape timestamp of the most recent popped sample."""
        return self._sample_at

    def sample_clock(self) -> float:
        """Return the latest sample timestamp, or fall back to the session clock."""
        return self._sample_at if self._sample_at is not None else self.session.clock()

    def _send_request(self, *, stop: bool = False) -> str:
        """Write or expire a watch lease request annotation and return its nonce."""
        nonce = uuid.uuid4().hex
        request = kubernetes_fleet.WatchRequest(
            nonce,
            interval_s=self.interval_s,
            ttl_s=0.0 if stop else self.ttl_s,
            samples=None if stop else self.samples,
        )
        self.session.ws.annotate(FLEET, NAME, {kubernetes_fleet.WATCH_REQUEST: request.value()})
        if not stop:
            self._nonces = [*self._nonces[-3:], nonce]
            self._last_renewed = self.session.clock()
        return nonce

    def close(self) -> None:
        """Expire the active watch request annotation on the fleet."""
        if self._closed:
            return
        self._closed = True
        if self._nonces:
            with contextlib.suppress(KubernetesError, OSError, FleetRequestError):
                self._send_request(stop=True)

    def __enter__(self) -> KubernetesWatchReader:
        if self.session.live() is None:
            raise FleetRequestError(f"the {KIND} is gone")
        self._send_request()
        try:
            self._fill_buffer(deadline=self.session.clock() + self.timeout_s)
            first = self._buffer[0]
            if first.get("router"):
                self._url = str(first["router"])
            if first.get("error"):
                self._buffer.popleft()
                err = str(first["error"])
                if "no router controls the fleet" in err:
                    raise NoController(err)
                raise httpx.HTTPError(err)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def fetch(self, url: str) -> tuple[dict[str, Any], str]:
        """Return the next router state snapshot and Prometheus metrics payload."""
        _ = url
        if not self.once and self.session.clock() - self._last_renewed >= self._renew_after_s:
            self._send_request()
        if not self._buffer:
            self._fill_buffer(deadline=self.session.clock() + self.timeout_s)
        sample = self._buffer.popleft()
        raw_at = sample.get("at")
        if (
            not isinstance(raw_at, bool)
            and isinstance(raw_at, int | float)
            and math.isfinite(raw_at)
        ):
            self._sample_at = float(raw_at)
        if sample.get("router"):
            self._url = str(sample["router"])
        if sample.get("error"):
            err = str(sample["error"])
            if "no router controls the fleet" in err:
                raise NoController(err)
            raise httpx.HTTPError(err)
        state = sample.get("state")
        metrics = sample.get("metrics")
        if not isinstance(state, dict) or not isinstance(metrics, str):
            raise ValueError("the controller watch sample is missing router state or metrics")
        return state, metrics

    def _fill_buffer(self, *, deadline: float) -> None:
        """Poll `status.watch` until at least one unseen watch sample arrives."""
        poll_s = min(WATCH_POLL_SECONDS, max(0.05, self.interval_s * 0.5))
        while not self._buffer:
            if not self.once and self.session.clock() - self._last_renewed >= self._renew_after_s:
                self._send_request()
            live = self.session.live()
            if live is None:
                raise FleetRequestError(f"the {KIND} is gone")
            entries = (live.get("status") or {}).get("watch") or []
            matching = [entry for entry in entries if entry.get("nonce") in self._nonces]
            if matching:
                self._ever_answered = True
                latest = matching[-1]
                if latest.get("error"):
                    error = str(latest["error"])
                    if "no router controls the fleet" in error:
                        raise NoController(error)
                    raise FleetRequestError(f"the controller ran no watch: {error}")
                if "result" in latest:
                    job_name = str(latest.get("job") or "")
                    if job_name and job_name != self._last_job:
                        self._last_job = job_name
                        self._last_seq = 0
                    try:
                        parsed = json.loads(latest["result"])
                    except (TypeError, ValueError):
                        raise FleetRequestError(
                            "the controller watch response is missing a sample list"
                        ) from None
                    if not isinstance(parsed, list):
                        raise FleetRequestError(
                            "the controller watch response is missing a sample list"
                        )
                    for item in parsed:
                        if not isinstance(item, dict):
                            continue
                        seq = item.get("seq")
                        if (
                            not isinstance(seq, bool)
                            and isinstance(seq, int)
                            and seq > self._last_seq
                        ):
                            self._last_seq = seq
                            self._buffer.append(item)
                    if self._buffer:
                        return
            if self.session.clock() >= deadline:
                if not self._ever_answered:
                    raise FleetRequestError(
                        "the fleet controller did not respond to "
                        f"{kubernetes_fleet.WATCH_REQUEST}; upgrade the narwhal chart and its CRD "
                        f"to release {kubernetes_fleet.WATCH_RELEASE} or newer",
                        timeout=True,
                    )
                raise FleetRequestError(
                    "the controller published no new watch sample in time",
                    timeout=True,
                )
            self.session.sleep(poll_s)
