"""Lightweight membership-only Kubernetes autoscaling reconciler for `NarwhalFleet`."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from narwhal.runtime.control_token import headers as token_headers
from narwhal.runtime.kubernetes_api import (
    LEASE,
    POD,
    STATEFUL_SET,
    KubernetesError,
    NotFound,
)
from narwhal.runtime.lease import holder_router

from ....fleet import actions as fleet_actions
from ....fleet import autoscaling as fleet_autoscaling
from ....fleet import warm_standby as fleet_warm_standby
from ....fleet.routers import RouterClient
from ...launch_engine import engine_set
from ...pipeline import run_record
from ...pipeline.runner.contract import check_directory
from ...spec import autoscaling as spec_autoscaling
from ...spec import fleet_env as spec_fleet_env
from ...spec import warm_standby as spec_warm_standby
from ...spec.fleet_resource import identity as fleet_resource
from .. import jobs as kubernetes_jobs
from .. import objects as kubernetes_objects
from .. import placement as kubernetes_placement
from ..target import deployment as kubernetes_target
from ..target.deployment import FLEET
from . import controller as controller_module
from . import fleets, log, passes, runs

if TYPE_CHECKING:
    from .controller import Controller

POD_READY_TIMEOUT_SECONDS = 300.0
POD_TERMINATE_TIMEOUT_SECONDS = 120.0
FAILOVER_POLL_SECONDS = 0.5
SCALE_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class RouterLeaseHolder:
    """Active primary router pod resolved from Kubernetes Lease `narwhal-router`."""

    pod: str
    url: str
    holder_identity: str
    epoch: int


def resolve_router_lease(
    lease_obj: Mapping[str, Any] | None,
    *,
    namespace: str,
    cluster_domain: str = "cluster.local",
) -> RouterLeaseHolder | None:
    """Extract the active primary router pod and URL from Lease `narwhal-router`, or None."""
    if not isinstance(lease_obj, Mapping):
        return None
    spec = lease_obj.get("spec")
    if not isinstance(spec, Mapping):
        return None
    holder_identity = str(spec.get("holderIdentity") or "").strip()
    if not holder_identity:
        return None
    pod = holder_router(holder_identity)
    if pod not in kubernetes_objects.ROUTER_PODS:
        return None
    epoch = int(spec.get("leaseTransitions") or 0)
    domain = f"{kubernetes_objects.ROUTER_SERVICE}.{namespace}.svc.{cluster_domain}"
    url = f"http://{pod}.{domain}:{kubernetes_objects.ROUTER_PORT}"
    return RouterLeaseHolder(pod=pod, url=url, holder_identity=holder_identity, epoch=epoch)


def _statefulset_ordinal_start(sts: Mapping[str, Any]) -> int:
    """Return the starting ordinal configured on a Kubernetes engine `StatefulSet`."""
    ordinals = (sts.get("spec") or {}).get("ordinals")
    if isinstance(ordinals, Mapping) and isinstance(ordinals.get("start"), int):
        return int(ordinals["start"])
    return 1


def _statefulset_shape(sts: Mapping[str, Any]) -> str:
    """Extract the engine shape group name from a `StatefulSet`, or derive it from GPUs."""
    labels = (sts.get("metadata") or {}).get("labels") or {}
    group = labels.get(kubernetes_objects.ENGINE_GROUP_LABEL)
    if isinstance(group, str) and group:
        return group
    name = str((sts.get("metadata") or {}).get("name") or "")
    prefix = f"{engine_set.STATEFULSET}-"
    if name.startswith(prefix):
        return name.removeprefix(prefix)
    containers = (((sts.get("spec") or {}).get("template") or {}).get("spec") or {}).get(
        "containers"
    ) or []
    for container in containers:
        if container.get("name") == "engine":
            limits = (container.get("resources") or {}).get("limits") or {}
            for key, amount in limits.items():
                if str(key).endswith("/gpu") and str(amount).isdigit():
                    return f"gpu{amount}"
    return "gpu1"


def _statefulset_prepared_pods(sts: Mapping[str, Any]) -> set[str] | None:
    """Return the set of pod names prepared in `narwhal-spec`, or None if unspecified."""
    volumes = (((sts.get("spec") or {}).get("template") or {}).get("spec") or {}).get("volumes")
    if not isinstance(volumes, Sequence):
        return None
    for volume in volumes:
        if not isinstance(volume, Mapping) or volume.get("name") != engine_set.SPEC_VOLUME:
            continue
        sources = (volume.get("projected") or {}).get("sources")
        if not isinstance(sources, Sequence):
            return None
        pods: set[str] = set()
        for source in sources:
            cm = source.get("configMap") if isinstance(source, Mapping) else None
            items = cm.get("items") if isinstance(cm, Mapping) else None
            if not isinstance(items, Sequence):
                continue
            for item in items:
                path = str(item.get("path") or "") if isinstance(item, Mapping) else ""
                pod_name, sep, _ = path.partition("/")
                if sep and pod_name:
                    pods.add(pod_name)
        return pods
    return None


def _hardware_parallel_shape(
    entry: Mapping[str, Any],
) -> tuple[int, int, bool, bool, int] | None:
    """Extract `(tp, dp, ep, dwdp, dcp)` from a fleet engine entry's `hardware` block."""
    hw = entry.get("hardware")
    if not isinstance(hw, Mapping):
        return None
    tp = int(hw.get("tensor_parallel") or 1)
    dp = int(hw.get("data_parallel") or 1)
    ep = bool(hw.get("expert_parallel", False))
    dwdp = bool(hw.get("dwdp", False))
    dcp = int(hw.get("dcp_size") or 1)
    return (tp, dp, ep, dwdp, dcp)


class Autoscaler:
    """Membership-only Kubernetes autoscaler reconciling warm standby and swing StatefulSets."""

    def __init__(
        self,
        controller: Controller,
        *,
        router_client_factory: Callable[[RouterLeaseHolder], RouterClient] | None = None,
        poll_s: float = FAILOVER_POLL_SECONDS,
        scale_timeout_s: float = SCALE_TIMEOUT_SECONDS,
        pod_ready_timeout_s: float = POD_READY_TIMEOUT_SECONDS,
    ) -> None:
        self.controller = controller
        self._router_client_factory = router_client_factory
        self._poll_s = poll_s
        self._scale_timeout_s = scale_timeout_s
        self._pod_ready_timeout_s = pod_ready_timeout_s
        self._last_tick: dict[str, float] = {}
        self._status: dict[str, dict[str, Any]] = {}

    def forget(self, uid: str) -> None:
        """Clear cached poll timestamps and status snapshots for a deleted fleet UID."""
        with self.controller.status_lock:
            self._last_tick.pop(uid, None)
            self._status.pop(uid, None)

    def current_status(self, uid: str) -> dict[str, Any] | None:
        """Return the latest autoscaling status snapshot recorded for `uid`, or None."""
        with self.controller.status_lock:
            found = self._status.get(uid)
            return dict(found) if found is not None else None

    def hydrate_status(self, uid: str, snapshot: Mapping[str, Any]) -> None:
        """Seed the cached status snapshot from live `status.autoscaling` after restart."""
        with self.controller.status_lock:
            self._status.setdefault(uid, dict(snapshot))

    def lease_holder(self, cluster_domain: str = "cluster.local") -> RouterLeaseHolder | None:
        """Read Kubernetes Lease `narwhal-router` and return its active holder, or None."""
        try:
            lease_obj = self.controller.client.get(LEASE, kubernetes_objects.ROUTER_LEASE)
        except KubernetesError as exc:
            log.log.warning(
                "autoscaler could not read Lease %s: %s", kubernetes_objects.ROUTER_LEASE, exc
            )
            return None
        return resolve_router_lease(
            lease_obj,
            namespace=self.controller.namespace,
            cluster_domain=cluster_domain,
        )

    def _control_token(self, env: Mapping[str, str]) -> str:
        """Read the router control token from the fleet's Secret, raising when unreadable."""
        raw_secret = env.get(fleet_resource.CONTROL_TOKEN_SECRET_ENV, "")
        secret_name, _, secret_key = raw_secret.partition("/")
        if not secret_name or not secret_key:
            secret_name = fleet_resource.ROUTER_TOKEN_SECRET["name"]
            secret_key = fleet_resource.ROUTER_TOKEN_SECRET["key"]
        try:
            secret = self.controller.client.get(controller_module.SECRET, secret_name)
        except KubernetesError as exc:
            raise RuntimeError(
                f"control token Secret {secret_name} could not be read: {exc}"
            ) from exc
        if not isinstance(secret, Mapping):
            raise RuntimeError(f"control token Secret {secret_name} was not found")
        encoded = (secret.get("data") or {}).get(secret_key)
        if not isinstance(encoded, str) or not encoded:
            raise RuntimeError(
                f"control token Secret {secret_name} does not contain key {secret_key}"
            )
        try:
            token = base64.b64decode(encoded).decode("utf-8").strip()
        except ValueError as exc:
            raise RuntimeError(
                f"control token Secret {secret_name} key {secret_key} is not valid base64 UTF-8"
            ) from exc
        if not token:
            raise RuntimeError(f"control token Secret {secret_name} key {secret_key} is empty")
        return token

    def _open_primary_resolver(
        self, env: Mapping[str, str], cluster_domain: str
    ) -> fleet_autoscaling.PrimaryResolver:
        """Return an async `(holder_pod, RouterClient)` resolver for Lease `narwhal-router`."""
        token = self._control_token(env)
        hdrs = token_headers(token)

        async def resolve() -> tuple[str, RouterClient] | None:
            holder = self.lease_holder(cluster_domain=cluster_domain)
            if holder is None:
                return None
            if self._router_client_factory is not None:
                return holder.pod, self._router_client_factory(holder)
            return (
                holder.pod,
                RouterClient(
                    [holder.url],
                    timeout_s=min(self._scale_timeout_s, 30.0),
                    headers=hdrs,
                    retry_s=self._poll_s,
                ),
            )

        return resolve

    def reconcile_once(self) -> int:
        """Run one autoscaling pass across all ready fleets held by the informer."""
        if not self.controller.lease.valid():
            return 0
        count = 0
        for fleet in self.controller.informer.items():
            uid = fleets.uid(fleet)
            spec = fleets.spec(fleet)
            if spec.get("stopped"):
                continue
            try:
                env = self.controller.env(fleet)
                settings = spec_autoscaling.from_env(env)
            except ValueError as exc:
                log.log.warning("autoscaler skipped invalid fleet spec: %s", exc)
                continue
            if settings is None or not settings.enabled:
                continue
            now = self.controller.monotonic()
            with self.controller.status_lock:
                last = self._last_tick.get(uid)
                if last is not None and now - last < settings.poll_interval_s:
                    continue
                self._last_tick[uid] = now
            self.reconcile_fleet(fleet, settings=settings, env=env)
            count += 1
        return count

    def reconcile_fleet(
        self,
        fleet: Mapping[str, Any],
        *,
        settings: spec_autoscaling.AutoscalingSettings | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Reconcile one `NarwhalFleet` autoscaling target without running profiling gate Jobs."""
        uid = fleets.uid(fleet)
        resolved_env = dict(env) if env is not None else self.controller.env(fleet)
        resolved_settings = settings or spec_autoscaling.from_env(resolved_env)
        if resolved_settings is None or not resolved_settings.enabled:
            return {"action": "disabled", "outcome": fleet_actions.OK}
        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        if not (directory / run_record.RECORD).is_file():
            return {"action": "waiting_for_run", "outcome": fleet_actions.OK}
        check_directory(directory)
        deployment = self.controller.reconciler.deployment(directory, resolved_env)
        try:
            deployment.recorded("router-start")
            limits_dir = deployment.recorded("fleet-limits")
        except ValueError:
            return {"action": "waiting_for_serving", "outcome": fleet_actions.OK}

        fleet_doc = json.loads((limits_dir / "fleet.json").read_text(encoding="utf-8"))
        warm = spec_warm_standby.from_env(resolved_env)
        mode = "warmStandby" if warm is not None and warm.enabled else "statefulSet"
        cluster_domain = deployment.fleet().cluster_domain
        try:
            open_primary = self._open_primary_resolver(resolved_env, cluster_domain)
        except (RuntimeError, KubernetesError, ValueError) as exc:
            error_result: dict[str, Any] = {
                "mode": mode,
                "action": "control_token_error",
                "lastAction": "control_token_error",
                "cordonedEngines": len(fleet_warm_standby.CordonStore(directory).load()),
                "outcome": fleet_actions.FAILED,
                "error": str(exc),
            }
            self._publish_status(fleet, error_result)
            return error_result
        result = asyncio.run(
            self._reconcile_async(
                fleet,
                deployment,
                directory,
                fleet_doc,
                resolved_settings,
                mode=mode,
                open_primary=open_primary,
            )
        )
        self._publish_status(fleet, result)
        return result

    async def _reconcile_async(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        fleet_doc: Mapping[str, Any],
        settings: spec_autoscaling.AutoscalingSettings,
        *,
        mode: str,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Execute one async autoscaling pass, resuming any in-flight scale across failover."""
        store = fleet_autoscaling.AutoscalingStore(directory)
        cordon_store = fleet_warm_standby.CordonStore(directory)
        state_record = store.load()
        fleet_engines = list(fleet_doc.get("engines") or [])

        if state_record.in_flight is not None:
            resumed = await self._resume_in_flight(
                fleet,
                deployment,
                directory,
                fleet_doc,
                state_record,
                store,
                cordon_store,
                open_primary,
            )
            return resumed

        try:
            observed = await fleet_autoscaling.read_primary_view(open_primary)
        except (fleet_actions.FleetError, httpx.HTTPError) as exc:
            return {
                "mode": mode,
                "action": "deferred",
                "outcome": fleet_actions.FAILED,
                "cordonedEngines": len(cordon_store.load()),
                "error": str(exc),
            }
        if observed is None:
            return {
                "mode": mode,
                "action": "no_lease_holder",
                "outcome": fleet_actions.OK,
                "cordonedEngines": len(cordon_store.load()),
                "error": "no router currently holds Lease narwhal-router",
            }
        holder_pod, view = observed
        router_state = view["state"]
        membership = view["membership"]
        generation = int(membership.get("generation") or 0)
        rows = fleet_actions.engine_rows(view)
        active_rows = [
            row
            for row in rows
            if row.get("state") == "active" and not row.get("leaving") and not row.get("draining")
        ]
        active_total = len(active_rows)
        by_iid = {str(e.get("iid")): e for e in fleet_engines if e.get("iid")}
        pinned_total = sum(
            1 for row in active_rows if bool(by_iid.get(str(row["engine"]), {}).get("pin"))
        )
        pinned_prefill = sum(
            1
            for row in active_rows
            if bool(by_iid.get(str(row["engine"]), {}).get("pin")) and row.get("role") == "prefill"
        )
        pinned_decode = sum(
            1
            for row in active_rows
            if bool(by_iid.get(str(row["engine"]), {}).get("pin")) and row.get("role") == "decode"
        )
        min_prefill = int(
            router_state.get("min_prefill")
            or (fleet_doc.get("controller") or {}).get("min_prefill")
            or 1
        )
        min_decode = int(
            router_state.get("min_decode")
            or (fleet_doc.get("controller") or {}).get("min_decode")
            or 1
        )
        cordoned_map = cordon_store.load()
        available_ceiling = active_total + len(cordoned_map) if mode == "warmStandby" else None
        now = self.controller.clock()
        plan, next_since = fleet_autoscaling.plan_scale_step(
            router_state,
            settings,
            active_total=active_total,
            pinned_total=pinned_total,
            pinned_prefill=pinned_prefill,
            pinned_decode=pinned_decode,
            min_prefill=min_prefill,
            min_decode=min_decode,
            now=now,
            tracker=state_record,
            available_ceiling=available_ceiling,
        )
        state_record.scale_down_since = next_since
        state_record.last_generation = generation
        state_record.last_holder = holder_pod

        base_status: dict[str, Any] = {
            "mode": mode,
            "activeEngines": active_total,
            "desiredEngines": plan.desired_total,
            "cordonedEngines": len(cordoned_map),
            "leaseHolder": holder_pod,
            "membershipGeneration": generation,
            "lastAction": plan.action,
        }
        if plan.action in ("hold", "stabilizing"):
            state_record.last_action = plan.action
            store.save(state_record)
            return {
                **base_status,
                "action": plan.action,
                "reason": plan.reason,
                "stabilization_remaining_s": plan.stabilization_remaining_s,
                "outcome": fleet_actions.OK,
                "error": None,
            }

        shape_map = fleet_autoscaling.engine_shapes(fleet_engines)
        if plan.action == "scale_in":
            if mode == "warmStandby":
                return await self._actuate_warm_cordon(
                    deployment,
                    fleet_doc,
                    rows,
                    settings,
                    shape_map=shape_map,
                    min_prefill=min_prefill,
                    min_decode=min_decode,
                    holder_pod=holder_pod,
                    generation=generation,
                    active_total=active_total,
                    desired_total=plan.desired_total,
                    state_record=state_record,
                    store=store,
                    cordon_store=cordon_store,
                    open_primary=open_primary,
                )
            return await self._actuate_statefulset_scale_in(
                deployment,
                fleet_doc,
                rows,
                settings,
                shape_map=shape_map,
                min_prefill=min_prefill,
                min_decode=min_decode,
                holder_pod=holder_pod,
                generation=generation,
                active_total=active_total,
                desired_total=plan.desired_total,
                state_record=state_record,
                store=store,
                open_primary=open_primary,
            )

        if mode == "warmStandby":
            return await self._actuate_warm_restore(
                deployment,
                fleet_doc,
                settings,
                shape_map=shape_map,
                holder_pod=holder_pod,
                generation=generation,
                active_total=active_total,
                desired_total=plan.desired_total,
                state_record=state_record,
                store=store,
                cordon_store=cordon_store,
                open_primary=open_primary,
            )
        return await self._actuate_statefulset_scale_out(
            fleet,
            deployment,
            fleet_doc,
            rows,
            settings,
            holder_pod=holder_pod,
            generation=generation,
            active_total=active_total,
            desired_total=plan.desired_total,
            state_record=state_record,
            store=store,
            open_primary=open_primary,
        )

    async def _actuate_warm_cordon(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        member_rows: Sequence[Mapping[str, Any]],
        settings: spec_autoscaling.AutoscalingSettings,
        *,
        shape_map: Mapping[str, tuple[str, str, str]],
        min_prefill: int,
        min_decode: int,
        holder_pod: str,
        generation: int,
        active_total: int,
        desired_total: int,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        cordon_store: fleet_warm_standby.CordonStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Drain one eligible swing engine, stop its pod to 0 MiB GPU HBM, and record cordon."""
        fleet_engines = list(fleet_doc.get("engines") or [])
        victim = fleet_autoscaling.select_scale_in_victim(
            member_rows,
            fleet_engines,
            swing_shapes=settings.swing_shapes,
            shape_map=shape_map,
            min_prefill=min_prefill,
            min_decode=min_decode,
            prefer_highest_ordinal=False,
        )
        if victim is None:
            state_record.last_action = "hold"
            store.save(state_record)
            return {
                "mode": "warmStandby",
                "action": "hold",
                "reason": "no_eligible_victim",
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordon_store.load()),
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "hold",
                "outcome": fleet_actions.OK,
                "error": None,
            }
        iid = str(victim["iid"])
        role = fleet_warm_standby._engine_role_for(iid, fleet_engines)
        mapped = shape_map.get(iid)
        sts_name = (
            mapped[1] if mapped and mapped[1] else deployment.engine_stages.statefulset_name(role)
        )
        pod_name = mapped[2] if mapped and mapped[2] else deployment.engine_stages.pod_name(role)
        shape = mapped[0] if mapped else ""
        needs_flip = bool(victim.get("needs_replacement_flip", False))
        clean_victim = {k: v for k, v in victim.items() if k != "needs_replacement_flip"}
        op = fleet_autoscaling.InFlightScale(
            direction="scale_in",
            engine=iid,
            role=role,
            mode="warmStandby",
            started_generation=generation,
            started_holder=holder_pod,
            phase="draining",
            pod_name=pod_name,
            statefulset=sts_name,
            shape=shape,
            desired_total=desired_total,
            active_before=active_total,
            engine_entry=clean_victim,
            started_at=fleet_autoscaling.utc_now(),
            replacement_flip=needs_flip,
        )
        state_record.in_flight = op
        store.save(state_record)
        return await self._finish_scale_in(
            deployment,
            fleet_doc,
            op,
            state_record,
            store,
            cordon_store,
            open_primary,
            desired_total=desired_total,
            active_before=active_total,
        )

    async def _actuate_warm_restore(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        settings: spec_autoscaling.AutoscalingSettings,
        *,
        shape_map: Mapping[str, tuple[str, str, str]],
        holder_pod: str,
        generation: int,
        active_total: int,
        desired_total: int,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        cordon_store: fleet_warm_standby.CordonStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Verify live checkpoint digest, restore one cordoned pod, and join the primary."""
        cordoned_list = cordon_store.list()
        allowed = set(settings.swing_shapes)
        selected = next(
            (
                item
                for item in cordoned_list
                if not allowed or shape_map.get(item.iid, ("", "", ""))[0] in allowed
            ),
            None,
        )
        if selected is None:
            state_record.last_action = "hold"
            store.save(state_record)
            return {
                "mode": "warmStandby",
                "action": "hold",
                "reason": "no_cordoned_engines",
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordoned_list),
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "hold",
                "outcome": fleet_actions.OK,
                "error": None,
            }
        expected_tree = str(
            deployment.env.get("NARWHAL_MODEL_TREE_SHA256") or deployment.nodes.pinned_tree() or ""
        )
        if expected_tree and selected.model_tree_sha256 != expected_tree:
            recorded_digest = selected.model_tree_sha256 or "missing"
            cause = (
                f"cordoned checkpoint digest {recorded_digest} differs from "
                f"pinned model_tree_sha256 {expected_tree}"
            )
            return {
                "mode": "warmStandby",
                "action": "restore_refused",
                "engine": selected.iid,
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordoned_list),
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "restore_refused",
                "outcome": fleet_actions.REFUSED,
                "error": cause,
            }
        if not expected_tree and not selected.model_tree_sha256:
            cause = "cordoned checkpoint digest is missing and no model_tree_sha256 is pinned"
            return {
                "mode": "warmStandby",
                "action": "restore_refused",
                "engine": selected.iid,
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordoned_list),
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "restore_refused",
                "outcome": fleet_actions.REFUSED,
                "error": cause,
            }
        pod_name = selected.pod_name or deployment.engine_stages.pod_name(selected.role)
        sts_name = selected.statefulset or deployment.engine_stages.statefulset_name(selected.role)
        op = fleet_autoscaling.InFlightScale(
            direction="scale_out",
            engine=selected.iid,
            role=selected.role,
            mode="warmStandby",
            started_generation=generation,
            started_holder=holder_pod,
            phase="starting",
            pod_name=pod_name,
            statefulset=sts_name,
            shape=shape_map.get(selected.iid, ("", sts_name, pod_name))[0],
            desired_total=desired_total,
            active_before=active_total,
            engine_entry=dict(selected.engine_entry),
            started_at=fleet_autoscaling.utc_now(),
        )
        state_record.in_flight = op
        store.save(state_record)
        return await self._finish_scale_out(
            deployment,
            op,
            state_record,
            store,
            cordon_store,
            open_primary,
            desired_total=desired_total,
            active_before=active_total,
        )

    async def _actuate_statefulset_scale_in(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        member_rows: Sequence[Mapping[str, Any]],
        settings: spec_autoscaling.AutoscalingSettings,
        *,
        shape_map: Mapping[str, tuple[str, str, str]],
        min_prefill: int,
        min_decode: int,
        holder_pod: str,
        generation: int,
        active_total: int,
        desired_total: int,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Drain highest-ordinal swing pod on Lease holder and scale down its StatefulSet."""
        fleet_engines = list(fleet_doc.get("engines") or [])
        cluster = deployment.cluster()
        sts_list = self._swing_statefulsets(
            cluster, deployment, settings.swing_shapes, fleet_engines
        )
        allowed_sts = {str(sts["metadata"]["name"]): sts for sts in sts_list}
        enriched_shapes = dict(shape_map)
        allowed_shape_names = sorted({_statefulset_shape(sts) for sts in allowed_sts.values()})
        for row in member_rows:
            iid = str(row["engine"])
            role = fleet_warm_standby._engine_role_for(iid, fleet_engines)
            mapped = shape_map.get(iid)
            sts_name = (
                mapped[1]
                if mapped and mapped[1]
                else self._statefulset_for_ordinal(
                    allowed_sts.values(), fleet_autoscaling.engine_ordinal(iid)
                )
                or deployment.engine_stages.statefulset_name(role)
            )
            if sts_name in allowed_sts:
                ordinal = fleet_autoscaling.engine_ordinal(iid)
                pod_name = mapped[2] if mapped and mapped[2] else f"{sts_name}-{ordinal}"
                enriched_shapes[iid] = (
                    _statefulset_shape(allowed_sts[sts_name]),
                    sts_name,
                    pod_name,
                )
        tail_iids: set[str] = set()
        for sts in allowed_sts.values():
            replicas = int((sts.get("spec") or {}).get("replicas") or 0)
            if replicas <= 0:
                continue
            tail_ordinal = _statefulset_ordinal_start(sts) + replicas - 1
            tail_iids.add(f"n{tail_ordinal}")
        victim = fleet_autoscaling.select_scale_in_victim(
            member_rows,
            fleet_engines,
            swing_shapes=tuple(allowed_shape_names),
            shape_map=enriched_shapes,
            min_prefill=min_prefill,
            min_decode=min_decode,
            prefer_highest_ordinal=True,
            allowed_iids=tail_iids,
        )
        if victim is None:
            state_record.last_action = "hold"
            store.save(state_record)
            return {
                "mode": "statefulSet",
                "action": "hold",
                "reason": "no_eligible_victim",
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": 0,
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "hold",
                "outcome": fleet_actions.OK,
                "error": None,
            }
        iid = str(victim["iid"])
        role = fleet_warm_standby._engine_role_for(iid, fleet_engines)
        _, sts_name, pod_name = enriched_shapes[iid]
        sts = allowed_sts[sts_name]
        current_replicas = int((sts.get("spec") or {}).get("replicas") or 0)
        target_replicas = max(0, current_replicas - 1)
        needs_flip = bool(victim.get("needs_replacement_flip", False))
        clean_victim = {k: v for k, v in victim.items() if k != "needs_replacement_flip"}
        op = fleet_autoscaling.InFlightScale(
            direction="scale_in",
            engine=iid,
            role=role,
            mode="statefulSet",
            started_generation=generation,
            started_holder=holder_pod,
            phase="draining",
            pod_name=pod_name,
            statefulset=sts_name,
            shape=_statefulset_shape(sts),
            target_replicas=target_replicas,
            desired_total=desired_total,
            active_before=active_total,
            engine_entry=clean_victim,
            started_at=fleet_autoscaling.utc_now(),
            replacement_flip=needs_flip,
        )
        state_record.in_flight = op
        store.save(state_record)
        return await self._finish_scale_in(
            deployment,
            fleet_doc,
            op,
            state_record,
            store,
            fleet_warm_standby.CordonStore(deployment.directory),
            open_primary,
            desired_total=desired_total,
            active_before=active_total,
        )

    async def _actuate_statefulset_scale_out(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        member_rows: Sequence[Mapping[str, Any]],
        settings: spec_autoscaling.AutoscalingSettings,
        *,
        holder_pod: str,
        generation: int,
        active_total: int,
        desired_total: int,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Increment one swing StatefulSet's replicas, verify startup records, and join."""
        fleet_engines = list(fleet_doc.get("engines") or [])
        cluster = deployment.cluster()
        sts_list = self._swing_statefulsets(
            cluster, deployment, settings.swing_shapes, fleet_engines
        )
        if not sts_list:
            state_record.last_action = "hold"
            store.save(state_record)
            return {
                "mode": "statefulSet",
                "action": "hold",
                "reason": "no_swing_statefulset",
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": 0,
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "hold",
                "outcome": fleet_actions.OK,
                "error": None,
            }
        active_ordinals = {
            fleet_autoscaling.engine_ordinal(str(row["engine"])) for row in member_rows
        }
        chosen: tuple[dict[str, Any], int, str] | None = None
        for candidate in sts_list:
            cand_name = str(candidate["metadata"]["name"])
            cand_replicas = int((candidate.get("spec") or {}).get("replicas") or 0)
            cand_start = _statefulset_ordinal_start(candidate)
            cand_ordinal = cand_start + cand_replicas
            if cand_ordinal in active_ordinals:
                continue
            cand_pod = f"{cand_name}-{cand_ordinal}"
            prepared = _statefulset_prepared_pods(candidate)
            if prepared is not None and cand_pod not in prepared:
                continue
            chosen = (candidate, cand_ordinal, cand_pod)
            break
        if chosen is None:
            state_record.last_action = "hold"
            store.save(state_record)
            return {
                "mode": "statefulSet",
                "action": "hold",
                "reason": "no_prepared_swing_slot",
                "activeEngines": active_total,
                "desiredEngines": desired_total,
                "cordonedEngines": 0,
                "leaseHolder": holder_pod,
                "membershipGeneration": generation,
                "lastAction": "hold",
                "outcome": fleet_actions.OK,
                "error": None,
            }
        sts, next_ordinal, pod_name = chosen
        sts_name = str(sts["metadata"]["name"])
        shape = _statefulset_shape(sts)
        current_replicas = int((sts.get("spec") or {}).get("replicas") or 0)
        iid = f"n{next_ordinal}"
        role = f"engine-{next_ordinal}"
        entry = self._engine_entry_for_ordinal(
            fleet, deployment, fleet_doc, sts_name, pod_name, next_ordinal
        )
        op = fleet_autoscaling.InFlightScale(
            direction="scale_out",
            engine=iid,
            role=role,
            mode="statefulSet",
            started_generation=generation,
            started_holder=holder_pod,
            phase="starting",
            pod_name=pod_name,
            statefulset=sts_name,
            shape=shape,
            target_replicas=current_replicas + 1,
            desired_total=desired_total,
            active_before=active_total,
            engine_entry=entry,
            started_at=fleet_autoscaling.utc_now(),
        )
        state_record.in_flight = op
        store.save(state_record)
        return await self._finish_scale_out(
            deployment,
            op,
            state_record,
            store,
            fleet_warm_standby.CordonStore(deployment.directory),
            open_primary,
            desired_total=desired_total,
            active_before=active_total,
        )

    async def _resume_in_flight(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        fleet_doc: Mapping[str, Any],
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        cordon_store: fleet_warm_standby.CordonStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
    ) -> dict[str, Any]:
        """Resume a persisted scale operation across controller retry or router Lease failover."""
        _ = (fleet, directory)
        op = state_record.in_flight
        assert op is not None
        desired_total = op.desired_total or 0
        active_before = op.active_before or 0
        if op.direction == "scale_in":
            return await self._finish_scale_in(
                deployment,
                fleet_doc,
                op,
                state_record,
                store,
                cordon_store,
                open_primary,
                desired_total=desired_total,
                active_before=active_before,
            )
        return await self._finish_scale_out(
            deployment,
            op,
            state_record,
            store,
            cordon_store,
            open_primary,
            desired_total=desired_total,
            active_before=active_before,
        )

    async def _finish_scale_in(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        op: fleet_autoscaling.InFlightScale,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        cordon_store: fleet_warm_standby.CordonStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
        *,
        desired_total: int,
        active_before: int,
    ) -> dict[str, Any]:
        """Complete failover-safe router removal and stop the pod or decrement the StatefulSet."""
        removed = await fleet_autoscaling.failover_safe_remove(
            open_primary,
            op.engine,
            started_generation=op.started_generation,
            started_holder=op.started_holder,
            timeout_s=self._scale_timeout_s,
            poll_s=self._poll_s,
            replacement_flip=op.replacement_flip,
        )
        if removed.get("outcome") != fleet_actions.OK or not removed.get("left"):
            state_record.in_flight = None
            store.save(state_record)
            return {
                "mode": op.mode,
                "action": "scale_in",
                "engine": op.engine,
                "activeEngines": active_before,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordon_store.load()),
                "leaseHolder": removed.get("holder") or op.started_holder,
                "membershipGeneration": int(removed.get("generation") or op.started_generation),
                "failover_detected": bool(removed.get("failover_detected")),
                "lastAction": "scale_in_failed",
                "outcome": str(removed.get("outcome") or fleet_actions.FAILED),
                "error": removed.get("error"),
            }

        state_record.in_flight = fleet_autoscaling.InFlightScale(
            **{**op.to_dict(), "phase": "stopping"}
        )
        store.save(state_record)

        try:
            cluster = deployment.cluster()
            if op.mode == "warmStandby":
                self._stop_pod_for_cordon(deployment, cluster, op, cordon_store, fleet_doc)
                action_label = "cordon"
            else:
                if op.statefulset and op.target_replicas is not None:
                    sts = cluster.get(STATEFUL_SET, op.statefulset)
                    if sts is not None and deployment.controls(cluster, sts):
                        cluster.patch(
                            STATEFUL_SET,
                            op.statefulset,
                            [
                                {
                                    "op": "replace",
                                    "path": "/spec/replicas",
                                    "value": op.target_replicas,
                                }
                            ],
                        )
                action_label = "scale_in"
        except (TimeoutError, KubernetesError, RuntimeError, OSError, ValueError) as exc:
            state_record.in_flight = None
            store.save(state_record)
            return {
                "mode": op.mode,
                "action": "cordon" if op.mode == "warmStandby" else "scale_in",
                "engine": op.engine,
                "activeEngines": int(
                    removed["active_engines"]
                    if isinstance(removed.get("active_engines"), int)
                    else max(0, active_before - 1)
                ),
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordon_store.load()),
                "leaseHolder": str(removed.get("holder") or op.started_holder),
                "membershipGeneration": int(removed.get("generation") or op.started_generation),
                "failover_detected": bool(removed.get("failover_detected")),
                "lastAction": "scale_in_failed",
                "outcome": fleet_actions.FAILED,
                "error": str(exc),
            }

        now_iso = fleet_autoscaling.utc_now()
        state_record.in_flight = None
        state_record.scale_down_since = None
        state_record.last_action = action_label
        state_record.last_action_time = now_iso
        state_record.last_generation = int(removed.get("generation") or op.started_generation)
        state_record.last_holder = str(removed.get("holder") or op.started_holder)
        store.save(state_record)
        active_after = (
            int(removed["active_engines"])
            if isinstance(removed.get("active_engines"), int)
            else (max(0, active_before - 1) if active_before else 0)
        )
        effective_desired = desired_total or active_after
        return {
            "mode": op.mode,
            "action": action_label,
            "engine": op.engine,
            "pod": op.pod_name,
            "statefulset": op.statefulset,
            "activeEngines": active_after,
            "desiredEngines": effective_desired,
            "cordonedEngines": len(cordon_store.load()),
            "leaseHolder": state_record.last_holder,
            "membershipGeneration": state_record.last_generation,
            "failover_detected": bool(removed.get("failover_detected")),
            "lastAction": action_label,
            "lastActionTime": now_iso,
            "outcome": fleet_actions.OK,
            "error": None,
        }

    async def _finish_scale_out(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        op: fleet_autoscaling.InFlightScale,
        state_record: fleet_autoscaling.AutoscalingState,
        store: fleet_autoscaling.AutoscalingStore,
        cordon_store: fleet_warm_standby.CordonStore,
        open_primary: fleet_autoscaling.PrimaryResolver,
        *,
        desired_total: int,
        active_before: int,
    ) -> dict[str, Any]:
        """Start, live-verify, annotate, await engine+sidecar ready, and join on primary."""
        cluster = deployment.cluster()
        if op.phase == "starting":
            expected_tree = str(
                deployment.env.get("NARWHAL_MODEL_TREE_SHA256")
                or deployment.nodes.pinned_tree()
                or ""
            )
            cordoned_entry = cordon_store.get(op.engine)
            pinned_tree = expected_tree or (
                cordoned_entry.model_tree_sha256 if cordoned_entry is not None else ""
            )
            try:
                if op.mode == "warmStandby":
                    live = deployment.engine_stages.restore_pod(
                        op.role,
                        expected_tree=pinned_tree,
                        nonce=f"autoscale-{op.started_generation}",
                    )
                    observed_tree = str((live or {}).get("model_tree_sha256") or "")
                    if pinned_tree and observed_tree != pinned_tree:
                        raise ValueError(
                            f"live pod checkpoint digest {observed_tree or 'missing'} differs "
                            f"from pinned model_tree_sha256 {pinned_tree}"
                        )
                else:
                    if op.statefulset:
                        sts = cluster.get(STATEFUL_SET, op.statefulset)
                        if sts is not None and deployment.controls(cluster, sts):
                            current = int((sts.get("spec") or {}).get("replicas") or 0)
                            ordinal_start = _statefulset_ordinal_start(sts)
                            needed = op.target_replicas
                            if needed is None:
                                needed = max(
                                    current,
                                    fleet_autoscaling.engine_ordinal(op.engine) - ordinal_start + 1,
                                )
                            if current < needed:
                                cluster.patch(
                                    STATEFUL_SET,
                                    op.statefulset,
                                    [{"op": "replace", "path": "/spec/replicas", "value": needed}],
                                )
                    att_url = str(op.engine_entry.get("attestation_url") or "")
                    att_port = urlsplit(att_url).port if att_url else None
                    deployment.engine_stages.verify_scaled_pod(
                        op.role,
                        op.pod_name,
                        sts_name=op.statefulset,
                        attestation_port=att_port,
                        expected_tree=expected_tree,
                        nonce=f"autoscale-{op.started_generation}",
                        timeout_s=self._pod_ready_timeout_s,
                        poll_s=self._poll_s,
                    )
            except ValueError as exc:
                state_record.in_flight = None
                store.save(state_record)
                action = "restore_refused" if op.mode == "warmStandby" else "scale_out"
                return {
                    "mode": op.mode,
                    "action": action,
                    "engine": op.engine,
                    "activeEngines": active_before,
                    "desiredEngines": desired_total,
                    "cordonedEngines": len(cordon_store.load()),
                    "leaseHolder": op.started_holder,
                    "membershipGeneration": op.started_generation,
                    "lastAction": "restore_refused"
                    if op.mode == "warmStandby"
                    else "scale_out_failed",
                    "outcome": fleet_actions.REFUSED,
                    "error": str(exc),
                }
            except (
                TimeoutError,
                KubernetesError,
                RuntimeError,
                OSError,
                KeyError,
                kubernetes_jobs.GateFailed,
                kubernetes_placement.NodeLost,
            ) as exc:
                state_record.in_flight = None
                store.save(state_record)
                return {
                    "mode": op.mode,
                    "action": "restore" if op.mode == "warmStandby" else "scale_out",
                    "engine": op.engine,
                    "activeEngines": active_before,
                    "desiredEngines": desired_total,
                    "cordonedEngines": len(cordon_store.load()),
                    "leaseHolder": op.started_holder,
                    "membershipGeneration": op.started_generation,
                    "lastAction": "scale_out_failed",
                    "outcome": fleet_actions.FAILED,
                    "error": str(exc),
                }
            state_record.in_flight = fleet_autoscaling.InFlightScale(
                **{**op.to_dict(), "phase": "joining"}
            )
            store.save(state_record)

        joined = await fleet_autoscaling.failover_safe_join(
            open_primary,
            op.engine_entry,
            started_generation=op.started_generation,
            started_holder=op.started_holder,
            timeout_s=self._scale_timeout_s,
            poll_s=self._poll_s,
        )
        if joined.get("outcome") != fleet_actions.OK or not joined.get("joined"):
            state_record.in_flight = None
            store.save(state_record)
            return {
                "mode": op.mode,
                "action": "restore" if op.mode == "warmStandby" else "scale_out",
                "engine": op.engine,
                "activeEngines": active_before,
                "desiredEngines": desired_total,
                "cordonedEngines": len(cordon_store.load()),
                "leaseHolder": joined.get("holder") or op.started_holder,
                "membershipGeneration": int(joined.get("generation") or op.started_generation),
                "failover_detected": bool(joined.get("failover_detected")),
                "lastAction": "scale_out_failed",
                "outcome": str(joined.get("outcome") or fleet_actions.FAILED),
                "error": joined.get("error"),
            }

        if op.mode == "warmStandby":
            cordon_store.remove(op.engine)
            action_label = "restore"
        else:
            action_label = "scale_out"

        now_iso = fleet_autoscaling.utc_now()
        state_record.in_flight = None
        state_record.scale_down_since = None
        state_record.last_action = action_label
        state_record.last_action_time = now_iso
        state_record.last_generation = int(joined.get("generation") or op.started_generation)
        state_record.last_holder = str(joined.get("holder") or op.started_holder)
        store.save(state_record)
        active_after = (
            int(joined["active_engines"])
            if isinstance(joined.get("active_engines"), int)
            else (active_before + 1 if active_before else 1)
        )
        effective_desired = desired_total or active_after
        return {
            "mode": op.mode,
            "action": action_label,
            "engine": op.engine,
            "pod": op.pod_name,
            "statefulset": op.statefulset,
            "activeEngines": active_after,
            "desiredEngines": effective_desired,
            "cordonedEngines": len(cordon_store.load()),
            "leaseHolder": state_record.last_holder,
            "membershipGeneration": state_record.last_generation,
            "failover_detected": bool(joined.get("failover_detected")),
            "lastAction": action_label,
            "lastActionTime": now_iso,
            "outcome": fleet_actions.OK,
            "error": None,
        }

    def _stop_pod_for_cordon(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        cluster: Any,
        op: fleet_autoscaling.InFlightScale,
        cordon_store: fleet_warm_standby.CordonStore,
        fleet_doc: Mapping[str, Any],
    ) -> None:
        """Delete a drained engine pod to release GPU HBM and record it in `CordonStore`."""
        fleet_engines = list(fleet_doc.get("engines") or [])
        existing_cordoned = set(cordon_store.load()) | {op.engine}
        sts_members = {
            str(entry["iid"])
            for entry in fleet_engines
            if entry.get("iid")
            and deployment.engine_stages.statefulset_name(
                fleet_warm_standby._engine_role_for(str(entry["iid"]), fleet_engines)
            )
            == op.statefulset
        }
        if op.statefulset and sts_members and sts_members.issubset(existing_cordoned):
            sts = cluster.get(STATEFUL_SET, op.statefulset)
            if sts is not None and deployment.controls(cluster, sts):
                cluster.patch(
                    STATEFUL_SET,
                    op.statefulset,
                    [{"op": "replace", "path": "/spec/replicas", "value": 0}],
                )
        pod = cluster.get(POD, op.pod_name)
        if pod is not None and deployment.controls(cluster, pod):
            deployment.remove(cluster, POD, op.pod_name)
        tree_sha = str(
            deployment.env.get("NARWHAL_MODEL_TREE_SHA256") or deployment.nodes.pinned_tree() or ""
        )
        profile_path = str((fleet_doc.get("profiles") or {}).get("path") or "")
        calibration_path = str(
            (fleet_doc.get("engine") or {}).get("first_token_calibration_path") or ""
        )
        node_name = str(op.engine_entry.get("node") or "")
        if not node_name:
            try:
                node_name = deployment.node(op.role)
            except KeyError:
                node_name = ""
        cordon_store.record(
            fleet_warm_standby.CordonedEngine(
                iid=op.engine,
                role=op.role,
                node=node_name,
                cordoned_at=fleet_autoscaling.utc_now(),
                model_tree_sha256=tree_sha,
                profile_path=profile_path,
                calibration_path=calibration_path,
                engine_entry=dict(op.engine_entry),
                pod_name=op.pod_name,
                statefulset=op.statefulset,
                gpu_footprint_mib=0,
            )
        )

    def _swing_statefulsets(
        self,
        cluster: Any,
        deployment: kubernetes_target.KubernetesDeployment,
        swing_shapes: Sequence[str],
        fleet_engines: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return fleet-owned engine StatefulSets eligible for swing scaling."""
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        live_sets = [
            sts
            for sts in cluster.list(STATEFUL_SET, component)
            if deployment.controls(cluster, sts)
        ]
        shape_map = fleet_autoscaling.engine_shapes(fleet_engines)
        pinned_by_sts: dict[str, list[bool]] = {}
        parallel_by_sts: dict[str, set[tuple[int, int, bool, bool, int]]] = {}
        for entry in fleet_engines:
            iid = str(entry.get("iid") or "")
            if not iid:
                continue
            role = fleet_warm_standby._engine_role_for(iid, fleet_engines)
            mapped = shape_map.get(iid)
            sts_name = (
                mapped[1]
                if mapped and mapped[1]
                else deployment.engine_stages.statefulset_name(role)
            )
            pinned_by_sts.setdefault(sts_name, []).append(bool(entry.get("pin")))
            if (pshape := _hardware_parallel_shape(entry)) is not None:
                parallel_by_sts.setdefault(sts_name, set()).add(pshape)

        allowed_shapes = set(swing_shapes)
        eligible: list[dict[str, Any]] = []
        for sts in live_sets:
            name = str((sts.get("metadata") or {}).get("name") or "")
            pins = pinned_by_sts.get(name, [])
            if pins and any(pins):
                continue
            if len(parallel_by_sts.get(name, set())) > 1:
                continue
            shape = _statefulset_shape(sts)
            if allowed_shapes and shape not in allowed_shapes:
                continue
            eligible.append(sts)
        eligible.sort(key=lambda item: str((item.get("metadata") or {}).get("name") or ""))
        return eligible

    @staticmethod
    def _statefulset_for_ordinal(
        statefulsets: Sequence[Mapping[str, Any]] | Any, ordinal: int
    ) -> str | None:
        """Return the StatefulSet whose active ordinal range contains `ordinal`, or None."""
        for sts in statefulsets:
            start = _statefulset_ordinal_start(sts)
            replicas = int((sts.get("spec") or {}).get("replicas") or 0)
            if start <= ordinal < start + replicas:
                return str((sts.get("metadata") or {}).get("name") or "")
        return None

    def _engine_entry_for_ordinal(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        fleet_doc: Mapping[str, Any],
        sts_name: str,
        pod_name: str,
        ordinal: int,
    ) -> dict[str, Any]:
        """Build or reuse the router `EngineSpec` entry for `pod_name` at `ordinal`."""
        iid = f"n{ordinal}"
        fleet_engines = list(fleet_doc.get("engines") or [])
        for existing in fleet_engines:
            if str(existing.get("iid")) == iid:
                return dict(existing)
        engines_spec = fleets.spec(fleet).get("engines") or {}
        ports = spec_fleet_env.node_ports(engines_spec, ordinal)
        host = f"{pod_name}.{fleet_resource.ENGINE_SERVICE}.{self.controller.namespace}.svc"
        entry: dict[str, Any] = {
            "iid": iid,
            "url": f"http://{host}:{ports['engine']}",
            "attestation_url": f"http://{host}:{ports['attestation']}{fleet_resource.ATTESTATION_PATH}",
            "role": "decode",
        }
        siblings: list[Mapping[str, Any]] = []
        for sibling in fleet_engines:
            sib_iid = str(sibling.get("iid") or "")
            if not sib_iid:
                continue
            sib_role = fleet_warm_standby._engine_role_for(sib_iid, fleet_engines)
            if deployment.engine_stages.statefulset_name(sib_role) == sts_name:
                siblings.append(sibling)
        unpinned_siblings = [s for s in siblings if not s.get("pin")]
        chosen_siblings = unpinned_siblings or siblings
        if chosen_siblings:
            template = chosen_siblings[-1]
            if isinstance(template.get("hardware"), Mapping):
                entry["hardware"] = dict(template["hardware"])
        return entry

    def _publish_status(self, fleet: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        """Patch `status.autoscaling` on `fleet` when reconciliation produced status fields."""
        uid = fleets.uid(fleet)
        if "mode" not in result:
            return
        payload: dict[str, Any] = {
            "mode": str(result["mode"]),
            "activeEngines": int(result.get("activeEngines") or 0),
            "desiredEngines": int(result.get("desiredEngines") or 0),
            "cordonedEngines": int(result.get("cordonedEngines") or 0),
            "lastAction": str(result.get("lastAction") or result.get("action") or "hold"),
        }
        if result.get("leaseHolder"):
            payload["leaseHolder"] = str(result["leaseHolder"])
        if result.get("membershipGeneration") is not None:
            payload["membershipGeneration"] = int(result["membershipGeneration"])
        if result.get("lastActionTime"):
            payload["lastActionTime"] = str(result["lastActionTime"])
        if result.get("error"):
            payload["error"] = passes.message(str(result["error"]))

        with self.controller.status_lock:
            if self._status.get(uid) == payload:
                return
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            operations: list[dict[str, Any]] = [
                {"op": "test", "path": "/metadata/uid", "value": uid}
            ]
            if self.controller.written.get(uid) or status:
                operations.append({"op": "add", "path": "/status/autoscaling", "value": payload})
            else:
                operations.append(
                    {"op": "add", "path": "/status", "value": {"autoscaling": payload}}
                )
            try:
                written = self.controller.writer.patch(
                    FLEET, fleet["metadata"]["name"], operations, status=True
                )
            except NotFound:
                return
            except (KubernetesError, ValueError) as exc:
                log.log.warning("autoscaling status not written: %s", exc)
                return
            self._status[uid] = payload
            self.controller.written[uid] = dict(written.get("status") or {})

    def autoscaling_work(self, stop: threading.Event) -> None:
        """Run the background autoscaling reconciliation loop until `stop` is set."""
        while not stop.wait(controller_module.WORK_WAIT_SECONDS):
            try:
                self.reconcile_once()
            except Exception:
                log.log.exception("controller autoscaler worker failed")
                time.sleep(controller_module.RETRY_SECONDS)
