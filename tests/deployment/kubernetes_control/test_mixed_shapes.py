"""Tests for mixed-size per-shape StatefulSets on Kubernetes."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.spec import fleet_env, topology
from narwhal.deployment.spec.fleet_resource.crd import crd
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    NODE,
    POD,
    SERVICE,
    STATEFUL_SET,
    KubernetesError,
)

from .apiserver import api_server, binaries, install_crd
from .conftest import (
    ENGINE_IMAGE,
    FLEET_UID,
    GPU,
    NAMESPACE,
    NARWHAL_IMAGE,
    OWNER,
    TREE,
    ready_node,
)
from .test_apiserver import RBAC, helm, put_node

pytestmark = pytest.mark.timeout(30)

ROOT = Path(__file__).resolve().parents[3]
ENVTEST = binaries()


def _mixed_fleet_doc(namespace: str = NAMESPACE) -> dict[str, Any]:
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": namespace, "uid": FLEET_UID},
        "spec": {
            "engines": {
                "image": ENGINE_IMAGE,
                "model": {"name": "test-model", "treeSha256": TREE},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                "resources": {"gpu": GPU},
                "nodes": [
                    {"node": "gpu-a", "gpus": 4},
                    {"node": "gpu-b", "gpus": 2},
                    {"node": "gpu-b", "gpus": 2},
                ],
            },
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
        },
    }


def test_spec_env_exports_per_node_gpus_and_per_shape_headless_urls(settings):
    env = fleet_env.spec_env(
        _mixed_fleet_doc(), state_claim="narwhal-state", policy=settings.policy
    )

    assert env["NARWHAL_NODE_1_GPUS_PER_ENGINE"] == "4"
    assert env["NARWHAL_NODE_2_GPUS_PER_ENGINE"] == "2"
    assert env["NARWHAL_NODE_3_GPUS_PER_ENGINE"] == "2"
    assert env["NARWHAL_NODE_1_URL"] == f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:8001"
    assert env["NARWHAL_NODE_2_URL"] == f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:8002"
    assert env["NARWHAL_NODE_3_URL"] == f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003"
    assert (
        env["NARWHAL_NODE_2_ATTESTATION_URL"]
        == f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:9002/v1/attestation"
    )


def test_spec_env_keeps_homogeneous_urls_when_nodes_declare_equal_gpus(settings):
    doc = _mixed_fleet_doc()
    for node in doc["spec"]["engines"]["nodes"]:
        node["gpus"] = 2

    env = fleet_env.spec_env(doc, state_claim="narwhal-state", policy=settings.policy)

    assert env["NARWHAL_NODE_1_URL"] == f"http://engine-1.engines.{NAMESPACE}.svc:8001"
    assert env["NARWHAL_NODE_2_URL"] == f"http://engine-2.engines.{NAMESPACE}.svc:8002"
    assert env["NARWHAL_NODE_3_URL"] == f"http://engine-3.engines.{NAMESPACE}.svc:8003"


def test_topology_assign_slices_mixed_gpu_counts_and_rejects_overallocation():
    machines = [
        topology.Machine("gpu-a", "node gpu-a", ["0", "1", "2", "3"]),
        topology.Machine("gpu-b", "node gpu-b", ["0", "1", "2", "3"]),
    ]
    engines = topology.assign(machines, [0, 1, 1], per_node=[4, 2, 2])

    assert [(e.n, e.machine, e.gpu_ids) for e in engines] == [
        (1, 0, ("0", "1", "2", "3")),
        (2, 1, ("0", "1")),
        (3, 1, ("2", "3")),
    ]

    with pytest.raises(ValueError, match="node gpu-b has 4 GPUs"):
        topology.assign(machines, [0, 1, 1], per_node=[4, 3, 2])


def test_nodes_layout_and_derive_assign_per_shape_gpu_slices_and_urls(
    make_deployment, api, settings
):
    env = rollout.settings_env(_mixed_fleet_doc(), settings.values)
    api.put(FLEET, _mixed_fleet_doc())
    api.put(NODE, ready_node("gpu-a", gpus="4"))
    api.put(NODE, ready_node("gpu-b", gpus="4"))
    deployment = make_deployment(env=env)
    deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")

    machines, engines, _ = deployment.nodes._layout()
    derived, _ = deployment.nodes._derive(machines, engines, {})

    assert [(e.n, len(e.gpu_ids)) for e in engines] == [(1, 4), (2, 2), (3, 2)]
    merged = {**env, **derived.written()}
    assert merged["NARWHAL_NODE_1_URL"] == f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:8001"
    assert merged["NARWHAL_NODE_2_URL"] == f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:8002"
    assert merged["NARWHAL_NODE_3_URL"] == f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:8003"


def test_engine_install_and_start_reconcile_per_shape_statefulsets_and_prune_legacy(
    make_deployment, api, settings, tmp_path
):
    env = rollout.settings_env(_mixed_fleet_doc(), settings.values)
    api.put(FLEET, _mixed_fleet_doc())
    api.put(NODE, ready_node("gpu-a", gpus="4"))
    api.put(NODE, ready_node("gpu-b", gpus="4"))
    # Seed a legacy single StatefulSet to prove mixed install prunes it.
    api.put(
        STATEFUL_SET,
        {
            "metadata": {
                "name": engine_set.STATEFULSET,
                "labels": kubernetes_objects.labels(kubernetes_objects.ENGINE),
                "ownerReferences": [OWNER],
            }
        },
    )
    deployment = make_deployment(env=env)
    deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")

    # Stub prepared launch outputs matching the 3 mixed-size engines.
    base_tpl = {
        "serviceAccountName": settings.values["engineServiceAccount"],
        "initContainers": [{"name": "checkpoint", "image": None, "env": []}],
        "containers": [
            {"name": "engine", "image": None, "resources": None, "env": [], "volumeMounts": []},
            {"name": "attestation", "image": NARWHAL_IMAGE, "env": []},
        ],
        "volumes": [{"name": "model"}, {"name": "narwhal-spec", "projected": None}],
    }
    sets_doc = {
        "schema": engine_set.SCHEMA,
        "schemaVersion": engine_set.SCHEMA_VERSION,
        "count": 3,
        "serviceName": "engines",
        "namespace": NAMESPACE,
        "sidecarImage": NARWHAL_IMAGE,
        "sets": [
            {
                "statefulSet": "engine-gpu4",
                "group": "gpu4",
                "ordinalStart": 1,
                "count": 1,
                "roles": ["engine-1"],
                "image": ENGINE_IMAGE,
                "gpuResource": GPU,
                "gpus": 4,
                "rdmaResource": None,
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
                "serviceName": "engines",
                "namespace": NAMESPACE,
                "sidecarImage": NARWHAL_IMAGE,
                "configMaps": [
                    {"metadata": {"name": "cm-tp4"}, "immutable": True, "data": {"k": "4"}}
                ],
                "podTemplate": copy.deepcopy(base_tpl),
            },
            {
                "statefulSet": "engine-gpu2",
                "group": "gpu2",
                "ordinalStart": 2,
                "count": 2,
                "roles": ["engine-2", "engine-3"],
                "image": ENGINE_IMAGE,
                "gpuResource": GPU,
                "gpus": 2,
                "rdmaResource": None,
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
                "serviceName": "engines",
                "namespace": NAMESPACE,
                "sidecarImage": NARWHAL_IMAGE,
                "configMaps": [
                    {"metadata": {"name": "cm-tp2"}, "immutable": True, "data": {"k": "2"}}
                ],
                "podTemplate": copy.deepcopy(base_tpl),
            },
        ],
    }
    deployment.engine_stages.engine_objects = lambda: kubernetes_objects.engines(  # type: ignore[method-assign]
        deployment.fleet(), sets_doc, deployment.placement(["engine-1", "engine-2", "engine-3"])
    )

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    deployment.engine_stages.install(SimpleNamespace(directory=install_dir))  # type: ignore[arg-type]

    assert api.get(STATEFUL_SET, "engine") is None
    assert api.get(STATEFUL_SET, "engine-gpu4") is not None
    assert api.get(STATEFUL_SET, "engine-gpu2") is not None
    assert api.get(SERVICE, "engines") is not None
    status_file = json.loads((install_dir / "statefulset.json").read_text())
    assert sorted(status_file) == ["engine-gpu2", "engine-gpu4"]

    # Mark engine-gpu2 observed and seed pod engine-gpu2-2 with scheduling gate.
    sts2 = api.get(STATEFUL_SET, "engine-gpu2")
    assert sts2 is not None
    sts2["metadata"]["generation"] = 1
    sts2["status"] = {"observedGeneration": 1, "updateRevision": "rev-tp2"}
    api.put(STATEFUL_SET, sts2)
    api.put(
        POD,
        {
            "metadata": {
                "name": "engine-gpu2-2",
                "labels": {"controller-revision-hash": "rev-tp2"},
            },
            "spec": {
                "nodeName": "gpu-b",
                "schedulingGates": [{"name": kubernetes_objects.PLACEMENT_GATE}],
            },
            "status": {
                "containerStatuses": [
                    {
                        "name": "engine",
                        "ready": True,
                        "containerID": "containerd://c2",
                        "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
                    },
                    {
                        "name": "attestation",
                        "ready": True,
                        "containerID": "containerd://s2",
                        "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
                    },
                ]
            },
        },
    )
    start_dir = tmp_path / "start-2"
    start_dir.mkdir()
    ctx = SimpleNamespace(
        instance="engine-2",
        directory=start_dir,
        previous=None,
        product=lambda *_: {"plan_sha256": "1" * 64},
    )

    outcome = deployment.engine_stages.engine_start(ctx)  # type: ignore[arg-type]

    identity = outcome.products["engine_identity"]
    assert identity["pod"] == "engine-gpu2-2"
    assert identity["node"] == "gpu-b"
    from narwhal.deployment.spec.fleet_resource import identity as fleet_identity

    pinned = api.get(POD, "engine-gpu2-2")
    assert pinned is not None
    assert pinned["spec"]["schedulingGates"] == []
    assert pinned["metadata"]["annotations"][fleet_identity.ATTESTATION_PORT] == "9002"
    assert deployment.engine_stages.engine_running("engine-2", identity) == identity


def test_helm_monitoring_relabel_regex_matches_homogeneous_and_mixed_engine_pods():
    rendered = subprocess.run(
        [
            helm(),
            "template",
            "narwhal",
            str(ROOT / "deploy/helm/narwhal"),
            "--namespace",
            NAMESPACE,
            "--set",
            f"images.narwhal={NARWHAL_IMAGE}",
            "--set",
            "monitoring.enabled=true",
            "--set",
            "monitoring.serviceMonitors.enabled=true",
            "--set",
            "monitoring.dashboardConfigMap.enabled=true",
            "--set",
            "monitoring.gpuMetrics.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(rendered) if d]
    sidecar_pm = next(
        d for d in docs if d["kind"] == "PodMonitor" and d["metadata"]["name"].endswith("-sidecars")
    )
    gpu_pm = next(
        d for d in docs if d["kind"] == "PodMonitor" and d["metadata"]["name"].endswith("-gpus")
    )
    sidecar_re = sidecar_pm["spec"]["podMetricsEndpoints"][0]["relabelings"][1]["regex"]
    gpu_keep_re = gpu_pm["spec"]["podMetricsEndpoints"][0]["metricRelabelings"][1]["regex"]
    gpu_iid_re = gpu_pm["spec"]["podMetricsEndpoints"][0]["metricRelabelings"][2]["regex"]

    for pod_name, expected_n in (
        ("engine-1", "1"),
        ("engine-gpu4-1", "1"),
        ("engine-gpu2-2", "2"),
        ("engine-gpu4-s3-3", "3"),
    ):
        assert re.fullmatch(sidecar_re, f"{pod_name};900{expected_n}"), pod_name
        assert re.fullmatch(gpu_keep_re, f"{NAMESPACE};{pod_name}"), pod_name
        match = re.fullmatch(gpu_iid_re, pod_name)
        assert match is not None
        assert match.group(1) == expected_n


@pytest.mark.timeout(60)
@pytest.mark.skipif(ENVTEST is None, reason="no kube-apiserver and etcd; run make envtest")
def test_envtest_crd_and_admission_policy_for_mixed_shape_statefulsets(tmp_path):
    assert ENVTEST is not None
    server_dir = tmp_path / "apiserver"
    server_dir.mkdir()
    with api_server(ENVTEST, server_dir) as running:
        install_crd(running, crd())
        namespace = running.namespace()
        admin = running.job_client(namespace, {})
        try:
            put_node(running, admin, ready_node("gpu-a", gpus="4"))
            put_node(running, admin, ready_node("gpu-b", gpus="4"))

            # CRD accepts mixed nodes[].gpus and rejects partial omission without a default.
            partial = _mixed_fleet_doc(namespace)
            partial["metadata"].pop("uid", None)
            del partial["spec"]["engines"]["nodes"][1]["gpus"]
            with pytest.raises(KubernetesError, match="gpusPerEngine"):
                admin.create(FLEET, partial)

            valid = _mixed_fleet_doc(namespace)
            valid["metadata"].pop("uid", None)
            stored_fleet = admin.create(FLEET, valid)
            owner = kubernetes_objects.Owner.of(stored_fleet)

            # Install chart RBAC + ValidatingAdmissionPolicy + Binding into envtest.
            rendered = subprocess.run(
                [
                    helm(),
                    "template",
                    "narwhal",
                    str(ROOT / "deploy/helm/narwhal"),
                    "--namespace",
                    namespace,
                    "--set",
                    f"images.narwhal={NARWHAL_IMAGE}",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            with running.http() as http:
                for item in yaml.safe_load_all(rendered):
                    if not item:
                        continue
                    kind = item["kind"]
                    if kind in RBAC:
                        http.post(
                            RBAC[kind].format(namespace=namespace), json=item
                        ).raise_for_status()
                    elif kind == "ValidatingAdmissionPolicy":
                        http.post(
                            "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies",
                            json=item,
                        ).raise_for_status()
                    elif kind == "ValidatingAdmissionPolicyBinding":
                        http.post(
                            "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicybindings",
                            json=item,
                        ).raise_for_status()
                # Wait until the API server compiles the ValidatingAdmissionPolicy binding.
                from .apiserver import wait_until

                forged_probe = {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "metadata": {
                        "name": "vap-probe",
                        "namespace": namespace,
                        "labels": kubernetes_objects.labels(kubernetes_objects.ENGINE),
                    },
                    "spec": {
                        "serviceName": "engines",
                        "selector": {
                            "matchLabels": kubernetes_objects.labels(kubernetes_objects.ENGINE)
                        },
                        "template": {
                            "metadata": {
                                "labels": kubernetes_objects.labels(kubernetes_objects.ENGINE)
                            },
                            "spec": {"containers": [{"name": "c", "image": "nginx:latest"}]},
                        },
                    },
                }

                def vap_active() -> bool:
                    resp = http.post(
                        f"/apis/apps/v1/namespaces/{namespace}/statefulsets?dryRun=All",
                        json=forged_probe,
                    )
                    return resp.status_code == 403

                wait_until(vap_active, "ValidatingAdmissionPolicy is enforced")
                token = http.post(
                    f"/api/v1/namespaces/{namespace}/serviceaccounts/narwhal-controller/token",
                    json={
                        "apiVersion": "authentication.k8s.io/v1",
                        "kind": "TokenRequest",
                        "spec": {},
                    },
                )
                token.raise_for_status()

            from narwhal.runtime.kubernetes_api import (
                ApiClient,
                Connection,
                ServiceAccountToken,
                cluster_ssl_context,
            )

            token_file = tmp_path / "controller-token"
            token_file.write_text(token.json()["status"]["token"])
            ctrl_api = ApiClient(
                Connection(
                    running.url,
                    namespace,
                    cluster_ssl_context(running.ca),
                    ServiceAccountToken(token_file),
                ),
                field_manager="narwhal-controller",
            )
            try:
                base_tpl = {
                    "hostNetwork": True,
                    "dnsPolicy": "ClusterFirstWithHostNet",
                    "enableServiceLinks": False,
                    "shareProcessNamespace": True,
                    "serviceAccountName": "narwhal-engine",
                    "automountServiceAccountToken": False,
                    "initContainers": [
                        {
                            "name": "checkpoint",
                            "image": None,
                            "command": ["true"],
                            "env": [],
                            "securityContext": {
                                "runAsUser": 0,
                                "runAsGroup": 0,
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"], "add": ["CHOWN", "FOWNER"]},
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                        }
                    ],
                    "containers": [
                        {
                            "name": "engine",
                            "image": None,
                            "command": ["true"],
                            "resources": None,
                            "env": [],
                            "volumeMounts": [
                                {"name": "model", "mountPath": "/model", "readOnly": True}
                            ],
                            "securityContext": {
                                "runAsUser": 0,
                                "runAsGroup": 0,
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"], "add": ["IPC_LOCK"]},
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                        },
                        {
                            "name": "attestation",
                            "image": NARWHAL_IMAGE,
                            "command": ["true"],
                            "env": [],
                            "securityContext": {
                                "runAsUser": 10002,
                                "runAsGroup": 10001,
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                        },
                    ],
                    "volumes": [{"name": "model"}],
                }
                model_vol = {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}}
                fleet_obj = kubernetes_objects.Fleet(
                    owner=owner,
                    narwhal_image=NARWHAL_IMAGE,
                    state_claim="narwhal-state",
                    engine_account="narwhal-engine",
                    model_volume=model_vol,
                )
                mixed_values = {
                    "schema": engine_set.SCHEMA,
                    "schemaVersion": engine_set.SCHEMA_VERSION,
                    "count": 3,
                    "serviceName": "engines",
                    "namespace": namespace,
                    "sidecarImage": NARWHAL_IMAGE,
                    "sets": [
                        {
                            "statefulSet": "engine-gpu4",
                            "group": "gpu4",
                            "ordinalStart": 1,
                            "count": 1,
                            "roles": ["engine-1"],
                            "image": ENGINE_IMAGE,
                            "gpuResource": GPU,
                            "gpus": 4,
                            "rdmaResource": None,
                            "modelVolume": copy.deepcopy(model_vol),
                            "serviceName": "engines",
                            "namespace": namespace,
                            "sidecarImage": NARWHAL_IMAGE,
                            "configMaps": [],
                            "podTemplate": copy.deepcopy(base_tpl),
                        },
                        {
                            "statefulSet": "engine-gpu2",
                            "group": "gpu2",
                            "ordinalStart": 2,
                            "count": 2,
                            "roles": ["engine-2", "engine-3"],
                            "image": ENGINE_IMAGE,
                            "gpuResource": GPU,
                            "gpus": 2,
                            "rdmaResource": None,
                            "modelVolume": copy.deepcopy(model_vol),
                            "serviceName": "engines",
                            "namespace": namespace,
                            "sidecarImage": NARWHAL_IMAGE,
                            "configMaps": [],
                            "podTemplate": copy.deepcopy(base_tpl),
                        },
                    ],
                }
                docs = kubernetes_objects.engines(
                    fleet_obj,
                    mixed_values,
                    {"engine-1": "gpu-a", "engine-2": "gpu-b", "engine-3": "gpu-b"},
                )
                cluster = ApiCluster(ctrl_api)
                for doc in docs:
                    kind = (
                        STATEFUL_SET
                        if doc["kind"] == "StatefulSet"
                        else SERVICE
                        if doc["kind"] == "Service"
                        else CONFIG_MAP
                    )
                    cluster.apply(kind, doc)

                sts4 = ctrl_api.get(STATEFUL_SET, "engine-gpu4")
                sts2 = ctrl_api.get(STATEFUL_SET, "engine-gpu2")
                assert sts4 is not None
                assert sts4["spec"]["ordinals"] == {"start": 1}
                assert sts2 is not None
                assert sts2["spec"]["ordinals"] == {"start": 2}

                # Non-controller principal cannot forge a per-shape engine StatefulSet.
                forged = copy.deepcopy(
                    next(d for d in docs if d["metadata"]["name"] == "engine-gpu4")
                )
                forged["metadata"]["name"] = "engine-gpu8"
                with pytest.raises(KubernetesError, match="ValidatingAdmissionPolicy"):
                    admin.create(STATEFUL_SET, forged)
            finally:
                ctrl_api.close()
        finally:
            admin.close()


def test_heterogeneous_nodes_without_explicit_gpus_override_default_pod_urls_and_write_records(
    make_deployment, tmp_path, settings
):
    from narwhal.deployment.provision import discovery

    spec = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": NAMESPACE},
        "spec": {
            "engines": {
                "image": ENGINE_IMAGE,
                "model": {"name": "m", "treeSha256": TREE},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
                "nodes": [
                    {"node": "gpu-a"},
                    {
                        "node": "gpu-b",
                        "ports": {
                            "engine": 8001,
                            "attestation": 8011,
                            "kvSideChannel": 5601,
                            "ucxTcp": "20101-20200",
                        },
                    },
                    {
                        "node": "gpu-b",
                        "ports": {
                            "engine": 8002,
                            "attestation": 8012,
                            "kvSideChannel": 5602,
                            "ucxTcp": "20201-20300",
                        },
                    },
                ],
                "launch": [
                    {"name": "NARWHAL_ENGINE_BACKEND", "value": "vllm"},
                ],
            }
        },
    }
    env = fleet_env.spec_env(spec, state_claim="narwhal-state", policy=settings.policy)
    env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"] = NARWHAL_IMAGE
    env["NARWHAL_FABRIC_IMAGE"] = NARWHAL_IMAGE
    env["NARWHAL_FABRIC_INTERFACE"] = "eth0"
    assert env["NARWHAL_NODE_1_URL"].startswith(f"http://engine-1.engines.{NAMESPACE}.svc:")

    machines = [
        topology.Machine("gpu-a", "gpu-a", ["0", "1", "2", "3"]),
        topology.Machine("gpu-b", "gpu-b", ["0", "1", "2", "3"]),
    ]
    engines = topology.assign(machines, [0, 1, 1], None, per_node=[4, 2, 2])
    observed = {
        "gpu-a": {
            "routes": [{"dst": "default", "dev": "eth0"}],
            "interfaces": [
                {"ifname": "eth0", "addr_info": [{"local": "10.0.0.1", "scope": "global"}]}
            ],
            "hcas": [],
        },
        "gpu-b": {
            "routes": [{"dst": "default", "dev": "eth0"}],
            "interfaces": [
                {"ifname": "eth0", "addr_info": [{"local": "10.0.0.2", "scope": "global"}]}
            ],
            "hcas": [],
        },
    }
    deployment = make_deployment(env=env)
    derived, _ = deployment.nodes._derive(machines, engines, observed)
    assert derived.values["NARWHAL_NODE_1_URL"].startswith(
        f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:"
    )
    assert derived.values["NARWHAL_NODE_2_URL"].startswith(
        f"http://engine-gpu2-2.engines.{NAMESPACE}.svc:"
    )
    assert derived.values["NARWHAL_NODE_3_URL"].startswith(
        f"http://engine-gpu2-3.engines.{NAMESPACE}.svc:"
    )
    assert derived.values["NARWHAL_NODE_1_ATTESTATION_URL"].startswith(
        f"http://engine-gpu4-1.engines.{NAMESPACE}.svc:"
    )

    from tests.deployment.provision.test_discovery import inspected

    deployment.derived_topology = derived.written()
    observations = {
        "engine-1": {
            **inspected("10.0.0.1", ("0", "1", "2", "3"), name="NVIDIA B200"),
            "num_key_value_heads": 8,
        },
        "engine-2": {
            **inspected("10.0.0.2", ("0", "1"), name="NVIDIA B200"),
            "num_key_value_heads": 8,
        },
        "engine-3": {
            **inspected("10.0.0.2", ("2", "3"), name="NVIDIA B200"),
            "num_key_value_heads": 8,
        },
    }
    stage_dir = tmp_path / "discover"
    (stage_dir / "inspection").mkdir(parents=True)
    deployment.nodes._write_records(SimpleNamespace(directory=stage_dir), observations)  # type: ignore[arg-type]
    fleet_doc = json.loads((stage_dir / "config" / "fleet.json").read_text())
    hws = {e["iid"]: e["hardware"]["tensor_parallel"] for e in fleet_doc["engines"]}
    assert hws == {"n1": 4, "n2": 2, "n3": 2}
    assert (
        discovery.build_records(
            deployment.nodes.hosts(),
            deployment.topology_env(),
            observations,
            stage_dir / "inspection",
        )[0]["engines"][0]["hardware"]["tensor_parallel"]
        == 4
    )


def test_resolve_k8s_targets_role_matches_per_shape_engine_pod():
    from narwhal.deployment import logs as deploy_logs

    payload = {
        "items": [
            {
                "metadata": {
                    "name": "engine-gpu4-1",
                    "labels": {"app.kubernetes.io/component": "engine"},
                },
                "spec": {"containers": [{"name": "engine"}]},
            },
            {
                "metadata": {
                    "name": "engine-gpu2-2",
                    "labels": {"app.kubernetes.io/component": "engine"},
                },
                "spec": {"containers": [{"name": "engine"}]},
            },
        ]
    }
    matched = deploy_logs.resolve_k8s_targets(
        NAMESPACE,
        role="engine-1",
        run_cmd=lambda *a, **kw: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr=""
        ),
    )
    assert [name for name, _, _ in matched] == ["engine-gpu4-1"]
