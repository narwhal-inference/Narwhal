"""Tests for spec.autoscaling CRD schema, offline plan validation, and gate-Job invariance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.spec import autoscaling, fleet_env, fleet_spec
from narwhal.deployment.spec.fleet_resource import crd, schema
from narwhal.deployment.ssh import inputs as ssh_inputs

TREE_SHA = "a" * 64
MANIFEST_SHA = "c" * 64


def _k8s_fleet(
    autoscaling_spec: dict[str, Any] | None = None,
    *,
    nodes: list[dict[str, Any]] | None = None,
    controller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    engines: dict[str, Any] = {
        "model": {"name": "served-model"},
        "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
    }
    if nodes is not None:
        engines["nodes"] = nodes
    spec: dict[str, Any] = {"engines": engines}
    if controller is not None:
        spec["controller"] = controller
    if autoscaling_spec is not None:
        spec["autoscaling"] = autoscaling_spec
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {
            "name": "fleet",
            "namespace": "inference",
            "uid": "1" * 8 + "-1111-4111-8111-" + "1" * 12,
        },
        "spec": spec,
    }


def _ssh_fleet(
    tmp_path: Path,
    autoscaling_spec: dict[str, Any] | None = None,
    *,
    controller: dict[str, Any] | None = None,
) -> dict[str, Any]:
    known = tmp_path / "known_hosts"
    known.write_text("host-a ssh-ed25519 AAAA\n", encoding="utf-8")
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(f"routerToken: {'1' * 64}\n", encoding="utf-8")
    secrets.chmod(0o600)
    spec: dict[str, Any] = {
        "release": {"version": "0.67.0", "manifestSha256": MANIFEST_SHA},
        "engines": {
            "image": "sha256:" + "d" * 64,
            "model": {"name": "served-model", "treeSha256": TREE_SHA},
            "gpusPerEngine": 2,
            "nodes": [
                {"node": "host-a", "gpus": 4, "pin": True},
                {"node": "host-b", "gpus": 2},
                {"node": "host-b", "gpus": 2},
            ],
        },
        "ssh": {
            "knownHosts": str(known),
            "secretsFile": str(secrets),
            "hosts": [
                {"name": "host-a", "destination": "deploy@192.0.2.10"},
                {"name": "host-b", "destination": "deploy@192.0.2.11"},
            ],
            "router": {"host": "host-a", "url": "http://192.0.2.10:8000"},
            "modelDir": "/srv/models/served",
            "runDir": "/srv/narwhal-run",
        },
    }
    if controller is not None:
        spec["controller"] = controller
    if autoscaling_spec is not None:
        spec["autoscaling"] = autoscaling_spec
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": spec,
    }


def test_autoscaling_crd_schema_defaults_and_status_fields():
    spec_props = schema.SCHEMA["properties"]["spec"]["properties"]
    assert "autoscaling" in spec_props
    auto_props = spec_props["autoscaling"]["properties"]
    assert auto_props["enabled"]["default"] is False
    assert auto_props["targetUtilization"]["default"] == "0.75"
    assert auto_props["scaleDownStabilizationS"]["default"] == "300.0"
    assert auto_props["pollIntervalS"]["default"] == "15.0"
    assert "minEngines" in auto_props
    assert "maxEngines" in auto_props
    assert "swingShapes" in auto_props

    status_props = schema.SCHEMA["properties"]["status"]["properties"]
    assert "autoscaling" in status_props
    assert "leaseHolder" in status_props["autoscaling"]["properties"]
    assert "membershipGeneration" in status_props["autoscaling"]["properties"]

    filled = crd.with_defaults(_k8s_fleet({"enabled": True, "minEngines": 2, "maxEngines": 6}))
    assert filled["spec"]["autoscaling"]["targetUtilization"] == "0.75"
    assert filled["spec"]["autoscaling"]["scaleDownStabilizationS"] == "300.0"

    spec_rules = [
        r["rule"] for r in schema.SCHEMA["properties"]["spec"]["x-kubernetes-validations"]
    ]
    assert any("self.autoscaling.maxEngines" in rule for rule in spec_rules)


def test_autoscaling_env_round_trip_and_zero_gate_fact_invalidation(tmp_path):
    policy = fleet_env.VolumePolicy(("persistentVolumeClaim",))
    nodes = [
        {"node": "gpu-a", "gpus": 4, "pin": True},
        {"node": "gpu-b", "gpus": 2},
        {"node": "gpu-b", "gpus": 2},
    ]
    doc = _k8s_fleet(
        {
            "enabled": True,
            "minEngines": 2,
            "maxEngines": 6,
            "targetUtilization": "0.8",
            "scaleDownStabilizationS": "120.0",
            "pollIntervalS": "10.0",
            "swingShapes": ["gpu2"],
        },
        nodes=nodes,
    )
    env = fleet_env.spec_env(doc, state_claim="narwhal-state", policy=policy)
    parsed = autoscaling.from_env(env)
    assert parsed is not None
    assert parsed.enabled is True
    assert parsed.min_engines == 2
    assert parsed.max_engines == 6
    assert parsed.target_utilization == pytest.approx(0.8)
    assert parsed.scale_down_stabilization_s == pytest.approx(120.0)
    assert parsed.poll_interval_s == pytest.approx(10.0)
    assert parsed.swing_shapes == ("gpu2",)
    assert env["NARWHAL_NODE_1_PIN"] == "true"

    fleet_section = parsed.to_fleet_config()
    assert fleet_section["enabled"] is True
    assert fleet_section["advisory"] is False
    assert fleet_section["swing_shapes"] == ["gpu2"]

    for var in autoscaling.VARIABLES:
        assert fleet_env.variable_fact(var) == "autoscaling"

    from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH

    reruns = {rerun.stage for rerun in KUBERNETES_GRAPH.reruns("autoscaling")}
    assert reruns == {"install", "router-start"}
    assert reruns.isdisjoint({"discover", "profile", "calibrate", "preflight"})

    chart_values = {
        "stateClaim": "narwhal-state",
        "engineServiceAccount": "narwhal-engine",
        "admissionPolicy": "narwhal-inference",
        "image": "registry.example.com/narwhal@sha256:" + "a" * 64,
        "hostImage": "registry.example.com/host@sha256:" + "b" * 64,
        "engineImages": {"vllm": "registry.example.com/engine@sha256:" + "c" * 64},
        "runAsUser": 10002,
        "runAsGroup": 10002,
        "sidecarUser": 10003,
        "fleet": "fleet",
    }
    k8s_env = rollout.settings_env(doc, chart_values)
    bare_env = rollout.settings_env(_k8s_fleet(nodes=nodes), chart_values)
    k8s_facts = k8s_inputs.inputs(k8s_env, policy=policy)
    bare_facts = k8s_inputs.inputs(bare_env, policy=policy)
    assert k8s_facts["autoscaling"] != bare_facts["autoscaling"]
    for fact_name in k8s_facts:
        if fact_name != "autoscaling":
            assert k8s_facts[fact_name] == bare_facts[fact_name]

    ssh_doc = _ssh_fleet(
        tmp_path,
        {
            "enabled": True,
            "minEngines": 2,
            "maxEngines": 6,
            "targetUtilization": "0.75",
            "scaleDownStabilizationS": "60.0",
            "swingShapes": ["gpu2"],
        },
    )
    assert fleet_spec.check_document(ssh_doc, target="ssh") == []
    s_env = fleet_spec.ssh_env(ssh_doc, {"routerToken": "1" * 64})
    assert autoscaling.from_env(s_env) is not None
    assert ssh_inputs.inputs(s_env)


@pytest.mark.parametrize(
    ("autoscaling_spec", "controller", "match"),
    [
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 6},
            {"minPrefill": 2, "minDecode": 2},
            "minPrefill",
        ),
        (
            {"enabled": True, "minEngines": 5, "maxEngines": 4},
            None,
            "maxEngines",
        ),
        (
            {"enabled": True, "minEngines": 1, "maxEngines": 4},
            None,
            "minEngines",
        ),
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 4, "targetUtilization": "1.2"},
            None,
            "targetUtilization",
        ),
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 4, "targetUtilization": "0"},
            None,
            "targetUtilization",
        ),
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 4, "scaleDownStabilizationS": "-1"},
            None,
            "scaleDownStabilizationS",
        ),
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu8"]},
            None,
            "unknown engine shape",
        ),
        (
            {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu4"]},
            None,
            "pinned",
        ),
    ],
)
def test_offline_plan_validation_rejects_invalid_autoscaling(
    tmp_path, autoscaling_spec, controller, match
):
    policy = fleet_env.VolumePolicy(("persistentVolumeClaim",))
    nodes = [
        {"node": "gpu-a", "gpus": 4, "pin": True},
        {"node": "gpu-b", "gpus": 2},
        {"node": "gpu-b", "gpus": 2},
    ]
    k8s_doc = _k8s_fleet(autoscaling_spec, nodes=nodes, controller=controller)
    problems = fleet_spec.check_document(k8s_doc, target="kubernetes")
    assert any(match in p for p in problems), problems
    with pytest.raises(ValueError, match=match):
        fleet_env.spec_env(k8s_doc, state_claim="narwhal-state", policy=policy)

    ssh_doc = _ssh_fleet(tmp_path, autoscaling_spec, controller=controller)
    ssh_problems = fleet_spec.check_document(ssh_doc, target="ssh")
    assert any(match in p for p in ssh_problems), ssh_problems


def test_same_gpu_asymmetric_ep_rejects_mixed_pin_and_mixed_parallel_groups():
    policy = fleet_env.VolumePolicy(("persistentVolumeClaim",))
    # 4-GPU same-GPU asymmetric EP: n1=TP4 swing, n2=TP4 swing, n3=DEP4 pinned decode.
    nodes = [
        {"node": "gpu-a", "gpus": 4},
        {"node": "gpu-b", "gpus": 4},
        {"node": "gpu-c", "gpus": 4, "role": "decode", "pin": True},
    ]
    launch = [
        {"name": "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_3_DATA_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_3_EXPERT_PARALLEL", "value": "true"},
    ]
    doc = _k8s_fleet(
        {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu4"]},
        nodes=nodes,
    )
    doc["spec"]["engines"]["launch"] = launch
    problems = autoscaling.spec_problems(doc["spec"])
    assert any("mixes pinned and unpinned" in p for p in problems), problems
    with pytest.raises(ValueError, match="mixes pinned and unpinned"):
        fleet_env.spec_env(doc, state_claim="narwhal-state", policy=policy)

    # Also rejected when swingShapes is omitted because no uniform unpinned group exists.
    doc_implicit = _k8s_fleet({"enabled": True, "minEngines": 2, "maxEngines": 4}, nodes=nodes)
    doc_implicit["spec"]["engines"]["launch"] = launch
    implicit_problems = autoscaling.spec_problems(doc_implicit["spec"])
    assert any("unpinned engine shape" in p for p in implicit_problems), implicit_problems

    # Unpinned same-GPU group mixing TP4 and DEP4 is also rejected without warmStandby.
    mixed_parallel_nodes = [
        {"node": "gpu-a", "gpus": 4},
        {"node": "gpu-b", "gpus": 4},
    ]
    mixed_parallel_doc = _k8s_fleet(
        {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu4"]},
        nodes=mixed_parallel_nodes,
    )
    mixed_parallel_doc["spec"]["engines"]["launch"] = [
        {"name": "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE", "value": "1"},
        {"name": "NARWHAL_NODE_2_DATA_PARALLEL_SIZE", "value": "4"},
        {"name": "NARWHAL_NODE_2_EXPERT_PARALLEL", "value": "true"},
    ]
    mp_problems = autoscaling.spec_problems(mixed_parallel_doc["spec"])
    assert any("mixes multiple parallel layouts" in p for p in mp_problems), mp_problems


def test_asymmetric_ep_layout_with_autoscaling_validates_and_non_trailing_swing_fails_fast():
    import yaml

    layout_path = Path(__file__).resolve().parents[3] / "deploy/layouts/asymmetric-ep/fleet.yaml"
    doc = yaml.safe_load(layout_path.read_text(encoding="utf-8"))
    doc["spec"]["autoscaling"] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "swingShapes": ["gpu2"],
    }
    assert fleet_spec.check_document(doc, target="kubernetes") == []
    assert autoscaling.spec_problems(doc["spec"]) == []

    # Placing pinned gpu4 AFTER swing gpu2 with maxEngines > len(nodes) must fail fast.
    bad_order = _k8s_fleet(
        {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu2"]},
        nodes=[
            {"node": "gpu-a", "gpus": 2},
            {"node": "gpu-b", "gpus": 2},
            {"node": "gpu-c", "gpus": 4, "role": "decode", "pin": True},
        ],
    )
    problems = autoscaling.spec_problems(bad_order["spec"])
    assert any("free trailing ordinals" in p for p in problems), problems


def test_autoscaling_spec_enforces_pinned_role_minimum_viable_floor():
    # 2 pinned decode + 2 swing with minPrefill=1, minDecode=1 => min_viable == 3.
    nodes = [
        {"node": "gpu-a", "gpus": 4, "role": "decode", "pin": True},
        {"node": "gpu-b", "gpus": 4, "role": "decode", "pin": True},
        {"node": "gpu-c", "gpus": 2},
        {"node": "gpu-d", "gpus": 2},
    ]
    too_low_min = _k8s_fleet(
        {"enabled": True, "minEngines": 2, "maxEngines": 4, "swingShapes": ["gpu2"]},
        nodes=nodes,
    )
    min_problems = autoscaling.spec_problems(too_low_min["spec"])
    assert any("minimum viable engine floor (3)" in p for p in min_problems), min_problems

    too_low_max = _k8s_fleet(
        {"enabled": True, "minEngines": 2, "maxEngines": 2, "swingShapes": ["gpu2"]},
        nodes=nodes,
    )
    max_problems = autoscaling.spec_problems(too_low_max["spec"])
    assert any("maxEngines (2) is below minimum viable engine floor (3)" in p for p in max_problems)

    valid = _k8s_fleet(
        {"enabled": True, "minEngines": 3, "maxEngines": 5, "swingShapes": ["gpu2"]},
        nodes=nodes,
    )
    assert autoscaling.spec_problems(valid["spec"]) == []
