"""Tests for the access stage and the controller's Role against a Kubernetes API server."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.pipeline.runner.contract import StageFailed
from narwhal.deployment.spec.fleet_resource.crd import crd
from narwhal.runtime.kubernetes_api import (
    JOB,
    NODE,
    ApiClient,
    Connection,
    ServiceAccountToken,
    cluster_ssl_context,
)

from .apiserver import api_server, binaries, install_crd
from .conftest import GPU, key_check, ready_node

ENVTEST = binaries()
pytestmark = pytest.mark.skipif(
    ENVTEST is None, reason="no kube-apiserver and etcd; run make envtest"
)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """API server with the NarwhalFleet CRD, shared by the tests of this module."""
    assert ENVTEST is not None
    with api_server(ENVTEST, tmp_path_factory.mktemp("apiserver")) as running:
        install_crd(running, crd())
        yield running


@pytest.fixture
def client(server):
    """API client in a namespace of the test's own, with only the nodes gpu-a and gpu-b."""
    api = server.job_client(server.namespace(), key_check())
    for node in api.list(NODE).items:
        api.delete(NODE, node["metadata"]["name"])
    for name in ("gpu-a", "gpu-b"):
        put_node(server, api, ready_node(name))
    yield api
    api.close()


def put_node(server, api, node):
    """Create or replace a node with its spec, status, and simulated not-ready taint."""
    name = node["metadata"]["name"]
    found = api.get(NODE, name) or api.create(NODE, {"metadata": {"name": name}})
    found = api.replace(NODE, {**found, "spec": node.get("spec", {})})
    with server.http() as http:
        http.put(
            f"/api/v1/nodes/{name}/status", json={**found, "status": node["status"]}
        ).raise_for_status()


@pytest.fixture
def fleet(client):
    """Fleet with two engines on named nodes that runs up to access, in the test's namespace."""
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": client.namespace},
        "spec": {
            "engines": {
                "model": {"name": "test-model", "treeSha256": "c" * 64},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                "resources": {"gpu": GPU},
                "nodes": [{"node": "gpu-a"}, {"node": "gpu-b"}],
            },
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
            "until": "access",
        },
    }


@pytest.fixture
def run_access(client, fleet, settings, tmp_path, clock):
    """Function that stores the fleet, runs the stages up to access and returns the deployment."""

    def run(stored=True):
        if stored:
            found = client.create(FLEET, copy.deepcopy(fleet))
        else:
            absent = {"uid": "00000000-0000-4000-8000-000000000000", "generation": 1}
            found = {**fleet, "metadata": {**fleet["metadata"], **absent}}
        env = rollout.settings_env(found, settings.values)
        directory = tmp_path / "run"
        directory.mkdir(mode=0o700, exist_ok=True)
        deployment = KubernetesDeployment(
            directory, env, cluster=lambda env, logs: ApiCluster(client)
        )
        deployment.clock = clock
        deployment.sleep = clock.sleep
        deployment.lines = []  # type: ignore[attr-defined]
        deployment.announce = deployment.lines.append  # type: ignore[attr-defined]
        deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")
        return deployment

    return run


def failure(run_access, **options):
    """Failure message of an access stage that fails."""
    with pytest.raises(StageFailed) as raised:
        run_access(**options)
    return raised.value.record["failure"]["message"]


def recorded(deployment):
    """Access record written by the passed access stage."""
    return json.loads((deployment.recorded("access") / "access.json").read_text())


def test_access_records_the_fleet_and_each_engine_node(run_access, client):
    found = recorded(run_access())

    assert found["namespace"] == client.namespace
    assert found["gpu_resource"] == GPU
    assert sorted(found["nodes"]) == ["engine-1", "engine-2"]
    assert [entry["node"] for entry in found["inventory"]] == ["gpu-a", "gpu-b"]


def test_access_fails_without_the_fleet(run_access):
    assert "holds no NarwhalFleet fleet" in failure(run_access, stored=False)


@pytest.mark.parametrize(
    ("node", "named"),
    [
        pytest.param(None, "no node gpu-b", id="gone"),
        pytest.param(
            ready_node("gpu-b", gpus="0"), f"node gpu-b of engine-2 offers no {GPU}", id="no-gpu"
        ),
        pytest.param(
            {
                **ready_node("gpu-b"),
                "spec": {"taints": [{"key": "dedicated", "effect": "NoSchedule"}]},
            },
            "dedicated",
            id="taint",
        ),
    ],
)
def test_access_fails_for_a_node_the_engines_cannot_use(run_access, server, client, node, named):
    if node is None:
        client.delete(NODE, "gpu-b")
    else:
        put_node(server, client, node)

    assert named in failure(run_access)


def test_access_takes_the_first_nodes_up_to_the_node_count(run_access, server, client, fleet):
    del fleet["spec"]["engines"]["nodes"]
    fleet["spec"]["engines"]["nodeCount"] = 2
    put_node(server, client, ready_node("gpu-c"))

    deployment = run_access()

    assert [entry["node"] for entry in recorded(deployment)["inventory"]] == ["gpu-a", "gpu-b"]
    assert any("beyond spec.engines.nodeCount" in line for line in deployment.lines)


def test_access_fails_when_no_node_matches_the_node_selector(run_access, fleet):
    del fleet["spec"]["engines"]["nodes"]
    fleet["spec"]["engines"]["nodeSelector"] = {"pool": "gpu"}

    assert "nodeSelector" in failure(run_access)


ROOT = Path(__file__).resolve().parents[3]
# Paths of the namespaced RBAC objects the chart renders, under /api/v1 or /apis.
RBAC = {
    "ServiceAccount": "/api/v1/namespaces/{namespace}/serviceaccounts",
    "Role": "/apis/rbac.authorization.k8s.io/v1/namespaces/{namespace}/roles",
    "RoleBinding": "/apis/rbac.authorization.k8s.io/v1/namespaces/{namespace}/rolebindings",
}


def helm():
    """Path of helm, from `make chart-tools` or the PATH."""
    local = ROOT / "local/bin/helm"
    found = str(local) if local.is_file() else shutil.which("helm")
    if found is None:
        if "helm" in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(","):
            pytest.fail("helm is not present; run make chart-tools")
        pytest.skip("helm is not present")
    return found


@pytest.fixture
def controller_client(server, client, tmp_path):
    """API client that acts as the chart's controller ServiceAccount in the test's namespace."""
    namespace = client.namespace
    image = "registry.example.com/narwhal@sha256:" + "a" * 64
    rendered = subprocess.run(
        [
            helm(),
            "template",
            "narwhal",
            str(ROOT / "deploy/helm/narwhal"),
            "--namespace",
            namespace,
            "--set",
            f"images.narwhal={image}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    with server.http() as http:
        for item in yaml.safe_load_all(rendered):
            if item and item["kind"] in RBAC:
                path = RBAC[item["kind"]].format(namespace=namespace)
                http.post(path, json=item).raise_for_status()
        token = http.post(
            f"/api/v1/namespaces/{namespace}/serviceaccounts/narwhal-controller/token",
            json={"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}},
        )
        token.raise_for_status()
    path = tmp_path / "controller-token"
    path.write_text(token.json()["status"]["token"])
    connection = Connection(
        server.url, namespace, cluster_ssl_context(server.ca), ServiceAccountToken(path)
    )
    api = ApiClient(connection, field_manager="narwhal-controller")
    yield api
    api.close()


def test_the_controller_role_lets_the_controller_start_a_prune_job(run_access, controller_client):
    deployment = run_access()
    cluster = ApiCluster(controller_client)

    assert deployment.prune_work_tree(cluster, "ab" * 16) is True
    assert deployment.prune_work_tree(cluster, "ab" * 16) is True
    assert [job["metadata"]["name"] for job in controller_client.list(JOB).items] == [
        "prune-" + hashlib.sha256(("ab" * 16).encode()).hexdigest()[:12]
    ]


def test_crd_status_accepts_a_join_fleet_request_answer(client, fleet):
    created = client.create(FLEET, copy.deepcopy(fleet))
    nonce = "0" * 32
    updated = client.patch(
        FLEET,
        created["metadata"]["name"],
        [
            {
                "op": "add",
                "path": "/status",
                "value": {
                    "fleetRequests": [
                        {
                            "nonce": nonce,
                            "verb": "join",
                            "job": "router-check-join",
                            "outcome": "ok",
                            "result": '{"action":"join","outcome":"ok"}',
                        }
                    ]
                },
            }
        ],
        status=True,
    )

    assert updated["status"]["fleetRequests"][0]["verb"] == "join"


def test_crd_status_accepts_a_remove_fleet_request_answer(client, fleet):
    created = client.create(FLEET, copy.deepcopy(fleet))
    nonce = "1" * 32
    updated = client.patch(
        FLEET,
        created["metadata"]["name"],
        [
            {
                "op": "add",
                "path": "/status",
                "value": {
                    "fleetRequests": [
                        {
                            "nonce": nonce,
                            "verb": "remove",
                            "job": "router-check-remove",
                            "outcome": "ok",
                            "result": '{"action":"remove","outcome":"ok"}',
                        }
                    ]
                },
            }
        ],
        status=True,
    )

    assert updated["status"]["fleetRequests"][0]["verb"] == "remove"


def test_crd_accepts_a_wave_drain_request_annotation_and_answer(client, fleet):
    nonce = "2" * 32
    annotated = copy.deepcopy(fleet)
    annotated["metadata"]["annotations"] = {
        kubernetes_fleet.FLEET_REQUEST: kubernetes_fleet.Request(
            nonce, "drain", deadline_s=600.0, wave=True
        ).value()
    }
    created = client.create(FLEET, annotated)
    updated = client.patch(
        FLEET,
        created["metadata"]["name"],
        [
            {
                "op": "add",
                "path": "/status",
                "value": {
                    "fleetRequests": [
                        {
                            "nonce": nonce,
                            "verb": "drain",
                            "job": "router-check-drain",
                            "outcome": "ok",
                            "result": '{"action":"drain","wave":true,"outcome":"ok"}',
                        }
                    ]
                },
            }
        ],
        status=True,
    )

    assert json.loads(updated["status"]["fleetRequests"][0]["result"])["wave"] is True


def test_crd_status_accepts_a_restart_fleet_request_answer(client, fleet):
    created = client.create(FLEET, copy.deepcopy(fleet))
    nonce = "3" * 32
    updated = client.patch(
        FLEET,
        created["metadata"]["name"],
        [
            {
                "op": "add",
                "path": "/status",
                "value": {
                    "fleetRequests": [
                        {
                            "nonce": nonce,
                            "verb": "restart",
                            "job": "router-check-restart",
                            "outcome": "ok",
                            "result": '{"action":"restart","outcome":"ok"}',
                        }
                    ]
                },
            }
        ],
        status=True,
    )

    assert updated["status"]["fleetRequests"][0]["verb"] == "restart"


def test_watch_and_wait_options_run_end_to_end_against_the_api_server(
    run_access, server, client, controller_client, settings, tmp_path, clock
):
    from narwhal.deployment import remote
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes.controller.controller import Controller
    from narwhal.dev import watch as dev_watch

    from .conftest import FakeLease, add_stage, gate_log

    deployment = run_access()
    add_stage(deployment.directory, "router-start")
    limits = add_stage(deployment.directory, "fleet-limits")
    (limits / "fleet.json").write_text(
        json.dumps(
            {
                "model": "test-model",
                "engines": [
                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                ],
            }
        )
    )

    router_url = f"http://router-0.routers.{client.namespace}.svc.cluster.local:8000"
    s1 = {
        "seq": 1,
        "at": 100.0,
        "router": router_url,
        "state": {
            "pools": {"prefill": ["n1"], "decode": ["n2"]},
            "resident": {"n1": {"prefill": 1}, "n2": {"decode": 2}},
            "ejected": [],
            "draining": [],
            "quarantined": [],
            "flips": [],
            "control": {"flips": {}},
        },
        "metrics": (
            "narwhal_served_total 10\n"
            "narwhal_output_tokens_total 100\n"
            'narwhal_ttft_seconds_bucket{le="0.2",slo="2"} 10\n'
            'narwhal_ttft_seconds_bucket{le="+Inf",slo="2"} 10\n'
            'narwhal_tpot_seconds_bucket{le="0.05",slo="0.1"} 100\n'
            'narwhal_tpot_seconds_bucket{le="+Inf",slo="0.1"} 100\n'
        ),
    }
    s2 = {
        **s1,
        "seq": 2,
        "at": 101.0,
        "metrics": (
            "narwhal_served_total 14\n"
            "narwhal_output_tokens_total 180\n"
            'narwhal_ttft_seconds_bucket{le="0.2",slo="2"} 14\n'
            'narwhal_ttft_seconds_bucket{le="+Inf",slo="2"} 14\n'
            'narwhal_tpot_seconds_bucket{le="0.05",slo="0.1"} 180\n'
            'narwhal_tpot_seconds_bucket{le="+Inf",slo="0.1"} 180\n'
        ),
    }

    def run_job(job):
        command_text = " ".join(job["spec"]["template"]["spec"]["containers"][0]["command"])
        if "watch" in command_text and "host_http" in command_text:
            return "Complete", f"narwhal-watch {json.dumps(s1)}\nnarwhal-watch {json.dumps(s2)}\n"
        import shlex as _shlex

        part = command_text.split("--request ", 1)[1]
        req = json.loads(_shlex.split(part)[0])
        assert req["wait"] is True
        if req["verb"] == "drain" and req.get("wave"):
            doc = {
                "action": "drain",
                "wave": True,
                "engines": ["n1", "n2"],
                "router": router_url,
                "outcome": "ok",
                "changes": [
                    {"action": "drain", "engine": "n1", "router": router_url, "outcome": "ok"},
                    {"action": "drain", "engine": "n2", "router": router_url, "outcome": "ok"},
                ],
                "error": None,
            }
        elif req["verb"] == "remove":
            doc = {
                "action": "remove",
                "engines": req["engines"],
                "router": router_url,
                "outcome": "ok",
                "changes": [
                    {
                        "action": "remove",
                        "engine": req["engines"][0],
                        "router": router_url,
                        "outcome": "ok",
                        "left": True,
                        "in_fleet_file": True,
                    }
                ],
                "error": None,
            }
        else:
            doc = {
                "action": "drain",
                "engines": req["engines"],
                "router": router_url,
                "outcome": "degraded",
                "changes": [
                    {
                        "action": "drain",
                        "engine": req["engines"][0],
                        "router": router_url,
                        "outcome": "degraded",
                        "error": f"{req['engines'][0]} passed its drain deadline",
                    }
                ],
                "error": (
                    f"drain {req['engines'][0]}: {req['engines'][0]} passed its drain deadline"
                ),
            }
        encoded = gate_log({"result.json": json.dumps(doc).encode()}).splitlines()[0]
        return "Complete", remote.FILE + "result.json " + encoded.split(" ", 2)[2] + "\n"

    from narwhal.deployment.kubernetes.controller import runs as controller_runs

    client.run_job = run_job
    state_root = tmp_path / "state"
    live_fleet = client.get(FLEET, "fleet")
    assert live_fleet is not None
    uid = live_fleet["metadata"]["uid"]
    controller_run = controller_runs.run_directory(state_root, client.namespace, uid)
    controller_run.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copytree(deployment.directory, controller_run)
    controller_run.chmod(0o700)

    ctrl = Controller(
        controller_client,
        writer=controller_client,
        settings=settings,
        lease=FakeLease(),
        state=state_root,
        clock=clock,
        monotonic=clock,
    )
    real_create = controller_client.create

    def create_with_kubelet(kind, obj):
        created = real_create(kind, obj)
        if kind is JOB:
            condition, log_text = run_job(created)
            client._end(created, condition, log_text)
        return created

    controller_client.create = create_with_kubelet  # type: ignore[method-assign]
    controller_client.log = client.log  # type: ignore[method-assign]
    ctrl.informer._relist()

    class ApiWorkstation:
        def annotate(self, kind, name, annotations):
            current = client.get(kind, name)
            assert current is not None
            merged = {**(current["metadata"].get("annotations") or {}), **dict(annotations)}
            ops = [{"op": "add", "path": "/metadata/annotations", "value": merged}]
            patched = client.patch(kind, name, ops)
            ctrl.informer._relist()
            ctrl.watches.watch_once()
            ctrl.fleet_requests.fleet_once()
            return patched

        def get(self, kind, name):
            return client.get(kind, name)

    ws = ApiWorkstation()
    session = kubernetes_cli.Session(
        tmp_path / "ws",
        {"NARWHAL_KUBERNETES_NAMESPACE": client.namespace},
    )
    session.ws = ws  # type: ignore[assignment]
    session.clock = clock
    session.sleep = clock.sleep

    with kubernetes_cli.KubernetesWatchReader(
        session, interval_s=1.0, once=True, timeout_s=10.0
    ) as reader:
        assert reader.url == router_url
        context = dev_watch.Context(
            instance=None, router=reader.url, model="test-model", slots=None, interval=1.0
        )
        shown = dev_watch.follow(
            reader.url,
            context,
            once=True,
            fetch=reader.fetch,
            clock=clock,
            sleep=clock.sleep,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )
    assert [(e["iid"], e["role"], e["requests"]) for e in shown["engines"]] == [
        ("n1", "prefill", 1),
        ("n2", "decode", 2),
    ]
    assert shown["requests_per_second"] == pytest.approx(4.0)
    assert shown["output_tokens_per_second"] == pytest.approx(80.0)

    _, drain_doc = session.fleet_request("drain", ("n1",), 120.0, 30.0, wait=True)
    assert drain_doc["outcome"] == "degraded"
    clock.sleep(kubernetes_fleet.REQUEST_INTERVAL_SECONDS + 1.0)
    _, remove_doc = session.fleet_request("remove", ("n2",), 120.0, 30.0, wait=True)
    assert (remove_doc["outcome"], remove_doc["changes"][0]["left"]) == ("ok", True)
    clock.sleep(kubernetes_fleet.REQUEST_INTERVAL_SECONDS + 1.0)
    _, wave_doc = session.fleet_request("drain", (), 120.0, 30.0, wave=True, wait=True)
    assert (wave_doc["outcome"], wave_doc["wave"]) == ("ok", True)


def test_crd_enforces_autoscaling_cel_rules_and_accepts_status_autoscaling(client, fleet):
    from narwhal.runtime.kubernetes_api import KubernetesError

    bad_floor = copy.deepcopy(fleet)
    bad_floor["spec"]["controller"] = {"minPrefill": 2, "minDecode": 2}
    bad_floor["spec"]["autoscaling"] = {"enabled": True, "minEngines": 3, "maxEngines": 6}
    with pytest.raises(KubernetesError, match="minPrefill"):
        client.create(FLEET, bad_floor)

    bad_bounds = copy.deepcopy(fleet)
    bad_bounds["spec"]["autoscaling"] = {"enabled": True, "minEngines": 5, "maxEngines": 3}
    with pytest.raises(KubernetesError, match="maxEngines"):
        client.create(FLEET, bad_bounds)

    valid = copy.deepcopy(fleet)
    valid["spec"]["autoscaling"] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 6,
        "targetUtilization": "0.75",
        "scaleDownStabilizationS": "300.0",
        "swingShapes": ["gpu2"],
    }
    created = client.create(FLEET, valid)
    updated = client.patch(
        FLEET,
        created["metadata"]["name"],
        [
            {
                "op": "add",
                "path": "/status",
                "value": {
                    "autoscaling": {
                        "mode": "statefulSet",
                        "activeEngines": 2,
                        "desiredEngines": 3,
                        "cordonedEngines": 0,
                        "leaseHolder": "router-0",
                        "membershipGeneration": 5,
                        "lastAction": "scale_out",
                    }
                },
            }
        ],
        status=True,
    )
    assert updated["status"]["autoscaling"]["leaseHolder"] == "router-0"
    assert updated["status"]["autoscaling"]["desiredEngines"] == 3
