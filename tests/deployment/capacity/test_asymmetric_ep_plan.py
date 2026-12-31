"""Tests for asymmetric wide-EP planning, feasibility, attestation, and reference layout."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest
import yaml

from narwhal.config import EngineContract, EngineSpec, FleetConfig, HardwareSpec
from narwhal.config.loading import load as load_fleet
from narwhal.deployment.attestation_contract.fleet import finalize_fleet
from narwhal.deployment.capacity.fabric import (
    Endpoint,
    Engine,
    _compatible_transfer_peer,
    decode_peers,
)
from narwhal.deployment.capacity.feasibility import ModelShape, settings, slo_targets
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.provision.discovery import (
    build_records,
    derive_hosts,
    parallel_config_problems,
    size_problems,
)
from narwhal.deployment.provision.engine_launch import selected_launch
from narwhal.deployment.spec import fleet_env, fleet_spec
from narwhal.deployment.spec.fleet_env import VolumePolicy
from narwhal.deployment.spec.hosts import Host
from narwhal.engines.attestation import (
    AttestationDocument,
    EngineIdentity,
    attest_identity,
    make_attestation,
)
from narwhal.profiling.model import nominal_profile
from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import SLO
from narwhal.types import Role
from tests.deployment.capacity.test_feasibility import ENV as FEASIBILITY_ENV
from tests.deployment.provision.test_discovery import ENV, inspected

MLA_MOE_CONFIG = {
    "num_hidden_layers": 61,
    "hidden_size": 7168,
    "num_attention_heads": 128,
    "num_key_value_heads": 128,
    "kv_lora_rank": 512,
    "qk_rope_head_dim": 64,
    "n_routed_experts": 288,
    "num_experts_per_tok": 8,
    "moe_intermediate_size": 2048,
    "max_position_embeddings": 16384,
}
GQA_MOE_CONFIG = {
    "num_hidden_layers": 48,
    "hidden_size": 4096,
    "num_attention_heads": 32,
    "num_key_value_heads": 4,
    "num_routed_experts": 288,
    "num_experts_per_tok": 8,
    "moe_intermediate_size": 2048,
    "max_position_embeddings": 16384,
}


def test_asymmetric_ep_reference_layout_validates_end_to_end():
    layout_path = Path(__file__).resolve().parents[3] / "deploy/layouts/asymmetric-ep/fleet.yaml"
    doc = yaml.safe_load(layout_path.read_text())

    assert fleet_spec.check_document(doc, target="kubernetes") == []

    runnable = copy.deepcopy(doc)
    runnable["metadata"]["uid"] = "11111111-1111-1111-1111-111111111111"
    runnable["spec"]["engines"]["image"] = "ghcr.io/example/vllm@sha256:" + "1" * 64
    runnable["spec"]["engines"]["apiKeySecret"] = {"name": "engine-key", "key": "key"}
    runnable["spec"]["controlTokenSecret"] = {"name": "router-token", "key": "token"}
    env = fleet_env.spec_env(runnable, state_claim="state", policy=VolumePolicy())
    env["NARWHAL_KUBERNETES_SERVICE_ACCOUNT"] = "narwhal"
    env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"] = "ghcr.io/example/narwhal@sha256:" + "2" * 64
    env["NARWHAL_KUBERNETES_FABRIC_IMAGE"] = "ghcr.io/example/host@sha256:" + "3" * 64
    env["NARWHAL_KUBERNETES_HAPROXY_IMAGE"] = "ghcr.io/example/haproxy@sha256:" + "4" * 64

    assert env["NARWHAL_NODE_1_ROLE"] == "decode"
    assert env["NARWHAL_NODE_1_PIN"] == "true"
    assert k8s_inputs.inputs(env)
    assert size_problems(env, [1, 2, 3]) == []
    assert parallel_config_problems(env, MLA_MOE_CONFIG) == []

    # Verify the reference layout + spec.autoscaling prepares trailing swing slot engine-gpu2-4.
    with_auto = copy.deepcopy(runnable)
    with_auto["spec"]["autoscaling"] = {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "swingShapes": ["gpu2"],
    }
    assert fleet_spec.check_document(with_auto, target="kubernetes") == []
    auto_env = fleet_env.spec_env(with_auto, state_claim="state", policy=VolumePolicy())
    assert auto_env["NARWHAL_AUTOSCALING_SWING_SHAPES"] == "gpu2"


@pytest.mark.parametrize(
    ("backend", "swing_env", "decode_gpus", "decode_dp", "model_cfg"),
    [
        pytest.param(
            "vllm",
            {"TENSOR_PARALLEL_SIZE": "2"},
            4,
            4,
            MLA_MOE_CONFIG,
            id="vllm-tp2-dep4",
        ),
        pytest.param(
            "vllm",
            {"TENSOR_PARALLEL_SIZE": "1", "DATA_PARALLEL_SIZE": "2", "EXPERT_PARALLEL": "true"},
            4,
            4,
            MLA_MOE_CONFIG,
            id="vllm-dep2-dep4",
        ),
        pytest.param(
            "vllm",
            {"TENSOR_PARALLEL_SIZE": "8"},
            36,
            36,
            MLA_MOE_CONFIG,
            id="vllm-tp8-dep36-mla",
        ),
        pytest.param(
            "vllm",
            {"TENSOR_PARALLEL_SIZE": "1", "DATA_PARALLEL_SIZE": "8", "EXPERT_PARALLEL": "true"},
            48,
            48,
            GQA_MOE_CONFIG,
            id="vllm-dep8-dep48-gqa",
        ),
        pytest.param(
            "sglang",
            {"TENSOR_PARALLEL_SIZE": "8"},
            36,
            36,
            MLA_MOE_CONFIG,
            id="sglang-tp8-dep36-mla",
        ),
        pytest.param(
            "sglang",
            {
                "TENSOR_PARALLEL_SIZE": "1",
                "DATA_PARALLEL_SIZE": "8",
                "EXPERT_PARALLEL": "true",
                "ROLE": "prefill",
                "PIN": "true",
            },
            48,
            48,
            GQA_MOE_CONFIG,
            id="sglang-dep8-dep48-gqa",
        ),
    ],
)
def test_deploy_plan_accepts_asymmetric_wide_ep_decode_and_swing_pools(
    backend, swing_env, decode_gpus, decode_dp, model_cfg
):
    swing_gpus = int(swing_env.get("TENSOR_PARALLEL_SIZE", "1")) * int(
        swing_env.get("DATA_PARALLEL_SIZE", "1")
    )
    env: dict[str, str] = {
        "NARWHAL_ENGINE_BACKEND": backend,
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": str(swing_gpus),
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": str(swing_gpus),
        "NARWHAL_NODE_3_GPUS_PER_ENGINE": str(decode_gpus),
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": str(decode_dp),
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_ROLE": "decode",
        "NARWHAL_NODE_3_PIN": "true",
    }
    for n in (1, 2):
        for key, val in swing_env.items():
            env[f"NARWHAL_NODE_{n}_{key}"] = val

    assert size_problems(env, [1, 2, 3]) == []
    assert parallel_config_problems(env, model_cfg) == []


def test_deploy_plan_rejects_incompatible_gqa_heads_page_sizes_and_survival_floor():
    bad_gqa = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "8",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "8",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "8",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "8",
        "NARWHAL_NODE_3_GPUS_PER_ENGINE": "36",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": "36",
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_ROLE": "decode",
        "NARWHAL_NODE_3_PIN": "true",
    }
    gqa_problems = parallel_config_problems(bad_gqa, GQA_MOE_CONFIG)
    assert any("KV heads" in p for p in gqa_problems), gqa_problems

    bad_sglang_page = {
        "NARWHAL_ENGINE_BACKEND": "sglang",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_1_BLOCK_SIZE": "64",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_2_BLOCK_SIZE": "64",
        "NARWHAL_NODE_3_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_BLOCK_SIZE": "1",
        "NARWHAL_NODE_3_ROLE": "decode",
        "NARWHAL_NODE_3_PIN": "true",
    }
    page_problems = size_problems(bad_sglang_page, [1, 2, 3])
    assert any("equal page sizes" in p for p in page_problems), page_problems

    single_swing = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_2_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_2_ROLE": "decode",
        "NARWHAL_NODE_2_PIN": "true",
    }
    floor_problems = size_problems(single_swing, [1, 2])
    assert any("losing pinned decode engine engine-2" in p for p in floor_problems), floor_problems

    unpinned_sglang_ep = {
        "NARWHAL_ENGINE_BACKEND": "sglang",
        "NARWHAL_NODE_1_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_2_GPUS_PER_ENGINE": "2",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_3_GPUS_PER_ENGINE": "4",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_ROLE": "decode",
    }
    ep_size_problems = size_problems(unpinned_sglang_ep, [1, 2, 3])
    assert any("cannot run --enable-pd-role-switch" in p for p in ep_size_problems), (
        ep_size_problems
    )
    ep_parallel_problems = parallel_config_problems(unpinned_sglang_ep, MLA_MOE_CONFIG)
    assert any("cannot run --enable-pd-role-switch" in p for p in ep_parallel_problems), (
        ep_parallel_problems
    )


def test_fleet_config_validates_asymmetric_survival_floor_and_rejects_underprovisioned_swing():
    hw_swing = HardwareSpec("NVIDIA B200", 2, 2)
    hw_dep4 = HardwareSpec("NVIDIA B200", 4, 1, data_parallel=4, expert_parallel=True)

    valid = FleetConfig(
        model="m",
        engines=[
            EngineSpec("n1", "http://n1:8001", Role.PREFILL, hardware=hw_swing),
            EngineSpec("n2", "http://n2:8002", Role.PREFILL, hardware=hw_swing),
            EngineSpec("n3", "http://n3:8003", Role.DECODE, pin=True, hardware=hw_dep4),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
    )
    valid.validate()

    underprovisioned = FleetConfig(
        model="m",
        engines=[
            EngineSpec("n1", "http://n1:8001", Role.PREFILL, hardware=hw_swing),
            EngineSpec("n2", "http://n2:8002", Role.DECODE, pin=True, hardware=hw_dep4),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
    )
    with pytest.raises(ValueError, match="losing pinned decode engine n2"):
        underprovisioned.validate()


def test_build_records_preserves_pinned_decode_role_and_validates_asymmetric_ep(tmp_path):
    env = {
        **ENV,
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_2_SSH": "root@10.0.0.2",
        "NARWHAL_NODE_3_SSH": "root@10.0.0.3",
        "NARWHAL_NODE_1_GPU_IDS": "0,1",
        "NARWHAL_NODE_2_GPU_IDS": "0,1",
        "NARWHAL_NODE_3_GPU_IDS": "0,1,2,3",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "1",
        "NARWHAL_NODE_3_DATA_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_EXPERT_PARALLEL": "true",
        "NARWHAL_NODE_3_ROLE": "decode",
        "NARWHAL_NODE_3_PIN": "true",
    }
    obs = {
        "engine-1": inspected("10.0.0.1", gpus=("0", "1"), name="NVIDIA B200"),
        "engine-2": inspected("10.0.0.2", gpus=("0", "1"), name="NVIDIA B200"),
        "engine-3": inspected("10.0.0.3", gpus=("0", "1", "2", "3"), name="NVIDIA B200"),
    }
    for entry in obs.values():
        entry["num_key_value_heads"] = 128
        entry["num_routed_experts"] = 256
        entry["mla"] = True

    fleet, launches_doc, _, _ = build_records(derive_hosts(env), env, obs, tmp_path / "discover")

    by_id = {entry["iid"]: entry for entry in fleet["engines"]}
    assert by_id["n3"]["role"] == "decode"
    assert by_id["n3"]["pin"] is True
    assert "pin" not in by_id["n1"]
    assert "pin" not in by_id["n2"]
    assert by_id["n3"]["hardware"] == {
        "accelerator": "NVIDIA B200",
        "accelerators_per_engine": 4,
        "tensor_parallel": 1,
        "data_parallel": 4,
        "expert_parallel": True,
    }
    assert launches_doc["engines"]["engine-3"]["serving_role"] == "decode"
    assert launches_doc["engines"]["engine-3"]["pin"] is True
    assert "pin" not in launches_doc["engines"]["engine-1"]
    selected = selected_launch(launches_doc, "engine-3", {"NARWHAL_FABRIC_INTERFACE": "eth0"})
    assert selected["role"] == "engine-3"
    assert selected["serving_role"] == "decode"
    assert selected["pin"] is True


def test_feasibility_and_slo_targets_exclude_decode_pinned_engine_from_prefill_pricing(tmp_path):
    env = {
        **FEASIBILITY_ENV,
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_2_SSH": "root@10.0.0.2",
        "NARWHAL_NODE_3_SSH": "root@10.0.0.3",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "4",
        "NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_3_ROLE": "decode",
        "NARWHAL_NODE_3_PIN": "true",
    }
    priced = settings(env)
    assert priced.gpus == 4

    shape = ModelShape.of(MLA_MOE_CONFIG)
    assert shape.kv_bytes_per_token == 61 * (512 + 64) * 2

    store_path = tmp_path / "profiles.json"
    store = ProfileStore(store_path)
    p_fast = nominal_profile(
        "n1",
        prefill_token_s=1e-4,
        token_interval_s=0.02,
        kv_capacity_tokens=100000,
        max_requests=8,
    )
    p_fast2 = nominal_profile(
        "n2",
        prefill_token_s=1e-4,
        token_interval_s=0.02,
        kv_capacity_tokens=100000,
        max_requests=8,
    )
    p_slow_prefill_decode = nominal_profile(
        "n3",
        prefill_token_s=9e-3,
        token_interval_s=0.03,
        kv_capacity_tokens=100000,
        max_requests=8,
    )
    for prof in (p_fast, p_fast2, p_slow_prefill_decode):
        store.put(prof)

    fleet = {
        "engines": [
            {"iid": "n1", "role": "prefill"},
            {"iid": "n2", "role": "prefill"},
            {"iid": "n3", "role": "decode", "pin": True},
        ],
        "engine": {"first_token_timeout_s": 0.5},
    }
    targets = slo_targets(
        fleet,
        ttft_s=None,
        tpot_s=None,
        router_overhead_s=0.05,
        calibration={"input_tokens": [1024]},
        profiles=store_path,
    )
    assert targets.basis["prefill_engine"] in {"n1", "n2"}
    assert targets.basis["decode_engine"] == "n3"


def test_fabric_compatible_transfer_peer_checks_full_parallel_shape(tmp_path):
    host = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "engine-2"))
    ep = Endpoint(host, "10.0.0.1", "eth0", "ucx_tcp", None)
    shared = {
        "image": "img",
        "model_config_sha256": "a" * 64,
        "accelerator": "NVIDIA B200",
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "transport": "ucx_tcp",
        "runtime": {
            "backend": "sglang",
            "connector": "mooncake",
            "model_dtype": "bfloat16",
            "kv_cache_dtype": "auto",
            "block_size": 64,
        },
    }
    swing = Engine("engine-1", host, ep, "eth0", 8, tmp_path / "l1", {}, shared, False, True, 1)
    dep36 = Engine(
        "engine-2",
        host,
        ep,
        "eth0",
        1,
        tmp_path / "l2",
        {},
        shared,
        False,
        True,
        36,
        expert_parallel=True,
    )
    bad_dcp = Engine(
        "engine-3",
        host,
        ep,
        "eth0",
        2,
        tmp_path / "l3",
        {},
        shared,
        False,
        True,
        4,
        expert_parallel=True,
        dcp_size=2,
    )

    assert _compatible_transfer_peer(swing, dep36) is True
    assert _compatible_transfer_peer(swing, bad_dcp) is False

    swing2 = Engine("engine-4", host, ep, "eth0", 8, tmp_path / "l4", {}, shared, False, True, 1)
    pinned_dep = Engine(
        "engine-2",
        host,
        ep,
        "eth0",
        1,
        tmp_path / "l2",
        {},
        shared,
        False,
        True,
        36,
        expert_parallel=True,
        serving_role="decode",
        pin=True,
    )
    peers = decode_peers({"engine-1": swing, "engine-2": pinned_dep, "engine-4": swing2})
    assert peers["engine-2"] in {"engine-1", "engine-4"}
    assert peers["engine-1"] == "engine-4"
    assert peers["engine-4"] == "engine-1"


def test_live_attestation_and_finalize_fleet_support_asymmetric_wide_ep(tmp_path, monkeypatch):
    base_contract = {
        "engine_version": "0.34.0",
        "image_digest": "sha256:" + "1" * 64,
        "transfer_version": "0.7.0",
        "connector_version": 2,
        "model_architecture": "DeepseekV3ForCausalLM",
        "model_dtype": "bfloat16",
        "kv_heads": 1,
        "head_size": 576,
        "hidden_layers": 61,
        "attention_backend": "FLASHINFER_MLA",
        "kv_cache_dtype": "auto",
        "cross_layers_blocks": False,
        "hybrid_kv_cache_manager": False,
        "connector": "NixlConnector",
        "kv_role": "kv_both",
        "transfer_mode": "pull",
        "speculative_config": "disabled",
        "speculative_cache_compatible": True,
        "enforce_handshake_compat": True,
    }
    fleet_doc = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "deepseek-v3",
        "engines": [
            {
                "iid": "n1",
                "url": "http://192.0.2.1:8001",
                "attestation_url": "http://192.0.2.1:9001/v1/attestation",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 8,
                    "tensor_parallel": 8,
                },
            },
            {
                "iid": "n2",
                "url": "http://192.0.2.2:8002",
                "attestation_url": "http://192.0.2.2:9002/v1/attestation",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 8,
                    "tensor_parallel": 8,
                },
            },
            {
                "iid": "n3",
                "url": "http://192.0.2.3:8003",
                "attestation_url": "http://192.0.2.3:9003/v1/attestation",
                "role": "decode",
                "pin": True,
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 36,
                    "tensor_parallel": 1,
                    "data_parallel": 36,
                    "expert_parallel": True,
                },
            },
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }
    fleet_path = tmp_path / "fleet.json"
    fleet_path.write_text(json.dumps(fleet_doc))

    identity = EngineIdentity("0.34.0", 1700000000.0)

    def make_payload(dp_size: int, ep_size: int, block_size: int = 128) -> dict:
        contract = EngineContract(**base_contract, dp_size=dp_size, ep_size=ep_size)
        sources = {
            name: "test"
            for name, val in contract.fields().items()
            if isinstance(val, bool) or (val is not None and val != "" and val != 0)
        }
        launch = {
            "args": ["--block-size", str(block_size)],
            "model_config_sha256": "a" * 64,
            "model_tree_sha256": "b" * 64,
            "model_sha256": None,
        }
        return make_attestation(AttestationDocument(contract, sources, launch), identity)

    payloads = {
        "http://192.0.2.1:9001/v1/attestation": make_payload(0, 0),
        "http://192.0.2.2:9002/v1/attestation": make_payload(0, 0),
        "http://192.0.2.3:9003/v1/attestation": make_payload(36, 36),
    }

    async def fake_fetch(*_args, **_kwargs):
        return identity

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url: str):
            return httpx.Response(200, json=payloads[url], request=httpx.Request("GET", url))

    monkeypatch.setattr(
        "narwhal.deployment.attestation_contract.fleet.fetch_spec_identity", fake_fetch
    )
    monkeypatch.setattr("narwhal.deployment.attestation_contract.fleet.httpx.Client", FakeClient)

    shared = finalize_fleet(fleet_path)
    assert shared.dp_size == 0
    assert shared.ep_size == 0

    loaded = load_fleet(fleet_path)
    for spec in loaded.engines:
        attested = asyncio.run(
            attest_identity(
                loaded,
                spec,
                payloads[spec.attestation_url],
                identify=fake_fetch,
            )
        )
        assert attested.failures == ()

    bad_payload = make_payload(16, 16)
    bad = asyncio.run(attest_identity(loaded, loaded.engines[2], bad_payload, identify=fake_fetch))
    assert any("contract.dp_size" in msg for msg in bad.failures)


@pytest.mark.parametrize("pinned_index", [0, 1], ids=["nodes-0-pin", "nodes-1-pin"])
def test_standalone_pin_without_role_is_accepted_across_spec_and_discovery(tmp_path, pinned_index):
    from narwhal.deployment.provision.discovery import node_role_pin

    layout_path = Path(__file__).resolve().parents[3] / "deploy/layouts/asymmetric-ep/fleet.yaml"
    doc = yaml.safe_load(layout_path.read_text())
    nodes = [
        {"node": "gpu-a", "gpus": 2},
        {"node": "gpu-b", "gpus": 2},
    ]
    nodes[pinned_index]["pin"] = True
    doc["spec"]["engines"]["nodes"] = nodes
    doc["spec"]["engines"]["launch"] = [
        {"name": "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE", "value": "2"},
        {"name": "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE", "value": "2"},
    ]

    assert fleet_spec.check_document(doc, target="kubernetes") == []

    runnable = copy.deepcopy(doc)
    runnable["metadata"]["uid"] = "11111111-1111-1111-1111-111111111111"
    runnable["spec"]["engines"]["image"] = "ghcr.io/example/vllm@sha256:" + "1" * 64
    runnable["spec"]["engines"]["apiKeySecret"] = {"name": "engine-key", "key": "key"}
    runnable["spec"]["controlTokenSecret"] = {"name": "router-token", "key": "token"}
    env = fleet_env.spec_env(runnable, state_claim="state", policy=VolumePolicy())
    env["NARWHAL_KUBERNETES_SERVICE_ACCOUNT"] = "narwhal"
    env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"] = "ghcr.io/example/narwhal@sha256:" + "2" * 64
    env["NARWHAL_KUBERNETES_FABRIC_IMAGE"] = "ghcr.io/example/host@sha256:" + "3" * 64
    env["NARWHAL_KUBERNETES_HAPROXY_IMAGE"] = "ghcr.io/example/haproxy@sha256:" + "4" * 64

    pinned_n = pinned_index + 1
    swing_n = 2 if pinned_n == 1 else 1
    assert env[f"NARWHAL_NODE_{pinned_n}_PIN"] == "true"
    assert f"NARWHAL_NODE_{pinned_n}_ROLE" not in env
    assert node_role_pin(env, pinned_n) == (None, True, [])
    assert k8s_inputs.inputs(env)
    assert size_problems(env, [1, 2]) == []

    ssh_env = {
        **ENV,
        "NARWHAL_NODE_1_SSH": "root@10.0.0.1",
        "NARWHAL_NODE_2_SSH": "root@10.0.0.2",
        "NARWHAL_NODE_1_GPU_IDS": "0,1",
        "NARWHAL_NODE_2_GPU_IDS": "0,1",
        "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "2",
        "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "2",
        f"NARWHAL_NODE_{pinned_n}_PIN": "true",
    }
    obs = {
        "engine-1": inspected("10.0.0.1", gpus=("0", "1"), name="NVIDIA B200"),
        "engine-2": inspected("10.0.0.2", gpus=("0", "1"), name="NVIDIA B200"),
    }
    fleet, _, _, _ = build_records(derive_hosts(ssh_env), ssh_env, obs, tmp_path / "discover")
    by_id = {entry["iid"]: entry for entry in fleet["engines"]}
    assert by_id[f"n{pinned_n}"]["role"] == "prefill"
    assert by_id[f"n{pinned_n}"]["pin"] is True
    assert by_id[f"n{swing_n}"]["role"] == "decode"
    assert "pin" not in by_id[f"n{swing_n}"]


@pytest.mark.parametrize(
    ("explicit_prefill_nodes", "expected_roles"),
    [
        pytest.param((1,), {"n1": "prefill", "n2": "decode"}, id="one-prefill-one-unassigned"),
        pytest.param(
            (1, 2),
            {"n1": "prefill", "n2": "prefill", "n3": "decode"},
            id="two-prefill-one-unassigned",
        ),
    ],
)
def test_build_records_assigns_decode_to_unassigned_when_explicit_prefill_covers_floor(
    tmp_path, explicit_prefill_nodes, expected_roles
):
    count = len(expected_roles)
    env = dict(ENV)
    obs = {}
    for idx in range(1, count + 1):
        env[f"NARWHAL_NODE_{idx}_SSH"] = f"root@10.0.0.{idx}"
        env[f"NARWHAL_NODE_{idx}_GPU_IDS"] = "0,1"
        env[f"NARWHAL_NODE_{idx}_TENSOR_PARALLEL_SIZE"] = "2"
        if idx in explicit_prefill_nodes:
            env[f"NARWHAL_NODE_{idx}_ROLE"] = "prefill"
        obs[f"engine-{idx}"] = inspected(f"10.0.0.{idx}", gpus=("0", "1"), name="NVIDIA B200")

    fleet, _, _, _ = build_records(derive_hosts(env), env, obs, tmp_path / "discover")
    roles = {entry["iid"]: entry["role"] for entry in fleet["engines"]}
    assert roles == expected_roles


def test_sglang_mla_with_triton_attention_passes_validation_and_finalize_fleet(
    tmp_path, monkeypatch
):
    from narwhal.deployment.attestation_contract.evidence import model_contract

    extracted = model_contract(
        {
            "architectures": ["DeepseekV3ForCausalLM"],
            "num_hidden_layers": 61,
            "hidden_size": 7168,
            "num_attention_heads": 128,
            "num_key_value_heads": 1,
            "head_dim": 576,
            "kv_lora_rank": 512,
        }
    )
    assert extracted["use_mla"] is True

    base_contract = {
        "engine_version": "0.5.9",
        "image_digest": "sha256:" + "1" * 64,
        "transfer_version": "0.3.2",
        "connector_version": 0,
        "model_architecture": "DeepseekV3ForCausalLM",
        "model_dtype": "bfloat16",
        "kv_heads": 1,
        "head_size": 576,
        "hidden_layers": 61,
        "attention_backend": "triton",
        "kv_cache_dtype": "auto",
        "cross_layers_blocks": None,
        "hybrid_kv_cache_manager": None,
        "connector": "mooncake",
        "kv_role": "",
        "transfer_mode": "",
        "speculative_config": "disabled",
        "speculative_cache_compatible": True,
        "enforce_handshake_compat": None,
        "mla": True,
    }
    fleet_doc = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "deepseek-v3",
        "engine": {"backend": "sglang", "connector": "mooncake"},
        "engines": [
            {
                "iid": "n1",
                "url": "http://192.0.2.1:8001",
                "attestation_url": "http://192.0.2.1:9001/v1/attestation",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 8,
                    "tensor_parallel": 8,
                },
            },
            {
                "iid": "n2",
                "url": "http://192.0.2.2:8002",
                "attestation_url": "http://192.0.2.2:9002/v1/attestation",
                "role": "prefill",
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 8,
                    "tensor_parallel": 8,
                },
            },
            {
                "iid": "n3",
                "url": "http://192.0.2.3:8003",
                "attestation_url": "http://192.0.2.3:9003/v1/attestation",
                "role": "decode",
                "pin": True,
                "hardware": {
                    "accelerator": "NVIDIA B200",
                    "accelerators_per_engine": 36,
                    "tensor_parallel": 1,
                    "data_parallel": 36,
                    "expert_parallel": True,
                },
            },
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }
    fleet_path = tmp_path / "sglang-mla-fleet.json"
    fleet_path.write_text(json.dumps(fleet_doc))

    identity = EngineIdentity("0.5.9", 1700000000.0)

    def make_payload(dp_size: int, ep_size: int) -> dict:
        contract = EngineContract(**base_contract, dp_size=dp_size, ep_size=ep_size)
        sources = {
            name: "test"
            for name, val in contract.fields().items()
            if isinstance(val, bool) or (val is not None and val != "" and val != 0)
        }
        launch = {
            "args": ["--page-size", "64"],
            "model_config_sha256": "a" * 64,
            "model_tree_sha256": "b" * 64,
            "model_sha256": None,
        }
        return make_attestation(AttestationDocument(contract, sources, launch), identity)

    payloads = {
        "http://192.0.2.1:9001/v1/attestation": make_payload(0, 0),
        "http://192.0.2.2:9002/v1/attestation": make_payload(0, 0),
        "http://192.0.2.3:9003/v1/attestation": make_payload(36, 36),
    }

    async def fake_fetch(*_args, **_kwargs):
        return identity

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url: str):
            return httpx.Response(200, json=payloads[url], request=httpx.Request("GET", url))

    monkeypatch.setattr(
        "narwhal.deployment.attestation_contract.fleet.fetch_spec_identity", fake_fetch
    )
    monkeypatch.setattr("narwhal.deployment.attestation_contract.fleet.httpx.Client", FakeClient)

    shared = finalize_fleet(fleet_path)
    assert shared.mla is True
    assert shared.attention_backend == "triton"

    loaded = load_fleet(fleet_path)
    loaded.validate()

    non_mla = copy.deepcopy(loaded)
    non_mla.engine_contract = EngineContract(**{**shared.fields(), "mla": None})
    with pytest.raises(ValueError, match="KV heads"):
        non_mla.validate()
