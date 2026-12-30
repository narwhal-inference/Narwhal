"""Tests for DP, EP, DWDP, and DCP discovery, launch records, fabric budgets, and feasibility."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from narwhal.deployment.capacity.cache_groups import layout_geometry
from narwhal.deployment.capacity.fabric import Endpoint, Engine, Fabric, _test_parameters
from narwhal.deployment.capacity.fabric_budget import (
    TRANSFER_SCHEMA,
    Workload,
    budget,
    runtime_payload,
)
from narwhal.deployment.capacity.feasibility import ModelShape, estimate, named, settings
from narwhal.deployment.kubernetes.engine_rollout import _KubernetesRollDriver
from narwhal.deployment.launch_engine import inspection as engine_inspection
from narwhal.deployment.launch_engine.plan import build as build_engine_plan
from narwhal.deployment.launch_engine.plan import model_facts
from narwhal.deployment.provision.discovery import (
    build_records,
    derive_hosts,
    model_parallel_problems,
    parallel_config_problems,
    size_problems,
)
from narwhal.deployment.provision.engine_launch import check_hardware, selected_launch
from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.ssh.rollout import SSHHostDriver
from tests.deployment.capacity.conftest import MODEL, PAGE_BYTES, sha
from tests.deployment.capacity.test_feasibility import CONFIG as FEASIBILITY_CONFIG
from tests.deployment.capacity.test_feasibility import ENV as FEASIBILITY_ENV
from tests.deployment.provision.test_discovery import ENV, inspected

MOE_256_CONFIG = {
    "num_hidden_layers": 61,
    "hidden_size": 7168,
    "num_attention_heads": 128,
    "num_key_value_heads": 128,
    "n_routed_experts": 256,
    "num_experts_per_tok": 8,
    "moe_intermediate_size": 2048,
    "max_position_embeddings": 16384,
}
MOE_192_CONFIG = {
    **MOE_256_CONFIG,
    "num_routed_experts": 192,
}


def _multi_gpu_observed(gpus: tuple[str, ...], *, kv_heads: int = 128, experts: int | None = 256):
    out = {}
    for index, role in enumerate(("engine-1", "engine-2"), start=1):
        obs = inspected(f"10.0.0.{index}", gpus=gpus, name="NVIDIA B200")
        obs["num_key_value_heads"] = kv_heads
        if experts is not None:
            obs["num_routed_experts"] = experts
        out[role] = obs
    return out


def _multi_rank_layout(
    launch_bytes: bytes,
    total_ranks: int,
    *,
    dp: int = 1,
    page_bytes: int = PAGE_BYTES,
    block_tokens: int = 16,
    extra_blocks: int = 0,
    with_dp_rank: bool = False,
) -> bytes:
    tp = total_ranks // dp
    ranks = []
    for rank in range(total_ranks):
        entry: dict[str, object] = {
            "rank": rank,
            "layers": [
                {
                    "layer": 0,
                    "page_bytes": page_bytes,
                    "block_tokens": block_tokens,
                    "extra_blocks": extra_blocks,
                }
            ],
        }
        if with_dp_rank:
            entry["dp_rank"] = rank // tp
        ranks.append(entry)
    return json.dumps(
        {
            "schema_version": 1,
            "sizing": "runtime_padded_page_upper_bound",
            "image": "sha256:" + "1" * 64,
            "plan_sha256": "0" * 64,
            "model_config_sha256": sha(MODEL),
            "launch_config_sha256": sha(launch_bytes),
            "ranks": ranks,
        }
    ).encode()


def test_fleet_spec_recognizes_parallel_launch_inputs():
    for suffix in ("DATA_PARALLEL_SIZE", "EXPERT_PARALLEL", "DWDP", "DCP_SIZE"):
        assert suffix in fleet_spec.LAUNCH_INPUTS
        assert fleet_spec.field_of(f"NARWHAL_{suffix}") == (
            f"the spec.engines.launch entry NARWHAL_{suffix}"
        )
        assert fleet_spec.field_of(f"NARWHAL_NODE_2_{suffix}") == (
            f"the spec.engines.launch entry NARWHAL_NODE_2_{suffix}"
        )


def test_model_facts_extracts_kv_heads_and_routed_experts(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(MOE_256_CONFIG))

    facts = model_facts(str(tmp_path))

    assert facts["num_key_value_heads"] == 128
    assert facts["num_routed_experts"] == 256


@pytest.mark.parametrize(
    ("gpus", "extra_env", "experts", "expected_launch", "expected_hw"),
    [
        pytest.param(
            tuple(str(i) for i in range(8)),
            {
                "NARWHAL_DATA_PARALLEL_SIZE": "8",
                "NARWHAL_EXPERT_PARALLEL": "true",
            },
            256,
            {"tensor_parallel_size": 1, "data_parallel_size": 8, "expert_parallel": True},
            {
                "accelerators_per_engine": 8,
                "tensor_parallel": 1,
                "data_parallel": 8,
                "expert_parallel": True,
            },
            id="dep8",
        ),
        pytest.param(
            tuple(str(i) for i in range(12)),
            {
                "NARWHAL_DATA_PARALLEL_SIZE": "12",
                "NARWHAL_TENSOR_PARALLEL_SIZE": "1",
                "NARWHAL_EXPERT_PARALLEL": "true",
                "NARWHAL_DWDP": "true",
            },
            192,
            {
                "tensor_parallel_size": 1,
                "data_parallel_size": 12,
                "expert_parallel": True,
                "dwdp": True,
            },
            {
                "accelerators_per_engine": 12,
                "tensor_parallel": 1,
                "data_parallel": 12,
                "expert_parallel": True,
                "dwdp": True,
            },
            id="dep12-dwdp",
        ),
        pytest.param(
            tuple(str(i) for i in range(16)),
            {
                "NARWHAL_DATA_PARALLEL_SIZE": "4",
                "NARWHAL_TENSOR_PARALLEL_SIZE": "4",
                "NARWHAL_EXPERT_PARALLEL": "true",
                "NARWHAL_DCP_SIZE": "2",
            },
            256,
            {
                "tensor_parallel_size": 4,
                "data_parallel_size": 4,
                "expert_parallel": True,
                "dcp_size": 2,
            },
            {
                "accelerators_per_engine": 16,
                "tensor_parallel": 4,
                "data_parallel": 4,
                "expert_parallel": True,
                "dcp_size": 2,
            },
            id="dp4-tp4-dcp2",
        ),
    ],
)
def test_build_records_emits_valid_wide_ep_launch_and_hardware(
    tmp_path, gpus, extra_env, experts, expected_launch, expected_hw
):
    env = ENV | extra_env
    observed = _multi_gpu_observed(gpus, experts=experts)

    fleet, launches, _, _ = build_records(derive_hosts(env), env, observed, tmp_path / "discover")

    for field, expected in expected_hw.items():
        assert fleet["hardware"][field] == expected
    selected = {}
    for role in ("engine-1", "engine-2"):
        for field, expected in expected_launch.items():
            assert launches["engines"][role][field] == expected
        selected[role] = selected_launch(launches, role, {})
    check_hardware(fleet, selected)


def test_tp_only_launch_records_and_digests_remain_byte_identical(tmp_path):
    observed = {
        "engine-1": inspected("10.0.0.1", gpus=("0", "1"), name="NVIDIA B200"),
        "engine-2": inspected("10.0.0.2", gpus=("0", "1"), name="NVIDIA B200"),
    }
    env_omitted = ENV | {"NARWHAL_TENSOR_PARALLEL_SIZE": "2"}
    env_defaults = env_omitted | {
        "NARWHAL_DATA_PARALLEL_SIZE": "1",
        "NARWHAL_EXPERT_PARALLEL": "false",
        "NARWHAL_DWDP": "false",
        "NARWHAL_DCP_SIZE": "1",
    }

    fleet_a, launches_a, _, _ = build_records(
        derive_hosts(env_omitted), env_omitted, observed, tmp_path / "d1"
    )
    fleet_b, launches_b, _, _ = build_records(
        derive_hosts(env_defaults), env_defaults, observed, tmp_path / "d1"
    )

    bytes_a = json.dumps(launches_a, indent=2).encode()
    bytes_b = json.dumps(launches_b, indent=2).encode()
    assert bytes_a == bytes_b
    assert hashlib.sha256(bytes_a).hexdigest() == hashlib.sha256(bytes_b).hexdigest()
    assert json.dumps(fleet_a, indent=2) == json.dumps(fleet_b, indent=2)
    for key in ("data_parallel_size", "expert_parallel", "dwdp", "dcp_size"):
        assert key not in launches_a["engines"]["engine-1"]
    for key in ("data_parallel", "expert_parallel", "dwdp", "dcp_size"):
        assert key not in fleet_a["hardware"]


def test_build_records_rejects_indivisible_routed_experts_and_kv_heads(tmp_path):
    env_ep = ENV | {
        "NARWHAL_DATA_PARALLEL_SIZE": "12",
        "NARWHAL_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_EXPERT_PARALLEL": "true",
        "NARWHAL_DWDP": "true",
    }
    observed_256 = _multi_gpu_observed(tuple(str(i) for i in range(12)), experts=256)

    with pytest.raises(
        ValueError,
        match=r"model routed experts \(256\) is not divisible by expert-parallel size 12",
    ):
        build_records(derive_hosts(env_ep), env_ep, observed_256, tmp_path / "d-ep")

    env_kv = ENV | {"NARWHAL_TENSOR_PARALLEL_SIZE": "4"}
    observed_kv = _multi_gpu_observed(("0", "1", "2", "3"), kv_heads=6, experts=None)

    with pytest.raises(
        ValueError,
        match=r"model num_key_value_heads \(6\) is not divisible by tensor-parallel size 4",
    ):
        build_records(derive_hosts(env_kv), env_kv, observed_kv, tmp_path / "d-kv")


def test_parallel_config_problems_validates_plan_against_model_config():
    env_bad_ep = ENV | {
        "NARWHAL_GPUS_PER_ENGINE": "12",
        "NARWHAL_DATA_PARALLEL_SIZE": "12",
        "NARWHAL_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_EXPERT_PARALLEL": "true",
        "NARWHAL_DWDP": "true",
    }
    problems = parallel_config_problems(env_bad_ep, MOE_256_CONFIG)
    assert any(
        "routed experts (256) is not divisible by expert-parallel size 12" in p for p in problems
    )

    assert parallel_config_problems(env_bad_ep, MOE_192_CONFIG) == []

    dense_config = {
        "num_hidden_layers": 32,
        "hidden_size": 4096,
        "num_attention_heads": 32,
        "num_key_value_heads": 8,
    }
    dense_problems = parallel_config_problems(env_bad_ep, dense_config)
    assert any("EXPERT_PARALLEL requires a MoE model config" in p for p in dense_problems)

    env_dcp_valid = ENV | {
        "NARWHAL_GPUS_PER_ENGINE": "16",
        "NARWHAL_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_DCP_SIZE": "2",
    }
    assert parallel_config_problems(env_dcp_valid, {**dense_config, "num_key_value_heads": 6}) == []
    env_gqa_rep = ENV | {"NARWHAL_GPUS_PER_ENGINE": "8", "NARWHAL_TENSOR_PARALLEL_SIZE": "8"}
    assert parallel_config_problems(env_gqa_rep, {**dense_config, "num_key_value_heads": 4}) == []
    bad_gqa_rep = parallel_config_problems(env_gqa_rep, {**dense_config, "num_key_value_heads": 3})
    assert any(
        "num_key_value_heads (3) is not divisible by tensor-parallel size 8" in p
        for p in bad_gqa_rep
    )


def test_size_problems_rejects_invalid_and_mismatched_wide_ep_inputs():
    assert size_problems(
        {"NARWHAL_GPUS_PER_ENGINE": "8", "NARWHAL_DATA_PARALLEL_SIZE": "8", "NARWHAL_DWDP": "true"},
        [1, 2],
    ) == [
        "engine-1: DWDP requires EXPERT_PARALLEL to be true",
        "engine-2: DWDP requires EXPERT_PARALLEL to be true",
    ]

    mismatch = size_problems(
        {
            "NARWHAL_GPUS_PER_ENGINE": "16",
            "NARWHAL_DATA_PARALLEL_SIZE": "4",
            "NARWHAL_TENSOR_PARALLEL_SIZE": "2",
        },
        [1, 2],
    )
    assert any(
        "DATA_PARALLEL_SIZE (4) * TENSOR_PARALLEL_SIZE (2) must equal" in p for p in mismatch
    )

    bad_dcp = size_problems(
        {
            "NARWHAL_GPUS_PER_ENGINE": "16",
            "NARWHAL_DATA_PARALLEL_SIZE": "4",
            "NARWHAL_TENSOR_PARALLEL_SIZE": "4",
            "NARWHAL_DCP_SIZE": "3",
        },
        [1, 2],
    )
    assert any("NARWHAL_DCP_SIZE 3 must divide tensor-parallel size 4" in p for p in bad_dcp)


def test_runtime_payload_and_budget_size_multi_rank_dep_and_dcp_layouts():
    workload = Workload(
        prompt_tokens=1024, handoffs_per_s=2.0, burst=1, transfer_budget_s=1.0, headroom=1.25
    )

    launch_dep12 = json.dumps(
        {
            "tensor_parallel_size": 1,
            "data_parallel_size": 12,
            "expert_parallel": True,
            "dwdp": True,
        }
    ).encode()
    layout_dep12 = _multi_rank_layout(launch_dep12, 12, dp=12)
    result_dep12 = budget(MODEL, launch_dep12, workload, runtime_layout=layout_dep12)

    assert result_dep12["payload_bytes_per_handoff"] == 64 * PAGE_BYTES
    assert result_dep12["data_parallel_size"] == 12
    assert result_dep12["expert_parallel"] is True
    assert result_dep12["dwdp"] is True
    assert "all parallel ranks" in result_dep12["scope"]

    launch_dp4_tp4 = json.dumps(
        {"tensor_parallel_size": 4, "data_parallel_size": 4, "expert_parallel": True}
    ).encode()
    layout_dp4_tp4 = _multi_rank_layout(launch_dp4_tp4, 16, dp=4, with_dp_rank=True)
    result_dp4_tp4 = budget(MODEL, launch_dp4_tp4, workload, runtime_layout=layout_dp4_tp4)
    assert result_dp4_tp4["payload_bytes_per_handoff"] == 4 * 64 * PAGE_BYTES

    launch_dcp = json.dumps(
        {"tensor_parallel_size": 4, "data_parallel_size": 4, "dcp_size": 2}
    ).encode()
    layout_dcp = _multi_rank_layout(launch_dcp, 16, dp=4)
    result_dcp = budget(MODEL, launch_dcp, workload, runtime_layout=layout_dcp)
    assert result_dcp["payload_bytes_per_handoff"] == 4 * 32 * PAGE_BYTES
    assert result_dcp["dcp_size"] == 2

    with pytest.raises(ValueError, match=r"every parallel rank \(dp=4 \* tp=4 = 16\)"):
        runtime_payload(
            json.loads(_multi_rank_layout(launch_dp4_tp4, 4, dp=1)), 4, 1024, data_parallel_size=4
        )


def test_cache_groups_layout_geometry_accepts_full_parallel_rank_set():
    launch_bytes = json.dumps(
        {"tensor_parallel_size": 4, "data_parallel_size": 4, "expert_parallel": True}
    ).encode()
    layout_doc = json.loads(_multi_rank_layout(launch_bytes, 16, dp=4))
    inputs = {
        "image_id": "sha256:" + "1" * 64,
        "model_config_sha256": sha(MODEL),
        "tensor_parallel_size": 4,
        "data_parallel_size": 4,
    }

    geometry = layout_geometry("engine-1", layout_doc, inputs, sha(launch_bytes))

    assert len(geometry["ranks"]) == 16


def test_feasibility_scales_prefill_flops_across_full_parallel_rank_layout():
    shape = ModelShape.of(FEASIBILITY_CONFIG)
    tp1 = settings(FEASIBILITY_ENV | {"NARWHAL_TENSOR_PARALLEL_SIZE": "1"})
    dep12 = settings(
        FEASIBILITY_ENV
        | {
            "NARWHAL_TENSOR_PARALLEL_SIZE": "1",
            "NARWHAL_DATA_PARALLEL_SIZE": "12",
            "NARWHAL_EXPERT_PARALLEL": "true",
            "NARWHAL_DWDP": "true",
        }
    )
    dp4_tp4 = settings(
        FEASIBILITY_ENV | {"NARWHAL_TENSOR_PARALLEL_SIZE": "4", "NARWHAL_DATA_PARALLEL_SIZE": "4"}
    )

    assert (dep12.gpus, dep12.tensor_parallel, dep12.data_parallel, dep12.expert_parallel) == (
        12,
        1,
        12,
        True,
    )
    assert (dp4_tp4.gpus, dp4_tp4.tensor_parallel, dp4_tp4.data_parallel) == (16, 4, 4)
    assert dep12.prefill_s(shape, 2048) == pytest.approx(tp1.prefill_s(shape, 2048) / 12)
    assert dp4_tp4.prefill_s(shape, 2048) == pytest.approx(tp1.prefill_s(shape, 2048) / 16)

    found = estimate(shape, dep12)
    assert found.data()["gpus"] == 12
    assert found.data()["data_parallel"] == 12
    assert found.data()["tensor_parallel"] == 1
    assert found.data()["expert_parallel"] is True


def test_mixed_size_wide_ep_discovery_check_hardware_and_feasibility(tmp_path):
    env = {
        **ENV,
        "NARWHAL_NODE_1_GPU_IDS": ",".join(str(i) for i in range(8)),
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_1_DATA_PARALLEL_SIZE": "8",
        "NARWHAL_NODE_1_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_2_GPU_IDS": ",".join(str(i) for i in range(16)),
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_2_DCP_SIZE": "2",
    }
    obs = {
        "engine-1": inspected("10.0.0.1", gpus=tuple(str(i) for i in range(8)), name="NVIDIA B200"),
        "engine-2": inspected(
            "10.0.0.2", gpus=tuple(str(i) for i in range(16)), name="NVIDIA B200"
        ),
    }
    obs["engine-1"]["num_key_value_heads"] = 128
    obs["engine-1"]["num_routed_experts"] = 256
    obs["engine-2"]["num_key_value_heads"] = 128
    obs["engine-2"]["num_routed_experts"] = 256

    fleet, launch, _, _ = build_records(derive_hosts(env), env, obs, tmp_path)

    assert "hardware" not in fleet
    assert fleet["engines"][0]["hardware"] == {
        "accelerator": "NVIDIA B200",
        "accelerators_per_engine": 8,
        "tensor_parallel": 1,
        "data_parallel": 8,
        "expert_parallel": True,
    }
    assert fleet["engines"][1]["hardware"] == {
        "accelerator": "NVIDIA B200",
        "accelerators_per_engine": 16,
        "tensor_parallel": 4,
        "data_parallel": 4,
        "expert_parallel": True,
        "dcp_size": 2,
    }
    check_hardware(fleet, launch["engines"])

    bad_bool = json.loads(json.dumps(fleet))
    bad_bool["engines"][0]["hardware"]["expert_parallel"] = 1
    with pytest.raises(ValueError, match=r"n1\.hardware\.expert_parallel"):
        check_hardware(bad_bool, launch["engines"])

    mixed_env = {
        **FEASIBILITY_ENV,
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_2_SSH": "root@10.0.0.2",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_1_DATA_PARALLEL_SIZE": "8",
        "NARWHAL_NODE_1_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_EXPERT_PARALLEL": "true",
    }
    mixed_settings = settings(mixed_env)
    assert (
        mixed_settings.gpus,
        mixed_settings.tensor_parallel,
        mixed_settings.data_parallel,
        mixed_settings.expert_parallel,
    ) == (8, 1, 8, True)

    per_node_env = {
        **FEASIBILITY_ENV,
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "16",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "16",
        "NARWHAL_DATA_PARALLEL_SIZE": "4",
    }
    per_node_settings = settings(per_node_env)
    assert (
        per_node_settings.gpus,
        per_node_settings.tensor_parallel,
        per_node_settings.data_parallel,
    ) == (
        16,
        4,
        4,
    )


def test_feasibility_named_requires_gpu_ids_or_tp_when_only_dp_is_set():
    dp_only = {
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma",
    }
    assert named(dp_only) is False
    assert named({**dp_only, "NARWHAL_TENSOR_PARALLEL_SIZE": "2"}) is True


def test_parallel_config_problems_checks_node_count_overrides_and_kv_heads_alias():
    k8s_env = {
        "NARWHAL_KUBERNETES_NODE_COUNT": "2",
        "NARWHAL_GPUS_PER_ENGINE": "12",
        "NARWHAL_NODE_2_DATA_PARALLEL_SIZE": "12",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_2_EXPERT_PARALLEL": "true",
    }
    problems = parallel_config_problems(k8s_env, MOE_256_CONFIG)
    assert any(
        "engine-2: model routed experts (256) is not divisible by expert-parallel size 12" in p
        for p in problems
    )

    alias_problems = model_parallel_problems({"kv_heads": 6}, tp=4, label="engine-1")
    assert any("num_key_value_heads (6) is not divisible" in p for p in alias_problems)
    dense_ep = model_parallel_problems({"kv_heads": 8}, tp=1, dp=8, expert_parallel=True)
    assert any("EXPERT_PARALLEL requires a MoE model config" in p for p in dense_ep)


def test_runtime_payload_rejects_bad_dp_rank_and_budget_validates_transfer_launch():
    launch_bytes = json.dumps({"tensor_parallel_size": 4, "data_parallel_size": 2}).encode()
    partial = json.loads(_multi_rank_layout(launch_bytes, 8, dp=2, with_dp_rank=True))
    del partial["ranks"][0]["dp_rank"]
    with pytest.raises(ValueError, match="integer dp_rank"):
        runtime_payload(partial, 4, 1024, data_parallel_size=2)

    out_of_range = json.loads(_multi_rank_layout(launch_bytes, 8, dp=2, with_dp_rank=True))
    out_of_range["ranks"][0]["dp_rank"] = 99
    with pytest.raises(ValueError, match="integer dp_rank"):
        runtime_payload(out_of_range, 4, 1024, data_parallel_size=2)

    workload = Workload(
        prompt_tokens=1024, handoffs_per_s=1.0, burst=1, transfer_budget_s=1.0, headroom=1.25
    )
    transfer_doc = json.dumps(
        {
            "schema": TRANSFER_SCHEMA,
            "schema_version": 1,
            "prompt_tokens": 1024,
            "series": "nixl_bytes",
            "handoffs": 4,
            "payload_bytes_per_handoff": 1024 * 1024,
            "metrics_sha256": {"before.prom": "a" * 64, "after.prom": "b" * 64},
        }
    ).encode()
    for bad_launch, match in (
        ({"tensor_parallel_size": 4, "data_parallel_size": 0}, "data_parallel_size"),
        ({"tensor_parallel_size": 4, "dcp_size": 3}, "dcp_size"),
        ({"tensor_parallel_size": 1, "expert_parallel": "false"}, "expert_parallel"),
        ({"tensor_parallel_size": 1, "dwdp": True}, "dwdp requires expert_parallel"),
    ):
        with pytest.raises(ValueError, match=match):
            budget(MODEL, json.dumps(bad_launch).encode(), workload, transfer=transfer_doc)


def test_plan_build_rejects_shared_device_with_wide_parallel_settings(tmp_path):
    record = {
        "role": "engine-1",
        "accelerator": "NVIDIA B200",
        "gpu_ids": ["0"],
        "tensor_parallel_size": 1,
        "expert_parallel": True,
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "accelerator_devices": ["/dev/nvidia0"],
        "network_mode": "host",
        "transfer": {
            "transport": "ucx_tcp",
            "net_devices": "eth0",
            "devices": [],
            "gpu_tls": "cuda",
        },
        "sources": {"allocation": "a", "devices": "b", "transfer": "c", "runtime": "d"},
        "environment": {"CUDA_VISIBLE_DEVICES": "0", "UCX_NET_DEVICES": "eth0"},
        "shared_device": {
            "group": "g1",
            "gpu_uuid": "GPU-1",
            "device_allowance": 0.9,
            "gpu_memory_utilization": 0.4,
        },
        "runtime": {
            "backend": "vllm",
            "connector": "nixl",
            "expected_packages": {"vllm": "0.34.0", "nixl": "0.7.0"},
            "model_dtype": "bfloat16",
            "kv_cache_dtype": "auto",
            "context_length": 4096,
            "block_size": 128,
            "extra_args": ["--gpu-memory-utilization", "0.4"],
            "environment": {},
        },
    }
    env = {
        "NARWHAL_ENGINE_IMAGE": "vllm/vllm-openai:v0.34.0@sha256:" + "0" * 64,
        "NARWHAL_MODEL_DIR": "/model",
        "NARWHAL_ENGINE_MODEL_NAME": "Qwen",
        "NARWHAL_ENGINE_PORT": "8001",
        "NARWHAL_ATTEST_PORT": "9001",
        "NARWHAL_KV_SIDE_CHANNEL_PORT": "5557",
        "NARWHAL_NODE_1_URL": "http://10.0.0.1:8001",
        "NARWHAL_NODE_1_ATTESTATION_URL": "http://10.0.0.1:9001",
        "NARWHAL_NODE_1_IP": "10.0.0.1",
        "NARWHAL_UCX_TCP_PORT_RANGE": "30000-30020",
    }
    with pytest.raises(ValueError, match="default parallel settings"):
        build_engine_plan(record, env, tmp_path / "hooks")


def test_rollout_cache_geometry_ucx_ports_and_tcp_fabric_parallel_ranks(tmp_path, monkeypatch):
    launch_doc = {
        "accelerator": "NVIDIA B200",
        "gpu_ids": [str(i) for i in range(8)],
        "tensor_parallel_size": 2,
        "data_parallel_size": 4,
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "transfer": {"transport": "ucx_tcp", "net_devices": "eth0", "devices": []},
        "runtime": {"backend": "vllm", "connector": "nixl"},
    }
    launch_path = tmp_path / "package" / "node-1" / "engine-launch.engine-1.json"
    launch_path.parent.mkdir(parents=True)
    launch_bytes = json.dumps(launch_doc).encode()
    launch_path.write_bytes(launch_bytes)
    layout_bytes = _multi_rank_layout(launch_bytes, 8, dp=4)
    layout_path = tmp_path / "cache-layout.json"
    layout_path.write_bytes(layout_bytes)

    obs = {"image_id": "sha256:" + "1" * 64, "model_sha256": sha(MODEL)}
    inputs = {
        "image_id": obs["image_id"],
        "model_config_sha256": obs["model_sha256"],
        "accelerator": "NVIDIA B200",
        "tensor_parallel_size": 2,
        "data_parallel_size": 4,
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "runtime": launch_doc["runtime"],
        "transport": "ucx_tcp",
    }
    geom = layout_geometry("engine-1", json.loads(layout_bytes), inputs, sha(launch_bytes))

    cache_dir = tmp_path / "cache-groups"
    cache_dir.mkdir()
    (cache_dir / "cache-groups.json").write_text(
        json.dumps({"engines": {"engine-1": {"geometry": geom}}})
    )

    class _Dep:
        def recorded(self, stage: str):
            return cache_dir

        def node(self, role: str) -> str:
            return "node-1"

    ssh_driver = object.__new__(SSHHostDriver)
    ssh_driver.record = {
        "stages": {"cache-groups": {"status": "passed", "directory": "cache-groups"}}
    }
    ssh_driver.deployment = SimpleNamespace(directory=tmp_path)  # type: ignore[assignment]
    ssh_cand = SimpleNamespace(
        roles_dir=tmp_path / "package",
        launches={"engine-1": launch_doc},
        observations={"engine-1": obs},
    )
    ssh_host = SimpleNamespace(id="node-1")
    ssh_driver._check_cache_geometry(
        "engine-1",
        ssh_host,  # type: ignore[arg-type]
        layout_path,
        ssh_cand,  # type: ignore[arg-type]
    )

    cand = SimpleNamespace(discover_dir=tmp_path, observations={"engine-1": obs})
    k8s_rollout = object.__new__(_KubernetesRollDriver)
    k8s_rollout.deployment = _Dep()  # type: ignore[assignment]
    k8s_rollout._check_cache_geometry("engine-1", cand, layout_path)  # type: ignore[arg-type]

    monkeypatch.setattr(engine_inspection, "check_engine_bind", lambda host, port: None)

    inputs_obj = SimpleNamespace(
        node=1,
        values={"UCX_TCP_PORT_RANGE": "31000-31006"},
        env={"NARWHAL_NODE_1_IP": "127.0.0.1"},
    )

    inspector = object.__new__(engine_inspection._Inspection)
    inspector.record = launch_doc
    inspector.inputs = inputs_obj  # type: ignore[assignment]
    observed_ports: dict[str, object] = {}
    port_problems = inspector.ucx_ports(observed_ports)
    assert observed_ports["ucx_tcp_port_range"]["listeners"] == 8  # type: ignore[index]
    assert port_problems

    fabric_env = {
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_2_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_3_SSH": "root@10.0.0.2",
    }
    hosts = derive_hosts(fabric_env)
    h1, h2 = hosts[0], hosts[1]
    ep1 = Endpoint(h1, "10.0.0.1", "eth0", "ucx_tcp", None)
    ep2 = Endpoint(h2, "10.0.0.2", "eth0", "ucx_tcp", None)
    fab = Fabric(
        engines={
            "engine-1": Engine(
                "engine-1", h1, ep1, "eth0", 1, launch_path, {}, {}, False, False, 4
            ),
            "engine-2": Engine(
                "engine-2", h1, ep1, "eth0", 1, launch_path, {}, {}, False, False, 8
            ),
            "engine-3": Engine(
                "engine-3", h2, ep2, "eth0", 1, launch_path, {}, {}, False, False, 4
            ),
        },
        groups=(),
        workload=Workload(1024, 1.0, 1, 1.0, 1.25),
        test_port=5201,
        remote_dir="/tmp",
        layouts={},
        transfers={},
    )
    with pytest.raises(ValueError, match="differ in parallel rank count"):
        fab.edges()
    same_fab = Fabric(
        engines={
            "engine-1": Engine(
                "engine-1", h1, ep1, "eth0", 2, launch_path, {}, {}, False, False, 4
            ),
            "engine-2": Engine(
                "engine-2", h2, ep2, "eth0", 2, launch_path, {}, {}, False, False, 4
            ),
        },
        groups=(),
        workload=Workload(1024, 1.0, 1, 1.0, 1.25),
        test_port=5201,
        remote_dir="/tmp",
        layouts={},
        transfers={},
    )
    params = _test_parameters(same_fab, same_fab.edges()[0].samples[0], ())
    assert params["parallel"] == 8
