"""Tests for DP, EP, DWDP, and DCP discovery, launch records, fabric budgets, and feasibility."""

from __future__ import annotations

import hashlib
import json

import pytest

from narwhal.deployment.capacity.cache_groups import layout_geometry
from narwhal.deployment.capacity.fabric_budget import Workload, budget, runtime_payload
from narwhal.deployment.capacity.feasibility import ModelShape, estimate, settings
from narwhal.deployment.launch_engine.plan import model_facts
from narwhal.deployment.provision.discovery import (
    build_records,
    derive_hosts,
    parallel_config_problems,
    size_problems,
)
from narwhal.deployment.provision.engine_launch import check_hardware, selected_launch
from narwhal.deployment.spec import fleet_spec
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
