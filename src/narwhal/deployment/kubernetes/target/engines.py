"""Kubernetes deployment stages for engine preparation, installation, startup, and checks."""

from __future__ import annotations

import functools
import json
import shlex
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    POD,
    SERVICE,
    STATEFUL_SET,
    OutcomeUnknown,
)

from ...attestation_contract.pod_engine import CONTAINERS
from ...launch_engine import engine_set
from ...launch_engine.backend import (
    launcher,
)
from ...launch_engine.evidence import write_json
from ...launch_engine.kubernetes import (
    CHECKED_ANNOTATION,
    POD_RECORDS,
)
from ...launch_engine.pod import CHECKPOINT_RECORD
from ...pipeline import run_record
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...spec import warm_standby
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.inputs import node_number
from ...spec.role_env import (
    HELPER_DIRECTORY,
    helpers,
    read_environment,
)
from ...spec.topology import GONE
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import Cluster
from ..inputs import (
    GPU_RESOURCE,
    MODEL_VOLUME,
    POD_INPUTS,
)
from . import contexts
from . import deployment as kubernetes_target

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


ENGINE_CONTAINER = "engine"


SIDECAR_CONTAINER = "attestation"


PLACEMENT_GATE = fleet_resource.PLACEMENT_GATE


ATTESTATION_PORT = fleet_resource.ATTESTATION_PORT


START_SECONDS = 1800


PUBLISH_SECONDS = 900


IMAGE_FAILURES = ("ErrImagePull", "ImagePullBackOff")


_FETCH = "python -m narwhal.deployment.attestation_contract.cli fetch"


POD_COPY = "/tmp/narwhal-pod"


class Engines:
    """Stage handlers that prepare, install, start, and check engine pods and sidecars."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def cordoned_roles(self) -> set[str]:
        """Return engine role names currently marked cordoned in `CordonStore`."""
        from ....fleet.warm_standby import CordonStore

        try:
            loaded = CordonStore(self.deployment.directory).load()
        except (OSError, ValueError):
            return set()
        roles: set[str] = set()
        for iid, entry in loaded.items():
            if entry.role:
                roles.add(entry.role)
            elif iid.startswith("n") and iid[1:].isdigit():
                roles.add(f"engine-{int(iid[1:])}")
        return roles

    def job_env(
        self,
        role_env: Mapping[str, str],
        *,
        credential: bool,
        extra: Mapping[str, str] | None = None,
    ) -> bytes:
        """Encode shell environment `export` lines for an engine Job without raw API keys."""
        fleet = placement.read_json(self.deployment.package() / "fleet.json")
        key = fleet.get("engine", {}).get("engine_api_key_env")
        values = {**role_env, **(extra or {})}
        lines = [
            f"export {name}={shlex.quote(value)}\n"
            for name, value in sorted(values.items())
            if name not in (key, "NARWHAL_ENGINE_API_KEY")
        ]
        if credential and key:
            lines.append(f'export NARWHAL_ENGINE_API_KEY="${{{key}:?the Job has no {key}}}"\n')
        return "".join(lines).encode()

    def engine_prepare(self, context: StageContext) -> Outcome:
        """Generate `launch.json` and Kubernetes manifests for one engine on its target node."""
        role = context.instance
        package = self.deployment.package()
        host = self.deployment.node(role)
        role_env = read_environment(package / host / f".env.{role}")
        pod_inputs = {
            name: self.deployment.env[name] for name in POD_INPUTS if self.deployment.env.get(name)
        }
        pod_inputs[GPU_RESOURCE] = self.deployment.nodes.gpu_resource()
        files = {
            ".env": self.job_env(role_env, credential=False, extra=pod_inputs),
            f"config/engine-launch.{role}.json": (
                package / host / f"engine-launch.{role}.json"
            ).read_bytes(),
        }
        engine = launcher(
            json.loads(files[f"config/engine-launch.{role}.json"]).get("runtime", {}).get("backend")
        )
        for helper in helpers(engine):
            files[f"{HELPER_DIRECTORY}/{helper.name}"] = (package / host / helper.name).read_bytes()
        script = (
            "cd /tmp/narwhal-in\nset -a\n. ./.env\nset +a\n"
            "narwhal-engine prepare --backend kubernetes --out /tmp/narwhal-launch\n"
        )
        self.deployment.gates.narwhal_gate(
            context,
            "prepare",
            script,
            {"launch/": "/tmp/narwhal-launch"},
            files,
            node=host,
            model_volume=json.loads(self.deployment.env[MODEL_VOLUME]),
        )
        launch = context.directory / "launch"
        return Outcome(
            {
                "launch": {
                    "plan_sha256": file_digest(launch / "launch.json"),
                    "manifests_sha256": file_digest(launch / "kubernetes.json"),
                }
            }
        )

    def pod_name(self, role: str) -> str:
        """Resolve the Kubernetes pod name for engine `role`."""
        url = self.deployment.attestation_url(role)
        host = urlsplit(url).hostname or ""
        first = host.split(".", 1)[0]
        if first.startswith(f"{engine_set.STATEFULSET}-") and first.endswith(
            f"-{node_number(role)}"
        ):
            return first
        return role

    def statefulset_name(self, role: str) -> str:
        """Resolve the owning Kubernetes StatefulSet name for engine `role`."""
        return engine_set.statefulset_name_for_pod(self.pod_name(role))

    def engine_objects(self) -> list[dict[str, Any]]:
        """Build engine ConfigMap, Service, and StatefulSet manifests from prepared launches."""
        values = engine_set.engine_sets(list(self.deployment.launches().values()))
        roles = [f"engine-{n}" for n in range(1, int(values["count"]) + 1)]
        return kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )

    def install(self, context: StageContext) -> None:
        """Apply desired engine manifests and prune obsolete engine resources from the cluster."""
        cluster = self.deployment.cluster(context)
        desired = self.engine_objects()
        cordoned = self.cordoned_roles()
        if cordoned:
            sts_roles: dict[str, set[str]] = {}
            for role in self.deployment.engines():
                sts_roles.setdefault(self.statefulset_name(role), set()).add(role)
            for document in desired:
                if document.get("kind") == "StatefulSet":
                    name = str((document.get("metadata") or {}).get("name") or "")
                    members = sts_roles.get(name, set())
                    if members and members.issubset(cordoned):
                        document["spec"]["replicas"] = 0
        write_json(context.directory / "objects.json", kubernetes_target.redacted(desired))
        for document in desired:
            self.deployment.apply(cluster, document)
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        live = [
            item
            for kind in (STATEFUL_SET, SERVICE, CONFIG_MAP)
            for item in cluster.list(kind, component)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.deployment.owner(), desired, live, pods):
            self.deployment.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)
        set_names = [d["metadata"]["name"] for d in desired if d["kind"] == "StatefulSet"]
        if len(set_names) == 1:
            statefulset = cluster.get(STATEFUL_SET, set_names[0]) or {}
            write_json(context.directory / "statefulset.json", statefulset.get("status", {}))
        else:
            statuses = {
                name: (cluster.get(STATEFUL_SET, name) or {}).get("status", {})
                for name in sorted(set_names)
            }
            write_json(context.directory / "statefulset.json", statuses)

    def engine_start(self, context: StageContext) -> Outcome:
        """Pin the engine pod to its node, wait for readiness, and return its identity."""
        role = context.instance
        previous = context.previous
        recorded = (previous or {}).get("products", {}).get("engine_identity") if previous else None
        if role in self.cordoned_roles() and isinstance(recorded, Mapping):
            self.deployment.announce(f"engine-start[{role}]: skipping cordoned engine")
            return Outcome({"engine_identity": dict(recorded)})
        pod_name = self.pod_name(role)
        sts_name = self.statefulset_name(role)
        cluster = self.deployment.cluster(context)
        launch = context.product("launch", role)
        pod = cluster.get(POD, pod_name)
        statefulset = self._observed_engines(context, sts_name)
        revision = statefulset.get("status", {}).get("updateRevision", "")
        if pod is not None:
            current = pod.get("metadata", {}).get("labels", {}).get("controller-revision-hash")
            same = (
                recorded is not None
                and recorded.get("pod_uid") == pod["metadata"].get("uid")
                and recorded.get("plan_sha256") == launch["plan_sha256"]
            )
            node = pod.get("spec", {}).get("nodeName")
            placed = node in (None, "", self.deployment.node(role))
            if not placed or (not same and current != revision):
                why = f"on node {node}" if not placed else f"of revision {current}"
                self.deployment.announce(f"engine-start[{role}]: replacing pod {pod_name} {why}")
                old = pod["metadata"].get("uid")
                self.deployment.remove(cluster, POD, pod_name)
                pod = self._wait_pod(context, pod_name, lambda p: p["metadata"].get("uid") != old)
        self._pin(cluster, self._wait_pod(context, pod_name, lambda p: True), role, pod_name)
        identity = None
        seconds = self.deployment.limited(START_SECONDS)
        deadline = self.deployment.clock() + seconds
        while identity is None:
            pod = cluster.get(POD, pod_name)
            if pod is not None:
                running = rollout.container_identity(pod, ENGINE_CONTAINER)
                status = rollout.container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    identity = running
                    break
                waiting = status.get("state", {}).get("waiting") or {}
                if why := self.deployment.node_lost(cluster, self.deployment.node(role)):
                    raise placement.NodeLost(
                        f"{role} cannot start: node {self.deployment.node(role)} {why}; "
                        + (
                            self.deployment.nodes.node_gone(self.deployment.node(role))
                            if why == GONE
                            else "the controller tries again once the node is Ready"
                        )
                    )
                if ended := jobs.disrupted(pod):
                    self.deployment.announce(
                        f"engine-start[{role}]: {ended}; pinning its replacement"
                    )
                    self.deployment.remove(cluster, POD, pod_name)
                    pod = self._wait_pod(
                        context, pod_name, functools.partial(jobs.other_pod, pod["metadata"]["uid"])
                    )
                    self._pin(cluster, pod, role, pod_name)
                    continue
                cause = jobs.never_runs(pod, scheduled=True) or jobs.refused_check(pod)
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise jobs.GateFailed(
                        self.deployment.node(role),
                        f"{role} start",
                        4,
                        cause,
                        context.directory / "logs",
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    self.deployment.node(role),
                    f"{role} start",
                    124,
                    f"the engine container did not become ready within {seconds:g}s",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        if pod is None:
            raise jobs.GateFailed(
                self.deployment.node(role),
                f"{role} start",
                4,
                f"pod {pod_name} disappeared before identity capture",
                context.directory / "logs",
            )
        node = pod.get("spec", {}).get("nodeName", "")
        write_json(
            context.directory / "pod.json",
            {"metadata": pod["metadata"], "status": pod.get("status", {})},
        )
        if node != self.deployment.node(role):
            raise jobs.GateFailed(
                node or "cluster",
                f"{role} placement",
                1,
                f"the scheduler placed {role} on {node}, and discovery inspected "
                f"{self.deployment.node(role)}; free {self.deployment.node(role)} for it or set "
                f"spec.engines.nodes[{node_number(role) - 1}].node to {node} and discover again",
                context.directory / "pod.json",
            )
        value = {
            "pod": pod_name,
            "pod_uid": pod["metadata"]["uid"],
            "node": node,
            "plan_sha256": launch["plan_sha256"],
            **identity,
        }
        return Outcome({"engine_identity": value}, ({"name": role, "host": node, **value},))

    def _pin(
        self, cluster: Cluster, pod: Mapping[str, Any], role: str, pod_name: str | None = None
    ) -> None:
        """Pin an engine pod to its discovered node and remove its scheduling gate."""
        target = pod_name or role
        for attempt in range(kubernetes_target.WRITE_TRIES):
            try:
                self._pin_once(cluster, pod, role, target)
                return
            except OutcomeUnknown:
                if attempt + 1 == kubernetes_target.WRITE_TRIES:
                    raise
                pod = cluster.get(POD, target) or {}
                if pod.get("metadata", {}).get("uid") is None:
                    raise

    def _pin_once(
        self, cluster: Cluster, pod: Mapping[str, Any], role: str, pod_name: str | None = None
    ) -> None:
        """Patch node affinity and attestation port onto `pod` and clear its scheduling gate."""
        target = pod_name or role
        spec = pod.get("spec", {})
        gates = [gate.get("name") for gate in spec.get("schedulingGates", []) or []]
        if PLACEMENT_GATE not in gates:
            return
        node = self.deployment.node(role)
        term = {"matchFields": [{"key": "metadata.name", "operator": "In", "values": [node]}]}
        affinity = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}
        present = (spec.get("affinity") or {}).get("nodeAffinity")
        uid = pod["metadata"]["uid"]
        same = {"op": "test", "path": "/metadata/uid", "value": uid}
        if present is None:
            value = {**(spec.get("affinity") or {}), "nodeAffinity": affinity}
            operation = "replace" if "affinity" in spec else "add"
            cluster.patch(
                POD, target, [same, {"op": operation, "path": "/spec/affinity", "value": value}]
            )
        elif present != affinity:
            raise ValueError(
                f"pod {target} has node affinity for another node than {node}; delete the pod so "
                "the StatefulSet makes a new one"
            )
        index = gates.index(PLACEMENT_GATE)
        path = f"/spec/schedulingGates/{index}"
        port = urlsplit(self.deployment.attestation_url(role)).port
        if port is None:
            raise ValueError(f"discover derived no attestation URL for {role}")
        annotations = pod["metadata"].get("annotations")
        annotate: dict[str, Any] = {
            "op": "add",
            "path": "/metadata/annotations/" + placement.pointer(ATTESTATION_PORT),
            "value": str(port),
        }
        if annotations is None:
            annotate = {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {ATTESTATION_PORT: str(port)},
            }
        cluster.patch(
            POD,
            target,
            [
                same,
                {"op": "test", "path": f"{path}/name", "value": PLACEMENT_GATE},
                annotate,
                {"op": "remove", "path": path},
            ],
        )
        self.deployment.announce(f"engine-start[{role}]: pinned pod {target} to node {node}")

    def _observed_engines(self, context: StageContext, name: str = engine_set.STATEFULSET) -> dict:
        """Wait until engine StatefulSet `name` observes its latest generation."""
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + START_SECONDS
        while why := rollout.observed(statefulset := cluster.get(STATEFUL_SET, name)):
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    f"StatefulSet {name}",
                    124,
                    why,
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        if statefulset is None:
            raise jobs.GateFailed(
                "cluster",
                f"StatefulSet {name}",
                4,
                f"StatefulSet {name} disappeared before observation",
                context.directory / "logs",
            )
        return statefulset

    def _wait_pod(
        self, context: StageContext, name: str, condition: Callable[[dict], bool]
    ) -> dict:
        """Poll until pod `name` exists and satisfies `condition`."""
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + START_SECONDS
        while True:
            pod = cluster.get(POD, name)
            if pod is not None and condition(pod):
                return pod
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster", f"pod {name}", 124, "no new pod started", context.directory / "logs"
                )
            self.deployment.pause(jobs.POLL_SECONDS)

    def _launch_files(self, role: str) -> dict[str, bytes]:
        """Read all files from the prepared `launch` directory for `role`."""
        launch = self.deployment.recorded("engine-prepare", role) / "launch"
        return {
            path.relative_to(launch).as_posix(): path.read_bytes()
            for path in sorted(launch.rglob("*"))
            if path.is_file()
        }

    def engine_check(self, context: StageContext) -> None:
        """Verify pod startup records from the sidecar and annotate the checked pod."""
        role = context.instance
        identity = context.product("engine_identity", role)
        uid = identity["pod_uid"]
        work = "/tmp/narwhal-check"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {START_SECONDS}\n"
            f"cp -R /tmp/narwhal-in {work}\n"
            f"narwhal-engine check --run {work} --pod-evidence {POD_COPY}\n"
        )
        result = self.deployment.gates.narwhal_gate(
            context,
            "engine-check",
            script,
            {"checked.json": f"{work}/checked.json", f"{POD_RECORDS}/": f"{work}/{POD_RECORDS}"},
            self._launch_files(role),
        )
        text = (context.directory / "checked.json").read_text()
        checked = jobs.gate_json(result, text, "checked.json", identity["node"])
        if not isinstance(checked, dict) or checked.get("pod_uid") != uid:
            raise jobs.GateFailed(
                identity["node"],
                f"{role} check",
                1,
                f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, not "
                f"to pod {uid} that engine-start started; start the engine again",
                result.log,
            )
        self._give_check(
            self.deployment.cluster(context), role, uid, text, identity.get("pod") or role
        )

    def _give_check(
        self, cluster: Cluster, role: str, uid: str, text: str, pod_name: str | None = None
    ) -> None:
        """Patch the check-result annotation onto the target engine pod."""
        target = pod_name or role
        pointer = "/metadata/annotations/" + placement.pointer(CHECKED_ANNOTATION)
        for attempt in range(kubernetes_target.WRITE_TRIES):
            pod = cluster.get(POD, target) or {}
            metadata = pod.get("metadata") or {}
            if metadata.get("uid") != uid:
                raise jobs.GateFailed(
                    "cluster",
                    f"{role} check",
                    4,
                    f"pod {target} is no longer the checked pod {uid}",
                    Path(),
                )
            annotations = metadata.get("annotations")
            if (annotations or {}).get(CHECKED_ANNOTATION) == text:
                return
            same = {"op": "test", "path": "/metadata/uid", "value": uid}
            operation: dict[str, Any] = {"op": "add", "path": pointer, "value": text}
            if annotations is None:
                operation = {
                    "op": "add",
                    "path": "/metadata/annotations",
                    "value": {CHECKED_ANNOTATION: text},
                }
            try:
                cluster.patch(POD, target, [same, operation])
                return
            except OutcomeUnknown:
                if attempt + 1 == kubernetes_target.WRITE_TRIES:
                    raise

    def published(self, context: StageContext, role: str, into: str) -> None:
        """Fetch published container attestation records into the stage directory."""
        identity = context.product("engine_identity", role)
        container = shlex.quote(identity["container_id"])
        launch = self.deployment.recorded("engine-prepare", role) / "launch" / "launch.json"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            f"python -c {shlex.quote(placement.PUBLISHED)} {POD_COPY}/{CONTAINERS}/{container} "
            "/tmp/narwhal-published\n"
        )
        self.deployment.gates.narwhal_gate(
            context,
            "pod-evidence",
            script,
            {f"{into}/": "/tmp/narwhal-published"},
            {"launch.json": launch.read_bytes()},
        )

    def engine_running(self, instance: str, recorded: Any) -> Any:
        """Return `recorded` while the same pod runs or the engine is intentionally cordoned."""
        if instance in self.cordoned_roles():
            return recorded
        pod = self.deployment.cluster().get(POD, recorded["pod"])
        if (
            pod is None
            or pod["metadata"].get("uid") != recorded["pod_uid"]
            or pod["metadata"].get("deletionTimestamp")
        ):
            return None
        identity = rollout.container_identity(pod, ENGINE_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded

    def sidecar_start(self, context: StageContext) -> Outcome:
        """Wait for the attestation sidecar container to become ready and return its identity."""
        role = context.instance
        engine = context.product("engine_identity", role)
        pod_name = str(engine.get("pod") or self.pod_name(role))
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + self.deployment.limited(START_SECONDS)
        while True:
            pod = cluster.get(POD, pod_name) or {}
            if pod.get("metadata", {}).get("uid") != engine["pod_uid"]:
                raise jobs.GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    4,
                    f"pod {pod_name} is no longer the checked pod",
                    context.directory / "logs",
                )
            identity = rollout.container_identity(pod, SIDECAR_CONTAINER)
            if identity is not None and (rollout.container(pod, SIDECAR_CONTAINER) or {}).get(
                "ready"
            ):
                break
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    124,
                    "the attestation sidecar did not become ready",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        value = {
            "pod": pod_name,
            "pod_uid": engine["pod_uid"],
            "node": engine["node"],
            **identity,
        }
        return Outcome(
            {"sidecar_identity": value},
            ({"name": f"{role}-sidecar", "host": engine["node"], **value},),
        )

    def sidecar_verify(self, context: StageContext) -> None:
        """Verify sidecar attestation records in a gate Job under the engine ServiceAccount."""
        role = context.instance
        identity = context.product("engine_identity", role)
        files = {f"launch/{name}": data for name, data in self._launch_files(role).items()}
        files["launch/checked.json"] = (
            self.deployment.recorded("engine-check", role) / "checked.json"
        ).read_bytes()
        container = shlex.quote(identity["container_id"])
        script = (
            "mkdir -p /tmp/narwhal-checks /tmp/narwhal-verify\n"
            f"{_FETCH} --run /tmp/narwhal-in/launch --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            "out=$(python -m narwhal.deployment.attestation_contract.cli verify "
            f"--run /tmp/narwhal-in/launch --pod-evidence {POD_COPY} --into /tmp/narwhal-checks)\n"
            "printf '%s\\n' \"$out\" >&2\n"
            'cp -R "${out##*captures in }"/. /tmp/narwhal-verify/\n'
        )
        self.deployment.gates.narwhal_gate(
            context,
            "sidecar-verify",
            script,
            {"verify/": "/tmp/narwhal-verify"},
            files,
            service_account=True,
        )

    def sidecar_running(self, instance: str, recorded: Any) -> Any:
        """Return `recorded` while the same sidecar runs or the engine is intentionally cordoned."""
        if instance in self.cordoned_roles():
            return recorded
        pod = self.deployment.cluster().get(POD, recorded["pod"])
        if (
            pod is None
            or pod["metadata"].get("uid") != recorded["pod_uid"]
            or pod["metadata"].get("deletionTimestamp")
        ):
            return None
        identity = rollout.container_identity(pod, SIDECAR_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded

    def restore_pod(
        self,
        role: str,
        *,
        expected_tree: str = "",
        nonce: str = "",
    ) -> dict[str, Any]:
        """Start, live-verify checkpoint digest, annotate, and record one cordoned engine pod."""
        pod_name = self.pod_name(role)
        sts_name = self.statefulset_name(role)
        cluster = self.deployment.cluster()
        sts = cluster.get(STATEFUL_SET, sts_name)
        if (
            sts is not None
            and self.deployment.controls(cluster, sts)
            and int((sts.get("spec") or {}).get("replicas") or 0) == 0
        ):
            desired_replicas = max(
                1,
                sum(
                    1
                    for item in self.deployment.engines()
                    if self.statefulset_name(item) == sts_name
                ),
            )
            cluster.patch(
                STATEFUL_SET,
                sts_name,
                [{"op": "replace", "path": "/spec/replicas", "value": desired_replicas}],
            )
        restore_ctx = contexts.FleetContext(
            self.deployment.directory,
            stage="restore",
            instance=f"{role}-{nonce}" if nonce else role,
        )
        restore_ctx.directory = self.deployment.directory / "restore" / role
        restore_ctx.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        context = cast(StageContext, restore_ctx)

        pod: dict[str, Any] | None = self._wait_pod(context, pod_name, lambda _p: True)
        assert pod is not None
        self._pin(cluster, pod, role, pod_name)
        identity: dict[str, Any] | None = None
        seconds = self.deployment.limited(START_SECONDS)
        deadline = self.deployment.clock() + seconds
        while identity is None:
            pod = cluster.get(POD, pod_name)
            if pod is not None:
                running = rollout.container_identity(pod, ENGINE_CONTAINER)
                status = rollout.container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    identity = running
                    break
                waiting = status.get("state", {}).get("waiting") or {}
                if why := self.deployment.node_lost(cluster, self.deployment.node(role)):
                    raise placement.NodeLost(
                        f"{role} cannot restore: node {self.deployment.node(role)} {why}"
                    )
                if ended := jobs.disrupted(pod):
                    self.deployment.announce(f"restore[{role}]: {ended}; pinning its replacement")
                    self.deployment.remove(cluster, POD, pod_name)
                    pod = self._wait_pod(
                        context, pod_name, functools.partial(jobs.other_pod, pod["metadata"]["uid"])
                    )
                    self._pin(cluster, pod, role, pod_name)
                    continue
                cause = jobs.never_runs(pod, scheduled=True) or jobs.refused_check(pod)
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise jobs.GateFailed(
                        self.deployment.node(role),
                        f"{role} restore",
                        4,
                        cause,
                        context.directory / "logs",
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    self.deployment.node(role),
                    f"{role} restore",
                    124,
                    f"the engine container did not become ready within {seconds:g}s",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        if pod is None:
            raise jobs.GateFailed(
                self.deployment.node(role),
                f"{role} restore",
                4,
                f"pod {pod_name} disappeared before identity capture",
                context.directory / "logs",
            )
        node = str(pod.get("spec", {}).get("nodeName") or "")
        if node != self.deployment.node(role):
            raise jobs.GateFailed(
                node or "cluster",
                f"{role} restore placement",
                1,
                f"the scheduler placed {role} on {node}, expected {self.deployment.node(role)}",
                context.directory / "logs",
            )
        uid = str(pod["metadata"]["uid"])
        work = "/tmp/narwhal-check"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {START_SECONDS}\n"
            f"cp -R /tmp/narwhal-in {work}\n"
            f"narwhal-engine check --run {work} --pod-evidence {POD_COPY}\n"
        )
        self.deployment.gates.begin(context)
        try:
            result = self.deployment.gates.narwhal_gate(
                context,
                "engine-check",
                script,
                {
                    "checked.json": f"{work}/checked.json",
                    CHECKPOINT_RECORD: f"{POD_COPY}/{CHECKPOINT_RECORD}",
                    f"{POD_RECORDS}/": f"{work}/{POD_RECORDS}",
                },
                self._launch_files(role),
            )
        finally:
            self.deployment.gates.clean_up(context)
        checked_text = (context.directory / "checked.json").read_text(encoding="utf-8")
        checked = jobs.gate_json(result, checked_text, "checked.json", node)
        if not isinstance(checked, dict) or checked.get("pod_uid") != uid:
            raise jobs.GateFailed(
                node,
                f"{role} restore check",
                1,
                f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, not "
                f"to pod {uid}",
                result.log,
            )
        live_checkpoint = jobs.gate_json(
            result,
            (context.directory / CHECKPOINT_RECORD).read_text(encoding="utf-8"),
            CHECKPOINT_RECORD,
            node,
        )
        live_tree = str(live_checkpoint.get("model_tree_sha256") or "")
        if expected_tree and live_tree != expected_tree:
            raise ValueError(
                f"live pod checkpoint digest {live_tree or 'missing'} differs from pinned "
                f"model_tree_sha256 {expected_tree}"
            )
        ws = warm_standby.from_env(self.deployment.env)
        live_ws = live_checkpoint.get("warm_standby")
        if ws is not None:
            ws_tree = (
                str(live_ws.get("model_tree_sha256") or "") if isinstance(live_ws, Mapping) else ""
            )
            if not ws_tree or (expected_tree and ws_tree != expected_tree):
                raise ValueError(
                    f"live pod warm-standby cache digest {ws_tree or 'missing'} differs from "
                    f"pinned model_tree_sha256 {expected_tree}"
                )
        self._give_check(cluster, role, uid, checked_text, pod_name)

        sidecar_deadline = self.deployment.clock() + self.deployment.limited(START_SECONDS)
        sidecar_identity: dict[str, Any] | None = None
        while sidecar_identity is None:
            live_pod = cluster.get(POD, pod_name) or {}
            if live_pod.get("metadata", {}).get("uid") != uid:
                raise jobs.GateFailed(
                    node,
                    f"{role} restore sidecar",
                    4,
                    f"pod {pod_name} is no longer the checked pod",
                    context.directory / "logs",
                )
            found_sidecar = rollout.container_identity(live_pod, SIDECAR_CONTAINER)
            if found_sidecar is not None and (
                rollout.container(live_pod, SIDECAR_CONTAINER) or {}
            ).get("ready"):
                sidecar_identity = found_sidecar
                break
            if self.deployment.clock() > sidecar_deadline:
                raise jobs.GateFailed(
                    node,
                    f"{role} restore sidecar",
                    124,
                    "the attestation sidecar did not become ready",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)

        launch_path = self.deployment.recorded("engine-prepare", role) / "launch" / "launch.json"
        plan_sha = file_digest(launch_path)
        engine_value = {
            "pod": pod_name,
            "pod_uid": uid,
            "node": node,
            "plan_sha256": plan_sha,
            **identity,
        }
        sidecar_value = {
            "pod": pod_name,
            "pod_uid": uid,
            "node": node,
            **sidecar_identity,
        }
        self._record_restored_pod(role, engine_value, sidecar_value, checked_text)
        return {
            "pod": pod_name,
            "pod_uid": uid,
            "node": node,
            "model_tree_sha256": live_tree,
            "warm_standby": live_ws if isinstance(live_ws, Mapping) else None,
        }

    def _record_restored_pod(
        self,
        role: str,
        engine_identity: Mapping[str, Any],
        sidecar_identity: Mapping[str, Any],
        checked_text: str,
    ) -> None:
        """Update recorded pod identities in `run.json` so Reconciler holds the restored engine."""
        record_path = self.deployment.directory / run_record.RECORD
        if not record_path.is_file():
            return
        with run_record.locked(self.deployment.directory):
            rec = run_record.read(self.deployment.directory)
            stages_map = rec.get("stages")
            if not isinstance(stages_map, dict):
                return
            start_entry = stages_map.get(run_record.key("engine-start", role))
            if isinstance(start_entry, dict):
                start_entry.setdefault("products", {})["engine_identity"] = dict(engine_identity)
            sidecar_entry = stages_map.get(run_record.key("sidecar-start", role))
            if isinstance(sidecar_entry, dict):
                sidecar_entry.setdefault("products", {})["sidecar_identity"] = dict(
                    sidecar_identity
                )
            check_entry = stages_map.get(run_record.key("engine-check", role))
            if isinstance(check_entry, dict) and check_entry.get("directory"):
                checked_file = (
                    self.deployment.directory / str(check_entry["directory"]) / "checked.json"
                )
                if checked_file.parent.is_dir():
                    checked_file.write_text(checked_text, encoding="utf-8")
            run_record.write(self.deployment.directory, rec)
