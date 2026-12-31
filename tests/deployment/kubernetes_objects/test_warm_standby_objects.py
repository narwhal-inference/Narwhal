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
from narwhal.deployment.kubernetes.target.engines import Engines as KubernetesEngines
from narwhal.deployment.kubernetes.target.nodes import Nodes
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.pipeline import run_record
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
        def __init__(self) -> None:
            self.restored_roles: list[tuple[str, str]] = []
            self.restore_result: dict[str, Any] = {"model_tree_sha256": tree_sha}

        def pod_name(self, role: str) -> str:
            return role

        def statefulset_name(self, _role: str) -> str:
            return "engine"

        def restore_pod(
            self, role: str, *, expected_tree: str = "", nonce: str = ""
        ) -> dict[str, Any]:
            _ = nonce
            self.restored_roles.append((role, expected_tree))
            return dict(self.restore_result)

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
    assert deployment.engine_stages.restored_roles == [("engine-2", DIGEST_A)]
    assert store.load() == {}
    assert [verb for verb, _, _ in deployment.router_calls] == ["remove", "join"]


def test_controller_restore_refuses_mismatched_digest_before_reconciling(tmp_path):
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

    restore_req = kubernetes_fleet.Request(NONCE, "restore", engines=("n2",))
    restore_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}}, deployment, run_dir, restore_req
    )

    assert restore_doc["outcome"] == "refused"
    assert "differs" in str(restore_doc["error"])
    assert deployment.engine_stages.restored_roles == []
    assert deployment.router_calls == []
    assert store.get("n2") is not None


def test_controller_restore_refuses_empty_cordoned_digest_and_mismatched_live_digest(tmp_path):
    cluster = _StubCluster(pods={"engine-1"}, statefulsets={})
    worker, deployment = _make_controller_and_deployment(tmp_path, cluster, tree_sha=DIGEST_A)
    run_dir = tmp_path / "run"
    store = fleet_warm_standby.CordonStore(run_dir)
    store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n2",
            role="engine-2",
            node="gpu-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256="",
            pod_name="engine-2",
            engine_entry={"iid": "n2", "url": "http://engine-2:8000", "role": "decode"},
        )
    )

    empty_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}},
        deployment,
        run_dir,
        kubernetes_fleet.Request(NONCE, "restore", engines=("n2",)),
    )
    assert empty_doc["outcome"] == "refused"
    assert "missing" in str(empty_doc["error"])
    assert deployment.engine_stages.restored_roles == []
    assert deployment.router_calls == []

    # Even when saved cordoned digest matches, live pod verification mismatch must refuse.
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
    deployment.engine_stages.restore_result = {"model_tree_sha256": DIGEST_B}
    live_bad_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}},
        deployment,
        run_dir,
        kubernetes_fleet.Request(NONCE, "restore", engines=("n2",)),
    )
    assert live_bad_doc["outcome"] == "refused"
    assert "live pod checkpoint" in str(live_bad_doc["error"])
    assert deployment.router_calls == []
    assert store.get("n2") is not None


def test_controller_restore_only_starts_selected_cordoned_engine_leaving_others_stopped(tmp_path):
    cluster = _StubCluster(pods={"engine-1"}, statefulsets={})
    worker, deployment = _make_controller_and_deployment(tmp_path, cluster, tree_sha=DIGEST_A)
    run_dir = tmp_path / "run"
    store = fleet_warm_standby.CordonStore(run_dir)
    for iid, role, node in (("n2", "engine-2", "gpu-b"), ("n3", "engine-3", "gpu-c")):
        store.record(
            fleet_warm_standby.CordonedEngine(
                iid=iid,
                role=role,
                node=node,
                cordoned_at="2026-01-01T00:00:00Z",
                model_tree_sha256=DIGEST_A,
                pod_name=role,
                engine_entry={"iid": iid, "url": f"http://{role}:8000", "role": "decode"},
                gpu_footprint_mib=0,
            )
        )

    restore_doc = worker._restore_request(
        {"metadata": {"name": "fleet"}},
        deployment,
        run_dir,
        kubernetes_fleet.Request(NONCE, "restore", engines=("n2",)),
    )

    assert restore_doc["outcome"] == "ok"
    assert deployment.engine_stages.restored_roles == [("engine-2", DIGEST_A)]
    assert len(deployment.router_calls) == 1
    assert deployment.router_calls[0][2]["iid"] == "n2"
    assert store.get("n2") is None
    n3 = store.get("n3")
    assert n3 is not None
    assert n3.gpu_footprint_mib == 0


def test_engine_statefulset_and_pod_spec_support_node_scoped_tmpfs_path(
    fleet, engine_values, tmp_path
):
    enabled = dataclasses.replace(
        fleet,
        warm_standby_size_limit="96Gi",
        warm_standby_tmpfs_path="/mnt/narwhal-warm-standby",
    )
    spec = _statefulset_pod_spec(objects.engines(enabled, copy.deepcopy(engine_values)))
    assert {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "hostPath": {"path": "/mnt/narwhal-warm-standby", "type": "Directory"},
    } in spec["volumes"]

    (tmp_path / "launch.json").write_text('{"schema": "narwhal.engine-launch"}\n', encoding="utf-8")
    (tmp_path / "container.env").write_text("", encoding="utf-8")
    plan = {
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
            "warm_standby": {
                "size_limit": "64Gi",
                "tmpfs_path": "/mnt/narwhal-warm-standby",
            },
        },
    }
    pod_spec = launch_kubernetes.pod_spec(tmp_path, plan, [], ("h", "p", "l"))
    assert {
        "name": warm_standby.WARM_STANDBY_VOLUME,
        "hostPath": {"path": "/mnt/narwhal-warm-standby", "type": "Directory"},
    } in pod_spec["volumes"]
    for container in [*pod_spec["initContainers"], pod_spec["containers"][0]]:
        assert {"name": warm_standby.WARM_STANDBY_POD_ENV, "value": "1"} in container["env"]


def test_kubernetes_discover_warm_standby_ram_counts_multiple_engines_per_node(monkeypatch):
    gib = 1024**3
    env = {
        warm_standby.ENABLED_ENV: "true",
        warm_standby.SIZE_LIMIT_ENV: "64Gi",
        warm_standby.RESERVE_GIB_ENV: "32",
    }

    class _CoLocatedDeployment(_FakeNodesDeployment):
        def node(self, _role: str) -> str:
            return "gpu-a"

    nodes = Nodes(_CoLocatedDeployment(env, {}))  # type: ignore[arg-type]
    monkeypatch.setattr(nodes, "inventory", lambda: {"gpu-a": {"memory": "256Gi"}})

    # 2 pods x 64Gi + 32Gi reserve = 160Gi required; 140Gi must be refused.
    with pytest.raises(ValueError, match="minHostRamReserveGib"):
        nodes._check_warm_standby_ram(
            env,
            {
                "engine-1": {"host_memory": {"mem_available_bytes": 140 * gib}},
                "engine-2": {"host_memory": {"mem_available_bytes": 140 * gib}},
            },
            {
                "engine-1": {"bytes_verified": 40 * gib},
                "engine-2": {"bytes_verified": 40 * gib},
            },
        )

    # 170Gi satisfies 2 pods x 64Gi + 32Gi reserve.
    nodes._check_warm_standby_ram(
        env,
        {
            "engine-1": {"host_memory": {"mem_available_bytes": 170 * gib}},
            "engine-2": {"host_memory": {"mem_available_bytes": 170 * gib}},
        },
        {
            "engine-1": {"bytes_verified": 40 * gib},
            "engine-2": {"bytes_verified": 40 * gib},
        },
    )

    # Shared node-scoped tmpfsPath uses 1 x 64Gi + 32Gi = 96Gi, so 110Gi passes.
    shared_env = {**env, warm_standby.TMPFS_PATH_ENV: "/mnt/narwhal-warm-standby"}
    nodes._check_warm_standby_ram(
        shared_env,
        {
            "engine-1": {"host_memory": {"mem_available_bytes": 110 * gib}},
            "engine-2": {"host_memory": {"mem_available_bytes": 110 * gib}},
        },
        {
            "engine-1": {"bytes_verified": 40 * gib},
            "engine-2": {"bytes_verified": 40 * gib},
        },
    )


def test_kubernetes_engines_probes_and_start_respect_cordon_store(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    store = fleet_warm_standby.CordonStore(run_dir)
    store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n2",
            role="engine-2",
            node="gpu-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256=DIGEST_A,
            pod_name="engine-2",
            gpu_footprint_mib=0,
        )
    )
    cluster = _StubCluster(pods=set(), statefulsets={})

    class _Dep:
        def __init__(self) -> None:
            self.directory = run_dir
            self.announced: list[str] = []

        def cluster(self, _ctx: Any = None) -> _StubCluster:
            return cluster

        def announce(self, line: str) -> None:
            self.announced.append(line)

    stages = KubernetesEngines(_Dep())  # type: ignore[arg-type]
    rec1 = {"pod": "engine-1", "pod_uid": "u1", "container_id": "c1", "started_at": "t1"}
    rec2 = {"pod": "engine-2", "pod_uid": "u2", "container_id": "c2", "started_at": "t2"}

    # Cordoned engine-2 holds without touching cluster; non-cordoned engine-1 is reported gone.
    assert stages.engine_running("engine-2", rec2) == rec2
    assert stages.sidecar_running("engine-2", rec2) == rec2
    assert stages.engine_running("engine-1", rec1) is None

    # Defense in depth: engine_start skips cordoned engine without unblocking PLACEMENT_GATE.
    class _StartCtx:
        def __init__(self) -> None:
            self.instance = "engine-2"
            self.previous = {"products": {"engine_identity": rec2}}

    outcome = stages.engine_start(_StartCtx())  # type: ignore[arg-type]
    assert outcome.products["engine_identity"] == rec2
    assert cluster.patches == []


def test_kubernetes_restore_pod_pins_checks_annotates_and_updates_run_record(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    prep_dir = run_dir / "prepare" / "launch"
    prep_dir.mkdir(parents=True)
    (prep_dir / "launch.json").write_text(
        json.dumps({"model_tree_sha256": DIGEST_A}) + "\n", encoding="utf-8"
    )
    check_dir = run_dir / "check"
    check_dir.mkdir()

    def _stage_entry(stage: str, directory: str, products: dict[str, Any]) -> dict[str, Any]:
        return {
            "stage": stage,
            "scope": "E",
            "instance": "engine-2",
            "status": run_record.PASSED,
            "attempt": 1,
            "directory": directory,
            "definition": "sha256:" + DIGEST_A,
            "input_digests": {},
            "outputs": [],
            "live_outputs": [],
            "products": products,
            "processes": [],
            "command": None,
            "started_at": 1.0,
            "ended_at": 2.0,
            "failure": None,
            "invalidation": None,
            "jobs": [],
            "job_uids": {},
            "stale_jobs": [],
            "reasons": [],
            "observed_at": {},
            "reused": None,
        }

    run_record.write(
        run_dir,
        {
            "run_id": NONCE,
            "target": "kubernetes",
            "narwhal_version": "0.67.0",
            "revision": "rev-1",
            "graph_sha256": "sha256:" + DIGEST_A,
            "created_at": 1.0,
            "updated_at": 2.0,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": {
                run_record.key("engine-prepare", "engine-2"): _stage_entry(
                    "engine-prepare", "prepare", {}
                ),
                run_record.key("engine-start", "engine-2"): _stage_entry(
                    "engine-start",
                    "start",
                    {"engine_identity": {"pod": "engine-2", "pod_uid": "old-uid"}},
                ),
                run_record.key("engine-check", "engine-2"): _stage_entry(
                    "engine-check", "check", {}
                ),
                run_record.key("sidecar-start", "engine-2"): _stage_entry(
                    "sidecar-start",
                    "sidecar",
                    {"sidecar_identity": {"pod": "engine-2", "pod_uid": "old-uid"}},
                ),
            },
        },
    )

    pod_doc: dict[str, Any] = {
        "metadata": {"name": "engine-2", "uid": "new-uid-2", "annotations": {}},
        "spec": {
            "nodeName": "gpu-b",
            "schedulingGates": [{"name": "narwhal-inference.com/placement"}],
        },
        "status": {
            "containerStatuses": [
                {
                    "name": "engine",
                    "ready": True,
                    "containerID": "containerd://eng-2",
                    "imageID": "img-1",
                    "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
                },
                {
                    "name": "attestation",
                    "ready": True,
                    "containerID": "containerd://att-2",
                    "imageID": "img-2",
                    "state": {"running": {"startedAt": "2026-01-01T00:00:01Z"}},
                },
            ]
        },
    }
    sts_doc: dict[str, Any] = {"metadata": {"name": "engine"}, "spec": {"replicas": 0}}
    patches: list[tuple[str, str, list[dict[str, Any]]]] = []

    class _PodCluster:
        def get(self, kind: Any, name: str) -> dict[str, Any] | None:
            if str(getattr(kind, "plural", kind)) == "pods" and name == "engine-2":
                return pod_doc
            if str(getattr(kind, "plural", kind)) == "statefulsets" and name == "engine":
                return sts_doc
            return None

        def patch(self, kind: Any, name: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
            k = str(getattr(kind, "plural", kind))
            patches.append((k, name, ops))
            if k == "statefulsets":
                sts_doc["spec"]["replicas"] = ops[0]["value"]
            if k == "pods":
                for op in ops:
                    if op.get("op") == "remove" and "/schedulingGates/" in str(op.get("path")):
                        pod_doc["spec"]["schedulingGates"] = []
                    elif op.get("op") == "add" and "checked-launch" in str(op.get("path")):
                        pod_doc["metadata"]["annotations"][launch_kubernetes.CHECKED_ANNOTATION] = (
                            op["value"]
                        )
            return pod_doc

    class _Gates:
        def begin(self, _ctx: Any) -> None:
            pass

        def clean_up(self, _ctx: Any) -> None:
            pass

        def narwhal_gate(self, ctx: Any, _kind: str, _script: str, _ret: Any, _files: Any) -> Any:
            (ctx.directory / "checked.json").write_text(
                json.dumps({"pod_uid": "new-uid-2", "backend": "kubernetes"}), encoding="utf-8"
            )
            (ctx.directory / "checkpoint.json").write_text(
                json.dumps(
                    {
                        "pod_uid": "new-uid-2",
                        "model_tree_sha256": DIGEST_A,
                        "warm_standby": {"model_tree_sha256": DIGEST_A, "cache_hit": True},
                    }
                ),
                encoding="utf-8",
            )

            class _Res:
                log = ctx.directory / "gate.log"

            return _Res()

    class _Dep:
        def __init__(self) -> None:
            self.directory = run_dir
            self.env = {
                warm_standby.ENABLED_ENV: "true",
                warm_standby.SIZE_LIMIT_ENV: "64Gi",
            }
            self.gates = _Gates()

        def cluster(self, _ctx: Any = None) -> _PodCluster:
            return _PodCluster()

        def controls(self, _cluster: Any, _obj: Any) -> bool:
            return True

        def engines(self) -> list[str]:
            return ["engine-1", "engine-2", "engine-3"]

        def node(self, role: str) -> str:
            return {"engine-1": "gpu-a", "engine-2": "gpu-b", "engine-3": "gpu-c"}[role]

        def attestation_url(self, role: str) -> str:
            return f"http://{role}.engines.narwhal.svc:9002/v1/attestation"

        def limited(self, seconds: float) -> float:
            return seconds

        def clock(self) -> float:
            return 0.0

        def pause(self, _seconds: float) -> None:
            pass

        def announce(self, _line: str) -> None:
            pass

        def node_lost(self, _cluster: Any, _node: str) -> str:
            return ""

        def recorded(self, stage: str, instance: str = "") -> Path:
            entry = run_record.read(run_dir)["stages"][run_record.key(stage, instance)]
            return run_dir / entry["directory"]

    engines = KubernetesEngines(_Dep())  # type: ignore[arg-type]
    live = engines.restore_pod("engine-2", expected_tree=DIGEST_A, nonce=NONCE)

    assert live["pod_uid"] == "new-uid-2"
    assert live["model_tree_sha256"] == DIGEST_A
    assert sts_doc["spec"]["replicas"] == 3
    assert pod_doc["spec"]["schedulingGates"] == []
    assert launch_kubernetes.CHECKED_ANNOTATION in pod_doc["metadata"]["annotations"]
    updated = run_record.read(run_dir)["stages"]
    assert (
        updated[run_record.key("engine-start", "engine-2")]["products"]["engine_identity"][
            "pod_uid"
        ]
        == "new-uid-2"
    )
    assert (
        updated[run_record.key("sidecar-start", "engine-2")]["products"]["sidecar_identity"][
            "pod_uid"
        ]
        == "new-uid-2"
    )
    assert all(name != "engine-3" for _, name, _ in patches)
