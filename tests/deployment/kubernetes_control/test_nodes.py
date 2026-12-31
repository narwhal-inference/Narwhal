"""Tests for node loss, the stale inventory and the pinned checkpoint tree in discover."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.kubernetes import placement
from narwhal.deployment.kubernetes.controller import reconcile
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.kubernetes.target.nodes import TREE_PIN_FILE
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.runner.contract import Interrupted, StageFailed
from narwhal.deployment.spec import router_settings
from narwhal.runtime.kubernetes_api import NODE, STATEFUL_SET, KubernetesError

from .conftest import GPU, KEY_REPORT, OWNER, condition, gate_log, status

TREES = {"engine-1": "1" * 64, "engine-2": "1" * 64}


def discover_failure(deployment, stage_inputs):
    """Failure message of a discover stage that fails."""
    with pytest.raises(StageFailed):
        deployment.runner().run(stage_inputs, until="discover")
    return run_record.read(deployment.directory)["stages"]["discover"]["failure"]["message"]


def test_discover_waits_for_an_engine_node_that_is_not_ready(accessed, api, stage_inputs):
    api.put(
        NODE,
        {
            "metadata": {"name": "gpu-b"},
            "status": {"conditions": [{"type": "Ready", "status": "False"}]},
        },
    )

    assert "node gpu-b is Ready False" in discover_failure(accessed, stage_inputs)
    assert api.list(STATEFUL_SET).items == []


def test_discover_records_an_engine_node_gone_from_the_cluster(accessed, api, stage_inputs):
    api.objects.pop(("nodes", "gpu-b"))

    assert "gpu-b is gone from the cluster" in discover_failure(accessed, stage_inputs)
    assert placement.stale_inventory(accessed.directory)["gone"] == ["gpu-b"]


def test_discover_refuses_role_minimums_above_the_number_of_engines(accessed, api, stage_inputs):
    accessed.env.update(router_settings.env({"controller": {"minPrefill": 9}}))

    assert "spec.controller.minPrefill 9 permits zero" in discover_failure(accessed, stage_inputs)
    assert api.deleted("StatefulSet") == []


def test_a_failed_discover_after_stopping_the_engines_leaves_the_fleet_down(controller, api, fleet):
    fleet["spec"]["until"] = "discover"
    api.put(FLEET, fleet)
    api.put(
        STATEFUL_SET,
        {
            "metadata": {
                "name": "engines",
                "labels": {"app.kubernetes.io/component": "engine"},
                "ownerReferences": [OWNER],
            }
        },
    )

    def run_job(job):
        if job["metadata"]["name"].startswith("key-check"):
            return "Complete", gate_log({"key.json": json.dumps(KEY_REPORT).encode()})
        return "Failed", "narwhal-probe: the GPU driver is missing\n"

    api.run_job = run_job
    controller.pump()
    controller.work_once()

    assert api.deleted("StatefulSet") == ["engines"]
    ready, reason, message = condition(api, "Ready")
    assert (ready, reason) == ("False", "EnginesStopped")
    assert "the GPU driver is missing" in message
    assert condition(api, "Stalled")[1] == reconcile.STAGE_FAILED
    assert status(api)["serving"] is False


def test_a_resumed_discover_keeps_the_record_of_the_stopped_engines(accessed, stage_inputs):
    resumed = []

    def discover(context):
        marker = context.directory / placement.ENGINES_STOPPED_FILE
        if not context.resumed:
            marker.write_text('{"wall": 50.5}')
            context.record_jobs(["probe"])
            raise Interrupted("the pod log could not be read")
        resumed.append(placement.engines_stopped_at(accessed.directory))
        raise RuntimeError("stop here")

    runner = accessed.runner()
    action = runner.actions["discover"]
    action.action = discover
    action.adopt = lambda previous: True
    with pytest.raises(StageFailed):
        runner.run(stage_inputs, until="discover")

    with pytest.raises(StageFailed):
        runner.run(stage_inputs, until="discover")

    assert resumed == [50.5]


def test_inventory_lists_the_nodes_access_recorded(accessed):
    inventory = accessed.nodes.inventory()

    assert sorted(inventory) == ["gpu-a", "gpu-b"]
    assert inventory["gpu-a"][GPU] == "1"
    assert accessed.nodes.gpu_resource() == GPU
    assert [(host.id, host.roles) for host in accessed.nodes.hosts()] == [
        ("gpu-a", ("engine-1",)),
        ("gpu-b", ("engine-2",)),
    ]


def test_node_gone_marks_the_inventory_stale_for_the_next_access(accessed, stage_inputs):
    assert "spec.engines.nodes" in accessed.nodes.node_gone("gpu-b")

    assert placement.stale_inventory(accessed.directory)["gone"] == ["gpu-b"]
    located = accessed.credentials.located(stage_inputs)
    assert located["cluster"].digest != stage_inputs["cluster"].digest


def test_tree_to_pin_takes_the_tree_every_engine_holds(deployment):
    assert deployment.nodes.tree_to_pin(TREES) == "1" * 64


@pytest.mark.parametrize(
    "trees",
    [
        pytest.param({**TREES, "engine-2": "2" * 64}, id="different"),
        pytest.param({"engine-1": ""}, id="unread"),
    ],
)
def test_tree_to_pin_refuses_engines_without_one_tree(deployment, trees):
    with pytest.raises(ValueError, match="different checkpoint trees"):
        deployment.nodes.tree_to_pin(trees)


def test_a_pinned_tree_holds_for_every_later_discover(deployment):
    deployment.nodes.pin_tree("3" * 64)
    deployment.nodes.pin_tree("4" * 64)

    assert deployment.nodes.pinned_tree() == "3" * 64
    assert deployment.nodes.tree_to_pin(TREES) == "3" * 64


def test_pinned_tree_refuses_a_pin_file_with_no_digest(deployment):
    (deployment.directory / TREE_PIN_FILE).write_text(json.dumps({"tree_sha256": "short"}))

    with pytest.raises(ValueError, match=TREE_PIN_FILE):
        deployment.nodes.pinned_tree()


@pytest.fixture
def engine_set(api):
    """Engine StatefulSet in the fake API."""
    labels = {"app.kubernetes.io/component": "engine"}
    metadata = {"name": "engines", "labels": labels, "ownerReferences": [OWNER]}
    return api.put(STATEFUL_SET, {"metadata": metadata})


def test_stop_engines_returns_false_without_engines(deployment, tmp_path):
    marker = tmp_path / "marker.json"

    assert deployment.nodes.stop_engines(deployment.cluster(), marker) is False
    assert not marker.exists()


def test_stop_engines_records_the_stop_before_it_deletes_the_statefulset(
    deployment, api, engine_set, tmp_path, monkeypatch
):
    marker = tmp_path / "marker.json"
    recorded = []
    remove = deployment.remove

    def record_first(*args):
        recorded.append(marker.exists())
        remove(*args)

    monkeypatch.setattr(deployment, "remove", record_first)

    assert deployment.nodes.stop_engines(deployment.cluster(), marker) is True
    assert api.deleted("StatefulSet") == ["engines"]
    assert recorded == [True]


def test_a_refused_deletion_of_the_engines_leaves_no_record_of_a_stop(
    deployment, api, engine_set, tmp_path
):
    marker = tmp_path / "marker.json"
    api.fail("delete", "StatefulSet", KubernetesError(403, "Forbidden", "forbidden"))

    with pytest.raises(KubernetesError, match="forbidden"):
        deployment.nodes.stop_engines(deployment.cluster(), marker)

    assert api.deleted("StatefulSet") == []
    assert not marker.exists()


def test_ports_free_detects_multi_dp_side_channel_rank_and_dp_rpc_listeners(accessed, tmp_path):
    from narwhal.deployment.kubernetes import jobs

    accessed.env.update(
        {
            "NARWHAL_ENGINE_BACKEND": "vllm",
            "NARWHAL_NODE_1_DATA_PARALLEL_SIZE": "2",
            "NARWHAL_NODE_1_ENGINE_PORT": "8001",
            "NARWHAL_NODE_1_ATTEST_PORT": "9001",
            "NARWHAL_NODE_1_KV_SIDE_CHANNEL_PORT": "5601",
            "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": "20000-20099",
        }
    )

    def probe_with(ports: list[int]) -> jobs.GateResult:
        lines = [*(f"{placement.LISTENING} {port:04X}" for port in ports), placement.LISTENING_DONE]
        return jobs.GateResult(
            name="probe", pod={}, output="\n".join(lines), files={}, log=tmp_path / "probe.log"
        )

    # Free node passes.
    accessed.nodes._ports_free("engine-1", probe_with([]))

    # Listener on DP rank 1 side-channel port (5602 = 5601 + 1) is caught.
    with pytest.raises(jobs.GateFailed, match="side channel port 5602"):
        accessed.nodes._ports_free("engine-1", probe_with([5602]))

    # Listener on default data-parallel RPC port (29551 = 29550 + 1) is caught.
    with pytest.raises(jobs.GateFailed, match="data-parallel RPC port 29551"):
        accessed.nodes._ports_free("engine-1", probe_with([29551]))

    # Listeners on multi-DP vLLM loopback TCP cache-event ports (27000..27003 for engine-1, dp=2)
    # are caught.
    with pytest.raises(jobs.GateFailed, match="cache-event TCP port 27000"):
        accessed.nodes._ports_free("engine-1", probe_with([27000]))
    with pytest.raises(jobs.GateFailed, match="cache-event TCP port 27003"):
        accessed.nodes._ports_free("engine-1", probe_with([27003]))
    # Port just outside engine-1's 2*dp span (27004) is not flagged.
    accessed.nodes._ports_free("engine-1", probe_with([27004]))

    # Multi-DP engine-2 uses base 27000 + 32 = 27032..27035.
    accessed.env.update(
        {
            "NARWHAL_NODE_2_DATA_PARALLEL_SIZE": "2",
            "NARWHAL_NODE_2_ENGINE_PORT": "8002",
            "NARWHAL_NODE_2_ATTEST_PORT": "9002",
            "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5603",
            "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "20100-20199",
        }
    )
    with pytest.raises(jobs.GateFailed, match="cache-event TCP port 27035"):
        accessed.nodes._ports_free("engine-2", probe_with([27035]))

    # Disabling KV events skips the loopback TCP cache-event port check.
    accessed.env["NARWHAL_KV_EVENTS"] = "false"
    accessed.nodes._ports_free("engine-1", probe_with([27000, 27003]))
    accessed.env.pop("NARWHAL_KV_EVENTS")

    # SGLang uses IPC KV events across DP ranks, so 27000..27003 is not flagged.
    accessed.env["NARWHAL_ENGINE_BACKEND"] = "sglang"
    accessed.nodes._ports_free("engine-1", probe_with([27000, 27003]))
