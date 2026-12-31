"""Tests for warm-standby Kubernetes pod rendering, RAM discovery checks, and controller actions."""

from __future__ import annotations

import copy
import dataclasses
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.controller.fleet_requests import FleetRequests
from narwhal.deployment.kubernetes.target.nodes import Nodes
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.spec import warm_standby
from narwhal.fleet import warm_standby as fleet_warm_standby

from .conftest import ENGINE_IMAGE, MODEL_VOLUME, NARWHAL_IMAGE

NONCE = "0123456789abcdef0123456789abcdef"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def _statefulset_pod_spec(documents: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the pod spec from the engine StatefulSet in `documents`."""
    sts = next(doc for doc in documents if doc["kind"] == "StatefulSet")
    return sts["spec"]["template"]["spec"]


def test_engine_statefulset_renders_memory_emptydir_when_warm_standby_enabled(fleet, engine_values):
    enabled = dataclasses.replace(fleet, warm_standby_size_limit="96Gi")

    spec = _statefulset_pod_spec(objects.engines(enabled, engine_values))

    expected_volume = {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "emptyDir": {"medium": "Memory", "sizeLimit": "96Gi"},
    }
    assert expected_volume in spec["volumes"]
    checkpoint_mounts = spec["initContainers"][0]["volumeMounts"]
    assert {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "mountPath": warm_standby.WARM_STANDBY_MOUNT,
    } in checkpoint_mounts
    for container in spec["containers"]:
        assert {
            "name": warm_standby.WARM_STANDBY_VOLUME,
            "mountPath": warm_standby.WARM_STANDBY_MOUNT,
            "readOnly": True,
        } in container["volumeMounts"]


def test_engine_statefulset_is_unchanged_when_warm_standby_disabled(fleet, engine_values):
    spec = _statefulset_pod_spec(objects.engines(fleet, copy.deepcopy(engine_values)))

    names = [volume["name"] for volume in spec["volumes"]]
    assert warm_standby.WARM_STANDBY_VOLUME not in names
    for container in [*spec["initContainers"], *spec["containers"]]:
        mount_names = [mount["name"] for mount in container.get("volumeMounts", [])]
        assert warm_standby.WARM_STANDBY_VOLUME not in mount_names


def test_launch_engine_kubernetes_pod_spec_mounts_memory_emptydir_only_when_enabled(tmp_path):
    (tmp_path / "launch.json").write_text('{"schema": "narwhal.engine-launch"}\n', encoding="utf-8")
    (tmp_path / "container.env").write_text("", encoding="utf-8")
    base_plan: dict[str, Any] = {
        "backend": "vllm",
        "image": ENGINE_IMAGE,
        "args": ["--model", "/model"],
        "env": {},
        "endpoint": "http://127.0.0.1:8000",
        "side_channel_port": 5557,
        "attestation_port": 8010,
        "kv_events": None,
        "launcher_sha256": DIGEST_A,
        "kubernetes": {
            "namespace": "narwhal",
            "service_name": "engines",
            "sidecar_image": NARWHAL_IMAGE,
            "sidecar_user": 10002,
            "sidecar_group": 10002,
            "service_account": "narwhal-engine",
            "gpu_resource": "nvidia.com/gpu",
            "gpus": 2,
            "rdma_resource": None,
            "seccomp_unconfined": False,
            "runtime_check_seconds": 30.0,
            "api_key_secret": None,
            "model_volume": MODEL_VOLUME,
            "pod_files_sha256": {"pod.py": DIGEST_A},
        },
    }
    maps = ("narwhal-hooks-1", "narwhal-pod-1", "narwhal-launch-1")
    disabled_spec = launch_kubernetes.pod_spec(tmp_path, base_plan, [], maps)
    enabled_plan = copy.deepcopy(base_plan)
    enabled_plan["kubernetes"]["warm_standby"] = {
        "enabled": True,
        "size_limit": "64Gi",
        "min_host_ram_reserve_gib": 32,
    }
    enabled_spec = launch_kubernetes.pod_spec(tmp_path, enabled_plan, [], maps)

    assert all(v["name"] != warm_standby.WARM_STANDBY_VOLUME for v in disabled_spec["volumes"])
    assert {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "emptyDir": {"medium": "Memory", "sizeLimit": "64Gi"},
    } in enabled_spec["volumes"]
    by_name = {
        c["name"]: c.get("volumeMounts", [])
        for c in [*enabled_spec["initContainers"], *enabled_spec["containers"]]
    }
    assert {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "mountPath": warm_standby.WARM_STANDBY_MOUNT,
    } in by_name["checkpoint"]
    for name in ("runtime-check", "engine", "attestation"):
        assert {
            "name": warm_standby.WARM_STANDBY_VOLUME,
            "mountPath": warm_standby.WARM_STANDBY_MOUNT,
            "readOnly": True,
        } in by_name[name]


class _FakeNodesDeployment:
    """Minimal deployment stub for `Nodes._check_warm_standby_ram`."""

    def __init__(self, env: dict[str, str], node_objects: dict[str, dict[str, Any]]) -> None:
        self._env = env
        self._node_objects = node_objects

    def topology_env(self) -> dict[str, str]:
        """Return configured environment mapping."""
        return self._env

    def node(self, role: str) -> str:
        """Map `engine-1` to `gpu-a`."""
        return "gpu-a" if role == "engine-1" else "gpu-b"

    def _cluster(self) -> Any:
        """Return a cluster stub exposing `get`."""
        objects_by_name = self._node_objects

        class _ClusterStub:
            def get(self, _kind: str, name: str) -> dict[str, Any] | None:
                return objects_by_name.get(name)

        return _ClusterStub()


def test_kubernetes_discover_warm_standby_ram_check_accepts_headroom_and_refuses_shortfall(
    monkeypatch,
):
    gib = 1024**3
    env = {
        warm_standby.ENABLED_ENV: "true",
        warm_standby.SIZE_LIMIT_ENV: "64Gi",
        warm_standby.RESERVE_GIB_ENV: "32",
    }
    node_objects = {"gpu-a": {"status": {"allocatable": {"memory": "256Gi"}}}}
    nodes = Nodes(_FakeNodesDeployment(env, node_objects))  # type: ignore[arg-type]
    monkeypatch.setattr(nodes, "inventory", lambda: {"gpu-a": {"memory": "256Gi"}})

    nodes._check_warm_standby_ram(
        env,
        {"engine-1": {"host_memory": {"mem_available_bytes": 128 * gib}}},
        {"engine-1": {"bytes_verified": 40 * gib}},
    )

    with pytest.raises(ValueError, match="minHostRamReserveGib"):
        nodes._check_warm_standby_ram(
            env,
            {"engine-1": {"host_memory": {"mem_available_bytes": 60 * gib}}},
            {"engine-1": {"bytes_verified": 40 * gib}},
        )

    with pytest.raises(ValueError, match="sizeLimit"):
        nodes._check_warm_standby_ram(
            env,
            {"engine-1": {"host_memory": {"mem_available_bytes": 200 * gib}}},
            {"engine-1": {"bytes_verified": 70 * gib}},
        )


def test_kubernetes_fleet_request_roundtrips_cordon_and_restore_selectors():
    cordon_node = kubernetes_fleet.Request(NONCE, "cordon", node="gpu-a", deadline_s=180.0)
    cordon_group = kubernetes_fleet.Request(NONCE, "cordon", group="rack1")
    restore_all = kubernetes_fleet.Request(NONCE, "restore", all_engines=True)
    restore_ids = kubernetes_fleet.Request(NONCE, "restore", engines=("n1", "n2"))

    assert kubernetes_fleet.Request.parse(cordon_node.value()) == cordon_node
    assert kubernetes_fleet.Request.parse(cordon_group.value()) == cordon_group
    assert kubernetes_fleet.Request.parse(restore_all.value()) == restore_all
    assert kubernetes_fleet.Request.parse(restore_ids.value()) == restore_ids
    assert (
        kubernetes_fleet.required_controller_release("cordon")
        == kubernetes_fleet.WARM_STANDBY_RELEASE
    )
    assert (
        kubernetes_fleet.required_controller_release("restore")
        == kubernetes_fleet.WARM_STANDBY_RELEASE
    )

    for kwargs, match in (
        ({"verb": "cordon"}, "cordon names engines, node, or group"),
        (
            {"verb": "cordon", "engines": ("n1",), "node": "gpu-a"},
            "cordon names engines, node, or group",
        ),
        ({"verb": "cordon", "all_engines": True}, "restore only"),
        ({"verb": "restore"}, "restore names engines, node, group, or all"),
        ({"verb": "restore", "all_engines": True, "deadline_s": 10.0}, "cordon only"),
        ({"verb": "drain", "engines": ("n1",), "node": "gpu-a"}, "cordon or restore only"),
    ):
        with pytest.raises(ValueError, match=match):
            kubernetes_fleet.Request(NONCE, **kwargs)


class _StubCluster:
    """In-memory cluster stub for Kubernetes controller cordon/restore tests."""

    def __init__(self, pods: set[str], statefulsets: dict[str, dict[str, Any]]) -> None:
        self.pods = set(pods)
        self.statefulsets = copy.deepcopy(statefulsets)
        self.patches: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.deleted_pods: list[str] = []

    def get(self, kind: str, name: str) -> dict[str, Any] | None:
        """Return a pod or StatefulSet stub when present."""
        if kind == "pods":
            return {"metadata": {"name": name}} if name in self.pods else None
        if kind == "statefulsets":
            return self.statefulsets.get(name)
        return None

    def patch(self, kind: str, name: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
        """Record a JSON patch against a StatefulSet."""
        self.patches.append((kind, name, ops))
        if kind == "statefulsets" and name in self.statefulsets:
            for op in ops:
                if op.get("path") == "/spec/replicas":
                    self.statefulsets[name]["spec"]["replicas"] = op["value"]
        return self.statefulsets.get(name, {})

    def delete(self, kind: str, name: str) -> None:
        """Record a pod deletion."""
        if kind == "pods":
            self.pods.discard(name)
            self.deleted_pods.append(name)


def _make_controller_and_deployment(
    tmp_path: Path,
    cluster: _StubCluster,
    *,
    tree_sha: str = DIGEST_A,
    router_responses: list[dict[str, Any]] | None = None,
) -> tuple[FleetRequests, Any]:
    """Construct a `FleetRequests` worker and deployment stub backed by `tmp_path`."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    profiles_file = run_dir / "profiles.json"
    profiles_file.write_text('{"profiles": {}}\n', encoding="utf-8")
    calibration_file = run_dir / "calibration.json"
    calibration_file.write_text('{"candidate_deadline_s": 2.0}\n', encoding="utf-8")
    fleet_file = run_dir / "fleet.json"
    fleet_file.write_text(
        json.dumps(
            {
                "engines": [
                    {
                        "iid": "n1",
                        "url": "http://engine-1:8000",
                        "role": "prefill",
                        "node": "gpu-a",
                    },
                    {"iid": "n2", "url": "http://engine-2:8000", "role": "decode", "node": "gpu-b"},
                ],
                "profiles": {"path": str(profiles_file)},
                "engine": {"first_token_calibration_path": str(calibration_file)},
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, tuple[str, ...], dict[str, Any] | None]] = []
    queued = list(router_responses or [])

    class _RoutersStub:
        def fleet_request(
            self,
            _nonce: str,
            verb: str,
            engines: tuple[str, ...],
            _deadline_s: float | None,
            entry: dict[str, Any] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            calls.append((verb, engines, entry))
            if queued:
                return queued.pop(0)
            if verb == "remove":
                return {
                    "outcome": "ok",
                    "router": "http://router-0:8000",
                    "changes": [{"engine": engines[0], "left": True}],
                }
            return {"outcome": "ok", "router": "http://router-0:8000", "changes": []}

    class _EngineStagesStub:
        def pod_name(self, role: str) -> str:
            return role

        def statefulset_name(self, _role: str) -> str:
            return "engine"

    class _NodesStub:
        def pinned_tree(self) -> str:
            return tree_sha

    class _DeploymentStub:
        def __init__(self) -> None:
            self.env = {"NARWHAL_MODEL_TREE_SHA256": tree_sha}
            self.routers = _RoutersStub()
            self.engine_stages = _EngineStagesStub()
            self.nodes = _NodesStub()
            self.router_calls = calls

        def recorded(self, _stage: str) -> Path:
            return run_dir

        def fleet_file_path(self) -> Path:
            return fleet_file

        def node(self, role: str) -> str:
            return "gpu-a" if role == "engine-1" else "gpu-b"

        def cluster(self) -> _StubCluster:
            return cluster

        def controls(self, _cluster: Any, _obj: Any) -> bool:
            return True

    class _ControllerStub:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.status_lock = threading.Lock()
            self._pass_seq = 0
            self.namespace = "narwhal"
            self.fleet_answers: dict[str, Any] = {}
            self.written: dict[str, Any] = {}

        def monotonic(self) -> float:
            return 0.0

    worker = FleetRequests(_ControllerStub())  # type: ignore[arg-type]
    return worker, _DeploymentStub()


def test_controller_cordon_and_restore_persist_store_and_reuse_profiles(tmp_path, monkeypatch):
    cluster = _StubCluster(
        pods={"engine-1", "engine-2"},
        statefulsets={"engine": {"metadata": {"name": "engine"}, "spec": {"replicas": 2}}},
    )
    worker, deployment = _make_controller_and_deployment(tmp_path, cluster)
    run_dir = tmp_path / "run"
    monkeypatch.setattr(
        worker,
        "_delete_controlled_pod",
        lambda _dep, pod: (cluster.delete("pods", pod), "deleted")[1],
    )
    monkeypatch.setattr(worker, "_reconcile_after_pod_delete", lambda _f, _d, _dir: None)

    cordon_req = kubernetes_fleet.Request(NONCE, "cordon", node="gpu-b")
    cordon_doc = worker._cordon_request(
        {"metadata": {"name": "fleet"}}, deployment, run_dir, cordon_req
    )

    assert cordon_doc["outcome"] == "ok"
    assert cordon_doc["engines"] == ["n2"]
    assert cluster.deleted_pods == ["engine-2"]
    assert cluster.patches == []
    store = fleet_warm_standby.CordonStore(run_dir)
    cordoned = store.get("n2")
    assert cordoned is not None
    assert cordoned.model_tree_sha256 == DIGEST_A
    assert cordoned.gpu_footprint_mib == 0

    restore_req = kubernetes_fleet.Request(NONCE, "restore", all_engines=True)
    restore_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}}, deployment, run_dir, restore_req
    )

    assert restore_doc["outcome"] == "ok"
    assert restore_doc["reused_profiles"] == {"n2": True}
    assert store.load() == {}
    assert [verb for verb, _, _ in deployment.router_calls] == ["remove", "join"]


def test_controller_restore_refuses_mismatched_digest_before_reconciling(tmp_path, monkeypatch):
    cluster = _StubCluster(pods={"engine-1"}, statefulsets={})
    worker, deployment = _make_controller_and_deployment(tmp_path, cluster, tree_sha=DIGEST_B)
    run_dir = tmp_path / "run"
    store = fleet_warm_standby.CordonStore(run_dir)
    store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n2",
            role="engine-2",
            node="gpu-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256=DIGEST_A,
            pod_name="engine-2",
            engine_entry={"iid": "n2", "url": "http://engine-2:8000", "role": "decode"},
        )
    )
    reconciled = False

    def _fail_reconcile(*_args: Any) -> None:
        nonlocal reconciled
        reconciled = True

    monkeypatch.setattr(worker, "_reconcile_after_pod_delete", _fail_reconcile)

    restore_req = kubernetes_fleet.Request(NONCE, "restore", engines=("n2",))
    restore_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}}, deployment, run_dir, restore_req
    )

    assert restore_doc["outcome"] == "refused"
    assert "differs" in str(restore_doc["error"])
    assert reconciled is False
    assert deployment.router_calls == []
    assert store.get("n2") is not None
