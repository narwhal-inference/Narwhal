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
from ...spec import autoscaling as spec_autoscaling
from ...spec import topology, warm_standby
from ...spec.fleet_resource import engines as fleet_resource_engines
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

    def scaled_in_roles(self) -> set[str]:
        """Return configured engine roles currently scaled in below live StatefulSet replicas."""
        env = getattr(self.deployment, "env", None)
        if not isinstance(env, Mapping):
            return set()
        try:
            auto = spec_autoscaling.from_env(env)
        except ValueError:
            return set()
        if auto is None or not auto.enabled:
            return set()
        try:
            roles = self.deployment.engines()
        except (OSError, ValueError, KeyError):
            return set()
        cluster = self.deployment.cluster()
        sets: dict[str, dict[str, Any] | None] = {}
        scaled_in: set[str] = set()
        for role in roles:
            sts_name = self.statefulset_name(role)
            if sts_name not in sets:
                sets[sts_name] = cluster.get(STATEFUL_SET, sts_name)
            sts = sets[sts_name]
            if sts is None or not self.deployment.controls(cluster, sts):
                continue
            spec = sts.get("spec") or {}
            ordinals = spec.get("ordinals")
            start = (
                int(ordinals["start"])
                if isinstance(ordinals, Mapping) and isinstance(ordinals.get("start"), int)
                else 1
            )
            replicas = int(spec.get("replicas") or 0)
            if node_number(role) >= start + replicas:
                scaled_in.add(role)
        return scaled_in

    def inactive_roles(self) -> set[str]:
        """Return engine roles intentionally stopped by warm-standby cordon or scale-in."""
        return self.cordoned_roles() | self.scaled_in_roles()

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

    def _autoscaling_extra_slots(
        self, launches: Mapping[str, Path]
    ) -> tuple[dict[str, list[int]], dict[int, dict[str, Any]]]:
        """Compute extra swing ordinals and resolved ports up to `maxEngines` when enabled."""
        try:
            auto = spec_autoscaling.from_env(self.deployment.env)
        except ValueError:
            return {}, {}
        if auto is None or not auto.enabled or auto.max_engines <= len(launches):
            return {}, {}
        extra = auto.max_engines - len(launches)
        gpus_by_role: dict[str, int] = {}
        pinned_roles: set[str] = set()
        parallel_by_role: dict[str, tuple[int, int, bool, bool, int]] = {}
        for role, launch_dir in launches.items():
            plan = json.loads((launch_dir / "launch.json").read_text(encoding="utf-8"))
            gpus_by_role[role] = int(plan["kubernetes"]["gpus"])
            n = node_number(role)
            if self.deployment.env.get(f"NARWHAL_NODE_{n}_PIN", "").strip().lower() == "true":
                pinned_roles.add(role)
            parallel_by_role[role] = spec_autoscaling.parallel_shape_from_env(
                self.deployment.env, n, gpus_by_role[role]
            )
        pods = engine_set.engine_pods(gpus_by_role)
        by_sts: dict[str, list[engine_set.EnginePod]] = {}
        for pod in pods.values():
            by_sts.setdefault(pod.statefulset, []).append(pod)
        used_ordinals = {pod.ordinal for pod in pods.values()}
        allowed_shapes = set(auto.swing_shapes)
        extra_slots: dict[str, list[int]] = {}
        extra_ports: dict[int, dict[str, Any]] = {}
        extra_dp_by_ordinal: dict[int, int] = {}
        for sts_name, group_pods in sorted(by_sts.items()):
            group_pods.sort(key=lambda item: item.ordinal)
            if any(item.role in pinned_roles for item in group_pods):
                continue
            if len({parallel_by_role[item.role] for item in group_pods}) > 1:
                continue
            shape = group_pods[0].group or f"gpu{group_pods[0].gpus}"
            if allowed_shapes and shape not in allowed_shapes:
                continue
            template_ordinal = group_pods[-1].ordinal
            template_dp = topology.engine_dp_size(self.deployment.env, template_ordinal)
            next_start = template_ordinal + 1
            ordinals = [next_start + offset for offset in range(extra)]
            if any(ordinal in used_ordinals for ordinal in ordinals):
                continue
            extra_slots[sts_name] = ordinals
            for ordinal in ordinals:
                extra_dp_by_ordinal[ordinal] = template_dp
                extra_ports[ordinal] = self._ports_for_ordinal(
                    ordinal,
                    template_ordinal=template_ordinal,
                    extra_dp_by_ordinal=extra_dp_by_ordinal,
                )
        return extra_slots, extra_ports

    def _ports_for_ordinal(
        self,
        ordinal: int,
        *,
        template_ordinal: int | None = None,
        extra_dp_by_ordinal: Mapping[int, int] | None = None,
    ) -> dict[str, Any]:
        """Resolve engine/attestation/side-channel/UCX ports for an autoscaled ordinal."""
        port_env = dict(self.deployment.env)
        if template_ordinal is not None:
            template_dp = topology.engine_dp_size(self.deployment.env, template_ordinal)
            for idx in range(template_ordinal + 1, ordinal + 1):
                port_env.setdefault(f"NARWHAL_NODE_{idx}_DATA_PARALLEL_SIZE", str(template_dp))
        if extra_dp_by_ordinal:
            for idx, dp_val in extra_dp_by_ordinal.items():
                port_env.setdefault(f"NARWHAL_NODE_{idx}_DATA_PARALLEL_SIZE", str(dp_val))
        resolved = dict(fleet_resource_engines.default_ports(ordinal, env=port_env))
        for field_name, env_suffix in fleet_resource_engines.PORT_FIELDS:
            raw = self.deployment.env.get(f"NARWHAL_{env_suffix}", "").strip()
            if not raw:
                continue
            if field_name == "ucxTcpPortRange":
                resolved[field_name] = raw
            elif raw.isdecimal():
                resolved[field_name] = int(raw)
        return resolved

    def engine_objects(self) -> list[dict[str, Any]]:
        """Build engine ConfigMap, Service, and StatefulSet manifests from prepared launches."""
        launches = self.deployment.launches()
        extra_slots, extra_ports = self._autoscaling_extra_slots(launches)
        values = engine_set.engine_sets(
            list(launches.values()),
            extra_slots=extra_slots or None,
            extra_ports=extra_ports or None,
        )
        roles = [f"engine-{n}" for n in range(1, int(values["count"]) + 1)]
        return kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )

    def install(self, context: StageContext) -> None:
        """Apply desired engine manifests and prune obsolete engine resources from the cluster."""
        cluster = self.deployment.cluster(context)
        desired = self.engine_objects()
        cordoned = self.cordoned_roles()
        try:
            auto = spec_autoscaling.from_env(self.deployment.env)
        except ValueError:
            auto = None
        if cordoned or (auto is not None and auto.enabled):
            sts_roles: dict[str, set[str]] = {}
            for role in self.deployment.engines():
                sts_roles.setdefault(self.statefulset_name(role), set()).add(role)
            for document in desired:
                if document.get("kind") == "StatefulSet":
                    name = str((document.get("metadata") or {}).get("name") or "")
                    members = sts_roles.get(name, set())
                    if cordoned and members and members.issubset(cordoned):
                        document["spec"]["replicas"] = 0
                    elif auto is not None and auto.enabled:
                        live_sts = cluster.get(STATEFUL_SET, name)
                        if live_sts is not None and self.deployment.controls(cluster, live_sts):
                            live_replicas = (live_sts.get("spec") or {}).get("replicas")
                            if isinstance(live_replicas, int) and not isinstance(
                                live_replicas, bool
                            ):
                                document["spec"]["replicas"] = max(0, live_replicas)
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
        if role in self.inactive_roles() and isinstance(recorded, Mapping):
            self.deployment.announce(f"engine-start[{role}]: skipping inactive engine")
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
        """Return `recorded` while the same pod runs or the engine is cordoned or scaled in."""
        if instance in self.inactive_roles():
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
        previous = context.previous
        recorded = (
            (previous or {}).get("products", {}).get("sidecar_identity") if previous else None
        )
        if role in self.inactive_roles() and isinstance(recorded, Mapping):
            self.deployment.announce(f"sidecar-start[{role}]: skipping inactive engine")
            return Outcome({"sidecar_identity": dict(recorded)})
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
        """Return `recorded` while the same sidecar runs or the engine is cordoned or scaled in."""
        if instance in self.inactive_roles():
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
        if sts is not None and self.deployment.controls(cluster, sts):
            spec = sts.get("spec") or {}
            current = int(spec.get("replicas") or 0)
            ordinals = spec.get("ordinals")
            start = (
                int(ordinals["start"])
                if isinstance(ordinals, Mapping) and isinstance(ordinals.get("start"), int)
                else 1
            )
            ordinal_needed = node_number(role) - start + 1
            if current == 0:
                desired_replicas = max(
                    1,
                    ordinal_needed,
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
            elif current < ordinal_needed:
                cluster.patch(
                    STATEFUL_SET,
                    sts_name,
                    [{"op": "replace", "path": "/spec/replicas", "value": ordinal_needed}],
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
            if (
                found_sidecar is not None
                and (rollout.container(live_pod, ENGINE_CONTAINER) or {}).get("ready")
                and (rollout.container(live_pod, SIDECAR_CONTAINER) or {}).get("ready")
            ):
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

    def _clear_unpinned_gate(
        self,
        cluster: Cluster,
        pod: Mapping[str, Any],
        pod_name: str,
        *,
        attestation_port: int,
    ) -> None:
        """Annotate `ATTESTATION_PORT` and clear `PLACEMENT_GATE` for an unpinned swing pod."""
        spec = pod.get("spec") or {}
        gates = [gate.get("name") for gate in spec.get("schedulingGates") or ()]
        if PLACEMENT_GATE not in gates:
            return
        index = gates.index(PLACEMENT_GATE)
        path = f"/spec/schedulingGates/{index}"
        uid = (pod.get("metadata") or {}).get("uid")
        ops: list[dict[str, Any]] = []
        if uid:
            ops.append({"op": "test", "path": "/metadata/uid", "value": uid})
        ops.append({"op": "test", "path": f"{path}/name", "value": PLACEMENT_GATE})
        annotations = (pod.get("metadata") or {}).get("annotations")
        if annotations is None:
            ops.append(
                {
                    "op": "add",
                    "path": "/metadata/annotations",
                    "value": {ATTESTATION_PORT: str(attestation_port)},
                }
            )
        else:
            ops.append(
                {
                    "op": "add",
                    "path": "/metadata/annotations/" + placement.pointer(ATTESTATION_PORT),
                    "value": str(attestation_port),
                }
            )
        ops.append({"op": "remove", "path": path})
        cluster.patch(POD, pod_name, ops)

    def _launch_files_for_scaled_pod(
        self, role: str, sts_name: str
    ) -> tuple[dict[str, bytes], str | None]:
        """Return launch files for `role`, synthesizing from a sibling slot when scaled out."""
        try:
            files = self._launch_files(role)
            launch_path = (
                self.deployment.recorded("engine-prepare", role) / "launch" / "launch.json"
            )
            return files, file_digest(launch_path)
        except ValueError:
            pass
        siblings = [
            item for item in self.deployment.engines() if self.statefulset_name(item) == sts_name
        ]
        if not siblings:
            siblings = list(self.deployment.engines())
        if not siblings:
            raise ValueError(f"no prepared sibling launch directory found for {role}")
        unpinned_siblings = [
            item
            for item in siblings
            if self.deployment.env.get(f"NARWHAL_NODE_{node_number(item)}_PIN", "").strip().lower()
            != "true"
        ]
        template_role = (unpinned_siblings or siblings)[-1]
        template_ordinal = node_number(template_role)
        template_dir = self.deployment.recorded("engine-prepare", template_role) / "launch"
        group = (
            sts_name.removeprefix(f"{engine_set.STATEFULSET}-")
            if sts_name.startswith(f"{engine_set.STATEFULSET}-")
            else None
        )
        ordinal = node_number(role)
        files = engine_set.extra_slot_launch_files(
            template_dir,
            ordinal,
            statefulset=sts_name,
            group=group,
            ports=self._ports_for_ordinal(ordinal, template_ordinal=template_ordinal),
        )
        return files, None

    def verify_scaled_pod(
        self,
        role: str,
        pod_name: str,
        *,
        sts_name: str,
        attestation_port: int | None = None,
        expected_tree: str = "",
        nonce: str = "",
        timeout_s: float | None = None,
        poll_s: float = jobs.POLL_SECONDS,
    ) -> dict[str, Any]:
        """Unblock gate, verify startup records, patch checked annotation, and await both ready."""
        cluster = self.deployment.cluster()
        scale_ctx = contexts.FleetContext(
            self.deployment.directory,
            stage="scale-out",
            instance=f"{role}-{nonce}" if nonce else role,
        )
        scale_ctx.directory = self.deployment.directory / "scale-out" / role
        scale_ctx.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        context = cast(StageContext, scale_ctx)

        seconds = (
            float(timeout_s) if timeout_s is not None else self.deployment.limited(START_SECONDS)
        )
        deadline = self.deployment.clock() + seconds
        resolved_port = attestation_port or int(
            self._ports_for_ordinal(node_number(role))["attestation"]
        )
        pod: dict[str, Any] | None = None
        engine_identity: dict[str, Any] | None = None
        while engine_identity is None:
            pod = cluster.get(POD, pod_name)
            if pod is not None:
                gates = [
                    gate.get("name")
                    for gate in (pod.get("spec") or {}).get("schedulingGates") or ()
                ]
                if PLACEMENT_GATE in gates:
                    try:
                        self._pin(cluster, pod, role, pod_name)
                    except KeyError:
                        self._clear_unpinned_gate(
                            cluster, pod, pod_name, attestation_port=resolved_port
                        )
                running = rollout.container_identity(pod, ENGINE_CONTAINER)
                status = rollout.container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    engine_identity = running
                    break
                cause = jobs.never_runs(pod, scheduled=True) or jobs.refused_check(pod)
                waiting = status.get("state", {}).get("waiting") or {}
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise jobs.GateFailed(
                        str((pod.get("spec") or {}).get("nodeName") or "cluster"),
                        f"{role} scale-out",
                        4,
                        cause,
                        context.directory / "logs",
                    )
            if self.deployment.clock() > deadline:
                raise TimeoutError(f"engine pod {pod_name} did not become ready in time")
            self.deployment.pause(poll_s)
        if pod is None:
            raise TimeoutError(f"engine pod {pod_name} disappeared before readiness")
        uid = str((pod.get("metadata") or {}).get("uid") or "")
        node = str((pod.get("spec") or {}).get("nodeName") or "")

        existing_checked = ((pod.get("metadata") or {}).get("annotations") or {}).get(
            CHECKED_ANNOTATION
        )
        checked_matches = False
        if isinstance(existing_checked, str) and existing_checked:
            try:
                parsed_existing = json.loads(existing_checked)
                checked_matches = (
                    isinstance(parsed_existing, Mapping) and parsed_existing.get("pod_uid") == uid
                )
            except ValueError:
                checked_matches = False

        checked_text = str(existing_checked or "")
        live_tree = expected_tree
        launch_files: dict[str, bytes] | None = None
        plan_sha: str | None = None
        if not checked_matches:
            launch_files, plan_sha = self._launch_files_for_scaled_pod(role, sts_name)
            work = "/tmp/narwhal-check"
            script = (
                f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {int(seconds)}\n"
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
                    launch_files,
                )
            finally:
                self.deployment.gates.clean_up(context)
            checked_text = (context.directory / "checked.json").read_text(encoding="utf-8")
            checked = jobs.gate_json(result, checked_text, "checked.json", node or "cluster")
            if not isinstance(checked, dict) or checked.get("pod_uid") != uid:
                raise jobs.GateFailed(
                    node or "cluster",
                    f"{role} scale-out check",
                    1,
                    f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, "
                    f"not to pod {uid}",
                    result.log,
                )
            checkpoint_file = context.directory / CHECKPOINT_RECORD
            if checkpoint_file.is_file():
                live_checkpoint = jobs.gate_json(
                    result,
                    checkpoint_file.read_text(encoding="utf-8"),
                    CHECKPOINT_RECORD,
                    node or "cluster",
                )
                live_tree = str(live_checkpoint.get("model_tree_sha256") or "")
                if expected_tree and live_tree != expected_tree:
                    raise ValueError(
                        f"live pod checkpoint digest {live_tree or 'missing'} differs from pinned "
                        f"model_tree_sha256 {expected_tree}"
                    )
            self._give_check(cluster, role, uid, checked_text, pod_name)

        sidecar_identity: dict[str, Any] | None = None
        while sidecar_identity is None:
            live_pod = cluster.get(POD, pod_name) or {}
            if (live_pod.get("metadata") or {}).get("uid") != uid:
                raise jobs.GateFailed(
                    node or "cluster",
                    f"{role} scale-out sidecar",
                    4,
                    f"pod {pod_name} is no longer the checked pod",
                    context.directory / "logs",
                )
            eng_status = rollout.container(live_pod, ENGINE_CONTAINER) or {}
            att_status = rollout.container(live_pod, SIDECAR_CONTAINER) or {}
            found_sidecar = rollout.container_identity(live_pod, SIDECAR_CONTAINER)
            if found_sidecar is not None and eng_status.get("ready") and att_status.get("ready"):
                sidecar_identity = found_sidecar
                break
            if self.deployment.clock() > deadline:
                raise TimeoutError(
                    f"pod {pod_name} engine and attestation containers did not both become ready"
                )
            self.deployment.pause(poll_s)

        if plan_sha is not None and checked_text:
            engine_value = {
                "pod": pod_name,
                "pod_uid": uid,
                "node": node,
                "plan_sha256": plan_sha,
                **engine_identity,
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
        }

    def _record_restored_pod(
        self,
        role: str,
        engine_identity: Mapping[str, Any],
        sidecar_identity: Mapping[str, Any],
        checked_text: str,
    ) -> None:
        """Update recorded pod identities in `run.json` so Reconciler tracks the restored engine."""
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
