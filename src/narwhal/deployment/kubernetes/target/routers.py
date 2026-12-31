"""Kubernetes stages for router preflight, rollout, fleet requests, and fabric probes."""

from __future__ import annotations

import hashlib
import json
import math
import shlex
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    LEASE,
    NODE,
    POD,
    STATEFUL_SET,
)
from narwhal.runtime.lease import holder_router

from ....fleet import restart as fleet_restart
from ... import remote
from ...capacity import fabric
from ...launch_engine.evidence import write_json
from ...pipeline import deployment_status, run_record, target_stages
from ...pipeline.run_record import PASSED
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Held, Outcome, Unobserved
from ...spec import autoscaling as spec_autoscaling
from ...spec.fleet_resource.identity import ROUTERS_ENV
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import NAMESPACE, Cluster
from ..graph import KUBERNETES_GRAPH
from ..inputs import (
    STATE,
    _object,
)
from . import deployment as kubernetes_target
from . import job_shell
from .contexts import FleetContext

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


ROUTERS = kubernetes_objects.ROUTER_PODS


ROUTER_FILES = target_stages.LIMITS_FILES[:3]


ROUTER_SECONDS = 600


CONTROL_SECONDS = 180


FLEET_REQUEST_SECONDS = 360


ROUTER_UNSCHEDULABLE_SECONDS = 300


_COMPLETION_PROMPT = "Return one sentence about narwhals."


class Routers:
    """Stage handlers and health probes for the Kubernetes router pair and HAProxy."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def preflight(self, context: StageContext) -> None:
        """Run `narwhal-check` against the generated fleet configuration in a gate Job."""
        work = self.deployment.state_dir(context)
        self.deployment.gates.narwhal_gate(
            context,
            "preflight",
            f"mkdir -p {work}\n{jobs.fresh(work, 'preflight-evidence.json')}"
            + shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    f"{STATE}/{self.deployment.measurement.limits_file(context)}",
                    "--evidence-out",
                    f"{work}/preflight-evidence.json",
                ]
            )
            + "\n",
            {"host/": work},
            state={
                jobs.on_state(work): True,
                self.deployment.measurement.limits_file(context).rpartition("/")[0]: False,
            },
        )

    def _routers(
        self, cluster: Cluster, pods: Mapping[str, Mapping[str, Any] | None] | None = None
    ) -> dict[str, dict] | None:
        """Collect container identities for both ready router pods, or return None."""
        found = {}
        for name in ROUTERS:
            pod = cluster.get(POD, name) if pods is None else pods[name]
            identity = rollout.container_identity(pod or {}, "router")
            if (
                pod is None
                or identity is None
                or not (rollout.container(pod, "router") or {}).get("ready")
            ):
                return None
            found[name] = {"pod_uid": pod["metadata"]["uid"], **identity}
        return found

    def _rolled_routers(self, cluster: Cluster) -> tuple[dict[str, dict] | None, str]:
        """Verify router, HAProxy, and Lease readiness and return `(identities, wait_reason)`."""
        pods = {name: cluster.get(POD, name) for name in ROUTERS}
        statefulset = cluster.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
        if why := rollout.statefulset_rolled(statefulset, pods):
            return None, f"StatefulSet {kubernetes_objects.ROUTER_SET}: {why}"
        routers = self._routers(cluster, pods)
        if routers is None:
            return None, "a router container is not ready"
        if why := rollout.deployment_rolled(cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)):
            return None, f"Deployment {kubernetes_objects.HAPROXY}: {why}"
        if why := rollout.lease_holder(
            cluster.get(LEASE, kubernetes_objects.ROUTER_LEASE), routers
        ):
            return None, why
        return routers, ""

    def router_objects(self, fleet_file: str, files: Mapping[str, bytes]) -> list[dict[str, Any]]:
        """Build Kubernetes manifests for the router pair, HAProxy, and file ConfigMaps."""
        fleet = self.deployment.fleet()
        settings = kubernetes_objects.Routers.of(
            _object(self.deployment.env, ROUTERS_ENV), fleet_file, files
        )
        return [*kubernetes_objects.routers(fleet, settings), *kubernetes_objects.haproxy(fleet)]

    def _fleet_bytes_with_autoscaling(self, raw: bytes) -> bytes:
        """Overlay live `spec.autoscaling` settings onto `fleet.json` bytes for the routers."""
        auto = spec_autoscaling.from_env(self.deployment.env)
        document = json.loads(raw.decode("utf-8"))
        changed = False
        if auto is not None:
            desired = auto.to_fleet_config()
            if document.get("autoscaling") != desired:
                document["autoscaling"] = desired
                changed = True
        elif "autoscaling" in document:
            document.pop("autoscaling", None)
            changed = True
        if not changed:
            return raw
        return (json.dumps(document, indent=2) + "\n").encode("utf-8")

    def router_start(self, context: StageContext) -> Outcome:
        """Apply router and HAProxy manifests, wait for rollout, and verify router responses."""
        cluster = self.deployment.cluster(context)
        fleet_path = self.deployment.measurement.limits_file(context)
        limits = context.outputs("fleet-limits")
        engines = {
            role: context.product("engine_identity", role) for role in self.deployment.engines()
        }
        files = {name: (limits / name).read_bytes() for name in ROUTER_FILES}
        files["fleet.json"] = self._fleet_bytes_with_autoscaling(files["fleet.json"])
        objects = self.router_objects(fleet_path, files)
        state = {
            "fleet_sha256": hashlib.sha256(files["fleet.json"]).hexdigest(),
            "fleet": fleet_path,
            "engines": engines,
            "objects_sha256": hashlib.sha256(
                json.dumps(objects, sort_keys=True).encode()
            ).hexdigest(),
        }
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, cluster, previous, state)
            if kept is not None:
                return kept
        write_json(context.directory / "objects.json", kubernetes_target.redacted(objects))
        for document in objects:
            self.deployment.apply(cluster, document)
        seconds = self.deployment.limited(ROUTER_SECONDS)
        deadline = self.deployment.clock() + seconds
        self._roll_router_pair(context, cluster, deadline, seconds)
        waiting: dict[str, float] = {}
        while True:
            routers, pending = self._rolled_routers(cluster)
            if routers is not None:
                break
            if stuck := rollout.deployment_stuck(
                cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)
            ):
                raise jobs.GateFailed(
                    "cluster", "HAProxy rollout", 4, stuck, context.directory / "logs"
                )
            for name in ROUTERS:
                pod = cluster.get(POD, name)
                if pod is None:
                    continue
                cause = jobs.never_runs(pod, scheduled=False)
                if cause is None and (unplaced := jobs.unschedulable(pod)):
                    since = waiting.setdefault(pod["metadata"]["uid"], self.deployment.clock())
                    if self.deployment.clock() - since > ROUTER_UNSCHEDULABLE_SECONDS:
                        cause = f"{unplaced}, for {ROUTER_UNSCHEDULABLE_SECONDS}s"
                if cause:
                    raise jobs.GateFailed(
                        "cluster", f"router {name}", 4, cause, context.directory / "logs"
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    "router pair",
                    124,
                    f"the router pair did not roll out within {seconds:g}s: {pending}",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        write_json(context.directory / "router.json", state)
        self._prune_router_files(cluster, objects)
        self._router_responses(context, completion=True)
        return Outcome(
            {"router_identity": routers},
            tuple({"name": name, "host": "cluster", **value} for name, value in routers.items()),
        )

    def _router_pair_status(self, context: StageContext, tag: str) -> dict[str, Any]:
        """Query both router pods via a gate Job and return the combined status document."""
        tool = "python -m narwhal.deployment.host_http"
        urls = shlex.join(self.router_urls())
        request = json.dumps({"verb": "status", "timeout_s": float(CONTROL_SECONDS)})
        script = f"exec {tool} fleet --request {shlex.quote(request)} {urls}\n"
        result = self.deployment.gates.gate(
            context,
            jobs.Gate("router-check", f"router-status-{tag}", ["sh", "-c", script], plain=True),
        )
        found = remote.files(result.output).get("result.json")
        if found is None:
            raise jobs.GateOutputError(
                f"Job {result.name} did not return router status. Last lines: "
                f"{jobs.output_tail(result.output)}"
            )
        document = jobs.gate_json(result, found, "result")
        if not isinstance(document, dict):
            raise jobs.GateOutputError(f"Job {result.name} returned a non-object router status")
        return document

    def _wait_router_pod_revision(
        self,
        context: StageContext,
        cluster: Cluster,
        name: str,
        revision: str,
        deadline: float,
        seconds: float,
    ) -> None:
        """Wait until router pod `name` runs `revision` and reports `Ready=True`."""
        waiting: dict[str, float] = {}
        while True:
            pod = cluster.get(POD, name)
            if pod is not None:
                held = (pod.get("metadata") or {}).get("labels", {}).get("controller-revision-hash")
                if (
                    held == revision
                    and not (pod.get("metadata") or {}).get("deletionTimestamp")
                    and rollout.pod_ready(pod)
                    and rollout.container_identity(pod, kubernetes_objects.ROUTER) is not None
                    and (rollout.container(pod, kubernetes_objects.ROUTER) or {}).get("ready")
                ):
                    return
                cause = jobs.never_runs(pod, scheduled=False)
                if cause is None and (unplaced := jobs.unschedulable(pod)):
                    since = waiting.setdefault(pod["metadata"]["uid"], self.deployment.clock())
                    if self.deployment.clock() - since > ROUTER_UNSCHEDULABLE_SECONDS:
                        cause = f"{unplaced}, for {ROUTER_UNSCHEDULABLE_SECONDS}s"
                if cause:
                    raise jobs.GateFailed(
                        "cluster", f"router {name}", 4, cause, context.directory / "logs"
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    f"router {name}",
                    124,
                    f"router pod {name} did not reach revision {revision} within {seconds:g}s",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)

    def _wait_router_pair_verified(
        self,
        context: StageContext,
        deadline: float,
        seconds: float,
        *,
        expected_holder: str | None = None,
        expected_shadow: str | None = None,
        require_shadow: bool = True,
        tag: str,
    ) -> dict[str, Any]:
        """Poll router status until the expected lease holder and optional standby are verified."""
        attempt = 0
        last_detail = "no router holds the lease"
        while True:
            attempt += 1
            doc = self._router_pair_status(context, f"{tag}-{attempt}")
            ok, holder, shadow, detail = fleet_restart.check_router_verified(
                doc, paired=require_shadow
            )
            if ok and holder is not None:
                holder_ok = expected_holder is None or holder.rstrip("/") == expected_holder.rstrip(
                    "/"
                )
                shadow_ok = (
                    expected_shadow is None
                    or not require_shadow
                    or (shadow is not None and shadow.rstrip("/") == expected_shadow.rstrip("/"))
                )
                if holder_ok and shadow_ok:
                    return doc
                last_detail = (
                    f"router holder is {holder}, shadowing {shadow or 'none'} "
                    f"(expected holder {expected_holder or 'any'}, "
                    f"shadow {expected_shadow or 'any'})"
                )
            else:
                last_detail = detail or "router pair not ready"
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    "router pair",
                    124,
                    f"the router pair did not verify within {seconds:g}s: {last_detail}",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)

    def _roll_router_pair(
        self,
        context: StageContext,
        cluster: Cluster,
        deadline: float,
        seconds: float,
    ) -> None:
        """Replace outdated router pods standby-first after verifying peer health."""
        while True:
            sts = cluster.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
            revision = str((sts or {}).get("status", {}).get("updateRevision") or "")
            if sts is not None and not rollout.observed(sts) and revision:
                break
            if self.deployment.clock() > deadline:
                return
            self.deployment.pause(jobs.POLL_SECONDS)
        pods = {name: cluster.get(POD, name) for name in ROUTERS}
        if not all(pods.values()):
            return
        outdated = [
            name
            for name, pod in pods.items()
            if pod is not None
            and (pod.get("metadata") or {}).get("labels", {}).get("controller-revision-hash")
            != revision
        ]
        if not outdated:
            return
        urls = dict(zip(ROUTERS, self.router_urls(), strict=True))
        status_doc = self._router_pair_status(context, "precheck")
        ok, holder_url, _shadow_url, detail = fleet_restart.check_router_verified(
            status_doc, paired=True
        )
        if not ok or holder_url is None:
            raise jobs.GateFailed(
                "cluster",
                "router pair",
                4,
                f"cannot roll router pair while peer is not healthy: {detail}",
                context.directory / "logs",
            )
        lease = cluster.get(LEASE, kubernetes_objects.ROUTER_LEASE)
        lease_pod = holder_router(str((lease or {}).get("spec", {}).get("holderIdentity") or ""))
        primary_pod = next(
            (name for name, url in urls.items() if url.rstrip("/") == holder_url.rstrip("/")),
            lease_pod if lease_pod in ROUTERS else ROUTERS[0],
        )
        standby_pod = next(name for name in ROUTERS if name != primary_pod)
        primary_url = urls[primary_pod]
        standby_url = urls[standby_pod]

        if standby_pod in outdated:
            self.deployment.announce(
                f"router-start: replacing standby pod {standby_pod} (revision {revision})"
            )
            self.deployment.remove(cluster, POD, standby_pod)
            self._wait_router_pod_revision(
                context, cluster, standby_pod, revision, deadline, seconds
            )
            self._wait_router_pair_verified(
                context,
                deadline,
                seconds,
                expected_holder=primary_url,
                expected_shadow=standby_url,
                require_shadow=True,
                tag="standby",
            )

        if primary_pod in outdated:
            recheck = self._router_pair_status(context, "pre-failover")
            re_ok, re_holder, re_shadow, re_detail = fleet_restart.check_router_verified(
                recheck, paired=True
            )
            if (
                not re_ok
                or (re_holder or "").rstrip("/") != primary_url.rstrip("/")
                or (re_shadow or "").rstrip("/") != standby_url.rstrip("/")
            ):
                raise jobs.GateFailed(
                    "cluster",
                    "router pair",
                    4,
                    f"standby pod {standby_pod} stopped shadowing before failover: {re_detail}",
                    context.directory / "logs",
                )
            self.deployment.announce(
                f"router-start: failing over to {standby_pod} and replacing {primary_pod} "
                f"(revision {revision})"
            )
            self.deployment.remove(cluster, POD, primary_pod)
            self._wait_router_pair_verified(
                context,
                deadline,
                seconds,
                expected_holder=standby_url,
                require_shadow=False,
                tag="failover",
            )
            self._wait_router_pod_revision(
                context, cluster, primary_pod, revision, deadline, seconds
            )
            self._wait_router_pair_verified(
                context,
                deadline,
                seconds,
                expected_holder=standby_url,
                expected_shadow=primary_url,
                require_shadow=True,
                tag="final",
            )

    def _prune_router_files(self, cluster: Cluster, objects: Sequence[Mapping[str, Any]]) -> None:
        """Delete obsolete router ConfigMaps that no live router pod mounts."""
        prefix = f"{kubernetes_objects.ROUTER_FLEET_MAP}-"
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ROUTER}
        desired = [
            item
            for item in objects
            if item["kind"] == "ConfigMap" and item["metadata"]["name"].startswith(prefix)
        ]
        live = [
            item
            for item in cluster.list(CONFIG_MAP, component)
            if item["metadata"]["name"].startswith(prefix)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.deployment.owner(), desired, live, pods):
            self.deployment.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)

    def _readmit(
        self,
        context: StageContext,
        cluster: Cluster,
        previous: Mapping[str, Any],
        state: Mapping[str, Any],
    ) -> Outcome | None:
        """Readmit restarted engines to an unchanged router pair, or return None."""
        earlier = self.deployment.directory / previous["directory"] / "router.json"
        recorded = previous["products"].get("router_identity")
        if not earlier.is_file() or recorded is None:
            return None
        before = placement.read_json(earlier)
        if (
            before["fleet_sha256"] != state["fleet_sha256"]
            or before.get("objects_sha256") != state["objects_sha256"]
            or self._routers(cluster) != recorded
        ):
            return None
        iids, engines = target_stages.restarted_engines(
            self.deployment.directory / previous["directory"], before, state
        )
        self.deployment.announce(f"router-start: readmitting {', '.join(iids) or 'no engines'}")
        self._host_http(context, "readmit", "readmit", "120", *engines)
        write_json(context.directory / "router.json", state)
        self._router_responses(context, completion=False)
        return Outcome(
            {"router_identity": recorded},
            tuple({"name": name, "host": "cluster", **value} for name, value in recorded.items()),
        )

    def publish_deployment_status(self, fleet_name: str) -> dict[str, Any] | None:
        """Write the deployment status locally and to its ConfigMap, and return the snapshot."""
        if not (self.deployment.directory / run_record.RECORD).is_file():
            return None
        record = run_record.read(self.deployment.directory)
        local = self.deployment.directory / deployment_status.LOCAL_NAME
        previous = placement.read_json(local) if local.is_file() else None
        cluster = self.deployment.cluster()
        nodes = placement.EngineNodes.read(
            lambda name: cluster.get(NODE, name), self.deployment.topology_env()
        )
        status = deployment_status.build(
            record,
            self.deployment.directory,
            KUBERNETES_GRAPH.order(),
            record.get("until") or kubernetes_target.LAST_STAGE,
            fleet_name,
            kubernetes_target.TARGET,
            previous,
            engine_nodes=nodes.rows(),
        )
        if status != previous:
            staged = local.with_name(local.name + ".tmp")
            staged.unlink(missing_ok=True)
            write_json(staged, status)
            staged.replace(local)
        desired = kubernetes_objects.deployment_status(self.deployment.fleet(), status)
        live = cluster.get(CONFIG_MAP, kubernetes_objects.DEPLOYMENT_STATUS)
        if live is None or live.get("data") != desired["data"]:
            self.deployment.apply(cluster, desired)
        return status

    def publish_sidecar_targets(self) -> list[str] | None:
        """Apply the sidecar target ConfigMap for all engines and return the target addresses."""
        urls = [self.deployment.attestation_url(role) for role in self.deployment.engines()]
        if not urls or not all(urls):
            return None
        addresses = [urlsplit(url).netloc for url in urls]
        desired = kubernetes_objects.sidecar_targets(self.deployment.fleet(), addresses)
        cluster = self.deployment.cluster()
        live = cluster.get(CONFIG_MAP, kubernetes_objects.SIDECAR_TARGETS)
        if live is None or live.get("data") != desired["data"]:
            self.deployment.apply(cluster, desired)
        return addresses

    def router_urls(self) -> list[str]:
        """Build the in-cluster HTTP base URLs for the router pods."""
        fleet = self.deployment.fleet()
        domain = f"{kubernetes_objects.ROUTER_SERVICE}.{self.deployment.env[NAMESPACE]}.svc"
        return [
            f"http://{pod}.{domain}.{fleet.cluster_domain}:{kubernetes_objects.ROUTER_PORT}"
            for pod in ROUTERS
        ]

    def _host_http(self, context: StageContext, into: str, action: str, *args: str) -> None:
        """Execute a `host_http` router probe in a gate Job and write its output files."""
        tool = "python -m narwhal.deployment.host_http"
        script = (
            f"base=$({tool} control {CONTROL_SECONDS} {shlex.join(self.router_urls())}) || exit 1\n"
            f'exec {tool} {shlex.quote(action)} "$base" {shlex.join(args)}\n'
        )
        command = ["sh", "-c", script]
        result = self.deployment.gates.gate(
            context, jobs.Gate("router-check", context.stage, command, plain=True)
        )
        remote.write(context.directory / into, remote.files(result.output))

    def fleet_request(
        self,
        nonce: str,
        verb: str,
        engines: Sequence[str],
        deadline_s: float | None,
        entry: Mapping[str, Any] | None = None,
        *,
        wave: bool = False,
        wait: bool = False,
        timeout_s: float | None = None,
        restart: bool = False,
    ) -> dict[str, Any]:
        """Execute a fleet request against the routers in a gate Job and return the result."""
        from ....fleet import actions as fleet_actions
        from .. import fleet as kubernetes_fleet

        self.deployment.recorded("router-start")
        if wait:
            if timeout_s is not None:
                wait_timeout = float(timeout_s)
            elif restart and deadline_s is not None:
                wait_timeout = float(max(FLEET_REQUEST_SECONDS, math.ceil(deadline_s) + 60))
            elif deadline_s is not None:
                wait_timeout = max(
                    kubernetes_fleet.DEFAULT_WAIT_TIMEOUT_SECONDS,
                    float(deadline_s) + 120.0,
                )
            else:
                wait_timeout = kubernetes_fleet.DEFAULT_WAIT_TIMEOUT_SECONDS
        else:
            wait_timeout = float(FLEET_REQUEST_SECONDS)
        request: dict[str, Any] = {
            "verb": verb,
            "engines": list(engines),
            "deadline_s": deadline_s,
            "timeout_s": wait_timeout,
        }
        if wave:
            request["wave"] = True
        if wait:
            request["wait"] = True
        if restart:
            request["restart"] = True
        if entry is not None:
            request["entry"] = dict(entry)
        if verb in ("status", "remove", "reset") or (verb == "join" and entry is None):
            fleet_engines = placement.read_json(
                self.deployment.recorded("fleet-limits") / "fleet.json"
            )["engines"]
            if verb == "join":
                request["entry"] = fleet_actions.configured_entry(engines[0], fleet_engines, {})
                request["engines"] = []
            else:
                request["fleet_engines"] = fleet_engines
        tool = "python -m narwhal.deployment.host_http"
        urls = shlex.join(self.router_urls())
        script = (
            "" if verb == "status" else f"{tool} control {CONTROL_SECONDS} {urls} >&2 || exit 1\n"
        )
        script += f"exec {tool} fleet --request {shlex.quote(json.dumps(request))} {urls}\n"
        context = cast(StageContext, FleetContext(self.deployment.directory, instance=nonce))
        gate_seconds = max(jobs.JOB_SECONDS["router-check"], math.ceil(wait_timeout) + 60)
        result = self.deployment.gates.gate(
            context,
            jobs.Gate("router-check", verb, ["sh", "-c", script], plain=True, seconds=gate_seconds),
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

    def _router_responses(self, context: StageContext, *, completion: bool) -> None:
        """Verify router HTTP responses and an optional test completion in a gate Job."""
        fleet = placement.read_json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        self._host_http(
            context,
            "router",
            "responses",
            *(["--completion", body] if completion else []),
        )

    def routers_running(self, instance: str, recorded: Any) -> Any:
        """Return `recorded` while both router containers remain ready and unchanged, or None."""
        return recorded if self._routers(self.deployment.cluster()) == recorded else None

    def link_now(self, instance: str, recorded: Any) -> Any:
        """Observe live fabric edge fingerprints, or wrap `recorded` when unobservable."""
        if self.deployment.dry:
            return Unobserved(recorded)
        plan = self.deployment.measurement.fabric_plan()
        edge = next(edge for edge in plan.edges() if edge.name == instance)
        cluster = self.deployment.cluster()
        lost = [
            f"node {host.id} {why}"
            for host in (edge.source, edge.destination)
            if (why := self.deployment.node_lost(cluster, host.id))
        ]
        if lost:
            self.deployment.notes.append(
                f"link[{instance}] held, not observed: {'; '.join(lost)}; the first pass "
                "after the node returns observes it"
            )
            return Held(recorded)
        shell = job_shell.JobShell(self.deployment, None)
        return {
            observation.sample.name: observation.fingerprint
            for observation in fabric.observe(plan, shell, edge)
        }
