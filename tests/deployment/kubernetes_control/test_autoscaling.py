"""Tests for the Kubernetes membership-only autoscaling reconciler and Lease failover."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.controller import autoscaling as k8s_autoscaling
from narwhal.deployment.kubernetes.controller import controller as controller_module
from narwhal.deployment.kubernetes.controller import runs as controller_runs
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.fleet import actions as fleet_actions
from narwhal.fleet import autoscaling as fleet_autoscaling
from narwhal.fleet import warm_standby as fleet_warm_standby
from narwhal.fleet.routers import RouterClient
from narwhal.runtime.kubernetes_api import LEASE, NODE, POD, STATEFUL_SET, KubernetesError

from .conftest import (
    ENGINE_IMAGE,
    FLEET_UID,
    GPU,
    NAMESPACE,
    OWNER,
    TREE,
    FakeApi,
    add_stage,
    gate_log,
    key_check,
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
        if request.method == "POST" and path == "/narwhal/engines/scale-in":
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            iid = str(body.get("engine") or "")
            target_row = next((row for row in shared["rows"] if row["engine"] == iid), None)
            if target_row is None:
                return httpx.Response(409, json={"error": f"unknown engine: {iid}"})
            target_role = str(target_row["role"])
            donor_role = "decode" if target_role == "prefill" else "prefill"
            pinned = set(shared.get("pinned", ()))
            donor = next(
                (
                    row
                    for row in shared["rows"]
                    if row["engine"] != iid
                    and row["role"] == donor_role
                    and row["engine"] not in pinned
                ),
                None,
            )
            flipped_iid = None
            if donor is not None:
                donor["role"] = target_role
                flipped_iid = str(donor["engine"])
                shared.setdefault("scale_in_flips", []).append((flipped_iid, target_role))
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
                    "scale_in": {
                        "victim_iid": iid,
                        "victim_role": target_role,
                        "replacement_flip_iid": flipped_iid,
                        "drain_horizon_s": 0.0,
                        "eviction_cost_blocks": 0,
                        "reason": "prefill_with_decode_replacement",
                    },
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
    sidecar_ready: bool | None = None,
    gated: bool = False,
    uid: str | None = None,
    checked: bool = False,
) -> dict[str, Any]:
    spec: dict[str, Any] = {"nodeName": node}
    if gated:
        spec["schedulingGates"] = [{"name": fleet_resource.PLACEMENT_GATE}]
    att_ready = ready if sidecar_ready is None else sidecar_ready
    annotations: dict[str, str] = {}
    pod_uid = uid or f"00000000-0000-4000-8000-{abs(hash(name)) % 10**12:012d}"
    if checked:
        annotations[launch_kubernetes.CHECKED_ANNOTATION] = json.dumps(
            {"pod_uid": pod_uid, "backend": "kubernetes"}
        )
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "uid": pod_uid,
            "namespace": NAMESPACE,
            "labels": kubernetes_objects.labels(kubernetes_objects.ENGINE),
            "annotations": annotations,
            "ownerReferences": [OWNER],
        },
        "spec": spec,
        "status": {
            "conditions": [
                {"type": "Ready", "status": "True" if (ready and att_ready) else "False"}
            ],
            "containerStatuses": [
                {
                    "name": "engine",
                    "ready": ready,
                    "containerID": f"containerd://{name}-engine",
                    "imageID": "img-engine",
                    "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
                },
                {
                    "name": "attestation",
                    "ready": att_ready,
                    "containerID": f"containerd://{name}-sidecar",
                    "imageID": "img-sidecar",
                    "state": {"running": {"startedAt": "2026-01-01T00:00:01Z"}},
                },
            ],
        },
    }
    return api.put(POD, pod)


def _install_engine_check_runner(
    api: FakeApi,
    *,
    tree_sha: str = TREE,
    warm_standby_tree: str | None = None,
) -> list[str]:
    """Install a Job runner that handles key-check and engine-check Jobs on `FakeApi`."""
    gate_kinds: list[str] = []
    base_key_check = key_check()

    def runner(job: dict[str, Any]) -> tuple[str, str]:
        labels = (job.get("metadata") or {}).get("labels") or {}
        kind = str(labels.get("narwhal-inference.com/gate") or "")
        gate_kinds.append(kind)
        if kind == "key-check":
            return base_key_check(job)
        if kind == "engine-check":
            pod_uid = ""
            # Match the pod referenced in the Job's launch.json input ConfigMap.
            cm_name = ""
            for vol in ((job.get("spec") or {}).get("template") or {}).get("spec", {}).get(
                "volumes"
            ) or ():
                if vol.get("name") == "narwhal-input":
                    cm_name = str((vol.get("configMap") or {}).get("name") or "")
            if cm_name:
                cm = api.objects.get(("configmaps", cm_name)) or {}
                raw_launch = (cm.get("data") or {}).get("launch.json") or ""
                if raw_launch:
                    plan = json.loads(raw_launch)
                    endpoint = str(plan.get("endpoint") or "")
                    pod_name = endpoint.split("://", 1)[-1].split(".", 1)[0]
                    pod = api.objects.get(("pods", pod_name))
                    if pod is not None:
                        pod_uid = str((pod.get("metadata") or {}).get("uid") or "")
            if not pod_uid:
                for (plural, _), obj in reversed(list(api.objects.items())):
                    if plural == "pods":
                        pod_uid = str((obj.get("metadata") or {}).get("uid") or "")
                        break
            checkpoint_doc: dict[str, Any] = {
                "pod_uid": pod_uid,
                "model_tree_sha256": tree_sha,
            }
            ws_sha = tree_sha if warm_standby_tree is None else warm_standby_tree
            checkpoint_doc["warm_standby"] = {"model_tree_sha256": ws_sha, "cache_hit": True}
            return (
                "Complete",
                gate_log(
                    {
                        "checked.json": json.dumps(
                            {"pod_uid": pod_uid, "backend": "kubernetes"}
                        ).encode(),
                        "checkpoint.json": json.dumps(checkpoint_doc).encode(),
                    }
                ),
            )
        return ("Complete", "")

    api.run_job = runner
    return gate_kinds


def _seed_engine_prepare(run_dir: Path, role: str, pod_name: str, gpus: int, port: int) -> None:
    prep_dir = add_stage(run_dir, "engine-prepare", role) / "launch"
    prep_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "backend": "kubernetes",
        "role": role,
        "name": f"narwhal-{role}",
        "endpoint": f"http://{pod_name}.engines.{NAMESPACE}.svc:{port}",
        "attestation_url": (
            f"http://{pod_name}.engines.{NAMESPACE}.svc:{port + 1000}/v1/attestation"
        ),
        "attestation_port": port + 1000,
        "side_channel_port": 5600 + int(role.split("-")[1]),
        "args": ["--port", str(port)],
        "kubernetes": {"gpus": gpus},
    }
    plan_text = json.dumps(plan, indent=2) + "\n"
    (prep_dir / "launch.json").write_text(plan_text, encoding="utf-8")
    (prep_dir / "container.env").write_text(
        f"NIXL_SIDE_CHANNEL_PORT={5600 + int(role.split('-')[1])}\n", encoding="utf-8"
    )
    import hashlib

    plan_sha = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()
    (prep_dir / "kubernetes.json").write_text(
        json.dumps({"plan_sha256": plan_sha}), encoding="utf-8"
    )


def _seed_serving_fleet(
    api: FakeApi,
    state: Path,
    settings: Any,
    *,
    warm_standby: bool = False,
    stabilization_s: str = "300.0",
    swing_shapes: list[str] | None = None,
    seed_token_secret: bool = True,
) -> tuple[dict[str, Any], Path]:
    api.put(NODE, ready_node("gpu-a", gpus="4"))
    api.put(NODE, ready_node("gpu-b", gpus="6"))
    if seed_token_secret:
        api.put(
            controller_module.SECRET,
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": fleet_resource.ROUTER_TOKEN_SECRET["name"],
                    "namespace": NAMESPACE,
                    "ownerReferences": [OWNER],
                },
                "type": "Opaque",
                "data": {
                    fleet_resource.ROUTER_TOKEN_SECRET["key"]: base64.b64encode(
                        ("a" * 64).encode("utf-8")
                    ).decode("ascii")
                },
            },
        )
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
    _seed_engine_prepare(run_dir, "engine-1", "engine-gpu4-1", 4, 8001)
    _seed_engine_prepare(run_dir, "engine-2", "engine-gpu2-2", 2, 8002)
    _seed_engine_prepare(run_dir, "engine-3", "engine-gpu2-3", 2, 8003)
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
    p1 = _put_engine_pod(api, "engine-gpu4-1", node="gpu-a", checked=True)
    p2 = _put_engine_pod(api, "engine-gpu2-2", node="gpu-b", checked=True)
    p3 = _put_engine_pod(api, "engine-gpu2-3", node="gpu-b", checked=True)
    for role, pod_obj in (("engine-1", p1), ("engine-2", p2), ("engine-3", p3)):
        add_stage(
            run_dir,
            "engine-start",
            role,
            products={
                "engine_identity": {
                    "pod": pod_obj["metadata"]["name"],
                    "pod_uid": pod_obj["metadata"]["uid"],
                    "node": pod_obj["spec"]["nodeName"],
                    "container_id": f"containerd://{pod_obj['metadata']['name']}-engine",
                    "image_id": "img-engine",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
        )
        add_stage(
            run_dir,
            "sidecar-start",
            role,
            products={
                "sidecar_identity": {
                    "pod": pod_obj["metadata"]["name"],
                    "pod_uid": pod_obj["metadata"]["uid"],
                    "node": pod_obj["spec"]["nodeName"],
                    "container_id": f"containerd://{pod_obj['metadata']['name']}-sidecar",
                    "image_id": "img-sidecar",
                    "started_at": "2026-01-01T00:00:01Z",
                }
            },
        )
        add_stage(run_dir, "engine-check", role)
    _install_engine_check_runner(api)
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
    gate_kinds = _install_engine_check_runner(api)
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
    _put_engine_pod(api, "engine-gpu2-4", node="gpu-b", ready=True, gated=True)
    api.writes.clear()

    out = scaler.reconcile_fleet(fleet_obj)
    assert out["outcome"] == fleet_actions.OK
    assert out["action"] == "scale_out"
    assert out["engine"] == "n4"
    assert out["statefulset"] == "engine-gpu2"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 3
    assert api.get(STATEFUL_SET, "engine-gpu4")["spec"]["replicas"] == 1
    scaled_pod = api.get(POD, "engine-gpu2-4")
    assert scaled_pod["spec"]["schedulingGates"] == []
    assert scaled_pod["metadata"]["annotations"][fleet_resource.ATTESTATION_PORT] == "9004"
    assert launch_kubernetes.CHECKED_ANNOTATION in scaled_pod["metadata"]["annotations"]
    assert set(gate_kinds) <= {"engine-check"}
    assert status(api)["autoscaling"]["lastAction"] == "scale_out"
    assert status(api)["autoscaling"]["leaseHolder"] == "router-0"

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
    assert set(gate_kinds) <= {"engine-check"}


def test_warm_standby_auto_cordons_after_stabilization_and_restores_without_gate_jobs(
    api, state, settings, clock, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=True, stabilization_s="60.0", swing_shapes=["gpu2"]
    )
    gate_kinds = _install_engine_check_runner(api)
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

    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    restored_pod = _put_engine_pod(api, cordoned["pod"], node="gpu-b", ready=True, gated=True)
    restored = scaler.reconcile_fleet(fleet_obj)
    assert restored["outcome"] == fleet_actions.OK
    assert restored["action"] == "restore"
    assert restored["engine"] == victim
    assert restored["cordonedEngines"] == 0
    assert fleet_warm_standby.CordonStore(run_dir).load() == {}
    live_restored = api.get(POD, cordoned["pod"])
    assert launch_kubernetes.CHECKED_ANNOTATION in live_restored["metadata"]["annotations"]
    assert (
        json.loads(live_restored["metadata"]["annotations"][launch_kubernetes.CHECKED_ANNOTATION])[
            "pod_uid"
        ]
        == restored_pod["metadata"]["uid"]
    )
    assert set(gate_kinds) == {"engine-check"}


def test_mid_scale_router_lease_failover_finishes_scale_in_and_scale_out_cleanly(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    gate_kinds = _install_engine_check_runner(api)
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
    assert set(gate_kinds) <= {"engine-check"}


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
    assert resumed["activeEngines"] == 2
    assert store.load().in_flight is None
    assert "n3" in fleet_warm_standby.CordonStore(run_dir).load()
    assert api.get(POD, "engine-gpu2-3") is None


def test_warm_restore_rejects_missing_or_tampered_live_checkpoint_digest(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=True, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-0")
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 4,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 3},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
    )
    cordon_store = fleet_warm_standby.CordonStore(run_dir)
    cordon_store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n3",
            role="engine-3",
            node="gpu-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256="",
            pod_name="engine-gpu2-3",
            statefulset="engine-gpu2",
            engine_entry={"iid": "n3", "url": f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003"},
        )
    )
    empty_refused = scaler.reconcile_fleet(fleet_obj)
    assert empty_refused["outcome"] == fleet_actions.REFUSED
    assert empty_refused["action"] == "restore_refused"
    assert "missing" in str(empty_refused["error"])

    cordon_store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n3",
            role="engine-3",
            node="gpu-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256=TREE,
            pod_name="engine-gpu2-3",
            statefulset="engine-gpu2",
            engine_entry={"iid": "n3", "url": f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003"},
        )
    )
    _install_engine_check_runner(api, tree_sha="f" * 64, warm_standby_tree="f" * 64)
    _put_engine_pod(api, "engine-gpu2-3", node="gpu-b", ready=True, gated=True)
    tampered = scaler.reconcile_fleet(fleet_obj)
    assert tampered["outcome"] == fleet_actions.REFUSED
    assert tampered["action"] == "restore_refused"
    assert "differs from pinned" in str(tampered["error"])
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None
    assert not any(method == "POST" for _, method, _ in shared.get("calls", []))


def test_scale_out_waits_for_attestation_sidecar_before_joining(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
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
        scale_timeout_s=1.0,
        pod_ready_timeout_s=0.05,
    )
    _put_engine_pod(api, "engine-gpu2-4", node="gpu-b", ready=True, sidecar_ready=False, gated=True)
    out = scaler.reconcile_fleet(fleet_obj)
    assert out["outcome"] == fleet_actions.FAILED
    assert "attestation" in str(out["error"])
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None
    assert not any(method == "POST" for _, method, _ in shared.get("calls", []))
    assert status(api)["autoscaling"]["error"]


def test_reconciler_skips_statefulset_scaled_in_pods_without_blocking(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    _put_sts(api, "engine-gpu2", "gpu2", replicas=1, ordinal_start=2, gpus=2)
    api.objects.pop(("pods", "engine-gpu2-3"), None)
    ctrl = make_controller()
    env = ctrl.env(fleet_obj)
    deployment = ctrl.reconciler.deployment(run_dir, env)
    assert deployment.engine_stages.scaled_in_roles() == {"engine-3"}
    assert "engine-3" in deployment.engine_stages.inactive_roles()
    rec = run_record.read(run_dir)["stages"]
    eng_identity = rec[run_record.key("engine-start", "engine-3")]["products"]["engine_identity"]
    side_identity = rec[run_record.key("sidecar-start", "engine-3")]["products"]["sidecar_identity"]
    assert deployment.engine_stages.engine_running("engine-3", eng_identity) == eng_identity
    assert deployment.engine_stages.sidecar_running("engine-3", side_identity) == side_identity


def test_unreadable_custom_control_token_secret_reports_explicit_error(
    api, state, settings, make_controller
):
    fleet_obj, _ = _seed_serving_fleet(
        api, state, settings, warm_standby=False, seed_token_secret=False
    )
    fleet_obj["spec"]["controlTokenSecret"] = {"name": "custom-router-token", "key": "token"}
    api.put(FLEET, fleet_obj)
    _put_lease(api, "router-0")
    api.fail("get", "Secret", KubernetesError(403, "forbidden", "secrets custom-router-token"))
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 1,
        "state": {"min_prefill": 1, "min_decode": 1},
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
    )
    result = scaler.reconcile_fleet(fleet_obj)
    assert result["outcome"] == fleet_actions.FAILED
    assert result["action"] == "control_token_error"
    assert "custom-router-token" in str(result["error"])
    assert shared.get("calls") is None
    assert "custom-router-token" in status(api)["autoscaling"]["error"]


def test_exception_safety_publish_retry_hydration_and_wall_clock_skew(
    api, state, settings, clock, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="120.0", swing_shapes=["gpu2"]
    )
    _put_lease(api, "router-0")

    wall_now = [1_700_000_000.0]
    mono_now = [10.0]
    ctrl = make_controller()
    ctrl.clock = lambda: wall_now[0]
    ctrl.monotonic = lambda: mono_now[0]

    shared: dict[str, Any] = {
        "generation": 3,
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
    # Fail first status patch so _status cache must NOT record the unpatched payload.
    api.fail("patch", "NarwhalFleet", KubernetesError(500, "transient", "boom"))
    first = scaler.reconcile_fleet(fleet_obj)
    assert first["action"] == "stabilizing"
    assert scaler.current_status(FLEET_UID) is None
    persisted = fleet_autoscaling.AutoscalingStore(run_dir).load()
    assert persisted.scale_down_since == wall_now[0]

    # Backward wall-clock skew clamps scale_down_since to now, and status patch now succeeds.
    wall_now[0] -= 50.0
    second = scaler.reconcile_fleet(fleet_obj)
    assert second["action"] == "stabilizing"
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().scale_down_since == wall_now[0]
    assert scaler.current_status(FLEET_UID) is not None
    assert status(api)["autoscaling"]["lastAction"] == "stabilizing"

    # Restart hydration restores autoscaler._status from live status.autoscaling.
    fresh_ctrl = make_controller()
    live_fleet = api.get(FLEET, "fleet")
    assert live_fleet is not None
    live_fleet["spec"]["until"] = "access"
    api.put(FLEET, live_fleet)
    fresh_ctrl.informer.items = lambda: [api.get(FLEET, "fleet")]  # type: ignore[method-assign]
    fresh_ctrl.informer.get = lambda _k: api.get(FLEET, "fleet")  # type: ignore[method-assign]
    fresh_ctrl.reconciler.reconcile(f"{NAMESPACE}/fleet")
    assert fresh_ctrl.autoscaler.current_status(FLEET_UID) is not None
    assert fresh_ctrl.autoscaler.current_status(FLEET_UID)["lastAction"] == "stabilizing"

    # Invalid fleet spec in reconcile_once does not crash the worker loop.
    bad_fleet = {
        **fleet_obj,
        "spec": {
            **fleet_obj["spec"],
            "autoscaling": {"enabled": True, "minEngines": 9, "maxEngines": 2},
        },
    }
    fresh_ctrl.informer.items = lambda: [bad_fleet]  # type: ignore[method-assign]
    assert fresh_ctrl.autoscaler.reconcile_once() == 0

    fresh_ctrl.autoscaler.forget(FLEET_UID)
    assert fresh_ctrl.autoscaler.current_status(FLEET_UID) is None


def test_router_start_overlays_autoscaling_onto_fleet_json(api, state, settings, make_controller):
    fleet_obj, run_dir = _seed_serving_fleet(api, state, settings)
    ctrl = make_controller()
    env = ctrl.env(fleet_obj)
    deployment = ctrl.reconciler.deployment(run_dir, env)
    base_bytes = (deployment.recorded("fleet-limits") / "fleet.json").read_bytes()
    assert "autoscaling" not in json.loads(base_bytes)

    overlaid = json.loads(deployment.routers._fleet_bytes_with_autoscaling(base_bytes))
    assert overlaid["autoscaling"]["enabled"] is True
    assert overlaid["autoscaling"]["min_engines"] == 2
    assert overlaid["autoscaling"]["max_engines"] == 4

    disabled_env = {k: v for k, v in env.items() if not k.startswith("NARWHAL_AUTOSCALING_")}
    disabled_dep = ctrl.reconciler.deployment(run_dir, disabled_env)
    stripped = json.loads(
        disabled_dep.routers._fleet_bytes_with_autoscaling(json.dumps(overlaid).encode("utf-8"))
    )
    assert "autoscaling" not in stripped


def test_statefulset_scale_in_targets_tail_ordinal_and_flips_donor_before_removing(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    # Mixed-GPU scenario: n1=gpu4 pinned decode, n2=gpu2 decode, n3=gpu2 prefill.
    limits_path = run_dir / "stages" / "fleet-limits" / "attempt-1" / "fleet.json"
    fleet_doc = json.loads(limits_path.read_text(encoding="utf-8"))
    fleet_doc["engines"][0]["role"] = "decode"
    fleet_doc["engines"][0]["pin"] = True
    fleet_doc["engines"][1]["role"] = "decode"
    fleet_doc["engines"][2]["role"] = "prefill"
    limits_path.write_text(json.dumps(fleet_doc), encoding="utf-8")

    _put_lease(api, "router-0")
    ctrl = make_controller()
    shared: dict[str, Any] = {
        "generation": 10,
        "pinned": {"n1"},
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "decode"), ("n2", "decode"), ("n3", "prefill")),
    }
    scaler = k8s_autoscaling.Autoscaler(
        ctrl,
        router_client_factory=lambda h: _make_router_client(h, shared),
        poll_s=0.01,
        scale_timeout_s=5.0,
    )

    scaled_in = scaler.reconcile_fleet(fleet_obj)
    assert scaled_in["outcome"] == fleet_actions.OK
    assert scaled_in["action"] == "scale_in"
    assert scaled_in["engine"] == "n3"
    assert scaled_in["pod"] == "engine-gpu2-3"
    assert api.get(STATEFUL_SET, "engine-gpu2")["spec"]["replicas"] == 1
    assert shared["scale_in_flips"] == [("n2", "prefill")]
    assert any(
        method == "POST" and path == "/narwhal/engines/scale-in"
        for _, method, path in shared["calls"]
    )
    assert not any(
        method == "DELETE" and path == "/narwhal/engines/n2" for _, method, path in shared["calls"]
    )
    assert {r["engine"]: r["role"] for r in shared["rows"]} == {"n1": "decode", "n2": "prefill"}


def test_same_gpu_asymmetric_ep_excludes_mixed_pin_and_mixed_parallel_statefulset(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    # 4-GPU same-GPU asymmetric EP: n1=TP4 swing, n2=TP4 swing, n3=DEP4 pinned decode.
    fleet_obj["spec"]["engines"]["nodes"] = [
        {"node": "gpu-a", "gpus": 4},
        {"node": "gpu-b", "gpus": 4},
        {"node": "gpu-b", "gpus": 4, "role": "decode", "pin": True},
    ]
    fleet_obj["spec"]["engines"]["launch"] = [
        {"name": "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_3_DATA_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_3_EXPERT_PARALLEL", "value": "true"},
    ]
    fleet_obj["spec"]["autoscaling"] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "scaleDownStabilizationS": "0.0",
    }
    api.put(FLEET, fleet_obj)
    api.objects.pop(("statefulsets", "engine-gpu4"), None)
    api.objects.pop(("statefulsets", "engine-gpu2"), None)
    _put_sts(api, "engine", "gpu4", replicas=3, ordinal_start=1, gpus=4)
    limits_path = run_dir / "stages" / "fleet-limits" / "attempt-1" / "fleet.json"
    fleet_doc = {
        "model": "served-model",
        "controller": {"min_prefill": 1, "min_decode": 1},
        "engines": [
            {
                "iid": "n1",
                "url": f"http://engine-1.engines.{NAMESPACE}.svc:8001",
                "attestation_url": f"http://engine-1.engines.{NAMESPACE}.svc:9001/v1/attestation",
                "role": "prefill",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n2",
                "url": f"http://engine-2.engines.{NAMESPACE}.svc:8002",
                "attestation_url": f"http://engine-2.engines.{NAMESPACE}.svc:9002/v1/attestation",
                "role": "decode",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n3",
                "url": f"http://engine-3.engines.{NAMESPACE}.svc:8003",
                "attestation_url": f"http://engine-3.engines.{NAMESPACE}.svc:9003/v1/attestation",
                "role": "decode",
                "pin": True,
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 1,
                    "data_parallel": 4,
                    "expert_parallel": True,
                },
            },
        ],
    }
    limits_path.write_text(json.dumps(fleet_doc), encoding="utf-8")

    ctrl = make_controller()
    env = {
        "NARWHAL_KUBERNETES_FLEET_UID": FLEET_UID,
        "NARWHAL_KUBERNETES_NAMESPACE": NAMESPACE,
        "NARWHAL_AUTOSCALING_ENABLED": "true",
        "NARWHAL_AUTOSCALING_MIN_ENGINES": "2",
        "NARWHAL_AUTOSCALING_MAX_ENGINES": "4",
        "NARWHAL_NODE_1_KUBERNETES_NODE": "gpu-a",
        "NARWHAL_NODE_2_KUBERNETES_NODE": "gpu-b",
        "NARWHAL_NODE_3_KUBERNETES_NODE": "gpu-b",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_3_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_PIN": "true",
    }
    deployment = ctrl.reconciler.deployment(run_dir, env)
    scaler = k8s_autoscaling.Autoscaler(ctrl, poll_s=0.01)
    assert (
        scaler._swing_statefulsets(deployment.cluster(), deployment, (), fleet_doc["engines"]) == []
    )
    # Extra-slot synthesis must also skip the mixed-pin/mixed-parallel StatefulSet.
    launches = {
        f"engine-{n}": run_dir
        / "stages"
        / "engine-prepare"
        / f"engine-{n}"
        / "attempt-1"
        / "launch"
        for n in (1, 2, 3)
    }
    for n in (1, 2, 3):
        plan_path = launches[f"engine-{n}"] / "launch.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan["kubernetes"]["gpus"] = 4
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
    extra_slots, extra_ports = deployment.engine_stages._autoscaling_extra_slots(launches)
    assert extra_slots == {}
    assert extra_ports == {}


def test_multi_dp_extra_slot_ports_avoid_side_channel_and_dp_rpc_collisions(
    api, state, settings, make_controller
):
    fleet_obj, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    fleet_obj["spec"]["autoscaling"]["maxEngines"] = 5
    fleet_obj["spec"]["engines"]["launch"] = [
        {"name": "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_1_DATA_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_1_EXPERT_PARALLEL", "value": "true"},
        {"name": "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_2_DATA_PARALLEL_SIZE", "value": "2"},
        {"name": "NARWHAL_NODE_2_EXPERT_PARALLEL", "value": "true"},
        {"name": "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_3_DATA_PARALLEL_SIZE", "value": "2"},
        {"name": "NARWHAL_NODE_3_EXPERT_PARALLEL", "value": "true"},
    ]
    api.put(FLEET, fleet_obj)
    # Seed DP RPC port into engine-3's launch.json so extra-slot synthesis rewrites it.
    prep3 = run_dir / "stages" / "engine-prepare" / "engine-3" / "attempt-1" / "launch"
    plan3 = json.loads((prep3 / "launch.json").read_text(encoding="utf-8"))
    plan3["args"] = [
        "--port",
        "8003",
        "--data-parallel-size",
        "2",
        "--data-parallel-rpc-port",
        "29553",
    ]
    plan3_text = json.dumps(plan3, indent=2) + "\n"
    (prep3 / "launch.json").write_text(plan3_text, encoding="utf-8")
    import hashlib

    (prep3 / "kubernetes.json").write_text(
        json.dumps({"plan_sha256": hashlib.sha256(plan3_text.encode("utf-8")).hexdigest()}),
        encoding="utf-8",
    )

    ctrl = make_controller()
    env = ctrl.env(fleet_obj)
    deployment = ctrl.reconciler.deployment(run_dir, env)
    launches = {
        f"engine-{n}": run_dir
        / "stages"
        / "engine-prepare"
        / f"engine-{n}"
        / "attempt-1"
        / "launch"
        for n in (1, 2, 3)
    }

    extra_slots, extra_ports = deployment.engine_stages._autoscaling_extra_slots(launches)
    assert extra_slots == {"engine-gpu2": [4, 5]}
    # engine-1 (DP4): 5601..5604, engine-2 (DP2): 5605..5606, engine-3 (DP2): 5607..5608
    # Extra slot 4 (DP2): 5609..5610, Extra slot 5 (DP2): 5611..5612
    assert extra_ports[4]["sideChannel"] == 5609
    assert extra_ports[5]["sideChannel"] == 5611

    files_4, _ = deployment.engine_stages._launch_files_for_scaled_pod("engine-4", "engine-gpu2")
    files_5, _ = deployment.engine_stages._launch_files_for_scaled_pod("engine-5", "engine-gpu2")
    synth_4 = json.loads(files_4["launch.json"].decode("utf-8"))
    synth_5 = json.loads(files_5["launch.json"].decode("utf-8"))
    assert synth_4["side_channel_port"] == 5609
    assert synth_5["side_channel_port"] == 5611
    assert "--data-parallel-rpc-port" in synth_4["args"]
    assert synth_4["args"][synth_4["args"].index("--data-parallel-rpc-port") + 1] == "29554"
    assert synth_5["args"][synth_5["args"].index("--data-parallel-rpc-port") + 1] == "29555"

    # Fleet-wide NARWHAL_DATA_PARALLEL_SIZE=2 also produces non-colliding cumulative offsets.
    fleet_wide_env = {
        **{k: v for k, v in env.items() if "DATA_PARALLEL_SIZE" not in k},
        "NARWHAL_DATA_PARALLEL_SIZE": "2",
    }
    fw_dep = ctrl.reconciler.deployment(run_dir, fleet_wide_env)
    fw_slots, fw_ports = fw_dep.engine_stages._autoscaling_extra_slots(launches)
    assert fw_slots == {"engine-gpu2": [4, 5]}
    # DP2 fleet-wide: e1=5601..5602, e2=5603..5604, e3=5605..5606, e4=5607..5608, e5=5609..5610
    assert fw_ports[4]["sideChannel"] == 5607
    assert fw_ports[5]["sideChannel"] == 5609


def test_asymmetric_ep_reference_layout_prepares_trailing_swing_slot_engine_gpu2_4(
    api, state, settings, make_controller
):
    import yaml

    _, run_dir = _seed_serving_fleet(
        api, state, settings, warm_standby=False, stabilization_s="0.0", swing_shapes=["gpu2"]
    )
    layout_path = Path(__file__).resolve().parents[3] / "deploy/layouts/asymmetric-ep/fleet.yaml"
    doc = yaml.safe_load(layout_path.read_text(encoding="utf-8"))
    doc["metadata"]["namespace"] = NAMESPACE
    doc["metadata"]["uid"] = FLEET_UID
    doc["spec"]["engines"]["image"] = ENGINE_IMAGE
    doc["spec"]["engines"]["model"]["treeSha256"] = TREE
    doc["spec"]["engines"]["resources"] = {"gpu": GPU}
    doc["spec"]["autoscaling"] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "swingShapes": ["gpu2"],
    }
    ctrl = make_controller()
    env = ctrl.env(doc)
    deployment = ctrl.reconciler.deployment(run_dir, env)
    launches = {
        f"engine-{n}": run_dir
        / "stages"
        / "engine-prepare"
        / f"engine-{n}"
        / "attempt-1"
        / "launch"
        for n in (1, 2, 3)
    }
    extra_slots, extra_ports = deployment.engine_stages._autoscaling_extra_slots(launches)
    assert extra_slots == {"engine-gpu2": [4]}
    # engine-1 (DEP4): 5601..5604, engine-2 (TP2): 5605, engine-3 (TP2): 5606, slot 4 (TP2): 5607
    assert extra_ports[4]["sideChannel"] == 5607
