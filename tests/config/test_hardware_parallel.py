"""Tests for DP, EP, DWDP, and DCP hardware fields on FleetConfig."""

from __future__ import annotations

import json

import pytest

from narwhal.config.loading import load
from narwhal.config.serialization import document


@pytest.mark.parametrize(
    ("hardware", "expected_ranks"),
    [
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 1,
                "data_parallel": 8,
                "expert_parallel": True,
            },
            8,
            id="dep8",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA GB200",
                "accelerators_per_engine": 12,
                "tensor_parallel": 1,
                "data_parallel": 12,
                "expert_parallel": True,
                "dwdp": True,
            },
            12,
            id="dep12-dwdp",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA GB200",
                "accelerators_per_engine": 16,
                "tensor_parallel": 4,
                "data_parallel": 4,
                "expert_parallel": True,
                "dcp_size": 2,
            },
            16,
            id="dp4-tp4-dcp2",
        ),
    ],
)
def test_fleet_config_round_trips_wide_ep_hardware_layouts(
    fleet, write_fleet, hardware, expected_ranks
):
    raw = {**fleet, "hardware": hardware}

    cfg = load(write_fleet(raw))

    assert cfg.hardware is not None
    assert cfg.hardware.parallel_ranks == expected_ranks
    assert document(cfg)["hardware"] == hardware


def test_tp_only_hardware_serialization_omits_default_parallel_fields(fleet, write_fleet):
    tp_only = {"accelerator": "NVIDIA B200", "accelerators_per_engine": 4, "tensor_parallel": 4}
    explicit_defaults = {
        **tp_only,
        "data_parallel": 1,
        "expert_parallel": False,
        "dwdp": False,
        "dcp_size": 1,
    }

    bare_bytes = json.dumps(
        document(load(write_fleet({**fleet, "hardware": tp_only}))), sort_keys=True
    )
    default_bytes = json.dumps(
        document(load(write_fleet({**fleet, "hardware": explicit_defaults}))), sort_keys=True
    )

    assert bare_bytes == default_bytes
    assert (
        document(load(write_fleet({**fleet, "hardware": explicit_defaults})))["hardware"] == tp_only
    )


@pytest.mark.parametrize(
    ("hardware", "match"),
    [
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 1,
                "data_parallel": 0,
            },
            "hardware.data_parallel must be at least 1",
            id="zero-dp",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 4,
                "data_parallel": 4,
            },
            r"hardware\.data_parallel \(4\) \* hardware\.tensor_parallel \(4\) must equal",
            id="rank-product-mismatch",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 1,
                "data_parallel": 8,
                "dwdp": True,
            },
            "hardware.dwdp requires hardware.expert_parallel",
            id="dwdp-without-ep",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 4,
                "data_parallel": 2,
                "dcp_size": 3,
            },
            r"hardware\.dcp_size \(3\) must divide hardware\.tensor_parallel \(4\)",
            id="dcp-not-dividing-tp",
        ),
        pytest.param(
            {
                "accelerator": "NVIDIA B200",
                "accelerators_per_engine": 8,
                "tensor_parallel": 1,
                "data_parallel": 8,
                "expert_parallel": "yes",
            },
            "hardware.expert_parallel must be a boolean",
            id="non-bool-ep",
        ),
    ],
)
def test_fleet_config_rejects_invalid_parallel_hardware(fleet, write_fleet, hardware, match):
    with pytest.raises(ValueError, match=match):
        load(write_fleet({**fleet, "hardware": hardware}))


def test_fleet_config_rejects_contract_kv_heads_not_divisible_by_tp(complete_fleet, fleet_with):
    with pytest.raises(ValueError, match=r"engine_contract\.kv_heads \(6\) is not divisible"):
        load(
            fleet_with(
                {
                    "engine_contract.kv_heads": 6,
                    "hardware": {
                        "accelerator": "NVIDIA B200",
                        "accelerators_per_engine": 4,
                        "tensor_parallel": 4,
                    },
                },
                base=complete_fleet,
            )
        )
