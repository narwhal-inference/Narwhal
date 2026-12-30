"""Tests for mixed-size engine validation, discovery, fleet hardware, and handoff pairing."""

from __future__ import annotations

import copy
import json

import pytest

from narwhal.backends import load as load_backend
from narwhal.config import EngineSpec, FleetConfig, HardwareSpec
from narwhal.config.loading import load
from narwhal.config.serialization import document
from narwhal.deployment.launch_engine.plan import model_facts
from narwhal.deployment.provision.discovery import build_records, derive_hosts, size_problems
from narwhal.deployment.provision.engine_launch import check_hardware, selected_launch
from narwhal.engines.connector import EngineShape, transfer_pair_problems
from narwhal.types import Role


def _inspected(address: str, gpus: tuple[str, ...], *, kv_heads: int = 8) -> dict:
    return {
        "interfaces": [
            {
                "addr_info": [
                    {"local": address, "scope": "global"},
                    {"local": "fe80::1", "scope": "link"},
                ]
            }
        ],
        "gpus": [
            {"id": gpu, "uuid": f"GPU-{gpu}", "name": "NVIDIA B200", "device": f"/dev/nvidia{gpu}"}
            for gpu in gpus
        ],
        "runtime": "cuda",
        "common_devices": ["/dev/nvidiactl"],
        "image_id": "sha256:" + "1" * 64,
        "model_sha256": "a" * 64,
        "model_dtype": "bfloat16",
        "max_model_len": 4096,
        "kv_heads": kv_heads,
        "image_environment": {},
        "packages": {"vllm": "0.34.0", "nixl": "0.6.0"},
    }


@pytest.mark.parametrize(
    ("backend_name", "connector_name", "prefill", "decode", "kv_heads", "valid"),
    [
        ("vllm", "nixl", EngineShape(4, 128), EngineShape(2, 128), 8, True),
        ("vllm", "nixl", EngineShape(2, 128), EngineShape(4, 128), 8, True),
        ("vllm", "nixl", EngineShape(2, 64), EngineShape(4, 128), 8, True),
        ("vllm", "nixl", EngineShape(4, 128), EngineShape(2, 64), 8, False),
        ("vllm", "nixl", EngineShape(2, 128), EngineShape(3, 128), 8, False),
        ("vllm", "nixl", EngineShape(4, 128), EngineShape(2, 128), 2, False),
        ("vllm", "nixl", EngineShape(4, 128), EngineShape(4, 128), 2, True),
        ("sglang", "mooncake", EngineShape(4, 64), EngineShape(2, 64), None, True),
        ("sglang", "mooncake", EngineShape(2, 64), EngineShape(6, 64), None, True),
        ("sglang", "mooncake", EngineShape(2, 64), EngineShape(3, 64), None, False),
        ("sglang", "mooncake", EngineShape(3, 64), EngineShape(3, 64), None, True),
        ("trtllm", "ucx", EngineShape(4), EngineShape(2), None, True),
        ("trtllm", "nixl", EngineShape(1), EngineShape(4), None, True),
        ("trtllm", "ucx", EngineShape(2), EngineShape(6), None, False),
        ("trtllm", "ucx", EngineShape(3), EngineShape(6), None, False),
        ("trtllm", "ucx", EngineShape(3), EngineShape(3), None, True),
        ("llamacpp", "slot-file", EngineShape(2), EngineShape(4), None, False),
        ("llamacpp", "slot-file", EngineShape(1), EngineShape(1), None, True),
    ],
)
def test_connector_transfer_pair_rules(
    backend_name, connector_name, prefill, decode, kv_heads, valid
):
    connector = load_backend(backend_name).connector(connector_name)
    problem = connector.transfer_pair_problem(prefill, decode, kv_heads=kv_heads)
    assert (problem is None) is valid


def test_transfer_pair_problems_checks_both_directions_by_default():
    connector = load_backend("vllm").connector("nixl")
    shapes = {"engine-1": EngineShape(2, 64), "engine-2": EngineShape(4, 128)}

    problems = transfer_pair_problems(connector, shapes, kv_heads=8)

    assert len(problems) == 1
    assert "engine-2 -> engine-1" in problems[0]
    assert "block sizes" in problems[0]


def test_transfer_pair_problems_deduplicates_symmetric_failures():
    connector = load_backend("sglang").connector("mooncake")
    shapes = {"engine-1": EngineShape(2), "engine-2": EngineShape(3)}

    problems = transfer_pair_problems(connector, shapes)

    assert len(problems) == 1
    assert "engine-1 and engine-2" in problems[0]


def test_fleet_config_loads_and_serializes_per_engine_hardware(tmp_path):
    raw = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "test-model",
        "engines": [
            {
                "iid": "n1",
                "url": "http://10.0.0.1:8001",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n2",
                "url": "http://10.0.0.1:8002",
                "role": "decode",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
            },
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps(raw))

    cfg = load(path)

    assert cfg.hardware is None
    assert cfg.engine_hardware("n1") == HardwareSpec("NVIDIA B200", 4, 4)
    assert cfg.engine_hardware("n2") == HardwareSpec("NVIDIA B200", 2, 2)
    serialized = document(cfg)
    assert "hardware" not in serialized
    assert serialized["engines"][0]["hardware"] == raw["engines"][0]["hardware"]
    assert serialized["engines"][1]["hardware"] == raw["engines"][1]["hardware"]


def test_fleet_config_rejects_invalid_mixed_tp_pair_and_kv_heads(tmp_path):
    base = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "test-model",
        "engines": [
            {
                "iid": "n1",
                "url": "http://10.0.0.1:8001",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n2",
                "url": "http://10.0.0.1:8002",
                "role": "decode",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 3,
                    "tensor_parallel": 3,
                },
            },
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }
    path = tmp_path / "bad-pair.json"
    path.write_text(json.dumps(base))
    with pytest.raises(ValueError, match="divide"):
        load(path)

    kv_cap = copy.deepcopy(base)
    kv_cap["engines"][1]["hardware"]["accelerators_per_engine"] = 2
    kv_cap["engines"][1]["hardware"]["tensor_parallel"] = 2
    kv_cap["engine_contract"] = {
        "engine_version": "0.34.0",
        "connector": "NixlConnector",
        "kv_heads": 2,
    }
    kv_path = tmp_path / "bad-kv.json"
    kv_path.write_text(json.dumps(kv_cap))
    with pytest.raises(ValueError, match="KV heads"):
        load(kv_path)


def test_model_facts_extracts_kv_heads(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"num_attention_heads": 32, "num_key_value_heads": 8})
    )
    assert model_facts(str(model_dir))["kv_heads"] == 8

    (model_dir / "config.json").write_text(json.dumps({"num_attention_heads": 16}))
    assert model_facts(str(model_dir))["kv_heads"] == 16


def test_build_records_supports_single_node_mixed_shape_ssh_fleet(tmp_path):
    env = {
        "NARWHAL_NODE_1_SSH": "user@gpu-box",
        "NARWHAL_NODE_2_SSH": "user@gpu-box",
        "NARWHAL_NODE_3_SSH": "user@gpu-box",
        "NARWHAL_NODE_1_GPU_IDS": "0,1,2,3",
        "NARWHAL_NODE_2_GPU_IDS": "4,5",
        "NARWHAL_NODE_3_GPU_IDS": "6,7",
        "NARWHAL_ENGINE_MODEL_NAME": "test-model",
        "NARWHAL_NODE_1_ENGINE_PORT": "8001",
        "NARWHAL_NODE_2_ENGINE_PORT": "8002",
        "NARWHAL_NODE_3_ENGINE_PORT": "8003",
        "NARWHAL_NODE_1_ATTEST_PORT": "9001",
        "NARWHAL_NODE_2_ATTEST_PORT": "9002",
        "NARWHAL_NODE_3_ATTEST_PORT": "9003",
        "NARWHAL_FABRIC_INTERFACE": "eth1",
    }
    obs = _inspected("10.0.0.1", ("0", "1", "2", "3", "4", "5", "6", "7"), kv_heads=8)
    observations = {f"engine-{n}": copy.deepcopy(obs) for n in (1, 2, 3)}

    fleet, launches, _, _ = build_records(
        derive_hosts(env), env, observations, tmp_path / "discover", allow_mixed=True
    )

    assert "hardware" not in fleet
    assert [entry["hardware"] for entry in fleet["engines"]] == [
        {"accelerator": "NVIDIA B200", "accelerators_per_engine": 4, "tensor_parallel": 4},
        {"accelerator": "NVIDIA B200", "accelerators_per_engine": 2, "tensor_parallel": 2},
        {"accelerator": "NVIDIA B200", "accelerators_per_engine": 2, "tensor_parallel": 2},
    ]
    selected = {
        role: selected_launch(launches, role, {}) for role in ("engine-1", "engine-2", "engine-3")
    }
    check_hardware(fleet, selected)


def test_build_records_rejects_vllm_mixed_pair_exceeding_kv_heads(tmp_path):
    env = {
        "NARWHAL_NODE_1_SSH": "user@gpu-box",
        "NARWHAL_NODE_2_SSH": "user@gpu-box",
        "NARWHAL_NODE_1_GPU_IDS": "0,1,2,3",
        "NARWHAL_NODE_2_GPU_IDS": "4,5",
        "NARWHAL_ENGINE_MODEL_NAME": "test-model",
        "NARWHAL_NODE_1_ENGINE_PORT": "8001",
        "NARWHAL_NODE_2_ENGINE_PORT": "8002",
        "NARWHAL_NODE_1_ATTEST_PORT": "9001",
        "NARWHAL_NODE_2_ATTEST_PORT": "9002",
        "NARWHAL_FABRIC_INTERFACE": "eth1",
    }
    obs = _inspected("10.0.0.1", ("0", "1", "2", "3", "4", "5"), kv_heads=2)
    observations = {"engine-1": copy.deepcopy(obs), "engine-2": copy.deepcopy(obs)}

    with pytest.raises(ValueError, match="KV heads"):
        build_records(derive_hosts(env), env, observations, tmp_path / "discover", allow_mixed=True)


@pytest.mark.parametrize(
    ("backend", "extra", "match"),
    [
        ("vllm", {"NARWHAL_NODE_1_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "2,3,4"}, "divide"),
        (
            "vllm",
            {
                "NARWHAL_NODE_1_GPU_IDS": "0,1,2,3",
                "NARWHAL_NODE_2_GPU_IDS": "4,5",
                "NARWHAL_NODE_1_BLOCK_SIZE": "64",
            },
            "block sizes",
        ),
        ("sglang", {"NARWHAL_NODE_1_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "2,3,4"}, "divide"),
        (
            "trtllm",
            {"NARWHAL_NODE_1_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "2,3,4,5,6,7"},
            "power-of-two",
        ),
    ],
)
def test_size_problems_rejects_unsupported_mixed_pairs_for_each_backend(backend, extra, match):
    env = {"NARWHAL_ENGINE_BACKEND": backend, **extra}
    problems = size_problems(env, [1, 2], allow_mixed=True)
    assert any(match in problem for problem in problems)


def test_size_problems_accepts_valid_mixed_pairs_across_backends():
    for backend in ("vllm", "sglang", "trtllm"):
        env = {
            "NARWHAL_ENGINE_BACKEND": backend,
            "NARWHAL_NODE_1_GPU_IDS": "0,1,2,3",
            "NARWHAL_NODE_2_GPU_IDS": "4,5",
            "NARWHAL_NODE_3_GPU_IDS": "6,7",
        }
        assert size_problems(env, [1, 2, 3], allow_mixed=True) == []


def test_check_hardware_rejects_mismatched_per_engine_hardware():
    fleet = {
        "engines": [
            {
                "iid": "n1",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            }
        ]
    }
    launches = {
        "engine-1": {
            "accelerator": "NVIDIA B200",
            "gpu_ids": ["0", "1"],
            "tensor_parallel_size": 2,
        }
    }

    with pytest.raises(
        ValueError, match=r"engine-1: the fleet's n1\.hardware\.accelerators_per_engine"
    ):
        check_hardware(fleet, launches)


def test_fleet_config_rejects_partial_per_engine_hardware_and_mixed_accelerators(tmp_path):
    partial = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "test-model",
        "engines": [
            {
                "iid": "n1",
                "url": "http://10.0.0.1:8001",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {"iid": "n2", "url": "http://10.0.0.1:8002", "role": "decode"},
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }
    partial_path = tmp_path / "partial.json"
    partial_path.write_text(json.dumps(partial))
    with pytest.raises(ValueError, match="n2: per-engine hardware is required"):
        load(partial_path)

    mixed_gpu = copy.deepcopy(partial)
    mixed_gpu["engines"][1]["hardware"] = {
        "accelerator": "NVIDIA H100",
        "accelerators_per_engine": 2,
        "tensor_parallel": 2,
    }
    mixed_path = tmp_path / "mixed-gpu.json"
    mixed_path.write_text(json.dumps(mixed_gpu))
    with pytest.raises(ValueError, match=r"engines must share one hardware\.accelerator"):
        load(mixed_path)


@pytest.mark.anyio
async def test_gate_pace_groups_median_by_engine_hardware(monkeypatch):
    import asyncio

    import httpx

    from narwhal.config import SLO
    from narwhal.diagnostics.check.engines import gate_pace
    from narwhal.diagnostics.check.report import Report

    hw_tp4 = HardwareSpec("NVIDIA B200", 4, 4)
    hw_tp2 = HardwareSpec("NVIDIA B200", 2, 2)
    cfg = FleetConfig(
        model="m",
        engines=[
            EngineSpec("n1", "http://n1:8001", Role.PREFILL, hardware=hw_tp4),
            EngineSpec("n2", "http://n2:8002", Role.DECODE, hardware=hw_tp4),
            EngineSpec("n3", "http://n3:8003", Role.DECODE, hardware=hw_tp4),
            EngineSpec("n4", "http://n4:8004", Role.DECODE, hardware=hw_tp2),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
    )
    latencies = {"n1": 0.10, "n2": 0.10, "n3": 0.10, "n4": 0.35}
    clock = [0.0]

    class FakeLoop:
        def time(self) -> float:
            return clock[0]

    monkeypatch.setattr(asyncio, "get_event_loop", lambda: FakeLoop())

    def handler(request: httpx.Request) -> httpx.Response:
        iid = request.url.host
        clock[0] += latencies[iid]
        return httpx.Response(200, json={"usage": {"prompt_tokens": 64}})

    report = Report()
    slow = await gate_pace(
        cfg,
        {"n1", "n2", "n3", "n4"},
        report,
        repeats=1,
        transport=httpx.MockTransport(handler),
    )

    assert slow == set()
    assert not report.failed
    assert any("missing evidence for n4" in item for item in report.skipped)


def test_size_problems_reads_per_node_gpus_per_engine():
    env = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "3",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
    }
    problems = size_problems(env, [1, 2])
    assert any("divide" in p for p in problems), problems

    bad_tp = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
    }
    assert any("exceeds" in p for p in size_problems(bad_tp, [1, 2]))

    ok = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
    }
    assert size_problems(ok, [1, 2]) == []


def test_ssh_derive_topology_uses_per_node_gpus_and_fleet_spec_rejects_partial_gpus():
    from narwhal.deployment.provision.discovery import derive_topology
    from narwhal.deployment.spec import fleet_spec

    class FakeShell:
        def run(self, host, stage, operation, script, **kwargs):
            return json.dumps(
                {
                    "gpus": [
                        {
                            "id": str(i),
                            "name": "NVIDIA B200",
                            "uuid": f"GPU-{i}",
                            "nvlink": [str(j) for j in range(6) if j != i],
                        }
                        for i in range(6)
                    ],
                    "default_interface": "eth0",
                    "interfaces": {"eth0": "10.0.0.1"},
                    "hcas": [],
                }
            )

    env = {
        "NARWHAL_NODE_1_SSH": "root@host-a",
        "NARWHAL_NODE_2_SSH": "root@host-a",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
        "NARWHAL_ENGINE_BACKEND": "vllm",
    }
    derived = derive_topology(env, derive_hosts(env), FakeShell())
    assert derived.values["NARWHAL_NODE_1_GPU_IDS"] == "0,1,2,3"
    assert derived.values["NARWHAL_NODE_2_GPU_IDS"] == "4,5"

    partial_doc = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "engines": {
                "image": "vllm/vllm-openai@sha256:" + "a" * 64,
                "model": {"name": "m", "treeSha256": "b" * 64},
                "nodes": [{"node": "h1", "gpus": 4}, {"node": "h1"}],
            },
            "ssh": {
                "hosts": [{"name": "h1", "destination": "root@10.0.0.1"}],
                "modelDir": "/models",
                "router": {"host": "h1", "url": "http://10.0.0.1:8000"},
            },
            "release": {"version": "0.66.0", "manifestSha256": "c" * 64},
        },
    }
    doc_problems = fleet_spec.check_document(partial_doc, target="ssh")
    assert any("spec.engines.nodes[].gpus" in p for p in doc_problems), doc_problems
