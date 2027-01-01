"""Tests for the StatefulSet values of Kubernetes engines and their launcher."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from narwhal.deployment import credential_files
from narwhal.deployment.launch_engine.engine_set import (
    LAUNCHER_DEFINITIONS,
    SCHEMA,
    check,
    statefulset_values,
)

from .conftest import ENGINE_IMAGE, SIDECAR_IMAGE, with_settings


@pytest.fixture
def engine_run(prepared_kubernetes, kubernetes_record, kubernetes_env):
    """Function that prepares the Kubernetes launch directory of one engine."""

    def prepare_engine(n, *, record_settings=None, env_settings=None):
        env = {
            **kubernetes_env,
            f"NARWHAL_NODE_{n}_URL": f"http://engine-{n}.engines.serving.svc:8000",
            f"NARWHAL_NODE_{n}_ATTESTATION_URL": (
                f"http://engine-{n}.engines.serving.svc:8010/v1/attestation"
            ),
        }
        return prepared_kubernetes(
            name=f"engine-{n}",
            base=with_settings(kubernetes_record, {"role": f"engine-{n}"}),
            env=env,
            record_settings=record_settings,
            env_settings=env_settings,
        )

    return prepare_engine


def test_statefulset_values_run_every_engine_from_one_pod_template(engine_run):
    runs = [engine_run(2), engine_run(1)]

    values = statefulset_values(runs)

    assert (values["schema"], values["count"], values["image"]) == (SCHEMA, 2, ENGINE_IMAGE)
    assert (values["serviceName"], values["namespace"]) == ("engines", "serving")
    assert values["sidecars"] == [
        "engine-1.engines.serving.svc:8010",
        "engine-2.engines.serving.svc:8010",
    ]
    assert (values["gpuResource"], values["gpus"], values["rdmaResource"]) == (
        "nvidia.com/gpu",
        1,
        "rdma.test/hca",
    )
    assert values["modelVolume"] == {"nfs": {"server": "nfs", "path": "/m"}}
    names = [item["metadata"]["name"] for item in values["configMaps"]]
    assert sum(name.startswith("narwhal-spec-engine-") for name in names) == 2
    template = values["podTemplate"]
    engine = next(c for c in template["containers"] if c["name"] == "engine")
    assert engine["image"] is None
    assert engine["command"][-1] == "engine"
    spec = next(v for v in template["volumes"] if v["name"] == "narwhal-spec")
    paths = [item["path"] for s in spec["projected"]["sources"] for item in s["configMap"]["items"]]
    assert "engine-1/engine.json" in paths
    assert "engine-2/runtime-check.json" in paths


def test_the_launcher_starts_the_role_command_from_its_pinned_spec_file(engine_run, tmp_path):
    values = statefulset_values([engine_run(1)])
    engine = next(c for c in values["podTemplate"]["containers"] if c["name"] == "engine")
    pins = json.loads(engine["command"][-2].replace("$$", "$"))
    spec_map = next(
        m for m in values["configMaps"] if m["metadata"]["name"].startswith("narwhal-spec")
    )
    (tmp_path / "engine.json").write_text(spec_map["data"]["engine.json"])
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)
    started = []

    namespace["launch"](
        str(tmp_path),
        pins,
        "engine",
        {"NARWHAL_ROLE": "engine-1", "NARWHAL_POD_IP": "10.1.0.5"},
        lambda program, argv, environ: started.append((argv, environ)),
    )

    [(argv, environ)] = started
    assert argv[:7] == ["python3", "-I", "-B", "-c", argv[4], argv[5], "serve"]
    assert environ["NIXL_HOST_IP"] == "10.1.0.5"
    assert "NARWHAL_ROLE" not in environ


def test_a_keyed_engine_loads_its_key_file_into_the_engine_environment(engine_run, tmp_path):
    run = engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})
    values = statefulset_values([run])
    engine = next(c for c in values["podTemplate"]["containers"] if c["name"] == "engine")
    spec_map = next(
        m for m in values["configMaps"] if m["metadata"]["name"].startswith("narwhal-spec")
    )
    (tmp_path / "engine.json").write_text(spec_map["data"]["engine.json"])
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)
    started = []
    namespace["launch"](
        str(tmp_path),
        json.loads(engine["command"][-2].replace("$$", "$")),
        "engine",
        {"NARWHAL_ROLE": "engine-1"},
        lambda program, argv, environ: started.append(argv),
    )
    [argv] = started
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "VLLM_API_KEY").write_text("engine-key-value")

    prefix = list(credential_files.prefix(["VLLM_API_KEY"]))
    assert argv[: len(prefix)] == prefix
    assert argv[len(prefix) : len(prefix) + 4] == [
        "python3",
        "-I",
        "-B",
        "-c",
    ]
    loaded = subprocess.run(
        [
            *argv[:3],
            str(keys),
            argv[4],
            sys.executable,
            "-c",
            "import os; print(os.environ['VLLM_API_KEY'])",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert loaded.stdout == "engine-key-value\n"
    (keys / "VLLM_API_KEY").write_text("")
    empty = subprocess.run(
        [*argv[:3], str(keys), argv[4], sys.executable, "-c", "print('started')"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (empty.returncode, empty.stdout) == (1, "")
    assert credential_files.mount("engine-credentials") in engine["volumeMounts"]
    assert all("valueFrom" not in item or "fieldRef" in item["valueFrom"] for item in engine["env"])


def test_the_launcher_refuses_a_spec_file_that_differs_from_its_pin(engine_run, tmp_path):
    (tmp_path / "engine.json").write_text("{}")
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)

    with pytest.raises(SystemExit, match="engine-1"):
        namespace["launch"](
            str(tmp_path), {}, "engine", {"NARWHAL_ROLE": "engine-1"}, lambda *a: None
        )


@pytest.mark.parametrize(
    ("second", "cause"),
    [
        ({"env_settings": {"NARWHAL_ENGINE_IMAGE": "other/vllm@sha256:" + "d" * 64}}, "image"),
        ({"record_settings": {"gpu_ids": ["0", "1"]}}, "resource limits"),
        ({"env_settings": {"NARWHAL_KUBERNETES_RUNTIME_CLASS": "gpu"}}, "beyond its role"),
    ],
    ids=["image", "gpus", "runtime-class"],
)
def test_statefulset_values_refuse_engines_whose_pods_differ(engine_run, second, cause):
    runs = [engine_run(1), engine_run(2, **second)]

    with pytest.raises(ValueError, match=cause):
        statefulset_values(runs)


def test_statefulset_values_refuse_roles_that_skip_a_pod_name(engine_run):
    with pytest.raises(ValueError, match="engine-2"):
        statefulset_values([engine_run(2)])


def test_statefulset_values_refuse_an_empty_fleet():
    with pytest.raises(ValueError, match="at least one engine"):
        statefulset_values([])


def test_statefulset_values_refuse_a_container_plan(prepared):
    run = prepared()
    (run / "kubernetes.json").write_text("{}")

    with pytest.raises(ValueError, match="no Kubernetes launch plan"):
        statefulset_values([run])


def test_statefulset_values_refuse_manifests_of_another_plan(engine_run):
    run = engine_run(1)
    document = json.loads((run / "kubernetes.json").read_text())
    (run / "kubernetes.json").write_text(json.dumps({**document, "plan_sha256": "0" * 64}))

    with pytest.raises(ValueError, match=r"another launch\.json"):
        statefulset_values([run])


@pytest.mark.parametrize(
    ("url", "cause"),
    [
        ("http://10.0.0.11:8000", "headless Service"),
        ("http://engine-2.engines.other.svc:8000", "more than one headless Service"),
    ],
)
def test_statefulset_values_refuse_engine_urls_outside_one_headless_service(engine_run, url, cause):
    runs = [engine_run(1), engine_run(2, env_settings={"NARWHAL_NODE_2_URL": url})]

    with pytest.raises(ValueError, match=cause):
        statefulset_values(runs)


SECRET = {"name": "engine-key", "key": "token"}


def test_check_accepts_values_for_the_fleet_namespace_image_and_secret(engine_run):
    values = statefulset_values(
        [engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})]
    )

    check(values, namespace="serving", narwhal_image=SIDECAR_IMAGE, api_key_secret=SECRET)


@pytest.mark.parametrize(
    ("namespace", "image", "secret", "cause"),
    [
        ("default", SIDECAR_IMAGE, SECRET, "namespace serving"),
        ("serving", "registry.test/narwhal@sha256:" + "e" * 64, SECRET, "Narwhal image"),
        ("serving", SIDECAR_IMAGE, None, "Secret engine-key key token"),
        ("serving", SIDECAR_IMAGE, {"name": "engine-key", "key": "other"}, "key token"),
    ],
    ids=["namespace", "sidecar-image", "no-secret", "other-key"],
)
def test_check_refuses_values_for_another_fleet(engine_run, namespace, image, secret, cause):
    values = statefulset_values(
        [engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})]
    )

    with pytest.raises(ValueError, match=cause):
        check(values, namespace=namespace, narwhal_image=image, api_key_secret=secret)


def test_engine_pods_preserves_single_statefulset_for_homogeneous_fleets():
    from narwhal.deployment.launch_engine.engine_set import engine_pods, pod_names

    pods = engine_pods({"engine-1": 2, "engine-2": 2, "engine-3": 2})

    assert pod_names({"engine-1": 2, "engine-2": 2, "engine-3": 2}) == {
        "engine-1": "engine-1",
        "engine-2": "engine-2",
        "engine-3": "engine-3",
    }
    assert all(p.statefulset == "engine" and p.group is None for p in pods.values())


def test_engine_pods_groups_mixed_shapes_with_role_matching_ordinals():
    from narwhal.deployment.launch_engine.engine_set import engine_pods

    pods = engine_pods({"engine-1": 4, "engine-2": 2, "engine-3": 2})

    assert (pods["engine-1"].statefulset, pods["engine-1"].group, pods["engine-1"].pod_name) == (
        "engine-gpu4",
        "gpu4",
        "engine-gpu4-1",
    )
    assert (pods["engine-2"].statefulset, pods["engine-2"].group, pods["engine-2"].pod_name) == (
        "engine-gpu2",
        "gpu2",
        "engine-gpu2-2",
    )
    assert (pods["engine-3"].statefulset, pods["engine-3"].group, pods["engine-3"].pod_name) == (
        "engine-gpu2",
        "gpu2",
        "engine-gpu2-3",
    )

    interleaved = engine_pods({"engine-1": 4, "engine-2": 2, "engine-3": 4, "engine-4": 2})
    assert [interleaved[f"engine-{n}"].pod_name for n in range(1, 5)] == [
        "engine-gpu4-1",
        "engine-gpu2-2",
        "engine-gpu4-s3-3",
        "engine-gpu2-s4-4",
    ]


def test_engine_sets_builds_per_shape_values_for_mixed_tp_fleet(engine_run, tmp_path):
    from narwhal.deployment.launch_engine.engine_set import engine_sets

    run1 = engine_run(
        1,
        record_settings={"gpu_ids": ["0", "1", "2", "3"], "tensor_parallel_size": 4},
        env_settings={
            "NARWHAL_NODE_1_URL": "http://engine-gpu4-1.engines.serving.svc:8000",
            "NARWHAL_NODE_1_ATTESTATION_URL": (
                "http://engine-gpu4-1.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )
    run2 = engine_run(
        2,
        record_settings={"gpu_ids": ["0", "1"], "tensor_parallel_size": 2},
        env_settings={
            "NARWHAL_NODE_2_URL": "http://engine-gpu2-2.engines.serving.svc:8000",
            "NARWHAL_NODE_2_ATTESTATION_URL": (
                "http://engine-gpu2-2.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )
    run3 = engine_run(
        3,
        record_settings={"gpu_ids": ["2", "3"], "tensor_parallel_size": 2},
        env_settings={
            "NARWHAL_NODE_3_URL": "http://engine-gpu2-3.engines.serving.svc:8000",
            "NARWHAL_NODE_3_ATTESTATION_URL": (
                "http://engine-gpu2-3.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )

    values = engine_sets([run3, run1, run2])

    assert values["count"] == 3
    assert [group["statefulSet"] for group in values["sets"]] == ["engine-gpu4", "engine-gpu2"]
    assert [group["group"] for group in values["sets"]] == ["gpu4", "gpu2"]
    assert [group["gpus"] for group in values["sets"]] == [4, 2]
    assert [group["count"] for group in values["sets"]] == [1, 2]
    assert [group["ordinalStart"] for group in values["sets"]] == [1, 2]
    assert values["sidecars"] == [
        "engine-gpu4-1.engines.serving.svc:8010",
        "engine-gpu2-2.engines.serving.svc:8010",
        "engine-gpu2-3.engines.serving.svc:8010",
    ]
    tp2_set = values["sets"][1]
    spec_vol = next(v for v in tp2_set["podTemplate"]["volumes"] if v["name"] == "narwhal-spec")
    paths = [
        item["path"] for s in spec_vol["projected"]["sources"] for item in s["configMap"]["items"]
    ]
    assert "engine-gpu2-2/engine.json" in paths
    assert "engine-gpu2-3/engine.json" in paths
    engine_c = next(c for c in tp2_set["podTemplate"]["containers"] if c["name"] == "engine")
    pins = json.loads(engine_c["command"][-2].replace("$$", "$"))
    assert sorted(pins) == ["engine-gpu2-2", "engine-gpu2-3"]


def test_engine_sets_preserves_single_set_schema_for_homogeneous_fleet(engine_run):
    from narwhal.deployment.launch_engine.engine_set import engine_sets

    runs = [engine_run(1), engine_run(2)]

    assert engine_sets(runs) == statefulset_values(runs)


def test_engine_sets_preprepares_extra_swing_ordinal_pins_and_projected_maps(engine_run, tmp_path):
    from narwhal.deployment.launch_engine.engine_set import engine_sets

    run1 = engine_run(
        1,
        record_settings={"gpu_ids": ["0", "1", "2", "3"], "tensor_parallel_size": 4},
        env_settings={
            "NARWHAL_NODE_1_URL": "http://engine-gpu4-1.engines.serving.svc:8000",
            "NARWHAL_NODE_1_ATTESTATION_URL": (
                "http://engine-gpu4-1.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )
    run2 = engine_run(
        2,
        record_settings={"gpu_ids": ["0", "1"], "tensor_parallel_size": 2},
        env_settings={
            "NARWHAL_NODE_2_URL": "http://engine-gpu2-2.engines.serving.svc:8000",
            "NARWHAL_NODE_2_ATTESTATION_URL": (
                "http://engine-gpu2-2.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )
    run3 = engine_run(
        3,
        record_settings={"gpu_ids": ["2", "3"], "tensor_parallel_size": 2},
        env_settings={
            "NARWHAL_NODE_3_URL": "http://engine-gpu2-3.engines.serving.svc:8000",
            "NARWHAL_NODE_3_ATTESTATION_URL": (
                "http://engine-gpu2-3.engines.serving.svc:8010/v1/attestation"
            ),
        },
    )

    values = engine_sets([run1, run2, run3], extra_slots={"engine-gpu2": [4]})
    tp2_set = values["sets"][1]
    assert tp2_set["count"] == 2
    assert tp2_set["preparedPods"] == ["engine-gpu2-2", "engine-gpu2-3", "engine-gpu2-4"]

    for vol_name in ("narwhal-spec", "narwhal-hooks", "narwhal-pod", "narwhal-launch"):
        vol = next(v for v in tp2_set["podTemplate"]["volumes"] if v["name"] == vol_name)
        paths = [
            item["path"] for s in vol["projected"]["sources"] for item in s["configMap"]["items"]
        ]
        assert any(p.startswith("engine-gpu2-4/") for p in paths), (vol_name, paths)

    engine_c = next(c for c in tp2_set["podTemplate"]["containers"] if c["name"] == "engine")
    pins = json.loads(engine_c["command"][-2].replace("$$", "$"))
    assert sorted(pins) == ["engine-gpu2-2", "engine-gpu2-3", "engine-gpu2-4"]

    spec_cm = next(
        cm
        for cm in tp2_set["configMaps"]
        if cm["metadata"]["name"].startswith("narwhal-spec-engine-4-")
    )
    (tmp_path / "engine.json").write_text(spec_cm["data"]["engine.json"], encoding="utf-8")
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)
    started = []
    namespace["launch"](
        str(tmp_path),
        pins,
        "engine",
        {"NARWHAL_ROLE": "engine-gpu2-4", "NARWHAL_POD_IP": "10.1.0.9"},
        lambda program, argv, environ: started.append((argv, environ)),
    )
    assert len(started) == 1
    launch_vol = next(v for v in tp2_set["podTemplate"]["volumes"] if v["name"] == "narwhal-launch")
    launch_cm_name = next(
        s["configMap"]["name"]
        for s in launch_vol["projected"]["sources"]
        if any(item["path"] == "engine-gpu2-4/launch.json" for item in s["configMap"]["items"])
    )
    launch_cm = next(cm for cm in tp2_set["configMaps"] if cm["metadata"]["name"] == launch_cm_name)
    extra_plan = json.loads(launch_cm["data"]["launch.json"])
    assert extra_plan["role"] == "engine-4"
    assert extra_plan["endpoint"] == "http://engine-gpu2-4.engines.serving.svc:8004"
    assert (
        extra_plan["attestation_url"]
        == "http://engine-gpu2-4.engines.serving.svc:9004/v1/attestation"
    )


def test_engine_sets_extra_slot_rewrites_sglang_and_trtllm_ports(engine_run):
    import hashlib

    from narwhal.deployment.launch_engine.engine_set import _synthesize_slot_plan, engine_sets

    sglang_plan = {
        "role": "engine-1",
        "name": "narwhal-engine-1",
        "endpoint": "http://engine-1.engines.serving.svc:8001",
        "attestation_url": "http://engine-1.engines.serving.svc:9001/v1/attestation",
        "attestation_port": 9001,
        "side_channel_port": 11001,
        "nccl_port": 21001,
        "args": ["--port", "8001", "--nccl-port", "21001"],
        "env_sha256": "old",
    }
    sglang_env = "NARWHAL_SGLANG_BOOTSTRAP_PORT=11001\nUCX_TCP_PORT_RANGE=20000-20099\n"
    extra_plan, _, extra_env, _, _, _, _, old_nccl, new_nccl = _synthesize_slot_plan(
        sglang_plan,
        sglang_env,
        extra_ordinal=3,
        extra_pod_name="engine-3",
        service="engines",
        namespace="serving",
        ports={"engine": 8003, "attestation": 9003, "sideChannel": 11003, "nccl": 21003},
    )
    assert old_nccl == 21001
    assert new_nccl == 21003
    assert extra_plan["nccl_port"] == 21003
    assert extra_plan["args"] == ["--port", "8003", "--nccl-port", "21003"]
    assert "NARWHAL_SGLANG_BOOTSTRAP_PORT=11003" in extra_env

    trtllm_env = "NARWHAL_TRTLLM_TRANSFER_PORT=11001\n"
    _, _, trt_extra_env, *_ = _synthesize_slot_plan(
        sglang_plan,
        trtllm_env,
        extra_ordinal=4,
        extra_pod_name="engine-4",
        service="engines",
        namespace="serving",
        ports={"sideChannel": 11004},
    )
    assert "NARWHAL_TRTLLM_TRANSFER_PORT=11004" in trt_extra_env

    run1 = engine_run(1)
    run2 = engine_run(2)
    run2_manifest = json.loads((run2 / "kubernetes.json").read_text(encoding="utf-8"))
    run2_plan = json.loads((run2 / "launch.json").read_text(encoding="utf-8"))
    run2_plan["nccl_port"] = 21002
    run2_plan["args"] = [*run2_plan.get("args", []), "--nccl-port", "21002"]
    run2_plan_text = json.dumps(run2_plan)
    (run2 / "launch.json").write_text(run2_plan_text, encoding="utf-8")
    run2_manifest["plan_sha256"] = hashlib.sha256(run2_plan_text.encode("utf-8")).hexdigest()
    for c in run2_manifest["podSpec"]["containers"]:
        if c["name"] == "engine":
            c["command"] = [*c["command"], "--nccl-port", "21002"]
            c.setdefault("env", []).append(
                {"name": "NARWHAL_SGLANG_BOOTSTRAP_PORT", "value": "11002"}
            )
    (run2 / "kubernetes.json").write_text(json.dumps(run2_manifest), encoding="utf-8")
    run1_manifest = json.loads((run1 / "kubernetes.json").read_text(encoding="utf-8"))
    for c in run1_manifest["podSpec"]["containers"]:
        if c["name"] == "engine":
            c["command"] = [*c["command"], "--nccl-port", "21001"]
            c.setdefault("env", []).append(
                {"name": "NARWHAL_SGLANG_BOOTSTRAP_PORT", "value": "11001"}
            )
    (run1 / "kubernetes.json").write_text(json.dumps(run1_manifest), encoding="utf-8")

    values = engine_sets(
        [run1, run2],
        extra_slots={"engine": [3]},
        extra_ports={3: {"sideChannel": 11003, "nccl": 21003}},
    )
    spec_cm = next(
        cm
        for cm in values["configMaps"]
        if cm["metadata"]["name"].startswith("narwhal-spec-engine-3-")
    )
    engine_spec = json.loads(spec_cm["data"]["engine.json"])
    assert "--nccl-port" in engine_spec["command"]
    nccl_idx = engine_spec["command"].index("--nccl-port")
    assert engine_spec["command"][nccl_idx + 1] == "21003"
    env_map = {item["name"]: item["value"] for item in engine_spec.get("env", [])}
    assert env_map["NARWHAL_SGLANG_BOOTSTRAP_PORT"] == "11003"


def test_engine_sets_extra_slot_rewrites_dp_rpc_port_in_launch_and_spec(engine_run):
    import hashlib

    from narwhal.deployment.launch_engine.engine_set import _synthesize_slot_plan, engine_sets

    dp_plan = {
        "role": "engine-2",
        "name": "narwhal-engine-2",
        "endpoint": "http://engine-2.engines.serving.svc:8002",
        "attestation_url": "http://engine-2.engines.serving.svc:9002/v1/attestation",
        "attestation_port": 9002,
        "side_channel_port": 5603,
        "args": [
            "--port",
            "8002",
            "--data-parallel-size",
            "2",
            "--data-parallel-rpc-port",
            "29552",
        ],
        "env_sha256": "old",
    }
    extra_plan, _, _, *_ = _synthesize_slot_plan(
        dp_plan,
        "NIXL_SIDE_CHANNEL_PORT=5603\n",
        extra_ordinal=4,
        extra_pod_name="engine-4",
        service="engines",
        namespace="serving",
        ports={"engine": 8004, "attestation": 9004, "sideChannel": 5607},
    )
    rpc_idx = extra_plan["args"].index("--data-parallel-rpc-port")
    assert extra_plan["args"][rpc_idx + 1] == "29554"
    assert extra_plan["side_channel_port"] == 5607

    run1 = engine_run(1)
    run2 = engine_run(2)
    for ordinal, run_dir in ((1, run1), (2, run2)):
        rpc_port = str(29550 + ordinal)
        plan = json.loads((run_dir / "launch.json").read_text(encoding="utf-8"))
        plan["args"] = [*plan.get("args", []), "--data-parallel-rpc-port", rpc_port]
        plan_text = json.dumps(plan)
        (run_dir / "launch.json").write_text(plan_text, encoding="utf-8")
        manifest = json.loads((run_dir / "kubernetes.json").read_text(encoding="utf-8"))
        manifest["plan_sha256"] = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()
        for c in manifest["podSpec"]["containers"]:
            if c["name"] == "engine":
                c["command"] = [*c["command"], "--data-parallel-rpc-port", rpc_port]
        (run_dir / "kubernetes.json").write_text(json.dumps(manifest), encoding="utf-8")

    values = engine_sets(
        [run1, run2],
        extra_slots={"engine": [3, 4]},
        extra_ports={
            3: {"sideChannel": 5605},
            4: {"sideChannel": 5607},
        },
    )
    launch_vol = next(v for v in values["podTemplate"]["volumes"] if v["name"] == "narwhal-launch")
    for ordinal, expected_rpc in ((3, "29553"), (4, "29554")):
        spec_cm = next(
            cm
            for cm in values["configMaps"]
            if cm["metadata"]["name"].startswith(f"narwhal-spec-engine-{ordinal}-")
        )
        engine_spec = json.loads(spec_cm["data"]["engine.json"])
        cmd_idx = engine_spec["command"].index("--data-parallel-rpc-port")
        assert engine_spec["command"][cmd_idx + 1] == expected_rpc
        launch_cm_name = next(
            s["configMap"]["name"]
            for s in launch_vol["projected"]["sources"]
            if any(
                item["path"] == f"engine-{ordinal}/launch.json" for item in s["configMap"]["items"]
            )
        )
        launch_cm = next(
            cm for cm in values["configMaps"] if cm["metadata"]["name"] == launch_cm_name
        )
        synth_plan = json.loads(launch_cm["data"]["launch.json"])
        plan_idx = synth_plan["args"].index("--data-parallel-rpc-port")
        assert synth_plan["args"][plan_idx + 1] == expected_rpc


def test_engine_sets_extra_slot_rewrites_tcp_kv_events_in_plan_engine_and_runtime_check(
    engine_run,
):
    from narwhal.deployment.launch_engine.engine_set import _synthesize_slot_plan, engine_sets

    kv_cfg_2 = json.dumps(
        {
            "enable_kv_cache_events": True,
            "buffer_steps": 1000,
            "publisher": "zmq",
            "endpoint": "tcp://127.0.0.1:27032",
            "replay_endpoint": "tcp://127.0.0.1:27036",
        }
    )
    dp_plan = {
        "role": "engine-2",
        "engine": "vllm",
        "name": "narwhal-engine-2",
        "endpoint": "http://engine-2.engines.serving.svc:8002",
        "attestation_url": "http://engine-2.engines.serving.svc:9002/v1/attestation",
        "attestation_port": 9002,
        "side_channel_port": 5605,
        "kv_events": {
            "endpoint": "tcp://127.0.0.1:27032",
            "replay_endpoint": "tcp://127.0.0.1:27036",
        },
        "args": [
            "--port",
            "8002",
            "--data-parallel-size",
            "4",
            "--data-parallel-rpc-port",
            "29552",
            "--kv-events-config",
            kv_cfg_2,
        ],
        "env_sha256": "old",
    }
    extra_plan, _, _, *_ = _synthesize_slot_plan(
        dp_plan,
        "VLLM_NIXL_SIDE_CHANNEL_PORT=5605\n",
        extra_ordinal=4,
        extra_pod_name="engine-4",
        service="engines",
        namespace="serving",
        ports={"engine": 8004, "attestation": 9004, "sideChannel": 5613},
    )
    assert extra_plan["kv_events"] == {
        "endpoint": "tcp://127.0.0.1:27096",
        "replay_endpoint": "tcp://127.0.0.1:27100",
    }
    cfg_idx = extra_plan["args"].index("--kv-events-config")
    assert json.loads(extra_plan["args"][cfg_idx + 1]) == {
        "enable_kv_cache_events": True,
        "buffer_steps": 1000,
        "publisher": "zmq",
        "endpoint": "tcp://127.0.0.1:27096",
        "replay_endpoint": "tcp://127.0.0.1:27100",
    }

    dp_record = {
        "gpu_ids": ["0", "1", "2", "3"],
        "tensor_parallel_size": 1,
        "data_parallel_size": 4,
        "expert_parallel": True,
        "runtime.kv_events": True,
    }
    run1 = engine_run(1, record_settings=dp_record)
    run2 = engine_run(2, record_settings=dp_record)

    values = engine_sets(
        [run1, run2],
        extra_slots={"engine": [3, 4]},
        extra_ports={3: {"sideChannel": 5609}, 4: {"sideChannel": 5613}},
    )
    assert all(v["name"] != "kv-events" for v in values["podTemplate"]["volumes"])
    launch_vol = next(v for v in values["podTemplate"]["volumes"] if v["name"] == "narwhal-launch")
    for ordinal, expected_pub, expected_replay in (
        (3, "tcp://127.0.0.1:27064", "tcp://127.0.0.1:27068"),
        (4, "tcp://127.0.0.1:27096", "tcp://127.0.0.1:27100"),
    ):
        spec_cm = next(
            cm
            for cm in values["configMaps"]
            if cm["metadata"]["name"].startswith(f"narwhal-spec-engine-{ordinal}-")
        )
        engine_spec = json.loads(spec_cm["data"]["engine.json"])
        eng_cfg = json.loads(
            engine_spec["command"][engine_spec["command"].index("--kv-events-config") + 1]
        )
        assert (eng_cfg["endpoint"], eng_cfg["replay_endpoint"]) == (expected_pub, expected_replay)
        check_spec = json.loads(spec_cm["data"]["runtime-check.json"])
        probe_args = next(
            json.loads(part)
            for part in check_spec["command"]
            if part.startswith("[") and "--kv-events-config" in part
        )
        probe_cfg = json.loads(probe_args[probe_args.index("--kv-events-config") + 1])
        assert (probe_cfg["endpoint"], probe_cfg["replay_endpoint"]) == (
            expected_pub,
            expected_replay,
        )
        launch_cm_name = next(
            s["configMap"]["name"]
            for s in launch_vol["projected"]["sources"]
            if any(
                item["path"] == f"engine-{ordinal}/launch.json" for item in s["configMap"]["items"]
            )
        )
        launch_cm = next(
            cm for cm in values["configMaps"] if cm["metadata"]["name"] == launch_cm_name
        )
        synth_plan = json.loads(launch_cm["data"]["launch.json"])
        assert synth_plan["kv_events"] == {
            "endpoint": expected_pub,
            "replay_endpoint": expected_replay,
        }
