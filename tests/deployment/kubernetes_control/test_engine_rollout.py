"""Tests for Kubernetes rolling engine-image upgrades."""

from __future__ import annotations

import base64
import copy
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import yaml

from narwhal.config import EngineContract
from narwhal.contracts import ATTESTATION, versioned
from narwhal.deployment import kubernetes_gate, remote
from narwhal.deployment.capacity import cache_groups
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes import placement, rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.controller import reconcile
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.kubernetes.target.engines import CHECKED_ANNOTATION
from narwhal.deployment.launch_engine import checkpoint as checkpoint_manifest
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.launch_engine.evidence import write_json
from narwhal.deployment.launch_engine.plan import prepare as prepare_launch
from narwhal.deployment.pipeline import run_record, target_stages
from narwhal.deployment.pipeline.graph import LIVE
from narwhal.deployment.pipeline.run_record import PASSED, key
from narwhal.deployment.pipeline.runner.run import Run
from narwhal.deployment.provision import discovery
from narwhal.deployment.provision.engine_launch import load_launches, profiling_limits
from narwhal.deployment.spec.fleet_resource.crd import crd
from narwhal.deployment.spec.inputs import node_number
from narwhal.deployment.spec.role_env import (
    helpers,
    read_environment,
    select_values,
    write_environment,
)
from narwhal.files import digest as file_digest
from narwhal.profiling import calibration as calibration_module
from narwhal.profiling import store as profile_store
from narwhal.profiling.model import nominal_profile, profile_row
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    LEASE,
    NODE,
    POD,
    STATEFUL_SET,
    ApiClient,
    Connection,
    ServiceAccountToken,
    cluster_ssl_context,
)

from .apiserver import api_server, binaries, install_crd
from .conftest import (
    ENGINE_IMAGE,
    FLEET_UID,
    GPU,
    KEY_REPORT,
    NAMESPACE,
    NARWHAL_IMAGE,
    OWNER,
    TREE,
    Clock,
    FakeApi,
    condition,
    gate_log,
    ready_node,
)
from .test_apiserver import RBAC, helm, put_node
from .test_reconcile import reconcile_once

pytestmark = pytest.mark.timeout(30)

NEXT_ENGINE_IMAGE = "registry.example.com/engine@sha256:" + "9" * 64
NODES_5 = ("gpu-a", "gpu-b", "gpu-c", "gpu-d", "gpu-e")


def _model_dir(root: Path) -> tuple[Path, str]:
    model = root / "model"
    model.mkdir(parents=True, exist_ok=True)
    (model / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["TestModel"],
                "torch_dtype": "bfloat16",
                "max_position_embeddings": 4096,
                "num_key_value_heads": 8,
                "head_dim": 128,
                "num_hidden_layers": 32,
            }
        )
    )
    (model / "tokenizer_config.json").write_text("{}")
    (model / "weights.safetensors").write_bytes(b"weights")
    tree = str(checkpoint_manifest.inspect_checkpoint(model)["model_tree_sha256"])
    return model, tree


def _contract_for(image: str, *, version: str = "0.11.0") -> EngineContract:
    return EngineContract(
        engine_version=version,
        image_digest=image.rpartition("@")[2],
        transfer_version="0.6.0",
        connector_version=1,
        model_architecture="TestModel",
        model_dtype="bfloat16",
        kv_heads=8,
        head_size=128,
        hidden_layers=32,
        attention_backend="FLASH_ATTN",
        kv_cache_dtype="auto",
        cross_layers_blocks=False,
        hybrid_kv_cache_manager=False,
        connector="nixl",
        kv_role="kv_both",
        transfer_mode="direct",
        speculative_config="none",
        enforce_handshake_compat=True,
    )


def _attestation_doc(image: str, role: str, *, version: str = "0.11.0") -> dict[str, Any]:
    contract = _contract_for(image, version=version)
    fields = contract.fields()
    sources = {
        name: "attested"
        for name, value in fields.items()
        if isinstance(value, bool) or (value is not None and value != "" and value != 0)
    }
    return versioned(
        ATTESTATION,
        {
            "contract": fields,
            "sources": sources,
            "launch": {
                "argv": ["vllm", "serve", "/model"],
                "env": {"CUDA_VISIBLE_DEVICES": "0"},
                "model_config_sha256": "1" * 64,
            },
        },
    )


def _cache_layout_doc(image: str, model_sha: str, launch_sha: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "sizing": cache_groups.LAYOUT_SIZING,
        "image": image,
        "model_config_sha256": model_sha,
        "launch_config_sha256": launch_sha,
        "ranks": [
            {
                "rank": 0,
                "kv_cache_bytes_per_token": 1024,
                "page_bytes": 16384,
                "layers": [{"layer": "0", "bytes": 1024}],
            }
        ],
    }


def _calibration_doc(contract: EngineContract, iids: list[str], namespace: str) -> dict[str, Any]:
    return {
        "schema": calibration_module.SCHEMA,
        "schema_version": 1,
        "status": "complete",
        "model": "test-model",
        "contract_fingerprint": contract.fingerprint(),
        "engine_urls": {
            iid: f"http://engine-{iid[1:]}.engines.{namespace}.svc:{8000 + int(iid[1:])}"
            for iid in iids
        },
        "captured_at_unix": 1_700_000_000.0,
        "process_starts": dict.fromkeys(iids, 1_700_000_000.0),
        "duration_s": 1.0,
        "input_tokens": [64],
        "samples_per_group": 10,
        "groups": [],
        "attempts": [],
        "changed_generations": [],
        "generation_errors": [],
        "generations": dict.fromkeys(iids, "g1"),
        "candidate_deadline_s": 0.5,
    }


def _profiles_docs(iids: list[str], *, pad_bytes: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
    rows = [
        nominal_profile(
            iid,
            prefill_token_s=0.001,
            token_interval_s=0.005,
            kv_capacity_tokens=65536,
            max_requests=64,
        )
        for iid in iids
    ]
    profiles = {
        "schema": "narwhal.profiles",
        "schema_version": 1,
        "profiles": [profile_row(row) for row in rows],
    }
    engines: dict[str, dict[str, Any]] = {row.iid: {"profile": asdict(row)} for row in rows}
    if pad_bytes > 0 and iids:
        engines[iids[0]]["padding"] = "x" * pad_bytes
    samples = {"method_version": profile_store.METHOD_VERSION, "engines": engines}
    return profiles, samples


def _five_engine_fleet(
    namespace: str = NAMESPACE,
    image: str = ENGINE_IMAGE,
    tree: str = TREE,
    nodes: tuple[str, ...] = NODES_5,
) -> dict[str, Any]:
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {
            "name": "fleet",
            "namespace": namespace,
            "uid": FLEET_UID,
            "generation": 1,
        },
        "spec": {
            "engines": {
                "image": image,
                "model": {"name": "test-model", "treeSha256": tree},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                "resources": {"gpu": GPU},
                "nodes": [{"node": name} for name in nodes],
            },
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
        },
    }


class _RolloutHarness:
    """In-memory cluster and router simulator driving Kubernetes rolling engine upgrades."""

    def __init__(
        self,
        api: Any,
        *,
        namespace: str,
        model_dir: Path,
        tree_sha: str,
        state_pvc: Path,
        nodes: tuple[str, ...] = NODES_5,
        image_versions: dict[str, str] | None = None,
        live_server: Any = None,
        admin_client: Any = None,
    ) -> None:
        self.api = api
        self.namespace = namespace
        self.model_dir = model_dir
        self.tree_sha = tree_sha
        self.state_pvc = state_pvc
        self.nodes = tuple(nodes)
        self.model_sha = file_digest(model_dir / "config.json")
        self.image_versions = image_versions or {
            ENGINE_IMAGE: "0.11.0",
            NEXT_ENGINE_IMAGE: "0.12.0",
        }
        self.live_server = live_server
        self.admin_client = admin_client
        self._pod_seq = itertools.count(1)
        self.sts_revisions: dict[str, tuple[int, str]] = {}
        self.pod_images: dict[str, str] = {}
        self.launch_config_sha: dict[tuple[str, str], str] = {}
        self.router_url = f"http://router-0.routers.{namespace}.svc.cluster.local:8000"
        self.router_urls = [
            f"http://router-{n}.routers.{namespace}.svc.cluster.local:8000" for n in (0, 1)
        ]
        self.current_contract = _contract_for(ENGINE_IMAGE, version="0.11.0")
        self.next_contract: dict[str, Any] | None = None
        count = len(self.nodes)
        prefill_count = 1 if count < 4 else 2
        self.engine_builds: dict[str, str] = {f"n{i}": "current" for i in range(1, count + 1)}
        self.members: dict[str, dict[str, Any]] = {
            f"n{i}": {
                "role": "prefill" if i <= prefill_count else "decode",
                "state": "active",
                "accepts_new": True,
            }
            for i in range(1, count + 1)
        }
        self.events: list[tuple[str, Any]] = []
        self.discovery_resources: list[dict[str, Any]] = []
        self.evidence_pushes: list[list[str]] = []
        self.fail_discovery = False
        self.fail_attest_role: str | None = None
        self.fail_cache_geometry_role: str | None = None
        self.fail_promote_cal = False
        self.fail_calibrate_for_iid: str | None = None
        self.evidence_snapshots: list[tuple[list[str], bytes]] = []
        self.on_builds_verb: Any = None
        self.stop_engines_deleted: list[str] = []
        self._recreating_pod = False

    def _assert_serving_pair(self, context: str) -> None:
        by_build: dict[str, set[str]] = {}
        for iid, row in self.members.items():
            if row["state"] == "active" and row["accepts_new"]:
                build = self.engine_builds.get(iid, "current")
                by_build.setdefault(build, set()).add(row["role"])
        assert any({"prefill", "decode"} <= roles for roles in by_build.values()), (
            f"lost live same-build split pair after {context}: "
            f"{self.members} / {self.engine_builds}"
        )

    def _set_status(self, path: str, body: dict[str, Any]) -> None:
        if self.live_server is None:
            return
        with self.live_server.http() as http:
            reply = http.put(path, json=body)
            if not reply.is_success:
                raise RuntimeError(f"{path}: {reply.status_code} {reply.text}")

    def _put_pod(self, pod: dict[str, Any]) -> dict[str, Any]:
        if self.admin_client is None:
            return self.api.put(POD, pod)
        name = pod["metadata"]["name"]
        existing = self.admin_client.get(POD, name)
        if existing is not None:
            with self.live_server.http() as http:
                http.delete(f"/api/v1/namespaces/{self.namespace}/pods/{name}?gracePeriodSeconds=0")
        spec_only = {k: v for k, v in pod.items() if k != "status"}
        created = self.admin_client.create(POD, spec_only)
        if "status" in pod:
            updated = {**created, "status": pod["status"]}
            self._set_status(f"/api/v1/namespaces/{self.namespace}/pods/{name}/status", updated)
            created = self.admin_client.get(POD, name) or updated
        return created

    def make_engine_pod(
        self,
        role: str,
        node: str,
        image: str,
        revision: str,
        *,
        gated: bool = False,
        owner_ref: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        seq = next(self._pod_seq)
        self.pod_images[role] = image
        spec: dict[str, Any] = {
            "containers": [
                {"name": "engine", "image": image},
                {"name": "attestation", "image": NARWHAL_IMAGE},
            ],
        }
        if gated:
            spec["schedulingGates"] = [{"name": "narwhal-inference.com/placement"}]
        else:
            spec["nodeName"] = node
        metadata: dict[str, Any] = {
            "name": role,
            "labels": {
                "app.kubernetes.io/name": "narwhal",
                "app.kubernetes.io/component": "engine",
                "controller-revision-hash": revision,
            },
            "ownerReferences": [owner_ref] if owner_ref else [OWNER],
        }
        statuses = (
            []
            if gated
            else [
                {
                    "name": "engine",
                    "image": image,
                    "imageID": image,
                    "ready": True,
                    "containerID": f"containerd://eng-{role}-{seq}",
                    "state": {"running": {"startedAt": f"2026-01-01T00:00:{seq % 60:02d}Z"}},
                },
                {
                    "name": "attestation",
                    "image": NARWHAL_IMAGE,
                    "imageID": NARWHAL_IMAGE,
                    "ready": True,
                    "containerID": f"containerd://sid-{role}-{seq}",
                    "state": {"running": {"startedAt": f"2026-01-01T00:00:{seq % 60:02d}Z"}},
                },
            ]
        )
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": metadata,
            "spec": spec,
            "status": {
                "phase": "Pending" if gated else "Running",
                "conditions": [{"type": "Ready", "status": "False" if gated else "True"}],
                "containerStatuses": statuses,
            },
        }

    def make_router_pod(
        self, name: str, revision: str, owner_ref: dict[str, Any]
    ) -> dict[str, Any]:
        seq = next(self._pod_seq)
        started = f"2026-01-01T00:{seq // 60:02d}:{seq % 60:02d}Z"
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": name,
                "labels": {
                    "app.kubernetes.io/name": "narwhal",
                    "app.kubernetes.io/component": "router",
                    "controller-revision-hash": revision,
                },
                "ownerReferences": [owner_ref],
            },
            "spec": {
                "nodeName": "gpu-a",
                "containers": [{"name": "router", "image": NARWHAL_IMAGE}],
            },
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [
                    {
                        "name": "router",
                        "image": NARWHAL_IMAGE,
                        "imageID": NARWHAL_IMAGE,
                        "ready": True,
                        "containerID": f"containerd://{name}-{seq}",
                        "state": {"running": {"startedAt": started}},
                    }
                ],
            },
        }

    def attach_api_hooks(self, target_api: Any, *, engine_owner_uid: str) -> None:
        real_apply = target_api.apply
        real_delete = target_api.delete
        real_patch = target_api.patch

        def wrapped_apply(kind: Any, obj: Any, **kwargs: Any) -> dict[str, Any]:
            existing_uid = None
            if self.admin_client is None:
                prev = target_api.objects.get((kind.plural, obj["metadata"]["name"]))
                if prev is not None:
                    existing_uid = (prev.get("metadata") or {}).get("uid")
            result = real_apply(kind, obj, **kwargs)
            if existing_uid is not None and self.admin_client is None:
                result["metadata"]["uid"] = existing_uid
                target_api.objects[(kind.plural, obj["metadata"]["name"])]["metadata"]["uid"] = (
                    existing_uid
                )
            if kind is STATEFUL_SET:
                name = obj["metadata"]["name"]
                gen = int(result["metadata"].get("generation") or 1)
                prev_gen, _ = self.sts_revisions.get(name, (0, ""))
                if self.admin_client is None:
                    gen = prev_gen + 1
                    result["metadata"]["generation"] = gen
                rev = f"{name}-rev-{gen}"
                self.sts_revisions[name] = (gen, rev)
                sts_status = {
                    "observedGeneration": gen,
                    "updateRevision": rev,
                    "currentRevision": rev if name == "router" else f"{name}-rev-1",
                    "replicas": int(obj["spec"]["replicas"]),
                    "readyReplicas": int(obj["spec"]["replicas"]),
                }
                result["status"] = sts_status
                if self.admin_client is None:
                    target_api.objects[(STATEFUL_SET.plural, name)]["metadata"]["generation"] = gen
                    target_api.objects[(STATEFUL_SET.plural, name)]["status"] = sts_status
                else:
                    self._set_status(
                        f"/apis/apps/v1/namespaces/{self.namespace}/statefulsets/{name}/status",
                        result,
                    )
                if name == "router":
                    ref = {
                        "apiVersion": "apps/v1",
                        "kind": "StatefulSet",
                        "name": "router",
                        "uid": result["metadata"]["uid"],
                        "controller": True,
                    }
                    for rpod in ("router-0", "router-1"):
                        self._put_pod(self.make_router_pod(rpod, rev, ref))
                    lease_doc = {
                        "apiVersion": "coordination.k8s.io/v1",
                        "kind": "Lease",
                        "metadata": {"name": kubernetes_objects.ROUTER_LEASE},
                        "spec": {
                            "holderIdentity": "router-0:abc",
                            "acquireTime": "2026-01-01T23:59:59.000000Z",
                        },
                    }
                    if self.admin_client is None:
                        target_api.put(LEASE, lease_doc)
                    else:
                        if self.admin_client.get(LEASE, kubernetes_objects.ROUTER_LEASE):
                            self.admin_client.delete(LEASE, kubernetes_objects.ROUTER_LEASE)
                        self.admin_client.create(LEASE, lease_doc)
            elif kind is DEPLOYMENT and obj["metadata"]["name"] == kubernetes_objects.HAPROXY:
                gen = int(result["metadata"].get("generation") or 1)
                replicas = int(obj["spec"].get("replicas", 1))
                dep_status = {
                    "observedGeneration": gen,
                    "replicas": replicas,
                    "readyReplicas": replicas,
                    "updatedReplicas": replicas,
                    "availableReplicas": replicas,
                }
                result["status"] = dep_status
                if self.admin_client is None:
                    target_api.objects[(DEPLOYMENT.plural, obj["metadata"]["name"])]["status"] = (
                        dep_status
                    )
                else:
                    self._set_status(
                        f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{obj['metadata']['name']}/status",
                        result,
                    )
            return result

        def wrapped_delete(kind: Any, name: str, **kwargs: Any) -> bool:
            if kind is STATEFUL_SET and name == engine_set.STATEFULSET:
                self.stop_engines_deleted.append(name)
            removed = real_delete(kind, name, **kwargs)
            if self.admin_client is not None and kind is JOB:
                pod_name = f"{name}-pod"
                self.admin_client.delete(POD, pod_name)
                live_job = self.admin_client.get(JOB, name)
                if live_job is not None and (live_job.get("metadata") or {}).get("finalizers"):
                    self.admin_client.patch(
                        JOB, name, [{"op": "remove", "path": "/metadata/finalizers"}]
                    )
            if kind is STATEFUL_SET and name == engine_set.STATEFULSET:
                for i in range(1, len(self.nodes) + 1):
                    real_delete(POD, f"engine-{i}")
            if kind is POD and re.fullmatch(r"engine-[0-9]+", name) and not self._recreating_pod:
                sts = target_api.get(STATEFUL_SET, engine_set.STATEFULSET)
                if sts is not None:
                    rev = sts["status"]["updateRevision"]
                    containers = sts["spec"]["template"]["spec"]["containers"]
                    eng_image = next(c["image"] for c in containers if c["name"] == "engine")
                    node = self.nodes[node_number(name) - 1]
                    ref = {
                        "apiVersion": "apps/v1",
                        "kind": "StatefulSet",
                        "name": engine_set.STATEFULSET,
                        "uid": sts["metadata"]["uid"],
                        "controller": True,
                    }
                    self._recreating_pod = True
                    try:
                        self._put_pod(
                            self.make_engine_pod(
                                name, node, eng_image, rev, gated=True, owner_ref=ref
                            )
                        )
                    finally:
                        self._recreating_pod = False
            return removed

        def wrapped_patch(kind: Any, name: str, operations: Any, **kwargs: Any) -> dict[str, Any]:
            patched = real_patch(kind, name, operations, **kwargs)
            if (
                kind is POD
                and re.fullmatch(r"engine-[0-9]+", name)
                and not (patched.get("spec") or {}).get("schedulingGates")
                and not (patched.get("spec") or {}).get("nodeName")
            ):
                node = self.nodes[node_number(name) - 1]
                image = self.pod_images[name]
                seq = next(self._pod_seq)
                statuses = [
                    {
                        "name": "engine",
                        "image": image,
                        "imageID": image,
                        "ready": True,
                        "containerID": f"containerd://eng-{name}-{seq}",
                        "state": {"running": {"startedAt": f"2026-01-01T00:01:{seq % 60:02d}Z"}},
                    },
                    {
                        "name": "attestation",
                        "image": NARWHAL_IMAGE,
                        "imageID": NARWHAL_IMAGE,
                        "ready": True,
                        "containerID": f"containerd://sid-{name}-{seq}",
                        "state": {"running": {"startedAt": f"2026-01-01T00:01:{seq % 60:02d}Z"}},
                    },
                ]
                if self.admin_client is None:
                    stored = target_api.objects[(POD.plural, name)]
                    stored["spec"]["nodeName"] = node
                    stored["status"] = {
                        "phase": "Running",
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": statuses,
                    }
                    patched = copy.deepcopy(stored)
                else:
                    uid = patched["metadata"]["uid"]
                    # Bind through the subresource to keep the same pod UID on kube-apiserver.
                    with self.live_server.http() as http:
                        binding = {
                            "apiVersion": "v1",
                            "kind": "Binding",
                            "metadata": {"name": name, "namespace": self.namespace, "uid": uid},
                            "target": {"apiVersion": "v1", "kind": "Node", "name": node},
                        }
                        http.post(
                            f"/api/v1/namespaces/{self.namespace}/pods/{name}/binding",
                            json=binding,
                        ).raise_for_status()
                    live = self.admin_client.get(POD, name)
                    live["status"] = {
                        "phase": "Running",
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": statuses,
                    }
                    self._set_status(
                        f"/api/v1/namespaces/{self.namespace}/pods/{name}/status", live
                    )
                    patched = self.admin_client.get(POD, name)
            return patched

        target_api.apply = wrapped_apply
        target_api.delete = wrapped_delete
        target_api.patch = wrapped_patch

    def _unpack_inputs(self, job: dict[str, Any]) -> dict[str, bytes]:
        reader = self.admin_client or self.api
        cm_name = job["metadata"]["name"]
        cm = reader.get(CONFIG_MAP, cm_name)
        if cm is None:
            return {}
        raw: dict[str, bytes] = {}
        for k, v in (cm.get("binaryData") or {}).items():
            raw[k] = base64.b64decode(v)
        for k, v in (cm.get("data") or {}).items():
            raw[k] = v.encode()
        if kubernetes_gate.INPUTS in raw:
            buf = BytesIO(raw[kubernetes_gate.INPUTS])
            unpacked: dict[str, bytes] = {}
            with tarfile.open(fileobj=buf, mode="r:gz") as archive:
                for member in archive.getmembers():
                    if member.isfile():
                        extracted = archive.extractfile(member)
                        assert extracted is not None
                        unpacked[member.name] = extracted.read()
            return unpacked
        return raw

    def run_job(self, job: dict[str, Any]) -> tuple[Any, ...]:
        name = job["metadata"]["name"]
        labels = job["metadata"].get("labels") or {}
        kind = labels.get("narwhal-inference.com/gate", "")
        container = job["spec"]["template"]["spec"]["containers"][0]
        cmd_text = " ".join(container["command"])

        if kind == "key-check" or name.startswith("key-check"):
            return "Complete", gate_log({"key.json": json.dumps(KEY_REPORT).encode()})

        if kind == "discovery":
            self.discovery_resources.append(dict(container.get("resources") or {}))
            if self.fail_discovery:
                return "Failed", "narwhal-probe: failed to pull candidate image\n"
            image = container["image"]
            version = self.image_versions.get(image, "0.12.0")
            observed = {
                "model_sha256": self.model_sha,
                "model_dtype": "bfloat16",
                "model_context_length": 4096,
                "conv_state_layers": 0,
                "packages": {"vllm": version, "nixl": "0.6.0"},
                "image_environment": {},
            }
            checkpoint = {
                "model_tree_sha256": self.tree_sha,
                "file_count": 3,
                "files": [{"path": "config.json", "sha256": self.model_sha}],
            }
            pod_status = {
                "containerStatuses": [
                    {
                        "name": "gate",
                        "image": image,
                        "imageID": image,
                        "state": {"terminated": {"exitCode": 0}},
                    }
                ]
            }
            return (
                "Complete",
                gate_log(
                    {
                        "observed.json": json.dumps(observed).encode(),
                        "checkpoint.json": json.dumps(checkpoint).encode(),
                        "model-config.json": (self.model_dir / "config.json").read_bytes(),
                    }
                ),
                pod_status,
            )

        if kind == "prepare":
            files = self._unpack_inputs(job)
            work = self.state_pvc / "_prep" / name
            if work.exists():
                shutil.rmtree(work)
            work.mkdir(parents=True, exist_ok=True)
            for rel, data in files.items():
                dest = work / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            launch_cfg = next((work / "config").glob("engine-launch.*.json"))
            role_from_cfg = launch_cfg.stem.removeprefix("engine-launch.")
            env = read_environment(work / ".env")
            self.launch_config_sha[(role_from_cfg, env["NARWHAL_ENGINE_IMAGE"])] = file_digest(
                launch_cfg
            )
            env["NARWHAL_ENGINE_LAUNCH_CONFIG"] = str(launch_cfg)
            env["NARWHAL_MODEL_DIR"] = str(self.model_dir)
            for helper_file in sorted(work.rglob("*.py")):
                env["NARWHAL_CACHE_CAPTURE_HOOK"] = str(helper_file)
            out = work / "launch"
            prepare_launch(out, env, backend="kubernetes")
            returned = {
                f"launch/{p.relative_to(out).as_posix()}": p.read_bytes()
                for p in sorted(out.rglob("*"))
                if p.is_file()
            }
            return "Complete", gate_log(returned)

        if kind == "engine-check":
            files = self._unpack_inputs(job)
            plan = json.loads(files["launch.json"])
            role = plan["role"]
            reader = self.admin_client or self.api
            pod = reader.get(POD, role)
            assert pod is not None
            checked = {
                "pod_uid": pod["metadata"]["uid"],
                "plan_sha256": hashlib.sha256(files["launch.json"]).hexdigest(),
                "peer_release": True,
            }
            return (
                "Complete",
                gate_log(
                    {
                        "checked.json": json.dumps(checked).encode(),
                        "pod-records/start.json": b"{}",
                    }
                ),
            )

        if kind == "pod-evidence":
            files = self._unpack_inputs(job)
            plan = json.loads(files["launch.json"])
            role = plan["role"]
            if self.fail_attest_role == role:
                return "Failed", f"narwhal-check: simulated failure on {role}\n"
            image = self.pod_images.get(role, plan["image"])
            version = self.image_versions.get(image, "0.12.0")
            launch_sha = self.launch_config_sha[(role, image)]
            if "attestation/" in cmd_text:
                doc = _attestation_doc(image, role, version=version)
                return (
                    "Complete",
                    gate_log({"attestation/engine-attestation.json": json.dumps(doc).encode()}),
                )
            layout = _cache_layout_doc(image, self.model_sha, launch_sha)
            if self.fail_cache_geometry_role == role:
                layout["ranks"][0]["kv_cache_bytes_per_token"] = 2048
                layout["ranks"][0]["layers"][0]["bytes"] = 2048
            return (
                "Complete",
                gate_log({"published/cache-layout.json": json.dumps(layout).encode()}),
            )

        if kind == "sidecar-verify":
            return "Complete", gate_log({"verify/result.json": b'{"ok": true}'})

        if kind == "finalize-fleet":
            files = self._unpack_inputs(job)
            fin_fleet = json.loads(files["fleet.json"])
            fin_fleet["engine_contract"] = self.current_contract.fields()
            data = (json.dumps(fin_fleet, indent=2) + "\n").encode()
            return "Complete", gate_log({"host/fleet.json": data})

        if kind == "preflight":
            return "Complete", gate_log({"host/preflight-evidence.json": b'{"ok": true}\n'})

        if kind == "state":
            script = container["command"][-1]
            if self.fail_promote_cal and "promote_build_evidence" in script:
                return "Failed", "simulated crash after build promotion\n"
            files = self._unpack_inputs(job)
            in_dir = self.state_pvc / "_in" / name
            in_dir.mkdir(parents=True, exist_ok=True)
            for rel, data in files.items():
                dest = in_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            rewritten = script.replace("/narwhal-state", str(self.state_pvc)).replace(
                "/tmp/narwhal-in", str(in_dir)
            )
            sub_env = {
                **os.environ,
                "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
            }
            subprocess.run(["sh", "-c", rewritten], check=True, env=sub_env)
            if "state/fleet.json=" in cmd_text:
                target = cmd_text.split("state/fleet.json=", 1)[1].split()[0]
                local_fleet = Path(target.replace("/narwhal-state", str(self.state_pvc)))
                return "Complete", gate_log({"state/fleet.json": local_fleet.read_bytes()})
            return "Complete", gate_log({})

        if kind == "profile":
            script = container["command"][-1]
            assert "flatten_samples" in script
            iids = sorted(self.members)
            profiles, samples = _profiles_docs(
                sorted(f"n{i}" for i in range(1, len(self.nodes) + 1))
            )
            # Persist into state_pvc roll dir referenced by the Job.
            mount = next(
                (
                    m["subPath"]
                    for m in container.get("volumeMounts", [])
                    if str(m.get("mountPath") or "").startswith("/narwhal-state/")
                ),
                "",
            )
            if mount:
                dest = self.state_pvc / mount
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "profiles.json").write_text(json.dumps(profiles, indent=2) + "\n")
                (dest / "profiles.samples.json").write_text(json.dumps(samples, indent=2) + "\n")
            self.events.append(("profile", iids))
            return (
                "Complete",
                gate_log(
                    {
                        "profiles.json": (json.dumps(profiles, indent=2) + "\n").encode(),
                        "profiles.samples.json": (json.dumps(samples, indent=2) + "\n").encode(),
                    }
                ),
            )

        if kind == "calibrate":
            files = self._unpack_inputs(job)
            cal_fleet = json.loads(files["fleet.json"])
            cal_iids = [e["iid"] for e in cal_fleet["engines"]]
            if self.fail_calibrate_for_iid and self.fail_calibrate_for_iid in cal_iids:
                return "Failed", f"simulated calibration failure on {self.fail_calibrate_for_iid}\n"
            contract = EngineContract(**cal_fleet["engine_contract"])
            cal_doc = _calibration_doc(contract, cal_iids, self.namespace)
            mount = next(
                (
                    m["subPath"]
                    for m in container.get("volumeMounts", [])
                    if str(m.get("mountPath") or "").startswith("/narwhal-state/")
                ),
                "",
            )
            if mount:
                dest = self.state_pvc / mount
                dest.mkdir(parents=True, exist_ok=True)
                script = container["command"][-1]
                for token in shlex.split(script):
                    if "cal-out-" in token and token.startswith("/narwhal-state/"):
                        out_p = Path(token.replace("/narwhal-state", str(self.state_pvc)))
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_text(json.dumps(cal_doc, indent=2) + "\n")
            self.events.append(("calibrate", cal_iids))
            return (
                "Complete",
                gate_log({"calibration.json": (json.dumps(cal_doc, indent=2) + "\n").encode()}),
            )

        if kind == "router-check":
            script = container["command"][-1]
            if " builds " in script:
                return self._handle_builds_job(script)
            if " readmit " in script:
                payload = base64.b64encode(b'{"ok": true}').decode()
                return "Complete", f"{remote.FILE}readmit.json {payload}\n"
            if " responses " in script:
                resp_files = {
                    "health.json": b'{"status":"ok"}',
                    "ready.json": b'{"status":"ready","controls_fleet":true}',
                    "state.json": b'{"pools":{"prefill":["n1","n2"],"decode":["n3","n4","n5"]}}',
                    "metrics.txt": b"",
                    "lifecycle.json": b'{"engines":{},"process_starts":{}}',
                    "completion.json": b'{"choices":[{"text":"narwhal"}]}',
                }
                lines = [
                    f"{remote.FILE}{fname} {base64.b64encode(data).decode()}"
                    for fname, data in resp_files.items()
                ]
                return "Complete", "\n".join(lines) + "\n"

        raise AssertionError(f"unexpected Job {name} ({kind}): {cmd_text}")

    def _handle_builds_job(self, script: str) -> tuple[str, str]:
        exec_line = [line for line in script.splitlines() if line.startswith("exec ")][-1]
        tokens = shlex.split(exec_line)
        req_idx = tokens.index("--request") + 1
        req = json.loads(tokens[req_idx])
        verb = req["verb"]
        bases = [tok for tok in tokens if tok.startswith("http://")]
        if self.on_builds_verb is not None:
            self.on_builds_verb(verb, req)
        if verb == "status":
            rows = [
                {
                    "engine": iid,
                    "role": row["role"],
                    "state": row["state"],
                    "accepts_new": row["accepts_new"],
                    "build": self.engine_builds.get(iid, "current"),
                }
                for iid, row in sorted(self.members.items())
            ]
            doc = {
                "status": {
                    "outcome": "ok",
                    "router": self.router_url,
                    "wave": {"active": False},
                    "membership": {"generation": 1, "engines": rows},
                },
                "builds": {
                    "current": {"contract": self.current_contract.fields()},
                    "next": (
                        {"contract": self.next_contract} if self.next_contract is not None else None
                    ),
                    "engines": {
                        iid: self.engine_builds.get(iid, "current") for iid in self.members
                    },
                },
                "error": None,
            }
        elif verb == "leave":
            iid = req["engine"]
            self.members.pop(iid, None)
            self.engine_builds.pop(iid, None)
            self.events.append(("leave", iid))
            self._assert_serving_pair(f"leave {iid}")
            doc = {"outcome": "ok", "error": None}
        elif verb == "evidence":
            ev_dir_idx = tokens.index("--evidence-dir") + 1
            ev_dir = Path(tokens[ev_dir_idx].replace("/narwhal-state", str(self.state_pvc)))
            profile_store.ProfileStore(ev_dir / "profiles.json")
            _, problems = profile_store.measured_evidence(ev_dir / "profiles.samples.json")
            assert not problems, f"invalid evidence sidecar: {problems}"
            raw_samples = json.loads((ev_dir / "profiles.samples.json").read_text())
            assert "engines" in raw_samples
            assert "sources" not in raw_samples
            self.evidence_snapshots.append((bases, (ev_dir / "profiles.samples.json").read_bytes()))
            self.evidence_pushes.append(bases)
            self.events.append(("evidence", bases))
            doc = {"outcome": "ok", "routers": dict.fromkeys(bases, 200)}
        elif verb == "accept":
            self.next_contract = dict(req["contract"])
            self.events.append(("accept", list(req["engines"])))
            doc = {"outcome": "ok", "error": None}
        elif verb == "pair":
            p_iid = req["prefill"]["iid"]
            d_iid = req["decode"]["iid"]
            reader = self.admin_client or self.api
            for check_iid in (p_iid, d_iid):
                role_name = f"engine-{int(check_iid.removeprefix('n'))}"
                pod = reader.get(POD, role_name)
                assert pod is not None
                assert CHECKED_ANNOTATION in (pod["metadata"].get("annotations") or {}), (
                    f"{role_name} joined without {CHECKED_ANNOTATION}"
                )
                assert (rollout.container(pod, "attestation") or {}).get("ready") is True
            self.members[p_iid] = {"role": "prefill", "state": "active", "accepts_new": True}
            self.members[d_iid] = {"role": "decode", "state": "active", "accepts_new": True}
            self.engine_builds[p_iid] = "next"
            self.engine_builds[d_iid] = "next"
            self.events.append(("pair", (p_iid, d_iid)))
            self._assert_serving_pair(f"pair ({p_iid}, {d_iid})")
            doc = {"outcome": "ok", "error": None}
        elif verb == "drain":
            for iid in req["engines"]:
                self.members[iid]["state"] = "drained"
                self.members[iid]["accepts_new"] = False
            self.events.append(("drain", list(req["engines"])))
            self._assert_serving_pair(f"drain {req['engines']}")
            doc = {"outcome": "ok", "error": None}
        elif verb == "readmit_peer":
            iid = req["engine"]
            self.members[iid]["state"] = "active"
            self.members[iid]["accepts_new"] = True
            self.events.append(("readmit_peer", iid))
            doc = {"outcome": "ok", "error": None}
        elif verb == "join":
            entry = req["entry"]
            iid = entry["iid"]
            role_name = f"engine-{int(iid.removeprefix('n'))}"
            reader = self.admin_client or self.api
            pod = reader.get(POD, role_name)
            assert pod is not None
            assert CHECKED_ANNOTATION in (pod["metadata"].get("annotations") or {}), (
                f"{role_name} joined without {CHECKED_ANNOTATION}"
            )
            assert (rollout.container(pod, "attestation") or {}).get("ready") is True
            self.members[iid] = {
                "role": entry["role"],
                "state": "active",
                "accepts_new": True,
            }
            self.engine_builds[iid] = "next" if self.next_contract is not None else "current"
            self.events.append(("join", (iid, entry["role"])))
            self._assert_serving_pair(f"join {iid}")
            doc = {"outcome": "ok", "error": None}
        elif verb == "promote":
            assert self.next_contract is not None
            self.current_contract = EngineContract(**self.next_contract)
            self.next_contract = None
            self.engine_builds = dict.fromkeys(self.members, "current")
            self.events.append(("promote", self.current_contract.fingerprint()))
            doc = {"outcome": "ok", "error": None}
        elif verb == "withdraw":
            self.next_contract = None
            self.events.append(("withdraw", None))
            doc = {"outcome": "ok", "error": None}
        else:
            raise AssertionError(f"unexpected builds verb {verb}")
        encoded = base64.b64encode(json.dumps(doc).encode()).decode()
        return "Complete", f"{remote.FILE}result.json {encoded}\n"


def _seed_passed_five_engine_fleet(
    api: Any,
    harness: _RolloutHarness,
    fleet_doc: dict[str, Any],
    settings: Any,
    run_directory: Path,
    clock: Clock,
    *,
    nodes: tuple[str, ...] = NODES_5,
    admin_client: Any = None,
) -> dict[str, Any]:
    """Seed a healthy engine deployment passed through `router-start` with 0-Job no-op state."""
    namespace = fleet_doc["metadata"]["namespace"]
    env = rollout.settings_env(fleet_doc, settings.values)
    stage_inputs = k8s_inputs.inputs(env, policy=settings.policy)
    run_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    deployment = KubernetesDeployment(run_directory, env, cluster=lambda _e, _p: ApiCluster(api))
    deployment.clock = clock
    deployment.sleep = clock.sleep
    deployment.announce = lambda _: None
    deployment.runner().run(stage_inputs, until="access")
    env = deployment.env

    record = run_record.read(run_directory)
    run_id = str(record["run_id"])
    salt = run_record.salt(run_directory)
    now = clock()
    count = len(nodes)
    prefill_count = 1 if count < 4 else 2
    roles = [f"engine-{i}" for i in range(1, count + 1)]
    hosts = [
        discovery.Host(nodes[i - 1], namespace, None, (f"engine-{i}",)) for i in range(1, count + 1)
    ]

    # Build real discover outputs for ENGINE_IMAGE.
    disc_dir = run_directory / "stages/discover/attempt-1"
    (disc_dir / "inspection").mkdir(mode=0o700, parents=True)
    (disc_dir / "config").mkdir(mode=0o700, parents=True)
    (disc_dir / "package").mkdir(mode=0o700, parents=True)

    topo_values: dict[str, str] = {}
    for i, node in enumerate(nodes, start=1):
        port = discovery.value(env, i, "ENGINE_PORT")
        attest = discovery.value(env, i, "ATTEST_PORT")
        topo_values[f"NARWHAL_NODE_{i}_KUBERNETES_NODE"] = node
        topo_values[f"NARWHAL_NODE_{i}_FABRIC_INTERFACE"] = "eth0"
        topo_values[f"NARWHAL_NODE_{i}_URL"] = f"http://engine-{i}.engines.{namespace}.svc:{port}"
        topo_values[f"NARWHAL_NODE_{i}_ATTESTATION_URL"] = (
            f"http://engine-{i}.engines.{namespace}.svc:{attest}/v1/attestation"
        )
    topo_env = {**env, **topo_values}
    write_environment(disc_dir / "config" / placement.TOPOLOGY_ENV, topo_values)
    observations: dict[str, dict[str, Any]] = {}
    for i, role in enumerate(roles, start=1):
        obs = {
            "hostname": nodes[i - 1],
            "image_id": ENGINE_IMAGE,
            "model_sha256": harness.model_sha,
            "model_dtype": "bfloat16",
            "model_context_length": 4096,
            "conv_state_layers": 0,
            "model_tree_sha256": harness.tree_sha,
            "model_file_count": 3,
            "packages": {"vllm": "0.11.0", "nixl": "0.6.0"},
            "runtime": "cuda",
            "gpus": [{"id": "0", "name": "Test GPU", "device": "/dev/nvidia0", "memory_mb": 81920}],
            "common_devices": ["/dev/nvidiactl"],
            "drivers": {"cuda": "12.4"},
            "interfaces": [
                {
                    "ifname": "eth0",
                    "addr_info": [{"family": "inet", "local": f"10.0.0.{i}", "scope": "global"}],
                }
            ],
            "hca_counters": {},
            "image_environment": {},
        }
        observations[role] = obs
        write_json(disc_dir / "inspection" / f"{role}.json", obs)

    fleet_cfg, launches, sources, derived = discovery.build_records(
        hosts, topo_env, observations, disc_dir / "inspection"
    )
    stage_env = {**topo_env, **derived}
    revision = env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"].rpartition("@sha256:")[2]
    fleet_cfg.setdefault("engine", {})["engine_api_key_env"] = "NARWHAL_ENGINE_API_KEY"
    fleet_cfg["engine"]["attestation_key_path"] = "/narwhal-attestation-key/key"
    from narwhal.deployment.launch_engine.backend import launcher as get_launcher

    eng_launcher = get_launcher("vllm")
    selected_envs = {}
    for role in launches["engines"]:
        selected_envs[role] = select_values(
            "engine", node_number(role), fleet_cfg, stage_env, by_reference=True
        )
        selected_envs[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
    from narwhal.deployment.launch_engine.plan import gpu_transport

    for role, entry in launches["engines"].items():
        if entry["transfer"]["transport"] == "ucx_tcp":
            entry["transfer"]["gpu_tls"] = gpu_transport(
                role, entry["transfer"], entry["gpu_visibility_env"], pod=True
            )
    write_json(disc_dir / "config" / "engine-launch.json", launches)
    records = load_launches(
        disc_dir / "config" / "engine-launch.json", list(selected_envs), selected_envs
    )
    snapshots = {h.name: h.source.read_bytes() for h in helpers(eng_launcher)}
    for h in helpers(eng_launcher):
        for role in selected_envs:
            selected_envs[role][h.sha256_env] = hashlib.sha256(snapshots[h.name]).hexdigest()
    router_vals = select_values("router", None, fleet_cfg, stage_env, by_reference=True)
    for host in hosts:
        folder = disc_dir / "package" / host.id
        folder.mkdir(mode=0o700, parents=True)
        for role in host.roles:
            write_environment(folder / f".env.{role}", selected_envs[role])
            write_json(folder / f"engine-launch.{role}.json", records[role])
        for h_name, content in snapshots.items():
            (folder / h_name).write_bytes(content)
    write_json(disc_dir / "package" / "profiling-limits.json", profiling_limits(records, fleet_cfg))
    resolved_fleet = copy.deepcopy(fleet_cfg)
    for idx, entry in enumerate(resolved_fleet["engines"]):
        entry["url"] = router_vals[f"NARWHAL_NODE_{idx + 1}_URL"]
        entry["attestation_url"] = router_vals[f"NARWHAL_NODE_{idx + 1}_ATTESTATION_URL"]
        entry["role"] = "prefill" if idx < prefill_count else "decode"
        entry["pin"] = True
    write_json(disc_dir / "config" / "fleet.json", fleet_cfg)
    write_json(disc_dir / "package" / "fleet.json", resolved_fleet)
    write_json(disc_dir / "config" / "engine-launch.sources.json", sources)
    write_environment(disc_dir / "config" / "deployment.env", {**topo_values, **derived})

    stages_map = record["stages"]

    def put_entry(
        stage: str, instance: str = "", products: dict | None = None, processes: list | None = None
    ) -> Path:
        parts = (
            ("stages", stage, instance, "attempt-1") if instance else ("stages", stage, "attempt-1")
        )
        rel = Path(*parts)
        path = run_directory / rel
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        entry = copy.deepcopy(stages_map["access"])
        entry.update(
            stage=stage,
            instance=instance,
            scope=KUBERNETES_GRAPH.stages[stage].scope,
            definition=KUBERNETES_GRAPH.definition(stage),
            attempt=1,
            directory=str(rel),
            status=PASSED,
            started_at=now,
            ended_at=now,
            failure=None,
            invalidation=None,
            reasons=["seeded"],
            reused=None,
            products=products or {},
            processes=processes or [],
            outputs=[],
            input_digests={},
            observed_at={},
        )
        stages_map[key(stage, instance)] = entry
        return path

    put_entry("discover", products={"topology": topo_values})

    # Prepare engine launches, apply engine StatefulSet and pods.
    launch_dirs: list[Path] = []
    launch_products: dict[str, dict[str, str]] = {}
    for i, role in enumerate(roles, start=1):
        host_id = nodes[i - 1]
        prep_dir = put_entry("engine-prepare", role)
        role_env = read_environment(disc_dir / "package" / host_id / f".env.{role}")
        role_env["NARWHAL_ENGINE_LAUNCH_CONFIG"] = str(
            disc_dir / "package" / host_id / f"engine-launch.{role}.json"
        )
        role_env["NARWHAL_MODEL_DIR"] = str(harness.model_dir)
        role_env["NARWHAL_KUBERNETES_GPU_RESOURCE"] = GPU
        role_env["NARWHAL_KUBERNETES_MODEL_VOLUME"] = env["NARWHAL_KUBERNETES_MODEL_VOLUME"]
        role_env["NARWHAL_KUBERNETES_SERVICE_ACCOUNT"] = env["NARWHAL_KUBERNETES_SERVICE_ACCOUNT"]
        role_env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"] = env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"]
        role_env["NARWHAL_KUBERNETES_API_KEY_SECRET"] = env["NARWHAL_KUBERNETES_API_KEY_SECRET"]
        for h_name in snapshots:
            if h_name.endswith(".py"):
                role_env["NARWHAL_CACHE_CAPTURE_HOOK"] = str(
                    disc_dir / "package" / host_id / h_name
                )
        prepare_launch(prep_dir / "launch", role_env, backend="kubernetes")
        launch_dirs.append(prep_dir / "launch")
        launch_products[role] = {
            "plan_sha256": file_digest(prep_dir / "launch" / "launch.json"),
            "manifests_sha256": file_digest(prep_dir / "launch" / "kubernetes.json"),
        }
        stages_map[key("engine-prepare", role)]["products"] = {"launch": launch_products[role]}

    run_record.write(run_directory, record)
    deployment.derived_topology = None
    values = engine_set.statefulset_values(launch_dirs)
    eng_objects = kubernetes_objects.engines(
        deployment.fleet(), values, deployment.placement(roles)
    )
    cluster = ApiCluster(admin_client or api)
    for doc in eng_objects:
        deployment.apply(cluster, doc)
    sts = (admin_client or api).get(STATEFUL_SET, engine_set.STATEFULSET)
    assert sts is not None
    sts_rev = sts["status"]["updateRevision"]
    sts_ref = {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "name": engine_set.STATEFULSET,
        "uid": sts["metadata"]["uid"],
        "controller": True,
    }
    put_entry("install")
    write_json(run_directory / "stages/install/attempt-1/statefulset.json", sts["status"])

    layouts: dict[str, Path] = {}
    for i, role in enumerate(roles, start=1):
        node = nodes[i - 1]
        pod = harness._put_pod(
            harness.make_engine_pod(
                role, node, ENGINE_IMAGE, sts_rev, gated=False, owner_ref=sts_ref
            )
        )
        eng_id = rollout.container_identity(pod, "engine")
        sid_id = rollout.container_identity(pod, "attestation")
        assert eng_id is not None
        assert sid_id is not None
        engine_identity = {
            "pod": role,
            "pod_uid": pod["metadata"]["uid"],
            "node": node,
            "plan_sha256": launch_products[role]["plan_sha256"],
            **eng_id,
        }
        sidecar_identity = {
            "pod": role,
            "pod_uid": pod["metadata"]["uid"],
            "node": node,
            **sid_id,
        }
        st_dir = put_entry(
            "engine-start",
            role,
            products={"engine_identity": engine_identity},
            processes=[{"name": role, "host": node, **engine_identity}],
        )
        write_json(st_dir / "pod.json", {"metadata": pod["metadata"], "status": pod["status"]})

        chk_dir = put_entry("engine-check", role)
        write_json(
            chk_dir / "checked.json",
            {
                "pod_uid": pod["metadata"]["uid"],
                "plan_sha256": launch_products[role]["plan_sha256"],
                "peer_release": True,
            },
        )
        cc_dir = put_entry("cache-capture", role)
        launch_sha = file_digest(disc_dir / "package" / node / f"engine-launch.{role}.json")
        harness.launch_config_sha[(role, ENGINE_IMAGE)] = launch_sha
        write_json(
            cc_dir / "cache-layout.json",
            _cache_layout_doc(ENGINE_IMAGE, harness.model_sha, launch_sha),
        )
        stages_map[key("cache-capture", role)]["products"] = {
            "cache_geometry": cache_groups.geometry_digest(cc_dir / "cache-layout.json")
        }
        layouts[role] = cc_dir / "cache-layout.json"

        at_dir = put_entry("attest-capture", role)
        (at_dir / "attestation").mkdir(mode=0o700, parents=True)
        att_path = at_dir / "attestation" / "engine-attestation.json"
        write_json(att_path, _attestation_doc(ENGINE_IMAGE, role, version="0.11.0"))
        att_out = target_stages.attestation_outcome(att_path, role)
        stages_map[key("attest-capture", role)]["products"] = dict(att_out.products)

        put_entry(
            "sidecar-start",
            role,
            products={"sidecar_identity": sidecar_identity},
            processes=[{"name": f"{role}-sidecar", "host": node, **sidecar_identity}],
        )
        sv_dir = put_entry("sidecar-verify", role)
        (sv_dir / "verify").mkdir(mode=0o700, parents=True)
        write_json(sv_dir / "verify" / "result.json", {"ok": True})

    cg_dir = put_entry("cache-groups")
    cache_groups.derive(
        disc_dir / "config" / "engine-launch.json",
        layouts,
        {},
        disc_dir / "package",
        cg_dir,
    )
    run_record.write(run_directory, record)
    deployment.derived_topology = None

    # Seed fabric-budget and fabric-edge for derived groups/edges so Topology matches.
    plan = deployment.measurement.fabric_plan()
    for group in plan.groups:
        put_entry("fabric-budget", group.name)
    for edge in plan.edges():
        put_entry("fabric-edge", edge.name, products={"link": {"ok": "1"}})

    iids = [f"n{i}" for i in range(1, count + 1)]
    profiles_doc, samples_doc = _profiles_docs(iids)
    cal_doc = _calibration_doc(harness.current_contract, iids, namespace)

    fin_dir = put_entry("finalize-fleet")
    (fin_dir / "host").mkdir(mode=0o700, parents=True)
    fin_fleet = copy.deepcopy(resolved_fleet)
    fin_fleet["engine_contract"] = harness.current_contract.fields()
    write_json(fin_dir / "host" / "fleet.json", fin_fleet)

    prof_dir = put_entry("profile")
    (prof_dir / "host").mkdir(mode=0o700, parents=True)
    write_json(prof_dir / "host" / "fleet.json", fin_fleet)
    write_json(prof_dir / "host" / "profiles.json", profiles_doc)
    write_json(prof_dir / "host" / "profiles.samples.json", samples_doc)

    cal_dir = put_entry("calibrate")
    (cal_dir / "host").mkdir(mode=0o700, parents=True)
    write_json(cal_dir / "host" / "fleet.json", fin_fleet)
    write_json(cal_dir / "host" / "first-token-calibration.json", cal_doc)

    lim_dir = put_entry("fleet-limits")
    lim_rel = lim_dir.relative_to(run_directory).as_posix()
    state_lim_dir = f"/narwhal-state/deploy/{run_id}/{lim_rel}"
    lim_fleet = copy.deepcopy(fin_fleet)
    lim_fleet["engine"]["first_token_timeout_s"] = 5.0
    lim_fleet["engine"]["first_token_calibration_path"] = (
        f"{state_lim_dir}/first-token-calibration.json"
    )
    lim_fleet.setdefault("profiles", {})["path"] = f"{state_lim_dir}/profiles.json"
    lim_fleet.setdefault("recovery", {})["state_path"] = "/narwhal-router/router-state.json"
    write_json(lim_dir / "fleet.json", lim_fleet)
    write_json(lim_dir / "profiles.json", profiles_doc)
    write_json(lim_dir / "profiles.samples.json", samples_doc)
    write_json(lim_dir / "first-token-calibration.json", cal_doc)

    # Mirror fleet-limits onto simulated state PVC.
    pvc_lim = harness.state_pvc / f"deploy/{run_id}/{lim_rel}"
    pvc_lim.mkdir(parents=True, exist_ok=True)
    for fname in target_stages.LIMITS_FILES:
        (pvc_lim / fname).write_bytes((lim_dir / fname).read_bytes())

    put_entry("preflight")

    # Apply initial router StatefulSet + HAProxy and record router-start.
    r_files = {fname: (lim_dir / fname).read_bytes() for fname in target_stages.LIMITS_FILES[:3]}
    r_objects = deployment.routers.router_objects(f"deploy/{run_id}/{lim_rel}/fleet.json", r_files)
    for doc in r_objects:
        deployment.apply(cluster, doc)
    router_ids = deployment.routers._routers(cluster)
    assert router_ids is not None
    rs_dir = put_entry(
        "router-start",
        products={"router_identity": router_ids},
        processes=[{"name": k, "host": "cluster", **v} for k, v in router_ids.items()],
    )
    write_json(
        rs_dir / "router.json",
        {
            "fleet_sha256": file_digest(lim_dir / "fleet.json"),
            "fleet": f"deploy/{run_id}/{lim_rel}/fleet.json",
            "engines": {
                role: stages_map[key("engine-start", role)]["products"]["engine_identity"]
                for role in roles
            },
            "objects_sha256": hashlib.sha256(
                json.dumps(r_objects, sort_keys=True).encode()
            ).hexdigest(),
        },
    )

    # Record keyed inputs & recompute all stage digests via dry Run so no-op reconcile runs 0 Jobs.
    keyed = deployment.credentials.located(deployment.credentials.keyed(stage_inputs, observe=True))
    for name, val in keyed.items():
        record["inputs"][name] = {
            "digest": run_record.keyed(salt, val.digest),
            "source": val.source,
        }
    run_record.write(run_directory, record)
    deployment.derived_topology = None

    runner = deployment.runner()
    order = KUBERNETES_GRAPH.order()
    dry_run = Run(runner, keyed, None, order, dry=True)
    dry_run.record = record
    dry_run._key(record, salt)
    for stage_name in order:
        spec = KUBERNETES_GRAPH.stages[stage_name]
        for instance in dry_run.instances_of(spec):
            skey = key(stage_name, instance)
            entry = stages_map.get(skey)
            if entry is None:
                continue
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            if stage_name == "access":
                continue
            entry["outputs"] = dry_run.outputs(run_directory / entry["directory"], set())
            entry["input_digests"] = dry_run.freshness.digests(spec, instance)
            entry["observed_at"] = {
                fact: runner.clock()
                for fact in spec.produces
                if KUBERNETES_GRAPH.facts[fact].kind == LIVE
            }
    record["updated_at"] = now
    run_record.write(run_directory, record)
    return resolved_fleet


def _setup_fake_five_engine(
    api: FakeApi,
    controller: Controller,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
    *,
    nodes: tuple[str, ...] = NODES_5,
) -> tuple[_RolloutHarness, dict[str, Any]]:
    for name in nodes:
        api.put(NODE, ready_node(name))
    model_dir, tree_sha = _model_dir(tmp_path)
    fleet_doc = _five_engine_fleet(tree=tree_sha, nodes=nodes)
    api.put(FLEET, fleet_doc)
    harness = _RolloutHarness(
        api,
        namespace=NAMESPACE,
        model_dir=model_dir,
        tree_sha=tree_sha,
        state_pvc=tmp_path / "pvc",
        nodes=nodes,
    )
    api.run_job = harness.run_job
    harness.attach_api_hooks(api, engine_owner_uid=FLEET_UID)
    _seed_passed_five_engine_fleet(
        api, harness, fleet_doc, settings, run_directory, clock, nodes=nodes
    )
    # Mark key-check fresh for generation 1 and let controller reconcile generation 1 as no-op.
    reconcile_once(controller)
    assert condition(api, "Ready")[0] == "True"
    return harness, fleet_doc


@pytest.mark.timeout(30)
def test_five_engine_image_upgrade_rolls_pair_then_remaining_and_holds_next_pass(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    before_record = run_record.read(run_directory)
    link_obs_before = {
        skey: entry["observed_at"]["link"]
        for skey, entry in before_record["stages"].items()
        if skey.startswith("fabric-edge[")
    }
    api.writes.clear()
    harness.events.clear()
    harness.discovery_resources.clear()
    harness.evidence_pushes.clear()

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert condition(api, "Stalled")[0] == "False"
    assert harness.stop_engines_deleted == []
    assert not list(run_directory.rglob(placement.ENGINES_STOPPED_FILE))
    assert harness.discovery_resources
    assert all(res == {} for res in harness.discovery_resources)
    assert harness.evidence_pushes
    assert all(set(urls) == set(harness.router_urls) for urls in harness.evidence_pushes)

    verbs = [verb for verb, _ in harness.events]
    assert verbs.index("accept") < verbs.index("pair")
    assert verbs.index("pair") < verbs.index("promote")
    assert verbs.count("leave") == 5
    assert verbs.count("join") == 3
    assert verbs.count("pair") == 1
    assert verbs[-1] == "promote"
    assert harness.current_contract.image_digest == NEXT_ENGINE_IMAGE.rpartition("@")[2]
    assert harness.next_contract is None

    # Next reconcile with unchanged generation creates 0 Jobs.
    api.writes.clear()
    controller.queue.add(f"{NAMESPACE}/fleet")
    controller.work_once()
    assert ("create", "Job") not in [w[:2] for w in api.writes]

    # Unprobed LIVE facts such as fabric-edge link retain their prior observed_at timestamp.
    record = run_record.read(run_directory)
    for skey, prior in link_obs_before.items():
        assert record["stages"][skey]["observed_at"]["link"] == prior


def test_bad_candidate_image_stalls_without_touching_running_engine_pods(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    uids_before = {
        f"engine-{i}": api.get(POD, f"engine-{i}")["metadata"]["uid"] for i in range(1, 6)
    }
    harness.fail_discovery = True

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert condition(api, "Ready")[:2] == ("False", "Stalled")
    assert "failed to pull candidate image" in condition(api, "Stalled")[2]
    assert harness.stop_engines_deleted == []
    uids_after = {
        f"engine-{i}": api.get(POD, f"engine-{i}")["metadata"]["uid"] for i in range(1, 6)
    }
    assert uids_after == uids_before
    assert len(harness.members) == 5


@pytest.mark.timeout(30)
def test_mid_rollout_phase2_failure_keeps_remaining_serving_and_resumes_on_retry(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    # Fail the 3rd engine (first Phase 2 engine after the (n1, n3) pair) during pod attestation.
    harness.fail_attest_role = "engine-4"

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert condition(api, "Ready")[:2] == ("False", "Stalled")
    assert "simulated failure on engine-4" in condition(api, "Stalled")[2]
    assert harness.next_contract is not None
    # Two engines serve on next (n1, n3) and two serve on current (n2, n5); n4 left.
    assert sorted(harness.members) == ["n1", "n2", "n3", "n5"]
    first_pair_uids = {
        "engine-1": api.get(POD, "engine-1")["metadata"]["uid"],
        "engine-3": api.get(POD, "engine-3")["metadata"]["uid"],
    }

    # Clear the failure and retry via requested-at annotation.
    harness.fail_attest_role = None
    harness.events.clear()
    retried = copy.deepcopy(api.get(FLEET, "fleet"))
    retried["metadata"]["annotations"] = {"narwhal-inference.com/requested-at": "retry-1"}
    api.put(FLEET, retried, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert condition(api, "Stalled")[0] == "False"
    # First pair pods stayed running untouched on resume (no pair join repeated).
    assert "pair" not in [verb for verb, _ in harness.events]
    assert api.get(POD, "engine-1")["metadata"]["uid"] == first_pair_uids["engine-1"]
    assert api.get(POD, "engine-3")["metadata"]["uid"] == first_pair_uids["engine-3"]
    assert sorted(harness.members) == ["n1", "n2", "n3", "n4", "n5"]
    assert harness.current_contract.image_digest == NEXT_ENGINE_IMAGE.rpartition("@")[2]


def test_non_image_change_falls_back_to_discover(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    # Changing launch settings alongside image falls back to normal discover (stops engines).
    harness.fail_discovery = True
    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["spec"]["engines"]["launch"] = [{"name": "NARWHAL_MAX_MODEL_LEN", "value": "2048"}]
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert harness.stop_engines_deleted == [engine_set.STATEFULSET]
    assert condition(api, "Ready")[:2] == ("False", "EnginesStopped")


def test_whole_wave_falls_back_to_discover(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    harness.fail_discovery = True
    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["spec"].setdefault("recovery", {})["engineRestartPolicy"] = "whole_wave"
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert harness.stop_engines_deleted == [engine_set.STATEFULSET]
    assert condition(api, "Ready")[:2] == ("False", "EnginesStopped")


def test_small_fleet_falls_back_to_discover(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_5[:2]
    )
    harness.fail_discovery = True
    small = copy.deepcopy(fleet_doc)
    small["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    small["metadata"]["generation"] = 2
    api.put(FLEET, small, event="MODIFIED")

    reconcile_once(controller)

    assert harness.stop_engines_deleted == [engine_set.STATEFULSET]
    assert condition(api, "Ready")[:2] == ("False", "EnginesStopped")


@pytest.mark.timeout(30)
def test_seed_limits_flattens_merged_sources_sidecar_from_source_dir(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    from narwhal.profiling.probe.offline import merge_profiles

    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    record = run_record.read(run_directory)
    run_id = str(record["run_id"])
    lim_rel = record["stages"]["fleet-limits"]["directory"]
    for base_dir in (run_directory / lim_rel, harness.state_pvc / f"deploy/{run_id}/{lim_rel}"):
        src_a = base_dir / "src-a"
        src_b = base_dir / "src-b"
        src_a.mkdir(parents=True, exist_ok=True)
        src_b.mkdir(parents=True, exist_ok=True)
        prof_a, samp_a = _profiles_docs(["n1", "n2", "n3"])
        prof_b, samp_b = _profiles_docs(["n4", "n5"])
        (src_a / "profiles.json").write_text(json.dumps(prof_a, indent=2) + "\n")
        (src_a / "profiles.samples.json").write_text(json.dumps(samp_a, indent=2) + "\n")
        (src_b / "profiles.json").write_text(json.dumps(prof_b, indent=2) + "\n")
        (src_b / "profiles.samples.json").write_text(json.dumps(samp_b, indent=2) + "\n")
        (base_dir / "profiles.json").unlink()
        (base_dir / "profiles.samples.json").unlink()
        assert (
            merge_profiles(
                [src_a / "profiles.json", src_b / "profiles.json"],
                base_dir / "profiles.json",
                {"n1", "n2", "n3", "n4", "n5"},
            )
            == 0
        )
        assert "sources" in json.loads((base_dir / "profiles.samples.json").read_text())
    record["stages"]["fleet-limits"]["outputs"] = [
        {
            **item,
            "size": (run_directory / item["path"]).stat().st_size,
            "sha256": file_digest(run_directory / item["path"]),
        }
        for item in record["stages"]["fleet-limits"]["outputs"]
    ]
    run_record.write(run_directory, record)

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert condition(api, "Stalled")[0] == "False"
    assert harness.evidence_snapshots


def test_phase1_cache_geometry_change_halts_before_accept(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    harness.fail_cache_geometry_role = "engine-1"

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert "KV cache layout geometry differs" in condition(api, "Stalled")[2]
    verbs = [verb for verb, _ in harness.events]
    assert "accept" not in verbs
    assert "pair" not in verbs


@pytest.mark.timeout(30)
def test_phase1_failure_then_revert_image_restores_fleet_without_wedge(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    engine_label = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
    before_cms = {cm["metadata"]["name"] for cm in api.list(CONFIG_MAP, labels=engine_label).items}
    # Fail the second pod of the Phase 1 pair after engine-1 has already left and relaunched.
    harness.fail_attest_role = "engine-3"

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert (run_directory / "roll" / "state.json").is_file()
    assert sorted(harness.members) == ["n2", "n4", "n5"]
    during_cms = {cm["metadata"]["name"] for cm in api.list(CONFIG_MAP, labels=engine_label).items}
    assert during_cms - before_cms

    # Revert spec.engines.image back to ENGINE_IMAGE; fleet must restore cleanly without wedging.
    harness.fail_attest_role = None
    reverted = copy.deepcopy(fleet_doc)
    reverted["spec"]["engines"]["image"] = ENGINE_IMAGE
    reverted["metadata"]["generation"] = 3
    api.put(FLEET, reverted, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert condition(api, "Stalled")[0] == "False"
    assert not (run_directory / "roll" / "state.json").exists()
    assert sorted(harness.members) == ["n1", "n2", "n3", "n4", "n5"]
    assert harness.current_contract.image_digest == ENGINE_IMAGE.rpartition("@")[2]
    assert all(harness.pod_images[f"engine-{i}"] == ENGINE_IMAGE for i in range(1, 6))
    after_cms = {cm["metadata"]["name"] for cm in api.list(CONFIG_MAP, labels=engine_label).items}
    assert after_cms == before_cms


@pytest.mark.timeout(30)
def test_crash_after_promote_completes_adoption_on_retry(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    harness.fail_promote_cal = True

    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert harness.current_contract.image_digest == NEXT_ENGINE_IMAGE.rpartition("@")[2]
    assert harness.next_contract is None

    # Clear the transient post-promote failure and retry; adoption must complete instead of wedging.
    harness.fail_promote_cal = False
    harness.events.clear()
    retried = copy.deepcopy(api.get(FLEET, "fleet"))
    retried["metadata"]["annotations"] = {"narwhal-inference.com/requested-at": "retry-promote"}
    api.put(FLEET, retried, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert condition(api, "Stalled")[0] == "False"
    assert not (run_directory / "roll" / "state.json").exists()
    assert "promote" not in [verb for verb, _ in harness.events]


def test_cancelled_rollout_does_not_enter_super_run(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    from narwhal.deployment.pipeline.runner.contract import Stop

    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    stop = Stop()
    harness.on_builds_verb = lambda verb, _req: (
        stop.cancel("discover") if verb == "status" else None
    )

    next_fleet = copy.deepcopy(fleet_doc)
    next_fleet["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    next_env = rollout.settings_env(next_fleet, settings.values)
    deployment = KubernetesDeployment(
        run_directory, next_env, cluster=lambda _e, _p: ApiCluster(api), max_age=reconcile.MAX_AGE
    )
    deployment.clock = clock
    deployment.sleep = clock.sleep
    deployment.key_check = False
    deployment.announce = lambda _: None
    result = deployment.runner().run(k8s_inputs.inputs(next_env, policy=settings.policy), stop=stop)

    assert result.stopped is True
    assert result.decisions == ()
    assert harness.stop_engines_deleted == []


@pytest.mark.timeout(30)
def test_large_evidence_rollback_restores_state_pvc(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
):
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path
    )
    # Replace seeded profiles.samples.json with a >750 KB self-contained sidecar on disk and PVC.
    record = run_record.read(run_directory)
    run_id = str(record["run_id"])
    lim_rel = record["stages"]["fleet-limits"]["directory"]
    big_profiles, big_samples = _profiles_docs([f"n{i}" for i in range(1, 6)], pad_bytes=780_000)
    big_samples_bytes = (json.dumps(big_samples, indent=2) + "\n").encode()
    assert len(big_samples_bytes) > 750_000
    for base_dir in (run_directory / lim_rel, harness.state_pvc / f"deploy/{run_id}/{lim_rel}"):
        (base_dir / "profiles.json").write_text(json.dumps(big_profiles, indent=2) + "\n")
        (base_dir / "profiles.samples.json").write_bytes(big_samples_bytes)
    # Recompute fleet-limits outputs digest in run.json so generation 2 enters rollout cleanly.
    record["stages"]["fleet-limits"]["outputs"] = [
        {
            **item,
            "size": (run_directory / item["path"]).stat().st_size,
            "sha256": file_digest(run_directory / item["path"]),
        }
        for item in record["stages"]["fleet-limits"]["outputs"]
    ]
    run_record.write(run_directory, record)

    # Fail Phase 1 calibration after profile overwrote state_roll_dir/profiles.samples.json.
    harness.fail_calibrate_for_iid = "n1"
    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    # The rollback evidence push must have restored the >750 KB snapshot on the state PVC.
    assert harness.evidence_snapshots
    assert harness.evidence_snapshots[-1][1] == big_samples_bytes


ENVTEST = binaries()


@pytest.mark.timeout(60)
@pytest.mark.skipif(ENVTEST is None, reason="no kube-apiserver and etcd; run make envtest")
def test_envtest_five_engine_rolling_upgrade_under_controller_rbac(
    settings: Any, tmp_path: Path, clock: Clock
):
    assert ENVTEST is not None
    apiserver_dir = tmp_path / "apiserver"
    apiserver_dir.mkdir(parents=True, exist_ok=True)
    with api_server(ENVTEST, apiserver_dir) as server:
        install_crd(server, crd())
        namespace = server.namespace()
        admin = server.client(namespace)
        for name in NODES_5:
            put_node(server, admin, ready_node(name))

        rendered = subprocess.run(
            [
                helm(),
                "template",
                "narwhal",
                str(Path(__file__).resolve().parents[3] / "deploy/helm/narwhal"),
                "--namespace",
                namespace,
                "--set",
                f"images.narwhal={NARWHAL_IMAGE}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cluster_rbac = {
            "ClusterRole": "/apis/rbac.authorization.k8s.io/v1/clusterroles",
            "ClusterRoleBinding": "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings",
        }
        with server.http() as http:
            for item in yaml.safe_load_all(rendered):
                if item and item["kind"] in RBAC:
                    path = RBAC[item["kind"]].format(namespace=namespace)
                    http.post(path, json=item).raise_for_status()
                elif item and item["kind"] in cluster_rbac:
                    http.post(cluster_rbac[item["kind"]], json=item).raise_for_status()
            token = http.post(
                f"/api/v1/namespaces/{namespace}/serviceaccounts/narwhal-controller/token",
                json={"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}},
            )
            token.raise_for_status()

        token_path = tmp_path / "controller-token"
        token_path.write_text(token.json()["status"]["token"])
        ctrl_api = ApiClient(
            Connection(
                server.url,
                namespace,
                cluster_ssl_context(server.ca),
                ServiceAccountToken(token_path),
            ),
            field_manager="narwhal-controller",
        )
        try:
            model_dir, tree_sha = _model_dir(tmp_path)
            fleet_doc = _five_engine_fleet(namespace=namespace, tree=tree_sha)
            fleet_doc["metadata"].pop("uid", None)
            fleet_doc["metadata"].pop("generation", None)
            created_fleet = admin.create(FLEET, fleet_doc)
            uid = created_fleet["metadata"]["uid"]

            harness = _RolloutHarness(
                ctrl_api,
                namespace=namespace,
                model_dir=model_dir,
                tree_sha=tree_sha,
                state_pvc=tmp_path / "pvc",
                live_server=server,
                admin_client=admin,
            )
            job_client = server.job_client(namespace, harness.run_job)
            real_create = ctrl_api.create

            def create_with_kubelet(kind: Any, obj: Any) -> dict[str, Any]:
                created = real_create(kind, obj)
                if kind is JOB:
                    outcome = harness.run_job(created)
                    cond, log_text = outcome[0], outcome[1]
                    job_client._end(created, cond, log_text)
                    if len(outcome) > 2 and outcome[2]:
                        pod_name = f"{created['metadata']['name']}-pod"
                        pod = admin.get(POD, pod_name)
                        assert pod is not None
                        pod["status"].update(outcome[2])
                        harness._set_status(
                            f"/api/v1/namespaces/{namespace}/pods/{pod_name}/status", pod
                        )
                return created

            ctrl_api.create = create_with_kubelet  # type: ignore[method-assign]
            ctrl_api.log = job_client.log  # type: ignore[method-assign]
            harness.attach_api_hooks(ctrl_api, engine_owner_uid=uid)
            harness.attach_api_hooks(admin, engine_owner_uid=uid)

            run_dir = tmp_path / "run"
            _seed_passed_five_engine_fleet(
                ctrl_api,
                harness,
                created_fleet,
                settings,
                run_dir,
                clock,
                admin_client=admin,
            )

            # Update image and run runner().run(...) under real controller RBAC.
            next_fleet = copy.deepcopy(created_fleet)
            next_fleet["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
            next_env = rollout.settings_env(next_fleet, settings.values)
            deployment = KubernetesDeployment(
                run_dir,
                next_env,
                cluster=lambda _e, _p: ApiCluster(ctrl_api),
                max_age=reconcile.MAX_AGE,
            )
            deployment.clock = clock
            deployment.sleep = clock.sleep
            deployment.key_check = False
            deployment.announce = lambda _: None
            deployment.runner().run(k8s_inputs.inputs(next_env, policy=settings.policy))

            assert harness.stop_engines_deleted == []
            assert harness.current_contract.image_digest == NEXT_ENGINE_IMAGE.rpartition("@")[2]
            assert ("promote", harness.current_contract.fingerprint()) in harness.events
            assert all(set(urls) == set(harness.router_urls) for urls in harness.evidence_pushes)
        finally:
            ctrl_api.close()
            admin.close()
