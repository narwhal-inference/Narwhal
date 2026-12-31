"""Tests for the Kubernetes membership-only autoscaling reconciler and Lease failover."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.controller import autoscaling as k8s_autoscaling
from narwhal.deployment.kubernetes.controller import runs as controller_runs
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.fleet import actions as fleet_actions
from narwhal.fleet import autoscaling as fleet_autoscaling
from narwhal.fleet import warm_standby as fleet_warm_standby
from narwhal.fleet.routers import RouterClient
from narwhal.runtime.kubernetes_api import LEASE, NODE, POD, STATEFUL_SET

from .conftest import (
    ENGINE_IMAGE,
    FLEET_UID,
    GPU,
    NAMESPACE,
    OWNER,
    TREE,
    FakeApi,
    add_stage,
    ready_node,
    status,
)


def _make_router_client(
    holder: k8s_autoscaling.RouterLeaseHolder, shared: dict[str, Any]
) -> RouterClient:
    """Build a real `RouterClient` backed by an `httpx.MockTransport` over shared state."""
    pod = holder.pod

    def handler(request: httpx.Request) -> httpx.Response:
        if pod in shared.get("down", set()):
            raise httpx.ConnectError(f"{pod} connection reset", request=request)
        path = request.url.path
        shared.setdefault("calls", []).append((pod, request.method, path))
        if request.method == "GET" and path == "/narwhal/state":
            pools: dict[str, list[str]] = {"prefill": [], "decode": []}
            for row in shared["rows"]:
                pools.setdefault(str(row["role"]), []).append(str(row["engine"]))
            return httpx.Response(
                200,
                json={
                    **shared["state"],
                    "pools": pools,
                    "draining": [row["engine"] for row in shared["rows"] if row.get("draining")],
                },
            )
        if request.method == "GET" and path == "/narwhal/lifecycle":
            return httpx.Response(
                200,
                json={
                    "engines": {
                        row["engine"]: {
                            "state": row["state"],
                            "accepts_new": row["state"] == "active",
                        }
                        for row in shared["rows"]
                    }
                },
            )
        if request.method == "GET" and path == "/narwhal/engines":
            if pod == "router-1" and shared.get("complete_drain_on_standby"):
                shared["complete_drain_on_standby"] = False
                shared["rows"] = [row for row in shared["rows"] if not row.get("draining")]
                shared["generation"] += 1
            return httpx.Response(
                200,
                json={
                    "generation": shared["generation"],
                    "engines": [
                        {"iid": row["engine"], "role": row["role"]} for row in shared["rows"]
                    ],
                    "leaving": [row["engine"] for row in shared["rows"] if row.get("leaving")],
                },
            )
        if request.method == "DELETE" and path.startswith("/narwhal/engines/"):
            iid = path.rsplit("/", 1)[-1]
            if shared.get("fail_primary_after_delete") and pod == "router-0":
                shared["fail_primary_after_delete"] = False
                shared.setdefault("down", set()).add("router-0")
                for row in shared["rows"]:
                    if row["engine"] == iid:
                        row["leaving"] = True
                        row["draining"] = True
                        row["state"] = "draining"
                shared["generation"] += 1
                shared["complete_drain_on_standby"] = True
                shared["switch_lease"]("router-1", transitions=2)
                return httpx.Response(202, json={"status": "draining", "engine": iid})
            shared["rows"] = [row for row in shared["rows"] if row["engine"] != iid]
            shared["generation"] += 1
            return httpx.Response(
                200,
                json={
                    "status": "removed",
                    "engine": iid,
                    "generation": shared["generation"],
                    "engines": [
                        {"iid": row["engine"], "role": row["role"]} for row in shared["rows"]
                    ],
                    "leaving": [row["engine"] for row in shared["rows"] if row.get("leaving")],
                },
            )
        if request.method == "POST" and path == "/narwhal/engines":
            body = json.loads(request.content.decode("utf-8"))
            iid = str(body["iid"])
            if shared.get("fail_primary_on_join") and pod == "router-0":
                shared["fail_primary_on_join"] = False
                shared.setdefault("down", set()).add("router-0")
                shared["switch_lease"]("router-1", transitions=2)
                raise httpx.ReadError("router-0 killed during join", request=request)
            if not any(row["engine"] == iid for row in shared["rows"]):
                shared["rows"].append(
                    {
                        "engine": iid,
                        "role": body.get("role", "decode"),
                        "state": "active",
                        "leaving": False,
                        "draining": False,
                    }
                )
            shared["generation"] += 1
            return httpx.Response(200, json={"status": "joined", "engine": iid})
        raise AssertionError(f"unexpected {request.method} {path}")

    return RouterClient(
        [holder.url],
        timeout_s=5.0,
        retry_s=0.01,
        transport=httpx.MockTransport(handler),
    )


def _put_lease(api: FakeApi, holder_pod: str | None, transitions: int = 1) -> None:
    spec: dict[str, Any] = {"leaseTransitions": transitions}
    if holder_pod is not None:
        spec["holderIdentity"] = f"{holder_pod}:00000000-0000-4000-8000-000000000001"
    api.put(
        LEASE,
        {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {"name": kubernetes_objects.ROUTER_LEASE, "namespace": NAMESPACE},
            "spec": spec,
        },
    )


def _put_sts(
    api: FakeApi,
    name: str,
    group: str,
    *,
    replicas: int,
    ordinal_start: int,
    gpus: int,
) -> None:
    api.put(
        STATEFUL_SET,
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {
                "name": name,
                "namespace": NAMESPACE,
                "labels": {
                    **kubernetes_objects.labels(kubernetes_objects.ENGINE),
                    kubernetes_objects.ENGINE_GROUP_LABEL: group,
                },
                "ownerReferences": [OWNER],
            },
            "spec": {
                "replicas": replicas,
                "ordinals": {"start": ordinal_start},
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "engine", "resources": {"limits": {GPU: str(gpus)}}}
                        ]
                    }
                },
            },
        },
    )


def _put_engine_pod(
    api: FakeApi,
    name: str,
    *,
    node: str = "gpu-b",
    ready: bool = True,
    gated: bool = False,
) -> None:
    spec: dict[str, Any] = {"nodeName": node}
    if gated:
        spec["schedulingGates"] = [{"name": fleet_resource.PLACEMENT_GATE}]
    api.put(
        POD,
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": name,
                "namespace": NAMESPACE,
                "labels": kubernetes_objects.labels(kubernetes_objects.ENGINE),
                "ownerReferences": [OWNER],
            },
            "spec": spec,
            "status": {
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                "containerStatuses": [{"name": "engine", "ready": ready}],
            },
        },
    )


def _seed_serving_fleet(
    api: FakeApi,
    state: Path,
    settings: Any,
    *,
    warm_standby: bool = False,
    stabilization_s: str = "300.0",
    swing_shapes: list[str] | None = None,
) -> tuple[dict[str, Any], Path]:
    api.put(NODE, ready_node("gpu-a", gpus="4"))
    api.put(NODE, ready_node("gpu-b", gpus="6"))
    engines_spec: dict[str, Any] = {
        "image": ENGINE_IMAGE,
        "model": {"name": "served-model", "treeSha256": TREE},
        "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
        "resources": {"gpu": GPU},
        "nodes": [
            {"node": "gpu-a", "gpus": 4, "pin": True},
            {"node": "gpu-b", "gpus": 2},
            {"node": "gpu-b", "gpus": 2},
        ],
    }
    if warm_standby:
        engines_spec["warmStandby"] = {
            "enabled": True,
            "sizeLimit": "96Gi",
            "minHostRamReserveGib": 32,
        }
    autoscaling_spec: dict[str, Any] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "targetUtilization": "0.75",
        "scaleDownStabilizationS": stabilization_s,
        "pollIntervalS": "5.0",
    }
    if swing_shapes is not None:
        autoscaling_spec["swingShapes"] = swing_shapes
    fleet_obj = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": NAMESPACE, "uid": FLEET_UID, "generation": 1},
        "spec": {
            "engines": engines_spec,
            "controller": {"minPrefill": 1, "minDecode": 1},
            "autoscaling": autoscaling_spec,
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
        },
    }
    api.put(FLEET, fleet_obj)

    run_dir = controller_runs.run_directory(state, NAMESPACE, FLEET_UID)
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = rollout.settings_env(fleet_obj, settings.values)
    deployment = KubernetesDeployment(
        run_dir,
        env,
        cluster=lambda e, logs: ApiCluster(api),  # type: ignore[arg-type]
    )
    deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")
    add_stage(run_dir, "router-start")
    limits_dir = add_stage(run_dir, "fleet-limits")
    fleet_doc = {
        "model": "served-model",
        "controller": {"min_prefill": 1, "min_decode": 1},
        "profiles": {"path": "/narwhal-state/profiles.json"},
        "engine": {"first_token_calibration_path": "/narwhal-state/calibration.json"},
        "engines": [
            {
                "iid": "n1",
                "url": f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:8001",
                "attestation_url": f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:9001/v1/attestation",
                "role": "prefill",
                "pin": True,
                "node": "gpu-a",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n2",
                "url": f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:8002",
                "attestation_url": f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:9002/v1/attestation",
                "role": "decode",
                "node": "gpu-b",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
            },
            {
                "iid": "n3",
                "url": f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003",
                "attestation_url": f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:9003/v1/attestation",
                "role": "decode",
                "node": "gpu-b",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
            },
        ],
    }
    (limits_dir / "fleet.json").write_text(json.dumps(fleet_doc), encoding="utf-8")
    _put_sts(api, "engine-gpu4", "gpu4", replicas=1, ordinal_start=1, gpus=4)
    _put_sts(api, "engine-gpu2", "gpu2", replicas=2, ordinal_start=2, gpus=2)
    _put_engine_pod(api, "engine-gpu4-1", node="gpu-a")
    _put_engine_pod(api, "engine-gpu2-2", node="gpu-b")
    _put_engine_pod(api, "engine-gpu2-3", node="gpu-b")
    return fleet_obj, run_dir


def _rows(*entries: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {"engine": iid, "role": role, "state": "active", "leaving": False, "draining": False}
        for iid, role in entries
    ]


def test_resolve_router_lease_extracts_holder_and_rejects_empty():
    assert k8s_autoscaling.resolve_router_lease(None, namespace=NAMESPACE) is None
    assert k8s_autoscaling.resolve_router_lease({"spec": {}}, namespace=NAMESPACE) is None
    holder = k8s_autoscaling.resolve_router_lease(
        {"spec": {"holderIdentity": "router-1:abc", "leaseTransitions": 4}},
        namespace=NAMESPACE,
    )
    assert holder is not None
    assert holder.pod == "router-1"
    assert holder.epoch == 4
    assert holder.url == f"http://router-1.routers.{NAMESPACE}.svc.cluster.local:8000"


def test_autoscaler_requires_lease_holder_and_talks_only_to_active_holder(
    api, state, settings, make_controller
):
    fleet_obj, _ = _seed_serving_fleet(api, state, settings)
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 3,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 3},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
    )

    no_lease = scaler.reconcile_fleet(fleet_obj)
    assert no_lease["action"] == "no_lease_holder"
    assert shared.get("calls") is None

    _put_lease(api, "router-1", transitions=3)
    held = scaler.reconcile_fleet(fleet_obj)
    assert held["action"] == "hold"
    assert held["leaseHolder"] == "router-1"
    assert all(pod == "router-1" for pod, _, _ in shared["calls"])


def test_statefulset_scale_out_and_scale_in_without_gate_jobs(
    api, state, settings, clock, make_controller
):
    fleet_obj, _ = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="120.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-0")
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 5,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 4},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
        scale_timeout_s=5.0,
        pod_ready_timeout_s=5.0,
    )
    # Seed the fourth swing pod so StatefulSet scale-out observes it ready with a scheduling gate.
    _put_engine_pod(api, "engine-gpu2-4", node="gpu-b", ready=True, gated=True)
    api.writes.clear()

    out = scaler.reconcile_fleet(fleet_obj)
    assert out["outcome"] == fleet_actions.OK
    assert out["action"] == "scale_out"
    assert out["engine"] == "n4"
    assert out["statefulset"] == "engine-gpu2"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 3
    assert api.get(STATEFUL_SET, "engine-gpu4")["spec"]["replicas"] == 1
    assert api.get(POD, "engine-gpu2-4")["spec"]["schedulingGates"] == []
    assert not any(kind == "Job" for _, kind, _ in api.writes)
    assert status(api)["autoscaling"]["lastAction"] == "scale_out"
    assert status(api)["autoscaling"]["leaseHolder"] == "router-0"

    # Scale-in waits for scaleDownStabilizationS before draining highest-ordinal unpinned pod.
    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 2}
    stabilizing = scaler.reconcile_fleet(fleet_obj)
    assert stabilizing["action"] == "stabilizing"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 3

    clock.sleep(125.0)
    scaled_in = scaler.reconcile_fleet(fleet_obj)
    assert scaled_in["outcome"] == fleet_actions.OK
    assert scaled_in["action"] == "scale_in"
    assert scaled_in["engine"] == "n4"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 2
    assert api.get(STATEFUL_SET, "engine-gpu4")["spec"]["replicas"] == 1
    assert not any(kind == "Job" for _, kind, _ in api.writes)


def test_warm_standby_auto_cordons_after_stabilization_and_restores_without_gate_jobs(
    api, state, settings, clock, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=True, stabilization_s="60.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-0")
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 8,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
    )
    api.writes.clear()

    first = scaler.reconcile_fleet(fleet_obj)
    assert first["action"] == "stabilizing"
    assert fleet_warm_standby.CordonStore(run_dir).load() == {}

    clock.sleep(65.0)
    cordoned = scaler.reconcile_fleet(fleet_obj)
    assert cordoned["outcome"] == fleet_actions.OK
    assert cordoned["action"] == "cordon"
    assert cordoned["mode"] == "warmStandby"
    assert cordoned["cordonedEngines"] == 1
    victim = cordoned["engine"]
    assert victim in ("n2", "n3")
    assert api.get(POD, cordoned["pod"]) is None
    record = fleet_warm_standby.CordonStore(run_dir).load()[victim]
    assert record.gpu_footprint_mib == 0
    assert record.model_tree_sha256 == TREE
    assert not any(kind == "Job" for _, kind, _ in api.writes)

    # Restore from warm standby on scale-out trigger without spawning any gate Jobs.
    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    _put_engine_pod(api, cordoned["pod"], node="gpu-b", ready=True)
    restored = scaler.reconcile_fleet(fleet_obj)
    assert restored["outcome"] == fleet_actions.OK
    assert restored["action"] == "restore"
    assert restored["engine"] == victim
    assert restored["cordonedEngines"] == 0
    assert fleet_warm_standby.CordonStore(run_dir).load() == {}
    assert not any(kind == "Job" for _, kind, _ in api.writes)


def test_mid_scale_router_lease_failover_finishes_scale_in_and_scale_out_cleanly(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-0", transitions=1)
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 12,
        "fail_primary_after_delete": True,
        "switch_lease": lambda pod, transitions: _put_lease(api, pod, transitions=transitions),
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
        scale_timeout_s=5.0,
        pod_ready_timeout_s=5.0,
    )
    api.writes.clear()

    scaled_in = scaler.reconcile_fleet(fleet_obj)
    assert scaled_in["outcome"] == fleet_actions.OK
    assert scaled_in["action"] == "scale_in"
    assert scaled_in["failover_detected"] is True
    assert scaled_in["leaseHolder"] == "router-1"
    assert scaled_in["membershipGeneration"] >= 13
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 1
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None
    assert not any(row.get("draining") or row.get("leaving") for row in shared["rows"])

    # Now fail over router-0 -> router-1 mid-scale-out join.
    _put_lease(api, "router-0", transitions=3)
    shared["down"] = set()
    shared["fail_primary_on_join"] = True
    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    _put_engine_pod(api, "engine-gpu2-3", node="gpu-b", ready=True)

    scaled_out = scaler.reconcile_fleet(fleet_obj)
    assert scaled_out["outcome"] == fleet_actions.OK
    assert scaled_out["action"] == "scale_out"
    assert scaled_out["failover_detected"] is True
    assert scaled_out["leaseHolder"] == "router-1"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 2
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None
    assert not any(kind == "Job" for _, kind, _ in api.writes)


def test_persisted_in_flight_scale_resumes_on_new_lease_holder_after_restart(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=True, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-1", transitions=5)
    store = fleet_autoscaling.AutoscalingStore(run_dir)
    store.save(
        fleet_autoscaling.AutoscalingState(
            in_flight=fleet_autoscaling.InFlightScale(
                direction="scale_in",
                engine="n3",
                role="engine-3",
                mode="warmStandby",
                started_generation=20,
                started_holder="router-0",
                phase="draining",
                pod_name="engine-gpu2-3",
                statefulset="engine-gpu2",
                shape="gpu2",
                engine_entry={
                    "iid": "n3",
                    "url": f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003",
                    "role": "decode",
                    "node": "gpu-b",
                },
            )
        )
    )
    shared: dict[str, Any] = {
        "generation": 21,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode")),
    }
    fresh_ctrl = make_controller()
    fresh_scaler = k8s_autoscaling.Autoscaler(
        fresh_ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
    )

    resumed = fresh_scaler.reconcile_fleet(fleet_obj)
    assert resumed["outcome"] == fleet_actions.OK
    assert resumed["action"] == "cordon"
    assert resumed["failover_detected"] is True
    assert resumed["leaseHolder"] == "router-1"
    assert store.load().in_flight is None
    assert "n3" in fleet_warm_standby.CordonStore(run_dir).load()
    assert api.get(POD, "engine-gpu2-3") is None
